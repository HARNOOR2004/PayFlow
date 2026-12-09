"""Ledger posting and merchant-scoped ledger reads."""

from uuid import UUID

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.models.ledger import (
    LedgerAccountType,
    LedgerDirection,
    LedgerEntry,
    LedgerTransaction,
    LedgerTransactionType,
)
from app.models.payment import Payment
from app.models.refund import Refund
from app.schemas.ledger import MerchantBalanceRead
from app.services.payments import PaymentNotFoundError


def post_capture_entries(db: Session, payment: Payment) -> LedgerTransaction:
    """Add the balanced double-entry transaction for one captured payment."""
    transaction = LedgerTransaction(
        payment_id=payment.id,
        merchant_id=payment.merchant_id,
        type=LedgerTransactionType.CAPTURE,
        reference=f"capture:{payment.id}",
        description="Payment captured",
    )
    db.add(transaction)
    db.flush()
    db.add_all(
        [
            LedgerEntry(
                transaction_id=transaction.id,
                account_type=LedgerAccountType.PSP_CLEARING,
                merchant_id=None,
                direction=LedgerDirection.DEBIT,
                amount=payment.amount,
                currency=payment.currency,
            ),
            LedgerEntry(
                transaction_id=transaction.id,
                account_type=LedgerAccountType.MERCHANT_PAYABLE,
                merchant_id=payment.merchant_id,
                direction=LedgerDirection.CREDIT,
                amount=payment.amount,
                currency=payment.currency,
            ),
        ]
    )
    db.flush()
    return transaction


def post_refund_entries(db: Session, refund: Refund) -> LedgerTransaction:
    """Add the balanced reverse entries for one successful refund."""
    transaction = LedgerTransaction(
        payment_id=refund.payment_id,
        merchant_id=refund.merchant_id,
        type=LedgerTransactionType.REFUND,
        reference=f"refund:{refund.id}",
        description="Refund succeeded",
    )
    db.add(transaction)
    db.flush()
    db.add_all(
        [
            LedgerEntry(
                transaction_id=transaction.id,
                account_type=LedgerAccountType.MERCHANT_PAYABLE,
                merchant_id=refund.merchant_id,
                direction=LedgerDirection.DEBIT,
                amount=refund.amount,
                currency=refund.currency,
            ),
            LedgerEntry(
                transaction_id=transaction.id,
                account_type=LedgerAccountType.PSP_CLEARING,
                merchant_id=None,
                direction=LedgerDirection.CREDIT,
                amount=refund.amount,
                currency=refund.currency,
            ),
        ]
    )
    db.flush()
    return transaction


def get_payment_ledger(
    db: Session, merchant_id: UUID, payment_id: UUID
) -> list[LedgerEntry]:
    """Return ledger entries only for a payment owned by the merchant."""
    payment_exists = db.scalar(
        select(Payment.id).where(
            Payment.id == payment_id,
            Payment.merchant_id == merchant_id,
        )
    )
    if payment_exists is None:
        raise PaymentNotFoundError("Payment not found")

    statement = (
        select(LedgerEntry)
        .join(LedgerTransaction)
        .where(LedgerTransaction.payment_id == payment_id)
        .order_by(LedgerEntry.created_at, LedgerEntry.direction)
    )
    return list(db.scalars(statement).all())


def get_merchant_balance(db: Session, merchant_id: UUID) -> list[MerchantBalanceRead]:
    """Compute payable balances by currency from immutable ledger entries."""
    balance = func.sum(
        case(
            (LedgerEntry.direction == LedgerDirection.CREDIT, LedgerEntry.amount),
            else_=-LedgerEntry.amount,
        )
    ).label("balance")
    statement = (
        select(LedgerEntry.currency, balance)
        .where(
            LedgerEntry.account_type == LedgerAccountType.MERCHANT_PAYABLE,
            LedgerEntry.merchant_id == merchant_id,
        )
        .group_by(LedgerEntry.currency)
        .order_by(LedgerEntry.currency)
    )
    return [
        MerchantBalanceRead(currency=currency, balance=int(amount))
        for currency, amount in db.execute(statement)
    ]
