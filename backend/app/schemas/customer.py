"""Pydantic schemas for customer creation and responses."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field


class CustomerCreate(BaseModel):
    """Fields accepted when a merchant adds a customer."""

    name: str = Field(min_length=1, max_length=255)
    email: EmailStr

    model_config = ConfigDict(from_attributes=True, str_strip_whitespace=True)


class CustomerRead(BaseModel):
    """Customer details returned to the owning merchant."""

    id: UUID
    merchant_id: UUID
    name: str
    email: EmailStr
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)
