"""Database schema. Every table except ``tenants`` carries ``tenant_id``.

Child rows reference parents through composite ``(tenant_id, id)`` foreign keys, so the
database itself refuses a line, payment or credit note pointing at another tenant's invoice.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    event,
    inspect,
)
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from invoiceflow.db import Base, Entity, Quantity, TenantScoped, utcnow
from invoiceflow.states import InvoiceStatus


class LedgerKind(StrEnum):
    PAYMENT = "payment"
    CREDIT_NOTE = "credit_note"


class EventOutcome(StrEnum):
    APPLIED = "applied"
    OVERPAID = "overpaid"
    UNMATCHED = "unmatched"


def _str_enum(enum_cls: type[StrEnum], name: str) -> Enum:
    return Enum(
        enum_cls,
        name=name,
        native_enum=False,
        length=20,
        create_constraint=True,
        values_callable=lambda members: [m.value for m in members],
    )


def _tenant_fk(column: str, parent: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["tenant_id", column], [f"{parent}.tenant_id", f"{parent}.id"], ondelete="CASCADE"
    )


class ImmutableRecordError(RuntimeError):
    pass


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class ApiKey(Entity, Base):
    __tablename__ = "api_keys"

    prefix: Mapped[str] = mapped_column(String(16))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    revoked_at: Mapped[datetime | None]


class Customer(Entity, Base):
    __tablename__ = "customers"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        Index("ix_customers_page", "tenant_id", "created_at", "id"),
    )

    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str | None] = mapped_column(String(320))


class Invoice(Entity, Base):
    __tablename__ = "invoices"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("tenant_id", "number"),
        _tenant_fk("customer_id", "customers"),
        Index("ix_invoices_page", "tenant_id", "created_at", "id"),
    )

    customer_id: Mapped[uuid.UUID]
    number: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[InvoiceStatus] = mapped_column(
        _str_enum(InvoiceStatus, "invoice_status"), default=InvoiceStatus.DRAFT
    )
    currency: Mapped[str] = mapped_column(String(3))
    invoice_discount_minor: Mapped[int] = mapped_column(BigInteger, default=0)
    subtotal_minor: Mapped[int] = mapped_column(BigInteger)
    discount_minor: Mapped[int] = mapped_column(BigInteger)
    tax_minor: Mapped[int] = mapped_column(BigInteger)
    total_minor: Mapped[int] = mapped_column(BigInteger)
    memo: Mapped[str | None] = mapped_column(String(2000))
    due_date: Mapped[date | None]
    issued_at: Mapped[datetime | None]
    voided_at: Mapped[datetime | None]

    lines: Mapped[list[InvoiceLine]] = relationship(
        back_populates="invoice",
        order_by="InvoiceLine.position",
        cascade="all, delete-orphan",
        overlaps="invoice",
    )


class InvoiceLine(Entity, Base):
    __tablename__ = "invoice_lines"
    __table_args__ = (_tenant_fk("invoice_id", "invoices"),)

    invoice_id: Mapped[uuid.UUID] = mapped_column(index=True)
    position: Mapped[int] = mapped_column(Integer)
    description: Mapped[str] = mapped_column(String(500))
    quantity: Mapped[Decimal] = mapped_column(Quantity())
    unit_price_minor: Mapped[int] = mapped_column(BigInteger)
    discount_bps: Mapped[int] = mapped_column(Integer)
    tax_bps: Mapped[int] = mapped_column(Integer)
    subtotal_minor: Mapped[int] = mapped_column(BigInteger)
    discount_minor: Mapped[int] = mapped_column(BigInteger)
    tax_minor: Mapped[int] = mapped_column(BigInteger)
    total_minor: Mapped[int] = mapped_column(BigInteger)

    invoice: Mapped[Invoice] = relationship(back_populates="lines", overlaps="lines")


class CreditNote(Entity, Base):
    __tablename__ = "credit_notes"
    __table_args__ = (
        UniqueConstraint("tenant_id", "number"),
        _tenant_fk("invoice_id", "invoices"),
        CheckConstraint("amount_minor > 0", name="amount_positive"),
    )

    invoice_id: Mapped[uuid.UUID] = mapped_column(index=True)
    number: Mapped[str] = mapped_column(String(32))
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3))
    reason: Mapped[str] = mapped_column(String(500))


class PaymentEvent(Entity, Base):
    __tablename__ = "payment_events"
    __table_args__ = (UniqueConstraint("tenant_id", "provider", "provider_event_id"),)

    provider: Mapped[str] = mapped_column(String(50))
    provider_event_id: Mapped[str] = mapped_column(String(255))
    payload_hash: Mapped[str] = mapped_column(String(64))
    # Not a foreign key: unmatched events keep whatever id the provider sent.
    invoice_id: Mapped[uuid.UUID]
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3))
    applied_minor: Mapped[int] = mapped_column(BigInteger)
    unapplied_minor: Mapped[int] = mapped_column(BigInteger)
    outcome: Mapped[EventOutcome] = mapped_column(_str_enum(EventOutcome, "event_outcome"))


class LedgerEntry(Entity, Base):
    """Append-only record of money applied to an invoice."""

    __tablename__ = "ledger_entries"
    __table_args__ = (
        _tenant_fk("invoice_id", "invoices"),
        CheckConstraint("amount_minor > 0", name="amount_positive"),
    )

    invoice_id: Mapped[uuid.UUID] = mapped_column(index=True)
    kind: Mapped[LedgerKind] = mapped_column(_str_enum(LedgerKind, "ledger_kind"))
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3))
    reference: Mapped[str | None] = mapped_column(String(200))
    payment_event_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("payment_events.id"), unique=True
    )
    credit_note_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("credit_notes.id"), unique=True
    )


class NumberCounter(TenantScoped, Base):
    """One row per (tenant, series, year); incremented inside the issuing transaction."""

    __tablename__ = "number_counters"
    __table_args__ = (PrimaryKeyConstraint("tenant_id", "series", "year"),)

    series: Mapped[str] = mapped_column(String(8))
    year: Mapped[int] = mapped_column(Integer)
    last_value: Mapped[int] = mapped_column(Integer)


class IdempotencyRecord(Entity, Base):
    __tablename__ = "idempotency_keys"
    __table_args__ = (UniqueConstraint("tenant_id", "key"),)

    key: Mapped[str] = mapped_column(String(255))
    request_hash: Mapped[str] = mapped_column(String(64))
    response_status: Mapped[int] = mapped_column(Integer)
    response_body: Mapped[str] = mapped_column(Text)


_FROZEN_AFTER_ISSUE = (
    "customer_id",
    "currency",
    "invoice_discount_minor",
    "subtotal_minor",
    "discount_minor",
    "tax_minor",
    "total_minor",
    "memo",
    "due_date",
)


@event.listens_for(Session, "before_flush")
def _enforce_immutability(session: Session, _ctx: Any, _instances: Any) -> None:
    for obj in session.dirty:
        if isinstance(obj, LedgerEntry | CreditNote) and session.is_modified(obj):
            raise ImmutableRecordError(f"{type(obj).__name__} rows are append-only")
        if isinstance(obj, Invoice):
            state = inspect(obj)
            previous = state.attrs.status.history.deleted
            was = previous[0] if previous else obj.status
            if was != InvoiceStatus.DRAFT and any(
                state.attrs[f].history.has_changes() for f in _FROZEN_AFTER_ISSUE
            ):
                raise ImmutableRecordError("issued invoices are immutable; use a credit note")
    for obj in (*session.new, *session.dirty, *session.deleted):
        if (
            isinstance(obj, InvoiceLine)
            and obj.invoice is not None
            and obj.invoice.status != InvoiceStatus.DRAFT
            and (obj in session.new or obj in session.deleted or session.is_modified(obj))
        ):
            raise ImmutableRecordError("lines of an issued invoice cannot change")
    for obj in session.deleted:
        if isinstance(obj, LedgerEntry | CreditNote):
            raise ImmutableRecordError(f"{type(obj).__name__} rows are append-only")
