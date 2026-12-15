from __future__ import annotations

import threading
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, sessionmaker

from invoiceflow import idempotency
from invoiceflow.db import utcnow
from invoiceflow.models import IdempotencyRecord
from invoiceflow.tenancy import Repository
from tests.conftest import TenantCtx

YEAR = utcnow().year


def ledger_count(session_factory: sessionmaker[Session]) -> int:
    with session_factory() as session:
        return int(session.execute(text("SELECT COUNT(*) FROM ledger_entries")).scalar_one())


def test_partial_then_full_payment(tenant: TenantCtx) -> None:
    invoice = tenant.invoice(issue=True)
    first = tenant.pay(invoice["id"], 4000)
    assert first.status_code == 201
    body = first.json()
    assert body["payment"]["amount_minor"] == 4000
    assert body["payment"]["kind"] == "payment"
    assert body["invoice"]["status"] == "partially_paid"
    assert body["invoice"]["balance_due_minor"] == 6000

    second = tenant.pay(invoice["id"], 6000).json()
    assert second["invoice"]["status"] == "paid"
    assert second["invoice"]["balance_due_minor"] == 0

    detail = tenant.get(f"/v1/invoices/{invoice['id']}").json()
    assert [e["amount_minor"] for e in detail["ledger"]] == [4000, 6000]
    assert detail["amount_paid_minor"] == 10000


@pytest.mark.parametrize(
    ("amount", "currency", "status", "code"),
    [
        (10001, "USD", 422, "overpayment"),
        (100, "EUR", 422, "currency_mismatch"),
        (0, "USD", 422, "validation_error"),
        (-5, "USD", 422, "validation_error"),
    ],
)
def test_payment_rejections(
    tenant: TenantCtx, amount: int, currency: str, status: int, code: str
) -> None:
    invoice = tenant.invoice(issue=True)
    response = tenant.pay(invoice["id"], amount, currency=currency)
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    if code == "overpayment":
        assert response.json()["error"]["details"] == {"balance_due_minor": 10000}


def test_draft_void_and_paid_invoices_are_not_payable(tenant: TenantCtx) -> None:
    draft = tenant.invoice()
    voided = tenant.invoice(issue=True)
    tenant.post(f"/v1/invoices/{voided['id']}/void")
    paid = tenant.invoice(issue=True)
    tenant.pay(paid["id"], 10000)
    for invoice in (draft, voided, paid):
        response = tenant.pay(invoice["id"], 1)
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "invoice_not_payable"


def test_same_key_same_body_replays_stored_response(
    tenant: TenantCtx, session_factory: sessionmaker[Session]
) -> None:
    invoice = tenant.invoice(issue=True)
    first = tenant.pay(invoice["id"], 2500, key="key-1")
    tenant.pay(invoice["id"], 1000)  # balance changes in between
    replay = tenant.pay(invoice["id"], 2500, key="key-1")

    assert first.headers["Idempotent-Replayed"] == "false"
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert replay.status_code == first.status_code == 201
    assert replay.json() == first.json()
    assert ledger_count(session_factory) == 2


def test_same_key_different_body_is_422(tenant: TenantCtx) -> None:
    invoice = tenant.invoice(issue=True)
    other = tenant.invoice(issue=True)
    tenant.pay(invoice["id"], 2500, key="key-1")
    for response in (
        tenant.pay(invoice["id"], 2600, key="key-1"),
        tenant.pay(other["id"], 2500, key="key-1"),
    ):
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "idempotency_key_reused"


def test_failed_requests_are_not_stored(tenant: TenantCtx) -> None:
    invoice = tenant.invoice(issue=True)
    assert tenant.pay(invoice["id"], 99999, key="retry-me").status_code == 422
    assert tenant.pay(invoice["id"], 100, key="retry-me").status_code == 201


