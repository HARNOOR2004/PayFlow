"""Pydantic schemas for merchant signup and profile responses."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field


class MerchantCreate(BaseModel):
    """Fields accepted when a merchant signs up."""

    name: str = Field(min_length=1, max_length=255)
    email: EmailStr

    model_config = ConfigDict(from_attributes=True, str_strip_whitespace=True)


class MerchantCreated(BaseModel):
    """One-time signup response containing the new plaintext API key."""

    id: UUID
    name: str
    email: EmailStr
    created_at: datetime
    api_key: str

    model_config = ConfigDict(from_attributes=True)


class MerchantRead(BaseModel):
    """Safe merchant profile that never includes API key material."""

    id: UUID
    name: str
    email: EmailStr
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)
