from __future__ import annotations

import threading
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from invoiceflow import services
from invoiceflow.db import utcnow
from invoiceflow.models import ImmutableRecordError, Invoice, LedgerEntry
from invoiceflow.tenancy import Repository
from tests.conftest import TenantCtx

YEAR = utcnow().year


def test_create_invoice_with_lines(tenant: TenantCtx) -> None:
    invoice = tenant.invoice(
        lines=[
            {"description": "Design", "quantity": "12.5", "unit_price_minor": 15000},
            {"description": "Hosting", "quantity": 1, "unit_price_minor": 4999, "tax_bps": 825},
        ],
        invoice_discount_minor=1000,
        memo="hello",
        due_date="2027-01-31",
    )
    assert invoice["status"] == "draft"
    assert invoice["number"] is None
    assert [line["subtotal_minor"] for line in invoice["lines"]] == [187500, 4999]
    assert [line["discount_minor"] for line in invoice["lines"]] == [974, 26]
    assert invoice["lines"][1]["tax_minor"] == 410  # (4999 - 26) x 8.25% = 410.27
    assert invoice["total_minor"] == 187500 + 4999 - 1000 + 410
    assert invoice["balance_due_minor"] == invoice["total_minor"]
    assert invoice["lines"][0]["quantity"] == "12.5"
    assert invoice["due_date"] == "2027-01-31"


@pytest.mark.parametrize(
    ("patch", "code"),
    [
        (
            {"lines": [{"description": "x", "quantity": 1.5, "unit_price_minor": 1}]},
            "validation_error",
        ),
        (
            {"lines": [{"description": "x", "quantity": "1.00001", "unit_price_minor": 1}]},
            "validation_error",
        ),
        (
            {"lines": [{"description": "x", "quantity": "1", "unit_price_minor": 1.0}]},
            "validation_error",
        ),
        ({"currency": "XYZ"}, "validation_error"),
        ({"lines": []}, "validation_error"),
        ({"invoice_discount_minor": 10**9}, "pricing_error"),
        ({"unknown": 1}, "validation_error"),
    ],
)
def test_invalid_invoice_payloads(tenant: TenantCtx, patch: dict[str, object], code: str) -> None:
    body = {
        "customer_id": tenant.customer(),
        "currency": "USD",
        "lines": [{"description": "x", "quantity": "1", "unit_price_minor": 100}],
        **patch,
    }
    response = tenant.post("/v1/invoices", body)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == code


def test_draft_can_be_edited(tenant: TenantCtx) -> None:
    invoice = tenant.invoice()
    response = tenant.patch(
        f"/v1/invoices/{invoice['id']}",
        {
            "memo": "updated",
            "lines": [{"description": "New", "quantity": "3", "unit_price_minor": 100}],
        },
    )
    assert response.status_code == 200
    assert response.json()["memo"] == "updated"
    assert response.json()["total_minor"] == 300

    other_customer = tenant.customer("Other")
    response = tenant.patch(
        f"/v1/invoices/{invoice['id']}",
        {
            "customer_id": other_customer,
            "currency": "EUR",
            "invoice_discount_minor": 50,
            "due_date": None,
        },
    )
    body = response.json()
    assert (body["customer_id"], body["currency"], body["total_minor"]) == (
        other_customer,
        "EUR",
        250,
    )


def test_issued_invoice_is_immutable(tenant: TenantCtx) -> None:
    invoice = tenant.invoice(issue=True)
    response = tenant.patch(f"/v1/invoices/{invoice['id']}", {"memo": "changed"})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "invoice_immutable"


def test_orm_guard_blocks_direct_edits_of_issued_invoices(
    tenant: TenantCtx, session_factory: sessionmaker[Session]
) -> None:
    invoice = tenant.invoice(issue=True)
    with session_factory() as session:
        Repository(session, tenant.id)
        row = session.scalars(select(Invoice)).one()
        row.total_minor = 1
        with pytest.raises(ImmutableRecordError, match="credit note"):
            session.flush()
    with session_factory() as session:
        Repository(session, tenant.id)
        line = session.scalars(select(Invoice)).one().lines[0]
        line.description = "rewritten"
        with pytest.raises(ImmutableRecordError, match="lines"):
            session.flush()
    assert (
        tenant.get(f"/v1/invoices/{invoice['id']}").json()["lines"][0]["description"]
        == "Consulting"
    )


def test_issue_assigns_sequential_numbers_per_tenant(
    tenant: TenantCtx, other_tenant: TenantCtx
) -> None:
    numbers = [tenant.invoice(issue=True)["number"] for _ in range(3)]
    assert numbers == [f"INV-{YEAR}-0001", f"INV-{YEAR}-0002", f"INV-{YEAR}-0003"]
    assert other_tenant.invoice(issue=True)["number"] == f"INV-{YEAR}-0001"


