"""Pure tests for the refund state machine."""

import pytest

from app.models.refund import RefundStatus
from app.services.refund_state import can_transition_refund


@pytest.mark.parametrize("new_status", [RefundStatus.SUCCEEDED, RefundStatus.FAILED])
def test_pending_refund_can_finish(new_status: RefundStatus) -> None:
    assert can_transition_refund(RefundStatus.PENDING, new_status)


@pytest.mark.parametrize(
    ("current", "new"),
    [
        (RefundStatus.SUCCEEDED, RefundStatus.PENDING),
        (RefundStatus.SUCCEEDED, RefundStatus.FAILED),
        (RefundStatus.FAILED, RefundStatus.PENDING),
        (RefundStatus.FAILED, RefundStatus.SUCCEEDED),
    ],
)
def test_terminal_refunds_cannot_transition(
    current: RefundStatus, new: RefundStatus
) -> None:
    assert not can_transition_refund(current, new)
