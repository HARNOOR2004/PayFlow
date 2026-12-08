"""Orchestrate payment state changes around provider calls."""

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from math import ceil
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.payment import Payment, PaymentStatus
from app.providers.base import (
    PaymentProvider,
    ProviderError,
    ProviderStatus,
    ProviderTimeoutError,
)
from app.services.payment_state import can_transition
from app.services.ledger import post_capture_entries
from app.services.payments import (
    ConcurrentUpdateError,
    InvalidTransitionError,
    PaymentNotFoundError,
    transition_payment,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProcessingOutcome:
    payment: Payment
    outcome_known: bool


class PaymentInProcessingError(Exception):
    """Raised when a pending payment cannot safely be cancelled."""


class PaymentTooRecentError(Exception):
    """Raised when a pending payment may still have a provider request in flight."""

    def __init__(self, seconds_to_wait: int) -> None:
        self.seconds_to_wait = seconds_to_wait
        super().__init__(f"Wait {seconds_to_wait} seconds before syncing this payment")


def _log_unexpected_provider_error(operation: str, error: Exception) -> None:
    """Log an unexpected provider failure without logging request data."""
    logger.error("Unexpected provider %s failure (%s)", operation, type(error).__name__)


def _get_payment(db: Session, merchant_id: UUID, payment_id: UUID) -> Payment:
    """Load a payment only when it belongs to the merchant."""
    payment = db.scalar(
        select(Payment).where(
            Payment.id == payment_id,
            Payment.merchant_id == merchant_id,
        )
    )
    if payment is None:
        raise PaymentNotFoundError("Payment not found")
    return payment


def _complete_capture(
    db: Session, payment_id: UUID, merchant_id: UUID, reason: str
) -> Payment:
    """Apply the shared capture transition and its atomic ledger posting."""
    return transition_payment(
        db,
        payment_id,
        merchant_id,
        PaymentStatus.CAPTURED,
        reason=reason,
        expected_status=PaymentStatus.AUTHORIZED,
        in_transaction=lambda session, current_payment: post_capture_entries(
            session, current_payment
        ),
    )


def process_payment(
    db: Session,
    provider: PaymentProvider,
    merchant_id: UUID,
    payment_id: UUID,
    payment_method: str,
) -> ProcessingOutcome:
    """Authorize a created payment through the selected provider."""
    payment = _get_payment(db, merchant_id, payment_id)
    amount = payment.amount
    currency = payment.currency

    # Claim CREATED as PENDING first so a retry or race cannot call the provider twice.
    payment = transition_payment(
        db,
        payment_id,
        merchant_id,
        PaymentStatus.PENDING,
        reason="Processing started",
        provider_name=provider.name,
    )
    # transition_payment refreshes after commit, so close that read transaction before I/O.
    db.rollback()

    try:
        # No transaction or database lock is held while waiting on the provider network.
        result = provider.authorize(
            amount=amount,
            currency=currency,
            payment_method=payment_method,
            reference=str(payment_id),
            idempotency_key=f"{payment_id}:authorize",
        )
    except ProviderTimeoutError:
        # A timeout leaves the outcome unknown, so never mark the payment FAILED here.
        return ProcessingOutcome(payment=payment, outcome_known=False)
    except ProviderError:
        raise
    except Exception as exc:
        # Any post-send failure leaves the result unknown, so sync must resolve PENDING later.
        _log_unexpected_provider_error("authorize", exc)
        return ProcessingOutcome(payment=payment, outcome_known=False)

    if result.status == ProviderStatus.AUTHORIZED:
        updated = transition_payment(
            db,
            payment_id,
            merchant_id,
            PaymentStatus.AUTHORIZED,
            reason="Authorized by provider",
            provider_payment_id=result.provider_payment_id,
            expected_status=PaymentStatus.PENDING,
        )
        return ProcessingOutcome(payment=updated, outcome_known=True)
    if result.status == ProviderStatus.DECLINED:
        reason = f"{result.failure_code}: {result.failure_message}"
        updated = transition_payment(
            db,
            payment_id,
            merchant_id,
            PaymentStatus.FAILED,
            reason=reason,
            expected_status=PaymentStatus.PENDING,
        )
        return ProcessingOutcome(payment=updated, outcome_known=True)
    raise ProviderError("Provider returned an unexpected authorization result")


def capture_payment(
    db: Session,
    provider: PaymentProvider,
    merchant_id: UUID,
    payment_id: UUID,
) -> ProcessingOutcome:
    """Capture an authorized payment through the provider."""
    payment = _get_payment(db, merchant_id, payment_id)
    if not can_transition(payment.status, PaymentStatus.CAPTURED):
        raise InvalidTransitionError(payment.status, PaymentStatus.CAPTURED)
    if payment.provider_payment_id is None:
        raise InvalidTransitionError(payment.status, PaymentStatus.CAPTURED)

    provider_payment_id = payment.provider_payment_id
    amount = payment.amount
    db.commit()
    try:
        result = provider.capture(
            provider_payment_id=provider_payment_id,
            amount=amount,
            idempotency_key=f"{payment_id}:capture",
        )
    except ProviderTimeoutError:
        return ProcessingOutcome(payment=payment, outcome_known=False)
    except ProviderError:
        raise
    except Exception as exc:
        _log_unexpected_provider_error("capture", exc)
        return ProcessingOutcome(payment=payment, outcome_known=False)

    if result.status != ProviderStatus.CAPTURED:
        raise ProviderError("Provider returned an unexpected capture result")
    updated = _complete_capture(db, payment_id, merchant_id, "Captured")
    return ProcessingOutcome(payment=updated, outcome_known=True)


def cancel_payment_with_provider(
    db: Session,
    provider: PaymentProvider,
    merchant_id: UUID,
    payment_id: UUID,
) -> ProcessingOutcome:
    """Cancel a created payment or void an authorization before cancelling."""
    payment = _get_payment(db, merchant_id, payment_id)
    if payment.status == PaymentStatus.PENDING:
        raise PaymentInProcessingError("Payment is being processed and cannot be cancelled")
    if payment.status == PaymentStatus.CREATED:
        updated = transition_payment(
            db,
            payment_id,
            merchant_id,
            PaymentStatus.CANCELLED,
            reason="Cancelled by merchant",
        )
        return ProcessingOutcome(payment=updated, outcome_known=True)

    if not can_transition(payment.status, PaymentStatus.CANCELLED):
        raise InvalidTransitionError(payment.status, PaymentStatus.CANCELLED)
    if payment.status != PaymentStatus.AUTHORIZED or payment.provider_payment_id is None:
        raise InvalidTransitionError(payment.status, PaymentStatus.CANCELLED)

    provider_payment_id = payment.provider_payment_id
    db.commit()
    try:
        result = provider.void(
            provider_payment_id=provider_payment_id,
            idempotency_key=f"{payment_id}:void",
        )
    except ProviderTimeoutError:
        return ProcessingOutcome(payment=payment, outcome_known=False)
    except ProviderError:
        raise
    except Exception as exc:
        _log_unexpected_provider_error("void", exc)
        return ProcessingOutcome(payment=payment, outcome_known=False)

    if result.status != ProviderStatus.VOIDED:
        raise ProviderError("Provider returned an unexpected void result")
    # A successful void followed by a lost state race needs reconciliation later.
    updated = transition_payment(
        db,
        payment_id,
        merchant_id,
        PaymentStatus.CANCELLED,
        reason="Cancelled by merchant; authorization voided",
        expected_status=PaymentStatus.AUTHORIZED,
    )
    return ProcessingOutcome(payment=updated, outcome_known=True)


def sync_payment(
    db: Session,
    provider: PaymentProvider,
    merchant_id: UUID,
    payment_id: UUID,
    min_age_seconds: int,
) -> ProcessingOutcome:
    """Resolve an old PENDING payment using the provider's current record."""
    payment = _get_payment(db, merchant_id, payment_id)
    if payment.status != PaymentStatus.PENDING:
        return ProcessingOutcome(payment=payment, outcome_known=True)

    elapsed_seconds = (datetime.now(timezone.utc) - payment.updated_at).total_seconds()
    if min_age_seconds > 0 and elapsed_seconds < min_age_seconds:
        # A request may still be in flight, making a provider None result misleading.
        seconds_to_wait = ceil(min_age_seconds - elapsed_seconds)
        raise PaymentTooRecentError(seconds_to_wait)

    reference = str(payment_id)
    db.rollback()
    try:
        result = provider.lookup(reference=reference)
    except ProviderTimeoutError:
        return ProcessingOutcome(payment=payment, outcome_known=False)
    except ProviderError:
        raise
    except Exception as exc:
        _log_unexpected_provider_error("lookup", exc)
        return ProcessingOutcome(payment=payment, outcome_known=False)

    if result is None:
        new_status = PaymentStatus.FAILED
        reason = "Synced from provider: provider has no record of this payment"
        provider_payment_id = None
    elif result.status == ProviderStatus.AUTHORIZED:
        new_status = PaymentStatus.AUTHORIZED
        reason = "Synced from provider: authorized"
        provider_payment_id = result.provider_payment_id
    elif result.status == ProviderStatus.DECLINED:
        new_status = PaymentStatus.FAILED
        reason = (
            f"Synced from provider: {result.failure_code}: {result.failure_message}"
        )
        provider_payment_id = None
    else:
        raise ProviderError("Provider returned an unexpected status for a pending payment")

    try:
        updated = transition_payment(
            db,
            payment_id,
            merchant_id,
            new_status,
            reason=reason,
            provider_payment_id=provider_payment_id,
            expected_status=PaymentStatus.PENDING,
        )
        return ProcessingOutcome(payment=updated, outcome_known=True)
    except (ConcurrentUpdateError, InvalidTransitionError):
        # A competing process or sync already finished the payment; return that saved state.
        db.rollback()
        current = _get_payment(db, merchant_id, payment_id)
        return ProcessingOutcome(payment=current, outcome_known=True)
