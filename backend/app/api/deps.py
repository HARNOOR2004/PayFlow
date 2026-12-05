"""Shared API authentication dependencies."""

from typing import Annotated

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import hash_api_key
from app.db.session import get_db
from app.models.merchant import Merchant


bearer_scheme = HTTPBearer(auto_error=False)


def get_current_merchant(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    db: Annotated[Session, Depends(get_db)],
) -> Merchant:
    """Return the merchant identified by a valid bearer API key."""
    if credentials is None or not credentials.credentials:
        raise _invalid_api_key()

    key_hash = hash_api_key(credentials.credentials)
    merchant = db.scalar(select(Merchant).where(Merchant.api_key_hash == key_hash))
    if merchant is None:
        raise _invalid_api_key()
    return merchant


def _invalid_api_key() -> HTTPException:
    """Build the same authentication error for every invalid key case."""
    return HTTPException(
        status_code=401,
        detail="Invalid or missing API key",
        headers={"WWW-Authenticate": "Bearer"},
    )
