"""Create, process, and read merchant-scoped refunds."""

import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models.merchant import Merchant
from app.models.payment import Payment, PaymentStatus
from app.models.refund import Refund, RefundStatus
from app.providers.base import (
    PaymentProvider,
    ProviderError,
    ProviderStatus,
    ProviderTimeoutError,
)
from app.services.ledger import post_refund_entries
from app.services.payments import PaymentNotFoundError
from app.services.refund_state import can_transition_refund

logger = logging.getLogger(__name__)


class RefundNotFoundError(Exception):
    """Raised when the refund is missing or belongs to another merchant."""


class RefundNotAllowedError(Exception):
    """Raised when a payment is not in a refundable state."""

    def __init__(self, current_status: PaymentStatus) -> None:
        self.current_status = current_status
        super().__init__(
            f"Payment must be CAPTURED to refund; current status is {current_status.value}"
        )


class RefundAmountExceededError(Exception):
    """Raised when the requested amount exceeds the remaining refundable amount."""

    def __init__(self, refundable_amount: int) -> None:
        self.refundable_amount = refundable_amount
        super().__init__(f"Refund exceeds the refundable amount of {refundable_amount}")


class RefundKeyReuseError(Exception):
    """Raised when a refund key is reused for a different request."""


class ConcurrentRefundUpdateError(Exception):
    """Raised when another request changes the refund first."""


class InvalidRefundTransitionError(Exception):
    """Raised when a refund state transition is not allowed."""


@dataclass(frozen=True)
class RefundProcessingOutcome:
    refund: Refund
    outcome_known: bool


