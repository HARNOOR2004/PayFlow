"""Refund request and response schemas."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.refund import RefundStatus


class RefundCreate(BaseModel):
    """Optional amount and reason for a full or partial refund."""

    amount: int | None = Field(default=None, gt=0, le=10_000_000_000)
    reason: str | None = Field(default=None, max_length=255)


class RefundRead(BaseModel):
    """Refund state returned by the API."""

    id: UUID
    payment_id: UUID
    merchant_id: UUID
    amount: int
    currency: str
    status: RefundStatus
    reason: str | None
    provider_refund_id: str | None
    failure_code: str | None
    failure_message: str | None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None

    model_config = ConfigDict(from_attributes=True)
