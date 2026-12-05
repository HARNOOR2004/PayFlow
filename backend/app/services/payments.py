"""Database operations for payments and their status audit events."""

from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.models.customer import Customer
from app.models.merchant import Merchant
from app.models.payment import Payment, PaymentStatus
from app.models.payment_event import PaymentEvent
from app.schemas.payment import PaymentCreate
from app.services.payment_state import can_transition


class InvalidTransitionError(Exception):
    """Raised when the payment state machine rejects a status change."""

    def __init__(self, current_status: PaymentStatus, new_status: PaymentStatus) -> None:
        self.current_status = current_status
        self.new_status = new_status
        super().__init__(f"Cannot transition payment from {current_status.value} to {new_status.value}")


class ConcurrentUpdateError(Exception):
    """Raised when another request changes the payment first."""


class PaymentNotFoundError(Exception):
    """Raised when a payment is missing or belongs to another merchant."""


class CustomerNotFoundError(Exception):
    """Raised when a selected customer is missing or belongs to another merchant."""


def create_payment(db: Session, merchant: Merchant, data: PaymentCreate) -> Payment:
    """Insert a new payment and its initial event in one commit."""
    customer_id = data.customer_id
    if customer_id is not None:
        customer_exists = db.scalar(
            select(Customer.id).where(
                Customer.id == customer_id,
                Customer.merchant_id == merchant.id,
            )
        )
        if customer_exists is None:
            raise CustomerNotFoundError("Customer not found")

    payment = Payment(
        merchant_id=merchant.id,
        customer_id=customer_id,
        order_id=data.order_id,
        amount=data.amount,
        currency=data.currency,
        status=PaymentStatus.CREATED,
        extra_metadata=data.extra_metadata,
    )
    db.add(payment)
    db.flush()
    db.add(
        PaymentEvent(
            payment_id=payment.id,
            previous_status=None,
            new_status=PaymentStatus.CREATED,
            reason="Payment created",
        )
    )
    db.commit()
    db.refresh(payment)
    return payment


def transition_payment(
    db: Session,
    payment_id: UUID,
    merchant_id: UUID,
    new_status: PaymentStatus,
    reason: str | None,
) -> Payment:
    """Atomically change a payment status and append its audit event."""
    payment = db.scalar(
        select(Payment).where(
            Payment.id == payment_id,
            Payment.merchant_id == merchant_id,
        )
    )
    if payment is None:
        raise PaymentNotFoundError("Payment not found")

    previous_status = payment.status
    if not can_transition(previous_status, new_status):
        raise InvalidTransitionError(previous_status, new_status)

    # The expected status is a compare-and-swap guard: only the request that saw
    # this state can update it, so racing requests cannot both append events.
    statement = (
        update(Payment)
        .where(
            Payment.id == payment_id,
            Payment.merchant_id == merchant_id,
            Payment.status == previous_status,
        )
        .values(
            status=new_status,
            version=Payment.version + 1,
            updated_at=func.now(),
        )
        .returning(Payment.id)
        # Core-style updates bypass mapper version checks; this statement performs
        # the status CAS and version increment itself, then refresh reloads state.
        .execution_options(synchronize_session=False)
    )
    updated_id = db.execute(statement).scalar_one_or_none()
    if updated_id is None:
        db.rollback()
        raise ConcurrentUpdateError("Payment was updated by another request")

    db.add(
        PaymentEvent(
            payment_id=payment.id,
            previous_status=previous_status,
            new_status=new_status,
            reason=reason,
        )
    )
    db.commit()
    db.refresh(payment)
    return payment
