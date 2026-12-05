"""Authenticated merchant routes for creating and tracking payments."""

from collections.abc import Sequence
from typing import Annotated, NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_merchant
from app.db.session import get_db
from app.models.merchant import Merchant
from app.models.payment import Payment, PaymentStatus
from app.models.payment_event import PaymentEvent
from app.schemas.payment import PaymentCreate, PaymentEventRead, PaymentRead
from app.services.payments import (
    ConcurrentUpdateError,
    CustomerNotFoundError,
    InvalidTransitionError,
    PaymentNotFoundError,
    create_payment,
    transition_payment,
)


router = APIRouter(prefix="/payments", tags=["payments"])


def _raise_payment_http_error(error: Exception) -> NoReturn:
    """Translate payment service errors into consistent HTTP responses."""
    if isinstance(error, (PaymentNotFoundError, CustomerNotFoundError)):
        raise HTTPException(status_code=404, detail=str(error)) from error
    if isinstance(error, InvalidTransitionError):
        raise HTTPException(status_code=409, detail=str(error)) from error
    if isinstance(error, ConcurrentUpdateError):
        raise HTTPException(status_code=409, detail="Payment was updated concurrently; retry") from error
    raise error


@router.post("", response_model=PaymentRead, status_code=status.HTTP_201_CREATED)
def post_payment(
    payload: PaymentCreate,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    db: Annotated[Session, Depends(get_db)],
) -> Payment:
    """Create a payment and its initial audit event."""
    try:
        return create_payment(db, merchant, payload)
    except (CustomerNotFoundError, PaymentNotFoundError) as exc:
        _raise_payment_http_error(exc)


@router.get("", response_model=list[PaymentRead])
def list_payments(
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    db: Annotated[Session, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    payment_status: Annotated[PaymentStatus | None, Query(alias="status")] = None,
) -> Sequence[Payment]:
    """List the current merchant's newest payments with pagination."""
    statement = select(Payment).where(Payment.merchant_id == merchant.id)
    if payment_status is not None:
        statement = statement.where(Payment.status == payment_status)
    statement = statement.order_by(Payment.created_at.desc()).limit(limit).offset(offset)
    return db.scalars(statement).all()


@router.get("/{payment_id}", response_model=PaymentRead)
def read_payment(
    payment_id: UUID,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    db: Annotated[Session, Depends(get_db)],
) -> Payment:
    """Return a payment only when it belongs to the authenticated merchant."""
    payment = db.scalar(
        select(Payment).where(
            Payment.id == payment_id,
            Payment.merchant_id == merchant.id,
        )
    )
    if payment is None:
        raise HTTPException(status_code=404, detail="Payment not found")
    return payment


@router.get("/{payment_id}/events", response_model=list[PaymentEventRead])
def list_payment_events(
    payment_id: UUID,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    db: Annotated[Session, Depends(get_db)],
) -> Sequence[PaymentEvent]:
    """List a payment's audit events in creation order."""
    payment_exists = db.scalar(
        select(Payment.id).where(
            Payment.id == payment_id,
            Payment.merchant_id == merchant.id,
        )
    )
    if payment_exists is None:
        raise HTTPException(status_code=404, detail="Payment not found")

    statement = (
        select(PaymentEvent)
        .where(PaymentEvent.payment_id == payment_id)
        .order_by(PaymentEvent.created_at.asc())
    )
    return db.scalars(statement).all()


@router.post("/{payment_id}/cancel", response_model=PaymentRead)
def cancel_payment(
    payment_id: UUID,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    db: Annotated[Session, Depends(get_db)],
) -> Payment:
    """Cancel a payment when its current status allows that transition."""
    try:
        return transition_payment(
            db,
            payment_id=payment_id,
            merchant_id=merchant.id,
            new_status=PaymentStatus.CANCELLED,
            reason="Cancelled by merchant",
        )
    except (
        ConcurrentUpdateError,
        CustomerNotFoundError,
        InvalidTransitionError,
        PaymentNotFoundError,
    ) as exc:
        _raise_payment_http_error(exc)