def test_failed_issue_does_not_consume_a_number(tenant: TenantCtx) -> None:
    invoice = tenant.invoice(issue=True)
    again = tenant.post(f"/v1/invoices/{invoice['id']}/issue")
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "illegal_transition"
    assert tenant.invoice(issue=True)["number"] == f"INV-{YEAR}-0002"


def test_threaded_issuance_is_gapless(
    tenant: TenantCtx, session_factory: sessionmaker[Session]
) -> None:
    invoice_ids = [uuid.UUID(tenant.invoice()["id"]) for _ in range(12)]
    errors: list[BaseException] = []

    def issue(invoice_id: uuid.UUID) -> None:
        try:
            with session_factory() as session:
                services.issue_invoice(Repository(session, tenant.id), invoice_id)
                session.commit()
        except BaseException as exc:  # pragma: no cover - surfaced by the assert below
            errors.append(exc)

    threads = [threading.Thread(target=issue, args=(i,)) for i in invoice_ids]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    numbers = sorted(i["number"] for i in tenant.get("/v1/invoices", limit=100).json()["data"])
    assert numbers == [f"INV-{YEAR}-{n:04d}" for n in range(1, 13)]


def test_void_draft_and_issued(tenant: TenantCtx) -> None:
    for invoice in (tenant.invoice(), tenant.invoice(issue=True)):
        response = tenant.post(f"/v1/invoices/{invoice['id']}/void")
        assert response.status_code == 200
        assert response.json()["status"] == "void"
        assert response.json()["voided_at"] is not None
        assert tenant.post(f"/v1/invoices/{invoice['id']}/issue").status_code == 409


def test_cannot_void_with_ledger_entries(tenant: TenantCtx) -> None:
    invoice = tenant.invoice(issue=True)
    tenant.post(f"/v1/invoices/{invoice['id']}/credit-notes", {"amount_minor": 100, "reason": "x"})
    response = tenant.post(f"/v1/invoices/{invoice['id']}/void")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "invoice_has_ledger_entries"


def test_cannot_void_paid_invoice(tenant: TenantCtx) -> None:
    invoice = tenant.invoice(issue=True)
    tenant.pay(invoice["id"], invoice["total_minor"])
    response = tenant.post(f"/v1/invoices/{invoice['id']}/void")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "illegal_transition"


def test_zero_total_invoice_is_paid_on_issue(tenant: TenantCtx) -> None:
    invoice = tenant.invoice(
        lines=[{"description": "Free", "quantity": "1", "unit_price_minor": 0}], issue=True
    )
    assert invoice["status"] == "paid"


def test_list_pagination_and_filter(tenant: TenantCtx) -> None:
    created = [tenant.invoice()["id"] for _ in range(5)]
    tenant.post(f"/v1/invoices/{created[0]}/issue")

    seen: list[str] = []
    cursor = None
    while True:
        params: dict[str, object] = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        page = tenant.get("/v1/invoices", **params).json()
        seen += [i["id"] for i in page["data"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == list(reversed(created))

    issued = tenant.get("/v1/invoices", status="issued").json()["data"]
    assert [i["id"] for i in issued] == [created[0]]

    customers = tenant.get("/v1/customers", limit=3).json()
    assert len(customers["data"]) == 3
    assert customers["next_cursor"]


def test_bad_cursor_and_limit(tenant: TenantCtx) -> None:
    response = tenant.get("/v1/invoices", cursor="not-a-cursor")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_cursor"
    assert tenant.get("/v1/invoices", limit=0).status_code == 422


def test_ledger_is_append_only(tenant: TenantCtx, session_factory: sessionmaker[Session]) -> None:
    invoice = tenant.invoice(issue=True)
    tenant.pay(invoice["id"], 100)
    for mutate in (
        lambda s, e: setattr(e, "amount_minor", 1),
        lambda s, e: s.delete(e),
    ):
        with session_factory() as session:
            Repository(session, tenant.id)
            entry = session.scalars(select(LedgerEntry)).one()
            mutate(session, entry)
            with pytest.raises(ImmutableRecordError, match="append-only"):
                session.flush()


def test_raw_sql_can_still_be_read_back(
    tenant: TenantCtx, session_factory: sessionmaker[Session]
) -> None:
    tenant.invoice(issue=True)
    with session_factory() as session:
        quantity = session.execute(text("SELECT quantity FROM invoice_lines")).scalar_one()
    assert quantity == 20000  # stored as integer ten-thousandths: exact, no REAL columns
