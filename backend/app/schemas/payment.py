"""Pydantic request and response schemas for payments."""

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.payment import PaymentStatus


class PaymentCreate(BaseModel):
    """Fields accepted when a merchant creates a payment."""

    order_id: str = Field(min_length=1, max_length=255)
    amount: int = Field(gt=0, le=10_000_000_000)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    customer_id: UUID | None = None
    extra_metadata: dict[str, Any] | None = Field(default=None, alias="metadata")

    model_config = ConfigDict(populate_by_name=True)

    @field_validator("currency", mode="before")
    @classmethod
    def normalize_currency(cls, value: object) -> object:
        """Accept case differences but only support INR for now."""
        if isinstance(value, str):
            value = value.upper()
            if value != "INR":
                raise ValueError("Only INR currency is supported")
        return value


class ProcessPaymentRequest(BaseModel):
    """Payment method token accepted for one processing request."""

    payment_method: str = Field(min_length=1, max_length=100)

    @field_validator("payment_method")
    @classmethod
    def reject_blank_payment_method(cls, value: str) -> str:
        """Reject whitespace-only values without changing the provider token."""
        if not value.strip():
            raise ValueError("Payment method cannot be blank")
        return value


class PaymentRead(BaseModel):
    """Payment details returned by the API."""

    id: UUID
    merchant_id: UUID
    customer_id: UUID | None
    order_id: str
    amount: int
    currency: str
    status: PaymentStatus
    extra_metadata: dict[str, Any] | None = Field(serialization_alias="metadata")
    version: int
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class PaymentEventRead(BaseModel):
    """One payment status change from the audit history."""

    id: UUID
    payment_id: UUID
    previous_status: PaymentStatus | None
    new_status: PaymentStatus
    reason: str | None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)
