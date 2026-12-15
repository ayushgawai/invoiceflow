from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from invoiceflow.money import Money
from invoiceflow.pricing import LineInput, PricingError, price_invoice


def line(qty: str, price: int, tax: int = 0, discount: int = 0, currency: str = "USD") -> LineInput:
    return LineInput("item", Decimal(qty), Money(price, currency), tax, discount)


def test_line_total_is_rounded_half_even_per_line() -> None:
    # 0.5 x 5 = 2.5 -> 2 and 0.5 x 7 = 3.5 -> 4; rounding happens per line, before summing.
    priced = price_invoice([line("0.5", 5), line("0.5", 7)], "USD")
    assert [p.subtotal.minor for p in priced.lines] == [2, 4]
    assert priced.total == Money(6, "USD")


def test_four_decimal_quantity() -> None:
    priced = price_invoice([line("1.2345", 1000)], "USD")
    assert priced.lines[0].subtotal == Money(1234, "USD")  # 1234.5 -> 1234 (even)


def test_tax_and_line_discount_in_basis_points() -> None:
    priced = price_invoice([line("3", 1999, tax=825, discount=1000)], "USD")
    p = priced.lines[0]
    assert p.subtotal.minor == 5997
    assert p.discount.minor == 600  # 599.7 -> 600
    assert p.net.minor == 5397
    assert p.tax.minor == 445  # 445.2525 -> 445
    assert p.total.minor == 5842


def test_invoice_discount_is_allocated_exactly_across_lines() -> None:
    priced = price_invoice(
        [line("1", 1000, tax=1000), line("1", 1000), line("1", 1000)], "USD", Money(100, "USD")
    )
    assert [p.discount.minor for p in priced.lines] == [34, 33, 33]
    assert priced.discount == Money(100, "USD")
    assert priced.lines[0].tax.minor == 97  # tax on the discounted net: 966 x 10%
    assert priced.total.minor == 3000 - 100 + 97


def test_jpy_has_no_minor_digits() -> None:
    priced = price_invoice([line("1.5", 333, currency="JPY")], "JPY")
    assert priced.total == Money(500, "JPY")  # 499.5 -> 500 (even)


@pytest.mark.parametrize(
    ("lines", "discount", "message"),
    [
        ([], 0, "at least one line"),
        ([line("0", 100)], 0, "positive"),
        ([line("1.00001", 100)], 0, "4 decimal places"),
        ([line("1", 100, tax=10_001)], 0, "tax_bps"),
        ([line("1", 100, discount=-1)], 0, "discount_bps"),
        ([line("1", 100, currency="EUR")], 0, "line currency"),
        ([line("1", -100)], 0, "unit price"),
        ([line("1", 100)], 101, "exceeds"),
        ([line("1", 100)], -1, "negative"),
    ],
)
def test_pricing_errors(lines: list[LineInput], discount: int, message: str) -> None:
    with pytest.raises(PricingError, match=message):
        price_invoice(lines, "USD", Money(discount, "USD"))


def test_discount_currency_must_match() -> None:
    with pytest.raises(PricingError, match="discount currency"):
        price_invoice([line("1", 100)], "USD", Money(1, "EUR"))


line_inputs = st.builds(
    LineInput,
    description=st.just("x"),
    quantity=st.decimals(min_value=Decimal("0.0001"), max_value=Decimal(10_000), places=4),
    unit_price=st.integers(min_value=0, max_value=10**8).map(lambda m: Money(m, "USD")),
    tax_bps=st.integers(min_value=0, max_value=10_000),
    discount_bps=st.integers(min_value=0, max_value=10_000),
)


@given(lines=st.lists(line_inputs, min_size=1, max_size=10), fraction=st.integers(0, 100))
def test_invoice_totals_always_add_up(lines: list[LineInput], fraction: int) -> None:
    undiscounted = price_invoice(lines, "USD")
    discountable = undiscounted.subtotal.minor - undiscounted.discount.minor
    priced = price_invoice(lines, "USD", Money(discountable * fraction // 100, "USD"))
    assert priced.total == priced.subtotal - priced.discount + priced.tax
    assert priced.total.minor == sum(p.total.minor for p in priced.lines)
    assert all(p.net.minor >= 0 and p.tax.minor >= 0 for p in priced.lines)
