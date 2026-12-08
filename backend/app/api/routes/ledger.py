"""Merchant-scoped ledger read endpoints."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.api.deps import get_current_merchant
from app.db.session import get_db
from app.models.merchant import Merchant
from app.schemas.ledger import LedgerEntryRead, MerchantBalanceRead
from app.services.ledger import get_merchant_balance, get_payment_ledger
from app.services.payments import PaymentNotFoundError


router = APIRouter(tags=["ledger"])


@router.get("/payments/{payment_id}/ledger", response_model=list[LedgerEntryRead])
def read_payment_ledger(
    payment_id: UUID,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    db: Annotated[Session, Depends(get_db)],
) -> list[LedgerEntryRead]:
    """Return a payment's entries when it belongs to the current merchant."""
    try:
        return get_payment_ledger(db, merchant.id, payment_id)
    except PaymentNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Payment not found") from exc


@router.get("/ledger/balance", response_model=list[MerchantBalanceRead])
def read_merchant_balance(
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    db: Annotated[Session, Depends(get_db)],
) -> list[MerchantBalanceRead]:
    """Return computed payable balances grouped by currency."""
    return get_merchant_balance(db, merchant.id)
