"""Concurrency tests for syncing one pending payment from a shared provider."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from sqlalchemy import func, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core.security import hash_api_key
from app.models.merchant import Merchant
from app.models.payment import Payment, PaymentStatus
from app.models.payment_event import PaymentEvent
from app.providers.mock import MockProvider
from app.schemas.payment import PaymentCreate
from app.services.payment_processing import ProcessingOutcome, process_payment, sync_payment
from app.services.payments import create_payment


def test_concurrent_syncs_finish_with_one_final_event(test_engine: Engine) -> None:
    """Two lookups can race while only one appends the authorization event."""
    with Session(test_engine) as setup_session:
        merchant = Merchant(
            name="Sync merchant",
            email="sync-race@example.com",
            api_key_hash=hash_api_key(str(uuid4())),
        )
        setup_session.add(merchant)
        setup_session.commit()
        payment = create_payment(
            setup_session,
            merchant,
            PaymentCreate(order_id="sync-race", amount=100),
        )
        payment_id = payment.id
        merchant_id = merchant.id

    provider = MockProvider()
    with Session(test_engine) as session:
        pending = process_payment(session, provider, merchant_id, payment_id, "tok_timeout")
        assert pending.payment.status == PaymentStatus.PENDING
    with Session(test_engine) as session:
        # Simulate a payment left PENDING long enough for a safe lookup.
        session.execute(
            text("UPDATE payments SET updated_at = now() - interval '10 minutes' WHERE id = :id"),
            {"id": payment_id},
        )
        session.commit()

    barrier = Barrier(2)

    def sync() -> ProcessingOutcome:
        with Session(test_engine) as session:
            barrier.wait(timeout=10)
            return sync_payment(session, provider, merchant_id, payment_id, min_age_seconds=0)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(sync) for _ in range(2)]
        outcomes = [future.result(timeout=20) for future in futures]

    assert all(outcome.outcome_known for outcome in outcomes)
    with Session(test_engine) as session:
        payment = session.get(Payment, payment_id)
        event_count = session.scalar(
            select(func.count())
            .select_from(PaymentEvent)
            .where(PaymentEvent.payment_id == payment_id)
        )
        events = session.scalars(
            select(PaymentEvent)
            .where(PaymentEvent.payment_id == payment_id)
            .order_by(PaymentEvent.created_at, PaymentEvent.id)
        ).all()
        assert payment is not None and payment.status == PaymentStatus.AUTHORIZED
        assert event_count == 3
        assert [event.new_status for event in events] == [
            PaymentStatus.CREATED,
            PaymentStatus.PENDING,
            PaymentStatus.AUTHORIZED,
        ]