def test_idempotency_keys_are_per_tenant(tenant: TenantCtx, other_tenant: TenantCtx) -> None:
    mine, theirs = tenant.invoice(issue=True), other_tenant.invoice(issue=True)
    assert tenant.pay(mine["id"], 100, key="shared").status_code == 201
    assert (
        other_tenant.pay(theirs["id"], 100, key="shared").headers["Idempotent-Replayed"] == "false"
    )


def test_missing_idempotency_key_is_rejected(tenant: TenantCtx) -> None:
    invoice = tenant.invoice(issue=True)
    response = tenant.post(
        f"/v1/invoices/{invoice['id']}/payments", {"amount_minor": 1, "currency": "USD"}
    )
    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["loc"] == ["header", "Idempotency-Key"]


def test_concurrent_duplicates_apply_once(
    tenant: TenantCtx, session_factory: sessionmaker[Session]
) -> None:
    invoice = tenant.invoice(issue=True)
    results: list[Any] = []
    lock = threading.Lock()

    def attempt() -> None:
        response = tenant.pay(invoice["id"], 700, key="concurrent")
        with lock:
            results.append(response)

    threads = [threading.Thread(target=attempt) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert {r.status_code for r in results} == {201}
    assert sorted(r.headers["Idempotent-Replayed"] for r in results).count("false") == 1
    assert len({r.json()["payment"]["id"] for r in results}) == 1
    assert ledger_count(session_factory) == 1


def test_race_loser_rolls_back_and_replays(
    tenant: TenantCtx, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulate two requests that both passed the lookup before either committed."""
    invoice = tenant.invoice(issue=True)
    winner = tenant.pay(invoice["id"], 700, key="race")

    real_find = idempotency.find_record
    calls = 0

    def stale_find(repo: Repository, key: str) -> IdempotencyRecord | None:
        nonlocal calls
        calls += 1
        return None if calls == 1 else real_find(repo, key)

    monkeypatch.setattr(idempotency, "find_record", stale_find)
    loser = tenant.pay(invoice["id"], 700, key="race")

    assert loser.status_code == 201
    assert loser.headers["Idempotent-Replayed"] == "true"
    assert loser.json() == winner.json()
    assert ledger_count(session_factory) == 1
    with session_factory() as session:
        Repository(session, tenant.id)
        assert session.scalar(select(func.count()).select_from(IdempotencyRecord)) == 1


def test_credit_notes(tenant: TenantCtx) -> None:
    invoice = tenant.invoice(issue=True)
    url = f"/v1/invoices/{invoice['id']}/credit-notes"
    note = tenant.post(url, {"amount_minor": 1500, "reason": "Late delivery"})
    assert note.status_code == 201
    assert note.json()["number"] == f"CN-{YEAR}-0001"
    assert note.json()["currency"] == "USD"

    after = tenant.get(f"/v1/invoices/{invoice['id']}").json()
    assert after["status"] == "issued"
    assert after["amount_credited_minor"] == 1500
    assert after["balance_due_minor"] == 8500
    assert after["total_minor"] == 10000  # the issued document itself is unchanged
    assert after["ledger"][0]["credit_note_id"] == note.json()["id"]

    too_much = tenant.post(url, {"amount_minor": 8501, "reason": "x"})
    assert too_much.status_code == 422
    assert too_much.json()["error"]["code"] == "credit_exceeds_balance"

    tenant.pay(invoice["id"], 500)
    rest = tenant.post(url, {"amount_minor": 8000, "reason": "write-off"})
    assert rest.json()["number"] == f"CN-{YEAR}-0002"
    assert tenant.get(f"/v1/invoices/{invoice['id']}").json()["status"] == "paid"


def test_credit_note_requires_issued_invoice(tenant: TenantCtx) -> None:
    draft = tenant.invoice()
    response = tenant.post(
        f"/v1/invoices/{draft['id']}/credit-notes", {"amount_minor": 1, "reason": "x"}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "invoice_not_creditable"
