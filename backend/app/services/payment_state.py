"""Pure payment status transition rules."""

from app.models.payment import PaymentStatus


ALLOWED_TRANSITIONS: dict[PaymentStatus, set[PaymentStatus]] = {
    PaymentStatus.CREATED: {
        PaymentStatus.PENDING,
        PaymentStatus.CANCELLED,
        PaymentStatus.FAILED,
    },
    PaymentStatus.PENDING: {
        PaymentStatus.AUTHORIZED,
        PaymentStatus.FAILED,
        PaymentStatus.CANCELLED,
    },
    PaymentStatus.AUTHORIZED: {
        PaymentStatus.CAPTURED,
        PaymentStatus.CANCELLED,
        PaymentStatus.FAILED,
    },
    PaymentStatus.CAPTURED: set(),
    PaymentStatus.FAILED: set(),
    PaymentStatus.CANCELLED: set(),
}


def can_transition(current: PaymentStatus, new: PaymentStatus) -> bool:
    """Return whether the state machine allows the requested change."""
    return new in ALLOWED_TRANSITIONS[current]


def is_terminal(status: PaymentStatus) -> bool:
    """Return whether a status has no allowed outgoing transitions."""
    return not ALLOWED_TRANSITIONS[status]