def hash_refund_request(
    payment_id: UUID, amount: int | None, reason: str | None
) -> str:
    """Hash the normalized request values so retries can be compared safely."""
    canonical = json.dumps(
        {"payment_id": str(payment_id), "amount": amount, "reason": reason},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def transition_refund(
    db: Session,
    refund_id: UUID,
    merchant_id: UUID,
    new_status: RefundStatus,
    *,
    expected_status: RefundStatus,
    provider_refund_id: str | None = None,
    failure_code: str | None = None,
    failure_message: str | None = None,
    in_transaction: Callable[[Session, Refund], None] | None = None,
) -> Refund:
    """Compare-and-swap a refund status and commit any related ledger work."""
    refund = db.scalar(
        select(Refund).where(
            Refund.id == refund_id,
            Refund.merchant_id == merchant_id,
        )
    )
    if refund is None:
        raise RefundNotFoundError("Refund not found")
    if refund.status != expected_status:
        db.rollback()
        raise ConcurrentRefundUpdateError("Refund status changed before transition")
    if not can_transition_refund(expected_status, new_status):
        db.rollback()
        raise InvalidRefundTransitionError(
            f"Cannot transition refund from {expected_status.value} to {new_status.value}"
        )

    values: dict[str, object] = {
        "status": new_status,
        "updated_at": func.now(),
        "completed_at": func.now(),
    }
    if provider_refund_id is not None:
        values["provider_refund_id"] = provider_refund_id
    if failure_code is not None:
        values["failure_code"] = failure_code
    if failure_message is not None:
        values["failure_message"] = failure_message

    updated_id = db.execute(
        update(Refund)
        .where(
            Refund.id == refund_id,
            Refund.merchant_id == merchant_id,
            Refund.status == expected_status,
        )
        .values(**values)
        .returning(Refund.id)
        .execution_options(synchronize_session=False)
    ).scalar_one_or_none()
    if updated_id is None:
        db.rollback()
        raise ConcurrentRefundUpdateError("Refund was updated by another request")

    try:
        if in_transaction is not None:
            in_transaction(db, refund)
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(refund)
    return refund


def create_refund(
    db: Session,
    merchant: Merchant,
    payment_id: UUID,
    amount: int | None,
    reason: str | None,
    idempotency_key: str,
) -> tuple[Refund, bool]:
    """Reserve refundable money and claim a merchant-scoped idempotency key."""
    payment = db.scalar(
        select(Payment)
        .where(Payment.id == payment_id, Payment.merchant_id == merchant.id)
        .with_for_update()
    )
    if payment is None:
        db.rollback()
        raise PaymentNotFoundError("Payment not found")

    request_hash = hash_refund_request(payment_id, amount, reason)
    already_reserved = db.scalar(
        select(func.coalesce(func.sum(Refund.amount), 0)).where(
            Refund.payment_id == payment_id,
            Refund.status.in_([RefundStatus.PENDING, RefundStatus.SUCCEEDED]),
        )
    )
    refundable_amount = payment.amount - int(already_reserved or 0)
    resolved_amount = refundable_amount if amount is None else amount
    # A positive placeholder lets a duplicate key replay even when nothing remains refundable.
    claim_amount = resolved_amount if resolved_amount > 0 else 1

    claim = (
        insert(Refund)
        .values(
            payment_id=payment.id,
            merchant_id=merchant.id,
            amount=claim_amount,
            currency=payment.currency,
            status=RefundStatus.PENDING,
            reason=reason,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
        )
        .on_conflict_do_nothing(index_elements=["merchant_id", "idempotency_key"])
        .returning(Refund.id)
    )
    refund_id = db.execute(claim).scalar_one_or_none()
    if refund_id is None:
        db.rollback()
        existing = db.scalar(
            select(Refund).where(
                Refund.merchant_id == merchant.id,
                Refund.idempotency_key == idempotency_key,
            )
        )
        if existing is None:
            raise ConcurrentRefundUpdateError("Refund claim disappeared")
        if existing.request_hash != request_hash:
            db.rollback()
            raise RefundKeyReuseError("Refund key was already used with a different request")
        # Refund replay returns its current state, unlike payment replay snapshots.
        return existing, True

    try:
        # Claim first so an old idempotency key can replay even after payment state changes.
        if payment.status != PaymentStatus.CAPTURED:
            raise RefundNotAllowedError(payment.status)
        if resolved_amount <= 0 or resolved_amount > refundable_amount:
            raise RefundAmountExceededError(refundable_amount)

        refund = db.get(Refund, refund_id)
        assert refund is not None
        db.commit()
        return refund, False
    except Exception:
        db.rollback()
        raise


def _load_refund(db: Session, merchant_id: UUID, refund_id: UUID) -> Refund:
    """Load a refund only when it belongs to the merchant."""
    refund = db.scalar(
        select(Refund).where(Refund.id == refund_id, Refund.merchant_id == merchant_id)
    )
    if refund is None:
        raise RefundNotFoundError("Refund not found")
    return refund


def process_refund(
    db: Session,
    provider: PaymentProvider,
    merchant_id: UUID,
    refund_id: UUID,
) -> RefundProcessingOutcome:
    """Ask the provider to refund a reserved amount outside a database transaction."""
    refund = _load_refund(db, merchant_id, refund_id)
    if refund.status != RefundStatus.PENDING:
        # A concurrent worker may have already completed this refund.
        return RefundProcessingOutcome(refund=refund, outcome_known=True)
    provider_payment_id = db.scalar(
        select(Payment.provider_payment_id).where(
            Payment.id == refund.payment_id,
            Payment.merchant_id == merchant_id,
        )
    )
    if provider_payment_id is None:
        raise ProviderError("The captured payment has no provider payment id")

    amount = refund.amount
    payment_reference = str(refund.id)
    idempotency_key = f"{refund.id}:refund"
    db.rollback()
    try:
        result = provider.refund(
            provider_payment_id=provider_payment_id,
            amount=amount,
            reference=payment_reference,
            idempotency_key=idempotency_key,
        )
    except ProviderTimeoutError:
        return RefundProcessingOutcome(
            refund=_load_refund(db, merchant_id, refund_id), outcome_known=False
        )
    except ProviderError:
        raise
    except Exception as exc:
        logger.error("Unexpected refund provider failure (%s)", type(exc).__name__)
        return RefundProcessingOutcome(
            refund=_load_refund(db, merchant_id, refund_id), outcome_known=False
        )

    try:
        if result.status == ProviderStatus.REFUNDED:
            updated = transition_refund(
                db,
                refund_id,
                merchant_id,
                RefundStatus.SUCCEEDED,
                expected_status=RefundStatus.PENDING,
                provider_refund_id=result.provider_refund_id,
                in_transaction=post_refund_entries,
            )
            return RefundProcessingOutcome(refund=updated, outcome_known=True)
        if result.status == ProviderStatus.DECLINED:
            updated = transition_refund(
                db,
                refund_id,
                merchant_id,
                RefundStatus.FAILED,
                expected_status=RefundStatus.PENDING,
                failure_code=result.failure_code,
                failure_message=result.failure_message,
            )
            return RefundProcessingOutcome(refund=updated, outcome_known=True)
        raise ProviderError("Provider returned an unexpected refund result")
    except ConcurrentRefundUpdateError:
        db.rollback()
        current = _load_refund(db, merchant_id, refund_id)
        return RefundProcessingOutcome(refund=current, outcome_known=True)


def get_refund(db: Session, merchant_id: UUID, refund_id: UUID) -> Refund:
    """Return one refund owned by the merchant."""
    return _load_refund(db, merchant_id, refund_id)


def list_payment_refunds(
    db: Session, merchant_id: UUID, payment_id: UUID
) -> list[Refund]:
    """Return a payment's refunds newest first after checking ownership."""
    owned_payment = db.scalar(
        select(Payment.id).where(
            Payment.id == payment_id,
            Payment.merchant_id == merchant_id,
        )
    )
    if owned_payment is None:
        raise PaymentNotFoundError("Payment not found")
    statement = (
        select(Refund)
        .where(Refund.payment_id == payment_id, Refund.merchant_id == merchant_id)
        .order_by(Refund.created_at.desc(), Refund.id.desc())
    )
    return list(db.scalars(statement).all())
