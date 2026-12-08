"""Raw database tests for ledger constraints and append-only triggers."""

from uuid import UUID, uuid4

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError, IntegrityError


def insert_ledger_context(
    connection: Connection, reference: str | None = None
) -> tuple[UUID, UUID, UUID]:
    """Insert a merchant, payment, and ledger transaction without services."""
    merchant_id = uuid4()
    payment_id = uuid4()
    transaction_id = uuid4()
    connection.execute(
        text(
            "INSERT INTO merchants (id, name, email, api_key_hash) "
            "VALUES (:id, :name, :email, :api_key_hash)"
        ),
        {
            "id": merchant_id,
            "name": "Ledger test merchant",
            "email": f"{uuid4().hex}@ledger-test.example",
            "api_key_hash": uuid4().hex,
        },
    )
    connection.execute(
        text(
            "INSERT INTO payments (id, merchant_id, order_id, amount) "
            "VALUES (:id, :merchant_id, :order_id, :amount)"
        ),
        {
            "id": payment_id,
            "merchant_id": merchant_id,
            "order_id": f"ledger-{uuid4().hex}",
            "amount": 100,
        },
    )
    connection.execute(
        text(
            'INSERT INTO ledger_transactions (id, payment_id, merchant_id, "type", reference) '
            "VALUES (:id, :payment_id, :merchant_id, 'CAPTURE', :reference)"
        ),
        {
            "id": transaction_id,
            "payment_id": payment_id,
            "merchant_id": merchant_id,
            "reference": reference or f"capture:{payment_id}",
        },
    )
    return merchant_id, payment_id, transaction_id


def insert_entry(
    connection: Connection,
    transaction_id: UUID,
    account_type: str,
    merchant_id: UUID | None,
    direction: str,
    amount: int,
) -> None:
    """Insert one ledger entry directly through SQL."""
    connection.execute(
        text(
            "INSERT INTO ledger_entries "
            "(id, transaction_id, account_type, merchant_id, direction, amount, currency) "
            "VALUES (:id, :transaction_id, :account_type, :merchant_id, :direction, :amount, 'INR')"
        ),
        {
            "id": uuid4(),
            "transaction_id": transaction_id,
            "account_type": account_type,
            "merchant_id": merchant_id,
            "direction": direction,
            "amount": amount,
        },
    )


def test_unbalanced_ledger_transaction_fails_at_commit(test_engine: Engine) -> None:
    """The deferred trigger rejects a transaction with one debit entry."""
    with pytest.raises(DBAPIError):
        with test_engine.begin() as connection:
            _, _, transaction_id = insert_ledger_context(connection)
            insert_entry(connection, transaction_id, "PSP_CLEARING", None, "DEBIT", 100)


def test_balanced_ledger_transaction_commits(test_engine: Engine) -> None:
    """Equal debit and credit entries pass the deferred balance check."""
    with test_engine.begin() as connection:
        merchant_id, _, transaction_id = insert_ledger_context(connection)
        insert_entry(connection, transaction_id, "PSP_CLEARING", None, "DEBIT", 100)
        insert_entry(
            connection, transaction_id, "MERCHANT_PAYABLE", merchant_id, "CREDIT", 100
        )


@pytest.mark.parametrize("amount", [0, -1])
def test_entry_amount_must_be_positive(test_engine: Engine, amount: int) -> None:
    """The database check rejects zero and negative ledger amounts."""
    with pytest.raises(IntegrityError):
        with test_engine.begin() as connection:
            _, _, transaction_id = insert_ledger_context(connection)
            insert_entry(connection, transaction_id, "PSP_CLEARING", None, "DEBIT", amount)


@pytest.mark.parametrize(
    ("account_type", "include_merchant_id"),
    [("MERCHANT_PAYABLE", False), ("PSP_CLEARING", True)],
)
def test_account_type_requires_matching_merchant(
    test_engine: Engine, account_type: str, include_merchant_id: bool
) -> None:
    """The database enforces the account's merchant-id rule."""
    with pytest.raises(IntegrityError):
        with test_engine.begin() as connection:
            actual_merchant_id, _, transaction_id = insert_ledger_context(connection)
            entry_merchant_id = actual_merchant_id if include_merchant_id else None
            insert_entry(connection, transaction_id, account_type, entry_merchant_id, "DEBIT", 100)


def test_ledger_rows_cannot_be_updated_or_deleted(test_engine: Engine) -> None:
    """Mutation triggers reject updates and deletes on both ledger tables."""
    with test_engine.begin() as connection:
        merchant_id, _, transaction_id = insert_ledger_context(connection)
        insert_entry(connection, transaction_id, "PSP_CLEARING", None, "DEBIT", 100)
        insert_entry(
            connection, transaction_id, "MERCHANT_PAYABLE", merchant_id, "CREDIT", 100
        )

    statements = [
        "UPDATE ledger_entries SET amount = 200",
        "DELETE FROM ledger_entries",
        "UPDATE ledger_transactions SET description = 'changed'",
        "DELETE FROM ledger_transactions",
    ]
    for statement in statements:
        with pytest.raises(DBAPIError):
            with test_engine.begin() as connection:
                connection.execute(text(statement))


def test_ledger_transaction_reference_is_unique(test_engine: Engine) -> None:
    """The database rejects duplicate ledger references."""
    with test_engine.begin() as connection:
        insert_ledger_context(connection, "duplicate-reference")

    with pytest.raises(IntegrityError):
        with test_engine.begin() as connection:
            insert_ledger_context(connection, "duplicate-reference")
