"""Database operations for payments and their status audit events."""

from collections.abc import Callable
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models.customer import Customer
from app.models.idempotency_key import IdempotencyKey, IdempotencyStatus
from app.models.merchant import Merchant
from app.models.payment import Payment, PaymentStatus
from app.models.payment_event import PaymentEvent
from app.schemas.payment import PaymentCreate, PaymentRead
from app.services.payment_state import can_transition
from app.services.idempotency import (
    IdempotencyInProgressError,
    IdempotencyKeyReuseError,
    IdempotentPaymentResult,
    hash_request,
)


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

    payment = _add_payment_with_initial_event(db, merchant, data)
    db.commit()
    db.refresh(payment)
    return payment


def _add_payment_with_initial_event(db: Session, merchant: Merchant, data: PaymentCreate) -> Payment:
    """Add a payment and its first event without committing the transaction."""
    payment = Payment(
        merchant_id=merchant.id,
        customer_id=data.customer_id,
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
    db.flush()
    return payment


def create_payment_idempotent(
    db: Session, merchant: Merchant, data: PaymentCreate, idempotency_key: str
) -> IdempotentPaymentResult:
    """Create a payment once per merchant key and replay its original response."""
    request_hash = hash_request(data)
    claim = (
        insert(IdempotencyKey)
        .values(
            merchant_id=merchant.id,
            key=idempotency_key,
            request_hash=request_hash,
            status=IdempotencyStatus.IN_PROGRESS,
        )
        # PostgreSQL makes a concurrent inserter wait for the first transaction to
        # commit or roll back, avoiding a select-then-insert check-then-act race.
        .on_conflict_do_nothing(index_elements=["merchant_id", "key"])
        .returning(IdempotencyKey.id)
    )
    claimed_id = db.execute(claim).scalar_one_or_none()

    if claimed_id is None:
        db.rollback()
        existing = db.scalar(
            select(IdempotencyKey).where(
                IdempotencyKey.merchant_id == merchant.id,
                IdempotencyKey.key == idempotency_key,
            )
        )
        if existing is None:
            raise IdempotencyInProgressError("Idempotent request is still in progress; retry")
        if existing.request_hash != request_hash:
            raise IdempotencyKeyReuseError("Idempotency key was already used with a different request")
        if existing.status == IdempotencyStatus.COMPLETED:
            return IdempotentPaymentResult(
                status_code=existing.response_status_code or 201,
                body=existing.response_body or {},
                replayed=True,
            )
        raise IdempotencyInProgressError("Idempotent request is still in progress; retry")

    try:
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

        payment = _add_payment_with_initial_event(db, merchant, data)
        db.flush()
        db.refresh(payment)
        body = PaymentRead.model_validate(payment).model_dump(mode="json", by_alias=True)
        idempotency_row = db.get(IdempotencyKey, claimed_id)
        assert idempotency_row is not None
        idempotency_row.status = IdempotencyStatus.COMPLETED
        idempotency_row.response_status_code = 201
        idempotency_row.response_body = body
        idempotency_row.payment_id = payment.id
        idempotency_row.completed_at = func.now()
        db.commit()
        return IdempotentPaymentResult(status_code=201, body=body, replayed=False)
    except Exception:
        # Error responses are intentionally not stored, so the key disappears and can be retried.
        db.rollback()
        raise


def transition_payment(
    db: Session,
    payment_id: UUID,
    merchant_id: UUID,
    new_status: PaymentStatus,
    reason: str | None,
    *,
    provider_name: str | None = None,
    provider_payment_id: str | None = None,
    expected_status: PaymentStatus | None = None,
    in_transaction: Callable[[Session, Payment], None] | None = None,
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

    if expected_status is not None and payment.status != expected_status:
        # The caller may have decided before a provider call while the saved state changed.
        db.rollback()
        raise ConcurrentUpdateError("Payment status changed before transition")

    previous_status = payment.status
    if not can_transition(previous_status, new_status):
        raise InvalidTransitionError(previous_status, new_status)

    # The expected status is a compare-and-swap guard: only the request that saw
    # this state can update it, so racing requests cannot both append events.
    update_values: dict[str, object] = {
        "status": new_status,
        "version": Payment.version + 1,
        "updated_at": func.now(),
    }
    if provider_name is not None:
        update_values["provider_name"] = provider_name
    if provider_payment_id is not None:
        update_values["provider_payment_id"] = provider_payment_id

    statement = (
        update(Payment)
        .where(
            Payment.id == payment_id,
            Payment.merchant_id == merchant_id,
            Payment.status == previous_status,
        )
        .values(**update_values)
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
    if in_transaction is None:
        db.commit()
    else:
        try:
            in_transaction(db, payment)
            db.commit()
        except Exception:
            db.rollback()
            raise
    db.refresh(payment)
    return payment
