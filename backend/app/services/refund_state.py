"""Allowed refund status changes."""

from app.models.refund import RefundStatus


ALLOWED_REFUND_TRANSITIONS: dict[RefundStatus, set[RefundStatus]] = {
    RefundStatus.PENDING: {RefundStatus.SUCCEEDED, RefundStatus.FAILED},
    RefundStatus.SUCCEEDED: set(),
    RefundStatus.FAILED: set(),
}


def can_transition_refund(current: RefundStatus, new: RefundStatus) -> bool:
    """Return whether a refund status change is permitted."""
    return new in ALLOWED_REFUND_TRANSITIONS[current]
