"""Postgres row-level security and append-only triggers.

Revision ID: 0002
Revises: 0001

Defence in depth behind the application's tenant guard. The app sets
``app.tenant_id`` per transaction (``SELECT set_config('app.tenant_id', ..., true)``);
each policy only exposes rows whose ``tenant_id`` matches, and an unset value matches
nothing (fail closed). ``FORCE`` applies the policies to the table owner too, but
superusers and roles with BYPASSRLS still bypass them, so the API must connect as a
plain role (``invoiceflow_app`` in docker-compose).

``tenants`` and ``api_keys`` are not covered: API-key lookup happens before a tenant
is known. They are only read by the authentication path.

No-op on SQLite, which has no RLS; tests there rely on the application-layer guard.
"""

from __future__ import annotations

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

RLS_TABLES = (
    "customers",
    "invoices",
    "invoice_lines",
    "credit_notes",
    "payment_events",
    "ledger_entries",
    "number_counters",
    "idempotency_keys",
)
APPEND_ONLY_TABLES = ("ledger_entries", "credit_notes")
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    for table in RLS_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            f"USING (tenant_id = {CURRENT_TENANT}) "
            f"WITH CHECK (tenant_id = {CURRENT_TENANT})"
        )
    op.execute(
        "CREATE FUNCTION invoiceflow_reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN RAISE EXCEPTION '% is append-only', TG_TABLE_NAME; END $$"
    )
    for table in APPEND_ONLY_TABLES:
        op.execute(
            f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION invoiceflow_reject_mutation()"
        )
    op.execute(
        "DO $$ BEGIN "
        "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'invoiceflow_app') THEN "
        "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO invoiceflow_app; "
        "END IF; END $$"
    )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    for table in APPEND_ONLY_TABLES:
        op.execute(f"DROP TRIGGER {table}_append_only ON {table}")
    op.execute("DROP FUNCTION invoiceflow_reject_mutation()")
    for table in RLS_TABLES:
        op.execute(f"DROP POLICY tenant_isolation ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
