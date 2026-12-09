"""Append-only ledger transactions and their double-entry lines."""

from datetime import datetime
from enum import Enum
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    DDL,
    Enum as SqlEnum,
    ForeignKey,
    String,
    Text,
    event,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.db.ledger_sql import (
    CREATE_LEDGER_BALANCED_TRIGGER_SQL,
    CREATE_LEDGER_BLOCK_MUTATION_FUNCTION_SQL,
    CREATE_LEDGER_CHECK_BALANCED_FUNCTION_SQL,
    CREATE_LEDGER_ENTRY_MUTATION_TRIGGER_SQL,
    CREATE_LEDGER_TRANSACTION_MUTATION_TRIGGER_SQL,
    DROP_LEDGER_SQL,
)


class LedgerAccountType(str, Enum):
    PSP_CLEARING = "PSP_CLEARING"
    MERCHANT_PAYABLE = "MERCHANT_PAYABLE"


class LedgerDirection(str, Enum):
    DEBIT = "DEBIT"
    CREDIT = "CREDIT"


class LedgerTransactionType(str, Enum):
    CAPTURE = "CAPTURE"
    REFUND = "REFUND"


def _ledger_enum(enum_type: type[Enum], name: str) -> SqlEnum:
    """Build string-backed enum columns with the shared ledger length."""
    return SqlEnum(
        enum_type,
        name=name,
        native_enum=False,
        length=32,
        values_callable=lambda enum_cls: [item.value for item in enum_cls],
    )


class LedgerTransaction(Base):
    __tablename__ = "ledger_transactions"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    payment_id: Mapped[UUID] = mapped_column(
        ForeignKey("payments.id"), index=True, nullable=False
    )
    merchant_id: Mapped[UUID] = mapped_column(
        ForeignKey("merchants.id"), index=True, nullable=False
    )
    type: Mapped[LedgerTransactionType] = mapped_column(
        _ledger_enum(LedgerTransactionType, "ledger_transaction_type"), nullable=False
    )
    reference: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    entries: Mapped[list["LedgerEntry"]] = relationship(back_populates="transaction")


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_ledger_entries_amount_positive"),
        CheckConstraint(
            "(account_type = 'MERCHANT_PAYABLE' AND merchant_id IS NOT NULL) OR "
            "(account_type = 'PSP_CLEARING' AND merchant_id IS NULL)",
            name="ck_ledger_entries_account_merchant",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    transaction_id: Mapped[UUID] = mapped_column(
        ForeignKey("ledger_transactions.id"), index=True, nullable=False
    )
    account_type: Mapped[LedgerAccountType] = mapped_column(
        _ledger_enum(LedgerAccountType, "ledger_account_type"), nullable=False
    )
    merchant_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("merchants.id"), nullable=True
    )
    direction: Mapped[LedgerDirection] = mapped_column(
        _ledger_enum(LedgerDirection, "ledger_direction"), nullable=False
    )
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    transaction: Mapped[LedgerTransaction] = relationship(back_populates="entries")


# Install the same PostgreSQL safeguards in the test schema created by create_all.
event.listen(
    LedgerTransaction.__table__,
    "after_create",
    DDL(CREATE_LEDGER_BLOCK_MUTATION_FUNCTION_SQL),
)
event.listen(
    LedgerTransaction.__table__,
    "after_create",
    DDL(CREATE_LEDGER_TRANSACTION_MUTATION_TRIGGER_SQL),
)
event.listen(
    LedgerEntry.__table__,
    "after_create",
    DDL(CREATE_LEDGER_CHECK_BALANCED_FUNCTION_SQL),
)
event.listen(
    LedgerEntry.__table__,
    "after_create",
    DDL(CREATE_LEDGER_BALANCED_TRIGGER_SQL),
)
event.listen(
    LedgerEntry.__table__,
    "after_create",
    DDL(CREATE_LEDGER_ENTRY_MUTATION_TRIGGER_SQL),
)
for drop_statement in DROP_LEDGER_SQL:
    event.listen(LedgerEntry.__table__, "before_drop", DDL(drop_statement))
