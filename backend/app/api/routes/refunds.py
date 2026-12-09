"""Merchant-scoped refund endpoints."""

from collections.abc import Sequence
from typing import Annotated, NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.api.deps import get_current_merchant
from app.db.session import get_db
from app.models.merchant import Merchant
from app.models.refund import Refund
from app.providers import get_payment_provider
from app.providers.base import PaymentProvider, ProviderError
from app.schemas.refund import RefundCreate, RefundRead
from app.services.payments import PaymentNotFoundError
from app.services.refunds import (
    ConcurrentRefundUpdateError,
    InvalidRefundTransitionError,
    RefundAmountExceededError,
    RefundKeyReuseError,
    RefundNotAllowedError,
    RefundNotFoundError,
    create_refund,
    get_refund,
    list_payment_refunds,
    process_refund,
)


router = APIRouter(tags=["refunds"])


def _raise_refund_http_error(error: Exception) -> NoReturn:
    """Translate refund service errors without exposing provider details."""
    if isinstance(error, (PaymentNotFoundError, RefundNotFoundError)):
        raise HTTPException(status_code=404, detail="Payment or refund not found") from error
    if isinstance(error, RefundNotAllowedError):
        raise HTTPException(status_code=409, detail=str(error)) from error
    if isinstance(error, (RefundAmountExceededError, RefundKeyReuseError)):
        raise HTTPException(status_code=422, detail=str(error)) from error
    if isinstance(error, (ConcurrentRefundUpdateError, InvalidRefundTransitionError)):
        raise HTTPException(status_code=409, detail="Refund was updated concurrently; retry") from error
    if isinstance(error, ProviderError):
        raise HTTPException(status_code=502, detail="Payment provider error") from error
    raise error


@router.post(
    "/payments/{payment_id}/refunds",
    response_model=RefundRead,
    status_code=status.HTTP_201_CREATED,
    responses={200: {"model": RefundRead}, 202: {"model": RefundRead}},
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
def post_refund(
    payment_id: UUID,
    payload: RefundCreate,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    db: Annotated[Session, Depends(get_db)],
    provider: Annotated[PaymentProvider, Depends(get_payment_provider)],
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key", include_in_schema=False)
    ] = None,
) -> JSONResponse:
    """Reserve a refund and submit it to the payment provider."""
    if idempotency_key is None or not idempotency_key.strip():
        raise HTTPException(
            status_code=400,
            detail="Idempotency-Key header is required and cannot be blank",
        )
    if len(idempotency_key) > 255:
        raise HTTPException(
            status_code=400,
            detail="Idempotency-Key header must be at most 255 characters",
        )

    try:
        refund, replayed = create_refund(
            db,
            merchant,
            payment_id,
            payload.amount,
            payload.reason,
            idempotency_key,
        )
        if replayed:
            return JSONResponse(
                status_code=200,
                content=RefundRead.model_validate(refund).model_dump(mode="json"),
                headers={"Idempotent-Replayed": "true"},
            )

        outcome = process_refund(db, provider, merchant.id, refund.id)
        return JSONResponse(
            status_code=202 if not outcome.outcome_known else 201,
            content=RefundRead.model_validate(outcome.refund).model_dump(mode="json"),
            headers={"Idempotent-Replayed": "false"},
        )
    except (
        ConcurrentRefundUpdateError,
        InvalidRefundTransitionError,
        PaymentNotFoundError,
        ProviderError,
        RefundAmountExceededError,
        RefundKeyReuseError,
        RefundNotAllowedError,
        RefundNotFoundError,
    ) as exc:
        _raise_refund_http_error(exc)


@router.get("/payments/{payment_id}/refunds", response_model=list[RefundRead])
def read_payment_refunds(
    payment_id: UUID,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    db: Annotated[Session, Depends(get_db)],
) -> Sequence[Refund]:
    """List refunds for a payment owned by the current merchant."""
    try:
        return list_payment_refunds(db, merchant.id, payment_id)
    except PaymentNotFoundError as exc:
        _raise_refund_http_error(exc)


@router.get("/refunds/{refund_id}", response_model=RefundRead)
def read_refund(
    refund_id: UUID,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    db: Annotated[Session, Depends(get_db)],
) -> Refund:
    """Return one refund owned by the current merchant."""
    try:
        return get_refund(db, merchant.id, refund_id)
    except RefundNotFoundError as exc:
        _raise_refund_http_error(exc)
