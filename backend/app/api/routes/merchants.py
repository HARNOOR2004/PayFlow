"""Public merchant signup and authenticated merchant profile routes."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import get_current_merchant
from app.core.security import generate_api_key, hash_api_key
from app.db.session import get_db
from app.models.merchant import Merchant
from app.schemas.merchant import MerchantCreate, MerchantCreated, MerchantRead


router = APIRouter(prefix="/merchants", tags=["merchants"])


@router.post("", response_model=MerchantCreated, status_code=status.HTTP_201_CREATED)
def create_merchant(
    payload: MerchantCreate,
    db: Annotated[Session, Depends(get_db)],
) -> MerchantCreated:
    """Create a merchant and return its plaintext key once."""
    api_key = generate_api_key()
    merchant = Merchant(
        name=payload.name,
        email=str(payload.email),
        api_key_hash=hash_api_key(api_key),
    )
    db.add(merchant)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A merchant with this email already exists",
        ) from exc

    db.refresh(merchant)
    return MerchantCreated(
        id=merchant.id,
        name=merchant.name,
        email=merchant.email,
        created_at=merchant.created_at,
        api_key=api_key,
    )


@router.get("/me", response_model=MerchantRead)
def read_current_merchant(
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
) -> Merchant:
    """Return the profile for the merchant authenticated by the API key."""
    return merchant
