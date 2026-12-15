from __future__ import annotations

import uuid

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session, sessionmaker

from invoiceflow.db import Base, CrossTenantWriteError, UnscopedQueryError
from invoiceflow.models import Customer, Invoice, LedgerEntry
from invoiceflow.tenancy import Repository, hash_api_key, issue_api_key
from tests.conftest import TenantCtx


def test_every_table_is_tenant_scoped() -> None:
    for table in Base.metadata.sorted_tables:
        if table.name != "tenants":
            assert "tenant_id" in table.columns, table.name


def test_requests_without_or_with_bad_key_are_401(tenant: TenantCtx) -> None:
    for headers in ({}, {"X-API-Key": "ifk_wrong"}):
        response = tenant.client.get("/v1/invoices", headers=headers)
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "unauthenticated"


def test_api_keys_are_stored_hashed(
    tenant: TenantCtx, session_factory: sessionmaker[Session]
) -> None:
    with session_factory() as session:
        rows = session.execute(text("SELECT prefix, key_hash FROM api_keys")).all()
    assert len(rows) == 1
    prefix, key_hash = rows[0]
    assert key_hash == hash_api_key(tenant.api_key)
    assert tenant.api_key not in key_hash
    assert tenant.api_key.startswith(prefix)


def test_second_key_and_revocation(
    tenant: TenantCtx, session_factory: sessionmaker[Session]
) -> None:
    with session_factory() as session:
        second = issue_api_key(session, tenant.id)
        session.commit()
    assert tenant.client.get("/v1/invoices", headers={"X-API-Key": second}).status_code == 200
    with session_factory() as session:
        session.execute(text("UPDATE api_keys SET revoked_at = CURRENT_TIMESTAMP"))
        session.commit()
    assert tenant.client.get("/v1/invoices", headers={"X-API-Key": second}).status_code == 401


def test_tenant_cannot_read_other_tenants_data(tenant: TenantCtx, other_tenant: TenantCtx) -> None:
    theirs = other_tenant.invoice(issue=True)
    their_customer = theirs["customer_id"]

    for url in (f"/v1/invoices/{theirs['id']}", f"/v1/customers/{their_customer}"):
        response = tenant.get(url)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"

    assert tenant.get("/v1/invoices").json()["data"] == []
    assert tenant.get("/v1/customers").json()["data"] == []
    assert other_tenant.get(f"/v1/invoices/{theirs['id']}").status_code == 200


def test_guessed_ids_get_404_never_403(tenant: TenantCtx, other_tenant: TenantCtx) -> None:
    theirs = other_tenant.invoice()
    for invoice_id in (theirs["id"], str(uuid.uuid4())):
        assert tenant.get(f"/v1/invoices/{invoice_id}").status_code == 404
        assert tenant.post(f"/v1/invoices/{invoice_id}/issue").status_code == 404


def test_tenant_cannot_update_or_transition_other_tenants_invoice(
    tenant: TenantCtx, other_tenant: TenantCtx
) -> None:
    draft = other_tenant.invoice()
    issued = other_tenant.invoice(issue=True)

    assert tenant.patch(f"/v1/invoices/{draft['id']}", {"memo": "pwned"}).status_code == 404
    assert tenant.post(f"/v1/invoices/{draft['id']}/issue").status_code == 404
    assert tenant.post(f"/v1/invoices/{issued['id']}/void").status_code == 404
    credit = tenant.post(
        f"/v1/invoices/{issued['id']}/credit-notes", {"amount_minor": 1, "reason": "x"}
    )
    assert credit.status_code == 404

    after = other_tenant.get(f"/v1/invoices/{draft['id']}").json()
    assert after["memo"] is None
    assert after["status"] == "draft"


def test_tenant_cannot_pay_other_tenants_invoice(
    tenant: TenantCtx, other_tenant: TenantCtx
) -> None:
    theirs = other_tenant.invoice(issue=True)
    assert tenant.pay(theirs["id"], 100).status_code == 404

    event = tenant.post(
        "/v1/payment-events",
        {
            "provider": "stripe",
            "provider_event_id": "evt_1",
            "invoice_id": theirs["id"],
            "amount_minor": 100,
            "currency": "USD",
        },
    )
    assert event.status_code == 201
    assert event.json()["outcome"] == "unmatched"
    assert other_tenant.get(f"/v1/invoices/{theirs['id']}").json()["amount_paid_minor"] == 0


def test_cannot_invoice_other_tenants_customer(tenant: TenantCtx, other_tenant: TenantCtx) -> None:
    their_customer = other_tenant.customer()
    response = tenant.post(
        "/v1/invoices",
        {
            "customer_id": their_customer,
            "currency": "USD",
            "lines": [{"description": "x", "quantity": "1", "unit_price_minor": 1}],
        },
    )
    assert response.status_code == 404
    assert response.json()["error"]["message"] == "customer not found"


def test_unscoped_queries_are_refused(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as session:
        for stmt in (
            select(Invoice),
            select(func.sum(LedgerEntry.amount_minor)),
            update(Customer).values(name="x"),
        ):
            with pytest.raises(UnscopedQueryError):
                session.execute(stmt)


def test_repository_only_sees_its_tenant(
    tenant: TenantCtx, other_tenant: TenantCtx, session_factory: sessionmaker[Session]
) -> None:
    mine, theirs = tenant.customer("mine"), other_tenant.customer("theirs")
    with session_factory() as session:
        repo = Repository(session, tenant.id)
        names = session.scalars(select(Customer.name)).all()
        assert names == ["mine"]
        assert repo.find(Customer, uuid.UUID(theirs)) is None
        assert repo.get(Customer, uuid.UUID(mine)).name == "mine"


def test_cross_tenant_writes_are_refused(
    tenant: TenantCtx, other_tenant: TenantCtx, session_factory: sessionmaker[Session]
) -> None:
    with session_factory() as session:
        Repository(session, tenant.id)
        session.add(Customer(tenant_id=other_tenant.id, name="sneaky"))
        with pytest.raises(CrossTenantWriteError):
            session.flush()

    with session_factory() as session:
        session.add(Customer(name="orphan"))
        with pytest.raises(CrossTenantWriteError):
            session.flush()

    theirs = other_tenant.customer()
    with session_factory() as session:
        Repository(session, other_tenant.id)
        customer = session.scalars(select(Customer)).one()
        assert str(customer.id) == theirs
        session.info["tenant_id"] = tenant.id
        customer.name = "renamed"
        with pytest.raises(CrossTenantWriteError):
            session.flush()


def test_new_rows_inherit_the_session_tenant(
    tenant: TenantCtx, session_factory: sessionmaker[Session]
) -> None:
    with session_factory() as session:
        Repository(session, tenant.id)
        customer = Customer(name="auto")
        session.add(customer)
        session.flush()
        assert customer.tenant_id == tenant.id
