from __future__ import annotations

import ast
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from invoiceflow.money import (
    CURRENCY_EXPONENTS,
    CurrencyMismatchError,
    Money,
    UnknownCurrencyError,
    round_half_even,
)

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "invoiceflow"

currencies = st.sampled_from(sorted(CURRENCY_EXPONENTS))
amounts = st.integers(min_value=-(10**15), max_value=10**15)
weights = st.lists(st.integers(min_value=0, max_value=10**6), min_size=1, max_size=30).filter(
    lambda ws: sum(ws) > 0
)


def test_no_floats_in_package() -> None:
    for path in PACKAGE.rglob("*.py"):
        source = path.read_text()
        assert "float(" not in source, path
        float_literals = [
            node
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Constant) and isinstance(node.value, float)
        ]
        assert not float_literals, path


@pytest.mark.parametrize(
    ("currency", "major", "minor"),
    [("USD", "12.34", 1234), ("JPY", "1234", 1234), ("KWD", "1.234", 1234), ("USD", "0.1", 10)],
)
def test_exponent_table(currency: str, major: str, minor: int) -> None:
    money = Money.from_decimal(major, currency)
    assert money.minor == minor
    assert money.to_decimal() == Decimal(major)


def test_str_uses_currency_exponent() -> None:
    assert str(Money(1234, "USD")) == "USD 12.34"
    assert str(Money(1234, "JPY")) == "JPY 1234"
    assert str(Money(-5, "KWD")) == "KWD -0.005"


def test_rejects_excess_precision_and_bad_inputs() -> None:
    with pytest.raises(ValueError, match="decimal places"):
        Money.from_decimal("1.005", "USD")
    with pytest.raises(ValueError, match="decimal places"):
        Money.from_decimal("1.5", "JPY")
    with pytest.raises(ValueError, match="finite"):
        Money.from_decimal("NaN", "USD")
    with pytest.raises(TypeError):
        Money.from_decimal(1.5, "USD")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        Money(Decimal(1), "USD")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        Money(True, "USD")
    with pytest.raises(UnknownCurrencyError):
        Money(1, "XXX")


def test_arithmetic_and_ordering() -> None:
    a, b = Money(150, "USD"), Money(50, "USD")
    assert a + b == Money(200, "USD")
    assert a - b == Money(100, "USD")
    assert -a == Money(-150, "USD")
    assert b < a
    assert a >= b
    assert Money(1, "USD") != Money(1, "EUR")


def test_currency_mismatch_raises() -> None:
    usd, eur = Money(1, "USD"), Money(1, "EUR")
    for op in (lambda: usd + eur, lambda: usd - eur, lambda: usd < eur):
        with pytest.raises(CurrencyMismatchError):
            op()


@pytest.mark.parametrize(
    ("value", "expected"),
    [("0.5", 0), ("1.5", 2), ("2.5", 2), ("3.5", 4), ("-2.5", -2), ("2.5001", 3), ("2.4999", 2)],
)
def test_round_half_even(value: str, expected: int) -> None:
    assert round_half_even(Decimal(value)) == expected


def test_multiply_and_bps_use_bankers_rounding() -> None:
    assert Money(5, "USD").multiply(Decimal("0.5")) == Money(2, "USD")  # 2.5 -> 2
    assert Money(7, "USD").multiply(Decimal("0.5")) == Money(4, "USD")  # 3.5 -> 4
    assert Money(1000, "USD").apply_bps(825) == Money(82, "USD")  # 82.5 -> 82
    assert Money(1020, "USD").apply_bps(825) == Money(84, "USD")  # 84.15 -> 84


def test_allocate_examples() -> None:
    assert Money(100, "USD").allocate([1, 1, 1]) == [
        Money(34, "USD"),
        Money(33, "USD"),
        Money(33, "USD"),
    ]
    assert Money(5, "JPY").allocate([3, 7]) == [Money(2, "JPY"), Money(3, "JPY")]
    assert Money(-100, "USD").allocate([1, 1, 1]) == [
        Money(-34, "USD"),
        Money(-33, "USD"),
        Money(-33, "USD"),
    ]
    assert Money(10, "USD").allocate([Money(1, "USD"), Money(0, "USD")]) == [
        Money(10, "USD"),
        Money(0, "USD"),
    ]


@pytest.mark.parametrize("bad", [[], [0, 0], [1, -1]])
def test_allocate_rejects_bad_weights(bad: list[int]) -> None:
    with pytest.raises(ValueError, match="weight"):
        Money(10, "USD").allocate(bad)


def test_allocate_rejects_non_integer_weight() -> None:
    with pytest.raises(TypeError):
        Money(10, "USD").allocate([Decimal(1)])  # type: ignore[list-item]


@given(amount=amounts, currency=currencies, ws=weights)
def test_allocation_parts_sum_exactly(amount: int, currency: str, ws: list[int]) -> None:
    total = Money(amount, currency)
    parts = total.allocate(ws)
    assert len(parts) == len(ws)
    assert sum(parts, Money.zero(currency)) == total
    assert all(p.currency == currency for p in parts)


@given(amount=st.integers(min_value=0, max_value=10**15), ws=weights)
def test_allocation_has_no_negative_parts_and_is_fair(amount: int, ws: list[int]) -> None:
    parts = Money(amount, "USD").allocate(ws)
    total_weight = sum(ws)
    for part, w in zip(parts, ws, strict=True):
        assert part.minor >= 0
        exact = Decimal(amount * w) / total_weight
        assert abs(Decimal(part.minor) - exact) < 1  # within one minor unit of the exact share
        if w == 0:
            assert part.minor == 0


@given(
    amount=amounts,
    currency=currencies,
    other=currencies,
    ws=st.lists(st.integers(min_value=1, max_value=1000), min_size=1, max_size=5),
)
def test_allocation_currency_mismatch_raises(
    amount: int, currency: str, other: str, ws: list[int]
) -> None:
    money_weights = [Money(w, other) for w in ws]
    if other == currency:
        assert (
            sum(Money(amount, currency).allocate(money_weights), Money.zero(currency)).minor
            == amount
        )
    else:
        with pytest.raises(CurrencyMismatchError):
            Money(amount, currency).allocate(money_weights)


@given(a=amounts, b=amounts, currency=currencies)
def test_addition_is_exact(a: int, b: int, currency: str) -> None:
    assert (Money(a, currency) + Money(b, currency)).minor == a + b
    assert (Money(a, currency) - Money(b, currency) + Money(b, currency)).minor == a
