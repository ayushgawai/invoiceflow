"""Postgres-only behaviour: RLS, append-only triggers, row-locked numbering, the app role.

Skipped unless ``PG_TEST_URL`` is set to a URL for a role with CREATEDB and CREATEROLE
(a superuser works). Each run migrates a scratch database and drops it afterwards. Roles
are cluster-wide: ``invoiceflow_app`` is created as docker/init-app-role.sh does, or has its
password reset if it already exists, so point this at a throwaway server.

Overriding ``engine`` puts every conftest fixture (sessions, HTTP client, tenants) on that
scratch database, connected as ``invoiceflow_app``.
"""

from __future__ import annotations

import os
import secrets
import threading
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from alembic import command
from sqlalchemy import Engine, NullPool, create_engine, make_url, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from invoiceflow import services
from invoiceflow.db import make_engine, utcnow
from invoiceflow.tenancy import Repository
from tests.conftest import TenantCtx
from tests.test_api_and_cli import ROOT, alembic_config

PG_TEST_URL = os.environ.get("PG_TEST_URL", "")
APP_ROLE = "invoiceflow_app"
YEAR = utcnow().year
THREADS = 8

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not PG_TEST_URL, reason="PG_TEST_URL is not set"),
]


def app_role_sql(password: str, *, exists: bool) -> str:
    """The SQL from docker/init-app-role.sh, so the tested role cannot drift from compose."""
    script = (ROOT / "docker" / "init-app-role.sh").read_text()
    sql = script.split("<<'SQL'\n", 1)[1].split("\nSQL", 1)[0]
    sql = sql.replace(":'app_password'", f"'{password}'")
    return sql.replace("CREATE ROLE", "ALTER ROLE", 1) if exists else sql


@pytest.fixture(scope="module")
def engine() -> Iterator[Engine]:
    owner_url = make_url(PG_TEST_URL)
    scratch_url = owner_url.set(database=f"invoiceflow_test_{secrets.token_hex(4)}")
    password = secrets.token_hex(16)
    admin = create_engine(owner_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    with admin.connect() as conn:
        exists = conn.execute(
            text("SELECT 1 FROM pg_roles WHERE rolname = :role"), {"role": APP_ROLE}
        ).first()
        conn.exec_driver_sql(f'CREATE DATABASE "{scratch_url.database}"')
    try:
        owner = create_engine(scratch_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
        with owner.connect() as conn:
            conn.exec_driver_sql(app_role_sql(password, exists=exists is not None))
        owner.dispose()
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("MIGRATION_DATABASE_URL", scratch_url.render_as_string(hide_password=False))
            command.upgrade(alembic_config(), "head")
        app_url = scratch_url.set(username=APP_ROLE, password=password)
        app_engine = make_engine(app_url.render_as_string(hide_password=False))
        try:
            yield app_engine
        finally:
            app_engine.dispose()
    finally:
        with admin.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE "{scratch_url.database}" WITH (FORCE)')
        admin.dispose()


def run_concurrently(target: Any, args: list[Any]) -> list[BaseException]:
    """Run ``target(arg)`` in one thread per arg, released together by a barrier."""
    barrier = threading.Barrier(len(args))
    errors: list[BaseException] = []

    def worker(arg: Any) -> None:
        try:
            barrier.wait(timeout=30)
            target(arg)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(arg,)) for arg in args]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return errors


def test_api_connects_as_a_role_that_cannot_bypass_rls(
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory() as session:
        row = session.execute(
            text(
                "SELECT current_user, rolsuper, rolbypassrls FROM pg_roles "
                "WHERE rolname = current_user"
            )
        ).one()
    assert tuple(row) == (APP_ROLE, False, False)


def test_rls_hides_other_tenants_rows_from_raw_sql(
    tenant: TenantCtx, other_tenant: TenantCtx, session_factory: sessionmaker[Session]
) -> None:
    tenant.invoice(issue=True)
    other_tenant.invoice(issue=True)

    def visible(table: str, tenant_id: uuid.UUID | None) -> set[str]:
        with session_factory() as session:
            if tenant_id is not None:
                Repository(session, tenant_id)
            # No WHERE clause, and text() is invisible to the ORM tenant guard.
            sql = f"SELECT DISTINCT tenant_id::text FROM {table}"  # noqa: S608
            return set(session.execute(text(sql)).scalars())

    for table in ("customers", "invoices", "invoice_lines", "number_counters"):
        assert visible(table, tenant.id) == {str(tenant.id)}, table
        assert visible(table, other_tenant.id) == {str(other_tenant.id)}, table
        assert visible(table, None) == set(), table


@pytest.mark.parametrize(
    "statement", ["UPDATE ledger_entries SET amount_minor = 1", "DELETE FROM ledger_entries"]
)
def test_ledger_trigger_rejects_update_and_delete(
    tenant: TenantCtx, session_factory: sessionmaker[Session], statement: str
) -> None:
    invoice = tenant.invoice(issue=True)
    assert tenant.pay(invoice["id"], 700).status_code == 201

    with session_factory() as session:
        Repository(session, tenant.id)
        with pytest.raises(DBAPIError, match="ledger_entries is append-only"):
            session.execute(text(statement))

    ledger = tenant.get(f"/v1/invoices/{invoice['id']}").json()["ledger"]
    assert [e["amount_minor"] for e in ledger] == [700]


def test_concurrent_issuance_is_gapless(
    tenant: TenantCtx, session_factory: sessionmaker[Session]
) -> None:
    def issue(invoice_id: uuid.UUID) -> None:
        with session_factory() as session:
            services.issue_invoice(Repository(session, tenant.id), invoice_id)
            session.commit()

    invoice_ids = [uuid.UUID(tenant.invoice()["id"]) for _ in range(THREADS)]
    assert run_concurrently(issue, invoice_ids) == []
    numbers = sorted(i["number"] for i in tenant.get("/v1/invoices", limit=100).json()["data"])
    assert numbers == [f"INV-{YEAR}-{n:04d}" for n in range(1, THREADS + 1)]


def test_concurrent_duplicate_idempotency_key_applies_once(tenant: TenantCtx) -> None:
    invoice = tenant.invoice(issue=True)
    results: list[Any] = []

    def attempt(_: int) -> None:
        results.append(tenant.pay(invoice["id"], 700, key="concurrent"))

    assert run_concurrently(attempt, list(range(THREADS))) == []
    assert [r.status_code for r in results] == [201] * THREADS
    assert [r.headers["Idempotent-Replayed"] for r in results].count("false") == 1
    assert len({r.json()["payment"]["id"] for r in results}) == 1
    detail = tenant.get(f"/v1/invoices/{invoice['id']}").json()
    assert [e["amount_minor"] for e in detail["ledger"]] == [700]
    assert detail["amount_paid_minor"] == 700
