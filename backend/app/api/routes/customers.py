"""Merchant-scoped customer creation and lookup routes."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_merchant
from app.db.session import get_db
from app.models.customer import Customer
from app.models.merchant import Merchant
from app.schemas.customer import CustomerCreate, CustomerRead


router = APIRouter(prefix="/customers", tags=["customers"])


@router.post("", response_model=CustomerRead, status_code=status.HTTP_201_CREATED)
def create_customer(
    payload: CustomerCreate,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    db: Annotated[Session, Depends(get_db)],
) -> Customer:
    """Create a customer owned by the authenticated merchant."""
    customer = Customer(
        merchant_id=merchant.id,
        name=payload.name,
        email=str(payload.email),
    )
    db.add(customer)
    db.commit()
    db.refresh(customer)
    return customer


@router.get("/{customer_id}", response_model=CustomerRead)
def read_customer(
    customer_id: UUID,
    merchant: Annotated[Merchant, Depends(get_current_merchant)],
    db: Annotated[Session, Depends(get_db)],
) -> Customer:
    """Return a customer only when it belongs to the authenticated merchant."""
    customer = db.scalar(
        select(Customer).where(
            Customer.id == customer_id,
            Customer.merchant_id == merchant.id,
        )
    )
    if customer is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
    return customer
