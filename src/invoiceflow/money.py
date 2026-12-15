"""Exact monetary arithmetic over integer minor units.

Amounts are stored as an ``int`` count of the currency's minor unit (cents for USD,
yen for JPY, fils for KWD). Fractional intermediate values (quantity x price,
percentages) are computed with ``Decimal`` and rounded once, half-to-even.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from functools import total_ordering

# ISO 4217 minor-unit exponents. Only currencies listed here are accepted.
CURRENCY_EXPONENTS: dict[str, int] = {
    "AUD": 2,
    "BHD": 3,
    "CAD": 2,
    "CHF": 2,
    "CLP": 0,
    "EUR": 2,
    "GBP": 2,
    "INR": 2,
    "JOD": 3,
    "JPY": 0,
    "KRW": 0,
    "KWD": 3,
    "MXN": 2,
    "OMR": 3,
    "SEK": 2,
    "USD": 2,
}

BPS_DENOMINATOR = 10_000


class UnknownCurrencyError(ValueError):
    pass


class CurrencyMismatchError(ValueError):
    pass


def exponent(currency: str) -> int:
    try:
        return CURRENCY_EXPONENTS[currency]
    except KeyError:
        raise UnknownCurrencyError(f"unsupported currency {currency!r}") from None


def round_half_even(value: Decimal) -> int:
    """Round to the nearest integer, ties to even (banker's rounding)."""
    return int(value.to_integral_value(rounding=ROUND_HALF_EVEN))


@total_ordering
@dataclass(frozen=True, slots=True)
class Money:
    minor: int
    currency: str

    def __post_init__(self) -> None:
        if type(self.minor) is not int:
            raise TypeError(f"Money.minor must be int, got {type(self.minor).__name__}")
        exponent(self.currency)

    @classmethod
    def zero(cls, currency: str) -> Money:
        return cls(0, currency)

    @classmethod
    def from_decimal(cls, amount: Decimal | str, currency: str) -> Money:
        """Build from major units, e.g. ``Money.from_decimal("12.34", "USD")``.

        Raises ``ValueError`` if the amount has more precision than the currency allows.
        """
        if not isinstance(amount, Decimal | str):
            raise TypeError("amount must be Decimal or str")
        value = Decimal(amount)
        if not value.is_finite():
            raise ValueError("amount must be finite")
        scaled = value.scaleb(exponent(currency))
        if scaled != scaled.to_integral_value():
            raise ValueError(f"{amount} has more decimal places than {currency} allows")
        return cls(int(scaled), currency)

    def to_decimal(self) -> Decimal:
        return Decimal(self.minor).scaleb(-exponent(self.currency))

    def __str__(self) -> str:
        return f"{self.currency} {self.to_decimal():.{exponent(self.currency)}f}"

    def _require_same_currency(self, other: Money) -> None:
        if self.currency != other.currency:
            raise CurrencyMismatchError(f"{self.currency} vs {other.currency}")

    def __add__(self, other: Money) -> Money:
        self._require_same_currency(other)
        return Money(self.minor + other.minor, self.currency)

    def __sub__(self, other: Money) -> Money:
        self._require_same_currency(other)
        return Money(self.minor - other.minor, self.currency)

    def __neg__(self) -> Money:
        return Money(-self.minor, self.currency)

    def __lt__(self, other: Money) -> bool:
        self._require_same_currency(other)
        return self.minor < other.minor

    def multiply(self, factor: Decimal) -> Money:
        """Multiply by an exact decimal factor, rounding half-to-even to a minor unit."""
        return Money(round_half_even(self.minor * factor), self.currency)

    def apply_bps(self, bps: int) -> Money:
        """Return ``bps`` basis points of this amount (1 bps = 0.01%), half-to-even."""
        return Money(round_half_even(Decimal(self.minor * bps) / BPS_DENOMINATOR), self.currency)

    def allocate(self, weights: Sequence[int | Money]) -> list[Money]:
        """Split into parts proportional to ``weights`` using the largest-remainder method.

        Parts always sum exactly to ``self``. Each part is the floor of its exact share;
        leftover minor units go to the largest fractional remainders, ties to the
        earliest index. Zero weights get zero. Money weights must share our currency.
        """
        raw = [self._weight(w) for w in weights]
        if not raw:
            raise ValueError("at least one weight is required")
        if any(w < 0 for w in raw):
            raise ValueError("weights must be non-negative")
        total_weight = sum(raw)
        if total_weight == 0:
            raise ValueError("weights must not all be zero")

        sign = -1 if self.minor < 0 else 1
        amount = abs(self.minor)
        shares = [divmod(amount * w, total_weight) for w in raw]
        parts = [q for q, _ in shares]
        leftover = amount - sum(parts)
        by_remainder = sorted(range(len(raw)), key=lambda i: (-shares[i][1], i))
        for i in by_remainder[:leftover]:
            parts[i] += 1
        return [Money(sign * p, self.currency) for p in parts]

    def _weight(self, weight: int | Money) -> int:
        if isinstance(weight, Money):
            self._require_same_currency(weight)
            return weight.minor
        if type(weight) is not int:
            raise TypeError("weights must be int or Money")
        return weight
