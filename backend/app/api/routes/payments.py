"""Authenticated merchant routes for creating and tracking payments."""

from collections.abc import Sequence
from typing import Annotated, NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_merchant
from app.core.config import get_settings
from app.db.session import get_db
from app.models.merchant import Merchant
from app.models.payment import Payment, PaymentStatus
from app.models.payment_event import PaymentEvent
from app.providers import get_payment_provider
from app.providers.base import PaymentProvider, ProviderError
from app.schemas.payment import PaymentCreate, PaymentEventRead, PaymentRead, ProcessPaymentRequest
from app.services.payments import (
    ConcurrentUpdateError,
    CustomerNotFoundError,
    InvalidTransitionError,
    PaymentNotFoundError,
    create_payment_idempotent,
)
from app.services.idempotency import IdempotencyInProgressError, IdempotencyKeyReuseError
from app.services.payment_processing import (
    PaymentInProcessingError,
    PaymentTooRecentError,
    cancel_payment_with_provider,
    capture_payment,
    process_payment,
    sync_payment,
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
    if isinstance(error, IdempotencyKeyReuseError):
        raise HTTPException(status_code=422, detail=str(error)) from error
    if isinstance(error, IdempotencyInProgressError):
        raise HTTPException(status_code=409, detail=str(error)) from error
    if isinstance(error, PaymentInProcessingError):
        raise HTTPException(status_code=409, detail=str(error)) from error
    if isinstance(error, PaymentTooRecentError):
        raise HTTPException(
            status_code=409,
            detail=f"Payment is too recent to sync; wait {error.seconds_to_wait} seconds",
        ) from error
    if isinstance(error, ProviderError):
        raise HTTPException(status_code=502, detail="Payment provider error") from error
    raise error


@router.post(
    "",
    response_model=PaymentRead,
    status_code=status.HTTP_201_CREATED,
    openapi_extra={
        "parameters": [
            {
                "name": "Idempotency-Key",
                "in": "header",
                "required": True,
                "schema": {"type": "string", "maxLength": 255},
            }
        ]
    },
)
def post_payment(
    payload: PaymentCreate,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    db: Annotated[Session, Depends(get_db)],
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key", include_in_schema=False)
    ] = None,
) -> JSONResponse:
    """Create a payment and its initial audit event."""
    if idempotency_key is None or not idempotency_key.strip():
        raise HTTPException(status_code=400, detail="Idempotency-Key header is required and cannot be blank")
    if len(idempotency_key) > 255:
        raise HTTPException(status_code=400, detail="Idempotency-Key header must be at most 255 characters")
    try:
        result = create_payment_idempotent(db, merchant, payload, idempotency_key)
        return JSONResponse(
            status_code=result.status_code,
            content=result.body,
            headers={"Idempotent-Replayed": "true" if result.replayed else "false"},
        )
    except (
        CustomerNotFoundError,
        IdempotencyInProgressError,
        IdempotencyKeyReuseError,
        PaymentNotFoundError,
    ) as exc:
        _raise_payment_http_error(exc)


@router.post(
    "/{payment_id}/process",
    response_model=PaymentRead,
    responses={202: {"model": PaymentRead}},
)
def process_payment_route(
    payment_id: UUID,
    payload: ProcessPaymentRequest,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    db: Annotated[Session, Depends(get_db)],
    provider: Annotated[PaymentProvider, Depends(get_payment_provider)],
    response: Response,
) -> Payment:
    """Submit a created payment for provider authorization."""
    try:
        outcome = process_payment(db, provider, merchant.id, payment_id, payload.payment_method)
        if not outcome.outcome_known:
            response.status_code = status.HTTP_202_ACCEPTED
        return outcome.payment
    except (
        ConcurrentUpdateError,
        InvalidTransitionError,
        PaymentNotFoundError,
        ProviderError,
    ) as exc:
        _raise_payment_http_error(exc)


@router.post(
    "/{payment_id}/capture",
    response_model=PaymentRead,
    responses={202: {"model": PaymentRead}},
)
def capture_payment_route(
    payment_id: UUID,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    db: Annotated[Session, Depends(get_db)],
    provider: Annotated[PaymentProvider, Depends(get_payment_provider)],
    response: Response,
) -> Payment:
    """Capture an authorized payment through the provider."""
    try:
        outcome = capture_payment(db, provider, merchant.id, payment_id)
        if not outcome.outcome_known:
            response.status_code = status.HTTP_202_ACCEPTED
        return outcome.payment
    except (
        ConcurrentUpdateError,
        InvalidTransitionError,
        PaymentNotFoundError,
        ProviderError,
    ) as exc:
        _raise_payment_http_error(exc)


@router.post(
    "/{payment_id}/sync",
    response_model=PaymentRead,
    responses={202: {"model": PaymentRead}, 409: {"description": "Payment is too recent to sync"}},
)
def sync_payment_route(
    payment_id: UUID,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    db: Annotated[Session, Depends(get_db)],
    provider: Annotated[PaymentProvider, Depends(get_payment_provider)],
    response: Response,
) -> Payment:
    """Resolve an aged pending payment using the provider's lookup result."""
    try:
        outcome = sync_payment(
            db,
            provider,
            merchant.id,
            payment_id,
            get_settings().PENDING_SYNC_MIN_AGE_SECONDS,
        )
        if not outcome.outcome_known:
            response.status_code = status.HTTP_202_ACCEPTED
        return outcome.payment
    except (
        PaymentNotFoundError,
        PaymentTooRecentError,
        ProviderError,
    ) as exc:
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
    provider: Annotated[PaymentProvider, Depends(get_payment_provider)],
    response: Response,
) -> Payment:
    """Cancel a payment and void any provider authorization."""
    try:
        outcome = cancel_payment_with_provider(db, provider, merchant.id, payment_id)
        if not outcome.outcome_known:
            response.status_code = status.HTTP_202_ACCEPTED
        return outcome.payment
    except (
        ConcurrentUpdateError,
        CustomerNotFoundError,
        InvalidTransitionError,
        PaymentInProcessingError,
        PaymentNotFoundError,
        ProviderError,
    ) as exc:
        _raise_payment_http_error(exc)
