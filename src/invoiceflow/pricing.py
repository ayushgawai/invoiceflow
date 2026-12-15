"""Invoice line pricing.

Rounding policy (applied per line, in this order, each step half-to-even to one minor unit):

1. ``subtotal = round(quantity x unit_price)``
2. ``line_discount = round(subtotal x discount_bps / 10000)``
3. the invoice-level fixed discount is allocated across lines in proportion to
   ``subtotal - line_discount`` by largest remainder (exact, no rounding drift)
4. ``net = subtotal - line_discount - allocated_discount``
5. ``tax = round(net x tax_bps / 10000)``
6. ``total = net + tax``

Invoice totals are plain sums of the rounded line amounts, so the document always adds up.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from invoiceflow.money import BPS_DENOMINATOR, Money

MAX_QUANTITY_PLACES = 4


class PricingError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class LineInput:
    description: str
    quantity: Decimal
    unit_price: Money
    tax_bps: int = 0
    discount_bps: int = 0


@dataclass(frozen=True, slots=True)
class PricedLine:
    line: LineInput
    subtotal: Money
    discount: Money
    tax: Money

    @property
    def net(self) -> Money:
        return self.subtotal - self.discount

    @property
    def total(self) -> Money:
        return self.net + self.tax


@dataclass(frozen=True, slots=True)
class PricedInvoice:
    lines: tuple[PricedLine, ...]
    subtotal: Money
    discount: Money
    tax: Money
    total: Money


def validate_quantity(quantity: Decimal) -> None:
    if not quantity.is_finite() or quantity <= 0:
        raise PricingError("quantity must be a positive number")
    scaled = quantity.scaleb(MAX_QUANTITY_PLACES)
    if scaled != scaled.to_integral_value():
        raise PricingError(f"quantity supports at most {MAX_QUANTITY_PLACES} decimal places")


def _validate_bps(name: str, bps: int) -> None:
    if not 0 <= bps <= BPS_DENOMINATOR:
        raise PricingError(f"{name} must be between 0 and {BPS_DENOMINATOR} basis points")


def price_invoice(
    lines: Sequence[LineInput], currency: str, invoice_discount: Money | None = None
) -> PricedInvoice:
    if not lines:
        raise PricingError("an invoice needs at least one line")
    zero = Money.zero(currency)
    invoice_discount = invoice_discount or zero
    if invoice_discount.currency != currency:
        raise PricingError("invoice discount currency must match the invoice")
    if invoice_discount.minor < 0:
        raise PricingError("invoice discount must not be negative")
    for line in lines:
        validate_quantity(line.quantity)
        _validate_bps("tax_bps", line.tax_bps)
        _validate_bps("discount_bps", line.discount_bps)
        if line.unit_price.currency != currency:
            raise PricingError("line currency must match the invoice")
        if line.unit_price.minor < 0:
            raise PricingError("unit price must not be negative")

    subtotals = [line.unit_price.multiply(line.quantity) for line in lines]
    line_discounts = [
        s.apply_bps(line.discount_bps) for s, line in zip(subtotals, lines, strict=True)
    ]
    discountable = [s - d for s, d in zip(subtotals, line_discounts, strict=True)]

    if invoice_discount.minor == 0:
        shares = [zero] * len(lines)
    elif invoice_discount > sum(discountable, zero):
        raise PricingError("invoice discount exceeds the discountable amount")
    else:
        shares = invoice_discount.allocate(discountable)

    priced = []
    for line, subtotal, line_discount, share in zip(
        lines, subtotals, line_discounts, shares, strict=True
    ):
        discount = line_discount + share
        tax = (subtotal - discount).apply_bps(line.tax_bps)
        priced.append(PricedLine(line=line, subtotal=subtotal, discount=discount, tax=tax))

    return PricedInvoice(
        lines=tuple(priced),
        subtotal=sum((p.subtotal for p in priced), zero),
        discount=sum((p.discount for p in priced), zero),
        tax=sum((p.tax for p in priced), zero),
        total=sum((p.total for p in priced), zero),
    )
