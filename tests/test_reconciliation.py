from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from invoiceflow import services
from invoiceflow.db import Base, utcnow
from invoiceflow.models import LedgerKind
from invoiceflow.tenancy import Repository
from tests.conftest import TenantCtx


def problems(session_factory: sessionmaker[Session], tenant: TenantCtx) -> list[str]:
    with session_factory() as session:
        return [d.problem for d in services.reconcile(Repository(session, tenant.id))]


def raw_ledger_entry(session: Session, tenant: TenantCtx, invoice_id: str, amount: int) -> None:
    # Core insert on the table bypasses the ORM guards, like a buggy script or manual SQL would.
    session.execute(
        Base.metadata.tables["ledger_entries"]
        .insert()
        .values(
            id=uuid.uuid4(),
            tenant_id=tenant.id,
            invoice_id=uuid.UUID(invoice_id),
            kind=LedgerKind.PAYMENT,
            amount_minor=amount,
            currency="USD",
            created_at=utcnow(),
        )
    )


def test_consistent_books_reconcile(tenant: TenantCtx, other_tenant: TenantCtx) -> None:
    paid = tenant.invoice(issue=True)
    tenant.pay(paid["id"], 10000)
    partial = tenant.invoice(issue=True)
    tenant.post(f"/v1/invoices/{partial['id']}/credit-notes", {"amount_minor": 100, "reason": "x"})
    tenant.post(
        "/v1/payment-events",
        {
            "provider": "p",
            "provider_event_id": "e",
            "invoice_id": partial["id"],
            "amount_minor": 99999,
            "currency": "USD",
        },
    )
    tenant.invoice()
    other_tenant.invoice(issue=True)

    response = tenant.get("/v1/reconciliation").json()
    assert response == {"ok": True, "discrepancies": []}


def test_reconciliation_finds_tampering(
    tenant: TenantCtx, session_factory: sessionmaker[Session]
) -> None:
    paid = tenant.invoice(issue=True)
    tenant.pay(paid["id"], 10000)
    issued = tenant.invoice(issue=True)
    draft = tenant.invoice()
    tenant.post(
        "/v1/payment-events",
        {
            "provider": "p",
            "provider_event_id": "e",
            "invoice_id": issued["id"],
            "amount_minor": 50,
            "currency": "USD",
        },
    )
    assert problems(session_factory, tenant) == []

    with session_factory() as session:
        session.execute(
            text("UPDATE invoices SET status = 'partially_paid' WHERE number = :n"),
            {"n": paid["number"]},
        )
        raw_ledger_entry(session, tenant, paid["id"], 1)
        raw_ledger_entry(session, tenant, draft["id"], 5)
        session.execute(
            text("UPDATE invoice_lines SET total_minor = total_minor + 1 WHERE invoice_id = :i"),
            {"i": uuid.UUID(issued["id"]).hex},
        )
        session.execute(text("UPDATE payment_events SET applied_minor = applied_minor - 1"))
        session.commit()

    found = problems(session_factory, tenant)
    assert "settled 10001 exceeds total 10000" in found
    assert "status is partially_paid, ledger implies paid" in found
    assert "ledger entries on a draft invoice" in found
    assert "lines sum to 10001, invoice total is 10000" in found
    assert "applied + unapplied does not equal amount" in found
    assert "applied 49 but ledger has 50" in found

    report = tenant.get("/v1/reconciliation").json()
    assert report["ok"] is False
    assert len(report["discrepancies"]) == len(found)
