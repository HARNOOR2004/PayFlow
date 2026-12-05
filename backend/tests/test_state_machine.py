"""Unit tests for the pure payment state machine."""

import pytest

from app.models.payment import PaymentStatus
from app.services.payment_state import ALLOWED_TRANSITIONS, can_transition, is_terminal


@pytest.mark.parametrize(
    ("current", "new"),
    [
        (PaymentStatus.CREATED, PaymentStatus.PENDING),
        (PaymentStatus.CREATED, PaymentStatus.CANCELLED),
        (PaymentStatus.CREATED, PaymentStatus.FAILED),
        (PaymentStatus.PENDING, PaymentStatus.AUTHORIZED),
        (PaymentStatus.PENDING, PaymentStatus.FAILED),
        (PaymentStatus.PENDING, PaymentStatus.CANCELLED),
        (PaymentStatus.AUTHORIZED, PaymentStatus.CAPTURED),
        (PaymentStatus.AUTHORIZED, PaymentStatus.CANCELLED),
        (PaymentStatus.AUTHORIZED, PaymentStatus.FAILED),
    ],
)
def test_allowed_transitions(current: PaymentStatus, new: PaymentStatus) -> None:
    """Every documented transition is accepted."""
    assert can_transition(current, new)


@pytest.mark.parametrize(
    ("current", "new"),
    [
        (PaymentStatus.CREATED, PaymentStatus.CAPTURED),
        (PaymentStatus.CAPTURED, PaymentStatus.CANCELLED),
        (PaymentStatus.FAILED, PaymentStatus.PENDING),
    ],
)
def test_forbidden_transitions(current: PaymentStatus, new: PaymentStatus) -> None:
    """Transitions outside the state machine are rejected."""
    assert not can_transition(current, new)


@pytest.mark.parametrize(
    "payment_status",
    [PaymentStatus.CAPTURED, PaymentStatus.FAILED, PaymentStatus.CANCELLED],
)
def test_terminal_statuses_have_no_exits(payment_status: PaymentStatus) -> None:
    """Captured, failed, and cancelled payments are terminal."""
    assert is_terminal(payment_status)
    assert ALLOWED_TRANSITIONS[payment_status] == set()


@pytest.mark.parametrize(
    "payment_status",
    [PaymentStatus.CREATED, PaymentStatus.PENDING, PaymentStatus.AUTHORIZED],
)
def test_nonterminal_statuses_have_exits(payment_status: PaymentStatus) -> None:
    """Statuses with outgoing transitions are not terminal."""
    assert not is_terminal(payment_status)
