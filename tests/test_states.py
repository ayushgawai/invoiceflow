from __future__ import annotations

import itertools

import pytest

from invoiceflow.states import (
    ALLOWED_TRANSITIONS,
    IllegalTransitionError,
    InvoiceStatus,
    check_transition,
    settled_status,
)

S = InvoiceStatus
LEGAL = {
    (S.DRAFT, S.ISSUED),
    (S.DRAFT, S.VOID),
    (S.ISSUED, S.PARTIALLY_PAID),
    (S.ISSUED, S.PAID),
    (S.ISSUED, S.VOID),
    (S.PARTIALLY_PAID, S.PAID),
}


@pytest.mark.parametrize(("current", "target"), list(itertools.product(S, S)))
def test_transition_table(current: InvoiceStatus, target: InvoiceStatus) -> None:
    if (current, target) in LEGAL:
        check_transition(current, target)
    else:
        with pytest.raises(IllegalTransitionError, match=f"from {current} to {target}"):
            check_transition(current, target)


def test_terminal_states() -> None:
    assert not ALLOWED_TRANSITIONS[S.PAID]
    assert not ALLOWED_TRANSITIONS[S.VOID]


@pytest.mark.parametrize(
    ("paid", "credited", "expected"),
    [
        (0, 0, S.ISSUED),
        (1, 0, S.PARTIALLY_PAID),
        (0, 40, S.ISSUED),
        (60, 40, S.PAID),
        (100, 0, S.PAID),
    ],
)
def test_settled_status(paid: int, credited: int, expected: InvoiceStatus) -> None:
    assert settled_status(100, paid, credited) == expected
