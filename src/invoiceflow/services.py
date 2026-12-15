"""Business operations. Every function works through a tenant-bound ``Repository``."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from invoiceflow.db import utcnow
from invoiceflow.errors import AppError
from invoiceflow.idempotency import fingerprint
from invoiceflow.models import (
    CreditNote,
    Customer,
    EventOutcome,
    Invoice,
    InvoiceLine,
    LedgerEntry,
    LedgerKind,
    NumberCounter,
    PaymentEvent,
)
from invoiceflow.money import Money
from invoiceflow.pricing import LineInput, PricedInvoice, price_invoice
from invoiceflow.schemas import InvoiceCreate, InvoiceUpdate, LineIn, PaymentEventIn
from invoiceflow.states import PAYABLE, InvoiceStatus, check_transition, settled_status
from invoiceflow.tenancy import Repository


@dataclass(frozen=True, slots=True)
class Settlement:
    paid: int = 0
    credited: int = 0


@dataclass(frozen=True, slots=True)
class Discrepancy:
    subject: str
    problem: str


# --- numbering -------------------------------------------------------------------------


def next_number(repo: Repository, series: str, year: int) -> str:
    """Gapless per-tenant number, e.g. ``INV-2026-0001``.

    The counter row is incremented with ``UPDATE ... RETURNING`` inside the caller's
    transaction. On Postgres the UPDATE holds a row lock until commit, so concurrent issuers
    queue up; on rollback the increment is undone, so no number is ever skipped.
    """
    session = repo.session
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    session.execute(
        insert(NumberCounter)
        .values(tenant_id=repo.tenant_id, series=series, year=year, last_value=0)
        .on_conflict_do_nothing()
    )
    value = session.execute(
        update(NumberCounter)
        .where(NumberCounter.series == series, NumberCounter.year == year)
        .values(last_value=NumberCounter.last_value + 1)
        .returning(NumberCounter.last_value)
        .execution_options(synchronize_session=False)
    ).scalar_one()
    return f"{series}-{year}-{value:04d}"


# --- customers -------------------------------------------------------------------------


def create_customer(repo: Repository, name: str, email: str | None) -> Customer:
    customer = Customer(name=name, email=email)
    repo.add(customer)
    repo.session.flush()
    return customer


# --- invoices --------------------------------------------------------------------------


def _price(currency: str, lines: Sequence[LineIn], invoice_discount_minor: int) -> PricedInvoice:
    return price_invoice(
        [
            LineInput(
                description=line.description,
                quantity=line.quantity,
                unit_price=Money(line.unit_price_minor, currency),
                tax_bps=line.tax_bps,
                discount_bps=line.discount_bps,
            )
            for line in lines
        ],
        currency,
        Money(invoice_discount_minor, currency),
    )


def _apply_pricing(invoice: Invoice, priced: PricedInvoice) -> None:
    invoice.subtotal_minor = priced.subtotal.minor
    invoice.discount_minor = priced.discount.minor
    invoice.tax_minor = priced.tax.minor
    invoice.total_minor = priced.total.minor
    invoice.lines = [
        InvoiceLine(
            position=position,
            description=p.line.description,
            quantity=p.line.quantity,
            unit_price_minor=p.line.unit_price.minor,
            discount_bps=p.line.discount_bps,
            tax_bps=p.line.tax_bps,
            subtotal_minor=p.subtotal.minor,
            discount_minor=p.discount.minor,
            tax_minor=p.tax.minor,
            total_minor=p.total.minor,
        )
        for position, p in enumerate(priced.lines, start=1)
    ]


def create_invoice(repo: Repository, data: InvoiceCreate) -> Invoice:
    repo.get(Customer, data.customer_id)
    invoice = Invoice(
        id=uuid.uuid4(),
        customer_id=data.customer_id,
        status=InvoiceStatus.DRAFT,
        currency=data.currency,
        invoice_discount_minor=data.invoice_discount_minor,
        memo=data.memo,
        due_date=data.due_date,
    )
    _apply_pricing(invoice, _price(data.currency, data.lines, data.invoice_discount_minor))
    repo.add(invoice)
    repo.session.flush()
    return invoice


def update_draft(repo: Repository, invoice_id: uuid.UUID, data: InvoiceUpdate) -> Invoice:
    invoice = repo.get(Invoice, invoice_id, lock=True)
    if invoice.status != InvoiceStatus.DRAFT:
        raise AppError(
            409,
            "invoice_immutable",
            f"invoice is {invoice.status}; only drafts can be edited, use a credit note instead",
        )
    fields = data.model_fields_set
    if "customer_id" in fields and data.customer_id is not None:
        repo.get(Customer, data.customer_id)
        invoice.customer_id = data.customer_id
    if "memo" in fields:
        invoice.memo = data.memo
    if "due_date" in fields:
        invoice.due_date = data.due_date
    if data.currency is not None:
        invoice.currency = data.currency
    if data.invoice_discount_minor is not None:
        invoice.invoice_discount_minor = data.invoice_discount_minor
    lines: Sequence[LineIn] = data.lines or [
        LineIn(
            description=line.description,
            quantity=line.quantity,
            unit_price_minor=line.unit_price_minor,
            tax_bps=line.tax_bps,
            discount_bps=line.discount_bps,
        )
        for line in invoice.lines
    ]
    _apply_pricing(invoice, _price(invoice.currency, lines, invoice.invoice_discount_minor))
    repo.session.flush()
    return invoice


def _transition(invoice: Invoice, target: InvoiceStatus) -> None:
    check_transition(invoice.status, target)
    invoice.status = target


def ledger_totals(
    repo: Repository, invoice_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, Settlement]:
    totals = dict.fromkeys(invoice_ids, Settlement())
    if not invoice_ids:
        return totals
    rows = repo.session.execute(
        select(LedgerEntry.invoice_id, LedgerEntry.kind, func.sum(LedgerEntry.amount_minor))
        .where(LedgerEntry.invoice_id.in_(invoice_ids))
        .group_by(LedgerEntry.invoice_id, LedgerEntry.kind)
    )
    for invoice_id, kind, amount in rows:
        current = totals[invoice_id]
        if kind == LedgerKind.PAYMENT:
            totals[invoice_id] = Settlement(int(amount), current.credited)
        else:
            totals[invoice_id] = Settlement(current.paid, int(amount))
    return totals


def balance_due(repo: Repository, invoice: Invoice) -> int:
    settlement = ledger_totals(repo, [invoice.id])[invoice.id]
    return invoice.total_minor - settlement.paid - settlement.credited


def _settle(repo: Repository, invoice: Invoice) -> None:
    settlement = ledger_totals(repo, [invoice.id])[invoice.id]
    target = settled_status(invoice.total_minor, settlement.paid, settlement.credited)
    if target != invoice.status:
        _transition(invoice, target)


def issue_invoice(repo: Repository, invoice_id: uuid.UUID) -> Invoice:
    invoice = repo.get(Invoice, invoice_id, lock=True)
    _transition(invoice, InvoiceStatus.ISSUED)
    now = utcnow()
    invoice.issued_at = now
    invoice.number = next_number(repo, "INV", now.year)
    _settle(repo, invoice)
    repo.session.flush()
    return invoice


def void_invoice(repo: Repository, invoice_id: uuid.UUID) -> Invoice:
    invoice = repo.get(Invoice, invoice_id, lock=True)
    check_transition(invoice.status, InvoiceStatus.VOID)
    if balance_due(repo, invoice) != invoice.total_minor:
        raise AppError(
            409, "invoice_has_ledger_entries", "invoices with payments or credits cannot be voided"
        )
    invoice.status = InvoiceStatus.VOID
    invoice.voided_at = utcnow()
    repo.session.flush()
    return invoice


# --- money in --------------------------------------------------------------------------


def record_payment(
    repo: Repository, invoice_id: uuid.UUID, amount: Money, reference: str | None
) -> LedgerEntry:
    """Apply a client-initiated payment. Overpayment is rejected: the client can retry
    with the right amount, unlike a provider webhook where the money has already moved.
    """
    invoice = repo.get(Invoice, invoice_id, lock=True)
    if invoice.status not in PAYABLE:
        raise AppError(409, "invoice_not_payable", f"invoice is {invoice.status}")
    if amount.currency != invoice.currency:
        raise AppError(422, "currency_mismatch", f"invoice is in {invoice.currency}")
    due = balance_due(repo, invoice)
    if amount.minor > due:
        raise AppError(
            422,
            "overpayment",
            "payment exceeds the balance due",
            details={"balance_due_minor": due},
        )
    entry = LedgerEntry(
        invoice_id=invoice.id,
        kind=LedgerKind.PAYMENT,
        amount_minor=amount.minor,
        currency=amount.currency,
        reference=reference,
    )
    repo.add(entry)
    repo.session.flush()
    _settle(repo, invoice)
    return entry


def create_credit_note(
    repo: Repository, invoice_id: uuid.UUID, amount_minor: int, reason: str
) -> CreditNote:
    invoice = repo.get(Invoice, invoice_id, lock=True)
    if invoice.status not in PAYABLE:
        raise AppError(409, "invoice_not_creditable", f"invoice is {invoice.status}")
    due = balance_due(repo, invoice)
    if amount_minor > due:
        raise AppError(
            422,
            "credit_exceeds_balance",
            "credit note exceeds the balance due",
            details={"balance_due_minor": due},
        )
    note = CreditNote(
        id=uuid.uuid4(),
        invoice_id=invoice.id,
        number=next_number(repo, "CN", utcnow().year),
        amount_minor=amount_minor,
        currency=invoice.currency,
        reason=reason,
    )
    repo.add(note)
    repo.session.flush()
    repo.add(
        LedgerEntry(
            invoice_id=invoice.id,
            kind=LedgerKind.CREDIT_NOTE,
            amount_minor=amount_minor,
            currency=invoice.currency,
            credit_note_id=note.id,
        )
    )
    repo.session.flush()
    _settle(repo, invoice)
    return note


def find_payment_event(
    repo: Repository, provider: str, provider_event_id: str
) -> PaymentEvent | None:
    return repo.session.scalars(
        select(PaymentEvent).where(
            PaymentEvent.provider == provider,
            PaymentEvent.provider_event_id == provider_event_id,
        )
    ).one_or_none()


def _replay_event(event: PaymentEvent, payload_hash: str) -> PaymentEvent:
    if event.payload_hash != payload_hash:
        raise AppError(
            422,
            "event_conflict",
            "this provider event id was already received with a different payload",
        )
    return event


def _apply_event(repo: Repository, data: PaymentEventIn, payload_hash: str) -> PaymentEvent:
    invoice = repo.find(Invoice, data.invoice_id, lock=True)
    matched = (
        invoice is not None
        and invoice.currency == data.currency
        and invoice.status in {*PAYABLE, InvoiceStatus.PAID}
    )
    applied = min(data.amount_minor, balance_due(repo, invoice)) if invoice and matched else 0
    if not matched:
        outcome = EventOutcome.UNMATCHED
    elif applied == data.amount_minor:
        outcome = EventOutcome.APPLIED
    else:
        outcome = EventOutcome.OVERPAID
    event = PaymentEvent(
        id=uuid.uuid4(),
        provider=data.provider,
        provider_event_id=data.provider_event_id,
        payload_hash=payload_hash,
        invoice_id=data.invoice_id,
        amount_minor=data.amount_minor,
        currency=data.currency,
        applied_minor=applied,
        unapplied_minor=data.amount_minor - applied,
        outcome=outcome,
    )
    repo.add(event)
    repo.session.flush()
    if invoice is not None and applied > 0:
        repo.add(
            LedgerEntry(
                invoice_id=invoice.id,
                kind=LedgerKind.PAYMENT,
                amount_minor=applied,
                currency=data.currency,
                reference=f"{data.provider}:{data.provider_event_id}",
                payment_event_id=event.id,
            )
        )
        repo.session.flush()
        _settle(repo, invoice)
    return event


def ingest_payment_event(repo: Repository, data: PaymentEventIn) -> tuple[PaymentEvent, bool]:
    """Record a provider payment event exactly once; returns ``(event, created)``.

    Webhook money has already moved, so it is never rejected: whatever exceeds the balance
    is kept as ``unapplied_minor`` (outcome ``overpaid``) and events for unknown, void,
    draft or wrong-currency invoices are stored as ``unmatched`` for manual follow-up.
    """
    payload_hash = fingerprint(data.model_dump(mode="json"))
    existing = find_payment_event(repo, data.provider, data.provider_event_id)
    if existing is not None:
        return _replay_event(existing, payload_hash), False
    try:
        event = _apply_event(repo, data, payload_hash)
        repo.session.commit()
    except IntegrityError:
        repo.session.rollback()
        existing = find_payment_event(repo, data.provider, data.provider_event_id)
        if existing is None:
            raise
        return _replay_event(existing, payload_hash), False
    return event, True


# --- reconciliation --------------------------------------------------------------------


def reconcile(repo: Repository) -> list[Discrepancy]:
    """Cross-check stored invoice state against the ledger and payment events."""
    # ponytail: loads all of a tenant's invoices and events at once; page by cursor past ~100k.
    session = repo.session
    invoices = list(session.scalars(select(Invoice).options(selectinload(Invoice.lines))))
    totals = ledger_totals(repo, [i.id for i in invoices])
    found: list[Discrepancy] = []
    for invoice in invoices:
        subject = invoice.number or f"draft {invoice.id}"
        settlement = totals[invoice.id]
        line_sum = sum(line.total_minor for line in invoice.lines)
        if line_sum != invoice.total_minor:
            found.append(
                Discrepancy(
                    subject, f"lines sum to {line_sum}, invoice total is {invoice.total_minor}"
                )
            )
        if invoice.status in (InvoiceStatus.DRAFT, InvoiceStatus.VOID):
            if settlement.paid or settlement.credited:
                found.append(Discrepancy(subject, f"ledger entries on a {invoice.status} invoice"))
            continue
        settled = settlement.paid + settlement.credited
        if settled > invoice.total_minor:
            found.append(
                Discrepancy(subject, f"settled {settled} exceeds total {invoice.total_minor}")
            )
        expected = settled_status(invoice.total_minor, settlement.paid, settlement.credited)
        if expected != invoice.status:
            found.append(
                Discrepancy(subject, f"status is {invoice.status}, ledger implies {expected}")
            )

    applied_by_event = {
        event_id: int(amount)
        for event_id, amount in session.execute(
            select(LedgerEntry.payment_event_id, func.sum(LedgerEntry.amount_minor))
            .where(LedgerEntry.payment_event_id.is_not(None))
            .group_by(LedgerEntry.payment_event_id)
        )
    }
    for event in session.scalars(select(PaymentEvent)):
        subject = f"event {event.provider}:{event.provider_event_id}"
        if event.applied_minor + event.unapplied_minor != event.amount_minor:
            found.append(Discrepancy(subject, "applied + unapplied does not equal amount"))
        in_ledger = applied_by_event.get(event.id, 0)
        if in_ledger != event.applied_minor:
            found.append(
                Discrepancy(subject, f"applied {event.applied_minor} but ledger has {in_ledger}")
            )
    return found
