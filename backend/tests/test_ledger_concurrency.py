"""Concurrent capture tests for atomic ledger posting."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core.security import hash_api_key
from app.models.ledger import LedgerEntry, LedgerTransaction
from app.models.merchant import Merchant
from app.models.payment import Payment, PaymentStatus
from app.providers.mock import MockProvider
from app.schemas.payment import PaymentCreate
from app.services.payment_processing import (
    ProcessingOutcome,
    capture_payment,
    process_payment,
)
from app.services.payments import ConcurrentUpdateError, InvalidTransitionError, create_payment


def test_concurrent_captures_post_one_ledger_transaction(test_engine: Engine) -> None:
    """Two capture requests produce one capture event and one balanced ledger pair."""
    provider = MockProvider()
    with Session(test_engine) as setup_session:
        merchant = Merchant(
            name="Ledger concurrency merchant",
            email="ledger-concurrency@example.com",
            api_key_hash=hash_api_key(str(uuid4())),
        )
        setup_session.add(merchant)
        setup_session.commit()
        payment = create_payment(
            setup_session,
            merchant,
            PaymentCreate(order_id="ledger-concurrency", amount=100),
        )
        payment_id = payment.id
        merchant_id = merchant.id
        authorized = process_payment(
            setup_session, provider, merchant_id, payment_id, "tok_success"
        )
        assert authorized.payment.status == PaymentStatus.AUTHORIZED

    barrier = Barrier(2)

    def capture() -> tuple[str, ProcessingOutcome | None]:
        with Session(test_engine) as session:
            barrier.wait(timeout=10)
            try:
                return "success", capture_payment(
                    session, provider, merchant_id, payment_id
                )
            except (ConcurrentUpdateError, InvalidTransitionError):
                return "rejected", None

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(capture) for _ in range(2)]
        results = [future.result(timeout=20) for future in futures]

    assert [result[0] for result in results].count("success") == 1
    assert [result[0] for result in results].count("rejected") == 1

    with Session(test_engine) as session:
        payment = session.get(Payment, payment_id)
        transaction_count = session.scalar(
            select(func.count())
            .select_from(LedgerTransaction)
            .where(LedgerTransaction.payment_id == payment_id)
        )
        entry_count = session.scalar(
            select(func.count())
            .select_from(LedgerEntry)
            .join(LedgerTransaction)
            .where(LedgerTransaction.payment_id == payment_id)
        )
        assert payment is not None and payment.status == PaymentStatus.CAPTURED
        assert transaction_count == 1
        assert entry_count == 2
