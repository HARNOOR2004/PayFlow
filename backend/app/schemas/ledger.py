"""Read-only ledger response schemas."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.models.ledger import LedgerAccountType, LedgerDirection


class LedgerEntryRead(BaseModel):
    """One immutable ledger entry returned by the API."""

    id: UUID
    transaction_id: UUID
    account_type: LedgerAccountType
    merchant_id: UUID | None
    direction: LedgerDirection
    amount: int
    currency: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class MerchantBalanceRead(BaseModel):
    """A merchant's computed balance for one currency."""

    currency: str
    balance: int
