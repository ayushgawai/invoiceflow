"""Request and response models. Amounts are integers in the currency's minor unit."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, StrictInt

from invoiceflow.models import EventOutcome, LedgerKind
from invoiceflow.money import BPS_DENOMINATOR, exponent
from invoiceflow.states import InvoiceStatus

MAX_MINOR = 10**13
MAX_QUANTITY = Decimal(10**8)


def _known_currency(code: str) -> str:
    exponent(code)
    return code


def _exact_quantity_only(value: object) -> object:
    if isinstance(value, float):
        raise ValueError('send quantity as a string (e.g. "1.25") or integer, never a float')
    return value


Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$"), AfterValidator(_known_currency)]
MinorAmount = Annotated[StrictInt, Field(ge=0, le=MAX_MINOR)]
PositiveMinor = Annotated[StrictInt, Field(gt=0, le=MAX_MINOR)]
Bps = Annotated[StrictInt, Field(ge=0, le=BPS_DENOMINATOR)]
QuantityIn = Annotated[
    Decimal,
    BeforeValidator(_exact_quantity_only),
    Field(gt=0, le=MAX_QUANTITY, decimal_places=4, examples=["1.5"]),
]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Output(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class CustomerCreate(Input):
    name: Annotated[str, Field(min_length=1, max_length=200)]
    email: Annotated[str | None, Field(max_length=320)] = None


class CustomerOut(Output):
    id: uuid.UUID
    name: str
    email: str | None
    created_at: datetime


class CustomerPage(BaseModel):
    data: list[CustomerOut]
    next_cursor: str | None


class LineIn(Input):
    description: Annotated[str, Field(min_length=1, max_length=500)]
    quantity: QuantityIn
    unit_price_minor: MinorAmount
    tax_bps: Bps = 0
    discount_bps: Bps = 0


class InvoiceCreate(Input):
    customer_id: uuid.UUID
    currency: Currency
    lines: Annotated[list[LineIn], Field(min_length=1, max_length=200)]
    invoice_discount_minor: MinorAmount = 0
    memo: Annotated[str | None, Field(max_length=2000)] = None
    due_date: date | None = None


class InvoiceUpdate(Input):
    """Draft-only edit. Omitted fields are left unchanged; ``lines`` replaces all lines."""

    customer_id: uuid.UUID | None = None
    currency: Currency | None = None
    lines: Annotated[list[LineIn] | None, Field(min_length=1, max_length=200)] = None
    invoice_discount_minor: MinorAmount | None = None
    memo: Annotated[str | None, Field(max_length=2000)] = None
    due_date: date | None = None


class LineOut(Output):
    position: int
    description: str
    quantity: Decimal
    unit_price_minor: int
    discount_bps: int
    tax_bps: int
    subtotal_minor: int
    discount_minor: int
    tax_minor: int
    total_minor: int


class LedgerEntryOut(Output):
    id: uuid.UUID
    invoice_id: uuid.UUID
    kind: LedgerKind
    amount_minor: int
    currency: str
    reference: str | None
    payment_event_id: uuid.UUID | None
    credit_note_id: uuid.UUID | None
    created_at: datetime


class InvoiceOut(Output):
    id: uuid.UUID
    number: str | None
    status: InvoiceStatus
    customer_id: uuid.UUID
    currency: str
    lines: list[LineOut]
    invoice_discount_minor: int
    subtotal_minor: int
    discount_minor: int
    tax_minor: int
    total_minor: int
    amount_paid_minor: int
    amount_credited_minor: int
    balance_due_minor: int
    memo: str | None
    due_date: date | None
    created_at: datetime
    issued_at: datetime | None
    voided_at: datetime | None


class InvoiceDetail(InvoiceOut):
    ledger: list[LedgerEntryOut]


class InvoicePage(BaseModel):
    data: list[InvoiceOut]
    next_cursor: str | None


class PaymentCreate(Input):
    amount_minor: PositiveMinor
    currency: Currency
    reference: Annotated[str | None, Field(max_length=200)] = None


class PaymentResult(BaseModel):
    payment: LedgerEntryOut
    invoice: InvoiceOut


class CreditNoteCreate(Input):
    amount_minor: PositiveMinor
    reason: Annotated[str, Field(min_length=1, max_length=500)]


class CreditNoteOut(Output):
    id: uuid.UUID
    invoice_id: uuid.UUID
    number: str
    amount_minor: int
    currency: str
    reason: str
    created_at: datetime


class PaymentEventIn(Input):
    provider: Annotated[str, Field(min_length=1, max_length=50, pattern=r"^[a-z0-9_-]+$")]
    provider_event_id: Annotated[str, Field(min_length=1, max_length=255)]
    invoice_id: uuid.UUID
    amount_minor: PositiveMinor
    currency: Currency


class PaymentEventOut(Output):
    id: uuid.UUID
    provider: str
    provider_event_id: str
    invoice_id: uuid.UUID
    amount_minor: int
    currency: str
    applied_minor: int
    unapplied_minor: int
    outcome: EventOutcome
    created_at: datetime


class DiscrepancyOut(BaseModel):
    subject: str
    problem: str


class ReconciliationOut(BaseModel):
    ok: bool
    discrepancies: list[DiscrepancyOut]
