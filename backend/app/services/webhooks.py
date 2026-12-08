"""Persist, deduplicate, and apply provider webhook events."""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models.payment import Payment, PaymentStatus
from app.models.webhook_event import WebhookEvent, WebhookEventStatus
from app.schemas.webhook import MockWebhookEvent
from app.services.payment_processing import _complete_capture
from app.services.payments import (
    ConcurrentUpdateError,
    InvalidTransitionError,
    transition_payment,
)


WebhookOutcome = Literal["processed", "duplicate", "ignored", "retry", "conflict"]
Action = Literal["apply", "ignore", "retry", "conflict"]


@dataclass(frozen=True)
class WebhookResult:
    """Outcome returned by the synchronous webhook handler."""

    outcome: WebhookOutcome
    http_status: int


_DECISIONS: dict[str, dict[PaymentStatus, Action]] = {
    "payment.authorized": {
        PaymentStatus.PENDING: "apply",
        PaymentStatus.AUTHORIZED: "ignore",
        PaymentStatus.CAPTURED: "ignore",
        PaymentStatus.FAILED: "ignore",
        PaymentStatus.CANCELLED: "ignore",
        PaymentStatus.CREATED: "retry",
    },
    "payment.declined": {
        PaymentStatus.PENDING: "apply",
        PaymentStatus.FAILED: "ignore",
        PaymentStatus.CREATED: "retry",
        PaymentStatus.AUTHORIZED: "conflict",
        PaymentStatus.CAPTURED: "conflict",
        PaymentStatus.CANCELLED: "conflict",
    },
    "payment.captured": {
        PaymentStatus.AUTHORIZED: "apply",
        PaymentStatus.CAPTURED: "ignore",
        PaymentStatus.CREATED: "retry",
        PaymentStatus.PENDING: "retry",
        PaymentStatus.FAILED: "conflict",
        PaymentStatus.CANCELLED: "conflict",
    },
    "payment.voided": {
        PaymentStatus.AUTHORIZED: "apply",
        PaymentStatus.CANCELLED: "ignore",
        PaymentStatus.CREATED: "retry",
        PaymentStatus.PENDING: "retry",
        PaymentStatus.CAPTURED: "conflict",
        PaymentStatus.FAILED: "conflict",
    },
}


def _load_payment(db: Session, payment_id: UUID) -> Payment | None:
    """Load a payment without merchant scoping for trusted provider events."""
    return db.scalar(select(Payment).where(Payment.id == payment_id))


def _record_result(
    db: Session,
    event_row_id: UUID,
    status: WebhookEventStatus,
    detail: str | None,
    outcome: WebhookOutcome,
    http_status: int,
) -> WebhookResult:
    """Save the processing result after the payment action completes."""
    db.execute(
        update(WebhookEvent)
        .where(WebhookEvent.id == event_row_id)
        .values(status=status, detail=detail, processed_at=func.now())
    )
    db.commit()
    return WebhookResult(outcome=outcome, http_status=http_status)


def _decision(event_type: str, status: PaymentStatus) -> tuple[Action, str | None]:
    """Choose an action from the provider event and saved payment state."""
    action = _DECISIONS[event_type][status]
    if action == "ignore":
        return action, "already applied or superseded"
    if action == "retry":
        return action, f"payment is currently {status.value}; retry delivery"
    if action == "conflict":
        return action, f"{event_type} conflicts with payment status {status.value}"
    return action, None


def _apply_event(
    db: Session,
    provider_name: str,
    event: MockWebhookEvent,
    payment: Payment,
) -> None:
    """Apply one event using the same guarded transitions as API processing."""
    reason = f"Webhook {event.type}"
    if event.type == "payment.captured":
        # Capture uses the normal atomic status, audit event, and ledger write.
        _complete_capture(db, payment.id, payment.merchant_id, reason)
        return

    target_status = {
        "payment.authorized": PaymentStatus.AUTHORIZED,
        "payment.declined": PaymentStatus.FAILED,
        "payment.voided": PaymentStatus.CANCELLED,
    }[event.type]
    transition_payment(
        db,
        payment.id,
        payment.merchant_id,
        target_status,
        reason=reason,
        provider_name=provider_name if event.type == "payment.authorized" else None,
        provider_payment_id=(
            event.provider_payment_id if event.type == "payment.authorized" else None
        ),
        expected_status=payment.status,
    )


def handle_webhook(
    db: Session,
    provider_name: str,
    event: MockWebhookEvent,
    raw_payload: dict[str, object],
) -> WebhookResult:
    """Save a delivery once, then apply or classify it safely."""
    claim = (
        insert(WebhookEvent)
        .values(
            provider=provider_name,
            event_id=event.event_id,
            event_type=event.type,
            payment_id=event.reference,
            payload=raw_payload,
            status=WebhookEventStatus.RECEIVED,
        )
        .on_conflict_do_nothing(index_elements=["provider", "event_id"])
        .returning(WebhookEvent.id)
    )

    event_row_id: UUID | None = None
    try:
        event_row_id = db.execute(claim).scalar_one_or_none()
        if event_row_id is not None:
            # Persist first so a process crash cannot erase evidence of delivery.
            db.commit()
        else:
            db.rollback()
            existing = db.scalar(
                select(WebhookEvent).where(
                    WebhookEvent.provider == provider_name,
                    WebhookEvent.event_id == event.event_id,
                )
            )
            if existing is None:
                raise RuntimeError("Webhook event claim disappeared")
            if existing.status in {
                WebhookEventStatus.PROCESSED,
                WebhookEventStatus.IGNORED,
                WebhookEventStatus.CONFLICT,
            }:
                db.rollback()
                return WebhookResult(outcome="duplicate", http_status=200)
            # Reprocessing is safe: payment transitions use CAS and ledger references are unique.
            event_row_id = existing.id
            db.rollback()

        for attempt in range(2):
            payment = _load_payment(db, event.reference)
            if payment is None:
                return _record_result(
                    db,
                    event_row_id,
                    WebhookEventStatus.IGNORED,
                    "unknown payment",
                    "ignored",
                    200,
                )

            action, detail = _decision(event.type, payment.status)
            if action == "ignore":
                return _record_result(
                    db, event_row_id, WebhookEventStatus.IGNORED, detail, "ignored", 200
                )
            if action == "conflict":
                # Reconciliation will handle provider state that conflicts with our terminal state.
                return _record_result(
                    db, event_row_id, WebhookEventStatus.CONFLICT, detail, "conflict", 200
                )
            if action == "retry":
                return _record_result(
                    db, event_row_id, WebhookEventStatus.FAILED, detail, "retry", 409
                )

            try:
                _apply_event(db, provider_name, event, payment)
                return _record_result(
                    db, event_row_id, WebhookEventStatus.PROCESSED, None, "processed", 200
                )
            except (ConcurrentUpdateError, InvalidTransitionError):
                db.rollback()
                if attempt == 0:
                    # Re-read once because sync or another webhook may have won the race.
                    continue

        payment = _load_payment(db, event.reference)
        status_text = payment.status.value if payment is not None else "unknown"
        return _record_result(
            db,
            event_row_id,
            WebhookEventStatus.FAILED,
            f"payment changed during processing; current status is {status_text}",
            "retry",
            409,
        )
    except Exception as exc:
        db.rollback()
        if event_row_id is not None:
            db.execute(
                update(WebhookEvent)
                .where(WebhookEvent.id == event_row_id)
                .values(
                    status=WebhookEventStatus.FAILED,
                    detail=type(exc).__name__,
                    processed_at=datetime.now(timezone.utc),
                )
            )
            db.commit()
        raise
