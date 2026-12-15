"""``invoiceflow`` command: tenant bootstrap and demo data. Uses ``DATABASE_URL``."""

from __future__ import annotations

import argparse
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

from invoiceflow import services
from invoiceflow.db import make_engine, make_sessionmaker, utcnow
from invoiceflow.money import Money
from invoiceflow.schemas import InvoiceCreate, LineIn
from invoiceflow.tenancy import Repository, create_tenant


@contextmanager
def _session() -> Iterator[Session]:
    engine = make_engine()
    try:
        with make_sessionmaker(engine)() as session:
            yield session
    finally:
        engine.dispose()


def _create_tenant(name: str) -> None:
    with _session() as session:
        tenant, api_key = create_tenant(session, name)
        session.commit()
    print(f"tenant_id: {tenant.id}")
    print(f"api_key:   {api_key}  (shown once; only its SHA-256 hash is stored)")


def _seed_demo() -> None:
    with _session() as session:
        tenant, api_key = create_tenant(session, "Demo Studio")
        session.commit()
        repo = Repository(session, tenant.id)
        customer = services.create_customer(repo, "Acme Corp", "ap@acme.example")
        invoice = services.create_invoice(
            repo,
            InvoiceCreate(
                customer_id=customer.id,
                currency="USD",
                invoice_discount_minor=1000,
                due_date=(utcnow() + timedelta(days=30)).date(),
                memo="Thanks for your business.",
                lines=[
                    LineIn(
                        description="Design sprint (hours)",
                        quantity=Decimal("12.5"),
                        unit_price_minor=15000,
                        tax_bps=0,
                    ),
                    LineIn(
                        description="Hosting, monthly",
                        quantity=Decimal(1),
                        unit_price_minor=4999,
                        tax_bps=825,
                    ),
                    LineIn(
                        description="Stock photos",
                        quantity=Decimal(3),
                        unit_price_minor=1999,
                        tax_bps=825,
                        discount_bps=1000,
                    ),
                ],
            ),
        )
        services.issue_invoice(repo, invoice.id)
        services.record_payment(repo, invoice.id, Money(50000, "USD"), "bank transfer")
        draft = services.create_invoice(
            repo,
            InvoiceCreate(
                customer_id=customer.id,
                currency="JPY",
                lines=[
                    LineIn(description="Workshop seat", quantity=Decimal(2), unit_price_minor=4500)
                ],
            ),
        )
        session.commit()
    print(f"tenant_id: {tenant.id}")
    print(f"api_key:   {api_key}")
    print(f"issued invoice {invoice.number} ({invoice.id}), partially paid")
    print(f"draft invoice {draft.id} (JPY)")


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="invoiceflow", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    tenant_cmd = commands.add_parser("create-tenant", help="create a tenant and print its API key")
    tenant_cmd.add_argument("name")
    commands.add_parser("seed-demo", help="create a demo tenant with sample invoices")
    args = parser.parse_args(argv)
    if args.command == "create-tenant":
        _create_tenant(args.name)
    else:
        _seed_demo()


if __name__ == "__main__":
    main()
