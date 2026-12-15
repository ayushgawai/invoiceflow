from __future__ import annotations

import threading
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from invoiceflow import services
from invoiceflow.models import PaymentEvent
from invoiceflow.tenancy import Repository
from tests.conftest import TenantCtx


def event(
    invoice_id: str, amount: int = 4000, event_id: str = "evt_1", currency: str = "USD"
) -> dict[str, Any]:
    return {
        "provider": "stripe",
        "provider_event_id": event_id,
        "invoice_id": invoice_id,
        "amount_minor": amount,
        "currency": currency,
    }


def ledger_count(session_factory: sessionmaker[Session]) -> int:
    with session_factory() as session:
        return int(session.execute(text("SELECT COUNT(*) FROM ledger_entries")).scalar_one())


def test_event_is_applied_once(tenant: TenantCtx, session_factory: sessionmaker[Session]) -> None:
    invoice = tenant.invoice(issue=True)
    first = tenant.post("/v1/payment-events", event(invoice["id"]))
    assert first.status_code == 201
    assert first.json()["outcome"] == "applied"
    assert first.json()["applied_minor"] == 4000

    duplicate = tenant.post("/v1/payment-events", event(invoice["id"]))
    assert duplicate.status_code == 200
    assert duplicate.json() == first.json()
    assert ledger_count(session_factory) == 1

    detail = tenant.get(f"/v1/invoices/{invoice['id']}").json()
    assert detail["status"] == "partially_paid"
    assert detail["ledger"][0]["reference"] == "stripe:evt_1"
    assert detail["ledger"][0]["payment_event_id"] == first.json()["id"]


def test_same_event_id_with_different_payload_is_422(tenant: TenantCtx) -> None:
    invoice = tenant.invoice(issue=True)
    tenant.post("/v1/payment-events", event(invoice["id"]))
    response = tenant.post("/v1/payment-events", event(invoice["id"], amount=4001))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "event_conflict"


def test_overpayment_is_kept_as_unapplied(tenant: TenantCtx) -> None:
    invoice = tenant.invoice(issue=True)
    response = tenant.post("/v1/payment-events", event(invoice["id"], amount=15000)).json()
    assert response["outcome"] == "overpaid"
    assert (response["applied_minor"], response["unapplied_minor"]) == (10000, 5000)
    assert tenant.get(f"/v1/invoices/{invoice['id']}").json()["status"] == "paid"

    again = tenant.post(
        "/v1/payment-events", event(invoice["id"], amount=300, event_id="evt_2")
    ).json()
    assert (again["outcome"], again["applied_minor"], again["unapplied_minor"]) == (
        "overpaid",
        0,
        300,
    )


def test_unmatched_events(tenant: TenantCtx) -> None:
    issued = tenant.invoice(issue=True)
    draft = tenant.invoice()
    voided = tenant.invoice(issue=True)
    tenant.post(f"/v1/invoices/{voided['id']}/void")
    cases = [
        event(str(uuid.uuid4()), event_id="unknown"),
        event(issued["id"], event_id="wrong-currency", currency="EUR"),
        event(draft["id"], event_id="draft"),
        event(voided["id"], event_id="void"),
    ]
    for body in cases:
        response = tenant.post("/v1/payment-events", body).json()
        assert response["outcome"] == "unmatched", body
        assert response["unapplied_minor"] == body["amount_minor"]
    assert tenant.get(f"/v1/invoices/{issued['id']}").json()["amount_paid_minor"] == 0


def test_concurrent_duplicate_events_apply_once(
    tenant: TenantCtx, session_factory: sessionmaker[Session]
) -> None:
    invoice = tenant.invoice(issue=True)
    statuses: list[int] = []
    lock = threading.Lock()

    def deliver() -> None:
        response = tenant.post("/v1/payment-events", event(invoice["id"], event_id="evt_dup"))
        with lock:
            statuses.append(response.status_code)

    threads = [threading.Thread(target=deliver) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(statuses) == [200] * 7 + [201]
    assert ledger_count(session_factory) == 1


def test_event_race_loser_replays(
    tenant: TenantCtx, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    invoice = tenant.invoice(issue=True)
    winner = tenant.post("/v1/payment-events", event(invoice["id"]))

    real_find = services.find_payment_event
    calls = 0

    def stale_find(repo: Repository, provider: str, event_id: str) -> PaymentEvent | None:
        nonlocal calls
        calls += 1
        return None if calls == 1 else real_find(repo, provider, event_id)

    monkeypatch.setattr(services, "find_payment_event", stale_find)
    loser = tenant.post("/v1/payment-events", event(invoice["id"]))
    assert loser.status_code == 200
    assert loser.json() == winner.json()
    assert ledger_count(session_factory) == 1
