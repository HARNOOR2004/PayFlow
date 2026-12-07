"""Concurrent processing tests for one payment and provider instance."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core.security import hash_api_key
from app.models.merchant import Merchant
from app.models.payment import Payment, PaymentStatus
from app.models.payment_event import PaymentEvent
from app.providers.mock import MockProvider
from app.schemas.payment import PaymentCreate
from app.services.payments import (
    ConcurrentUpdateError,
    InvalidTransitionError,
    create_payment,
)
from app.services.payment_processing import ProcessingOutcome, process_payment


def test_only_one_concurrent_request_calls_provider(test_engine: Engine) -> None:
    """A compare-and-swap allows one process request to authorize the payment."""
    with Session(test_engine) as setup_session:
        merchant = Merchant(
            name="Processing merchant",
            email="processing-race@example.com",
            api_key_hash=hash_api_key(str(uuid4())),
        )
        setup_session.add(merchant)
        setup_session.commit()
        payment = create_payment(
            setup_session,
            merchant,
            PaymentCreate(order_id="processing-race", amount=100),
        )
        payment_id = payment.id
        merchant_id = merchant.id

    provider = MockProvider()
    barrier = Barrier(2)

    def process() -> tuple[str, ProcessingOutcome | None]:
        with Session(test_engine) as session:
            barrier.wait(timeout=10)
            try:
                return "success", process_payment(
                    session, provider, merchant_id, payment_id, "tok_success"
                )
            except (InvalidTransitionError, ConcurrentUpdateError):
                return "rejected", None

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(process) for _ in range(2)]
        results = [future.result(timeout=20) for future in futures]

    assert [result[0] for result in results].count("success") == 1
    assert [result[0] for result in results].count("rejected") == 1
    assert provider.calls == [("authorize", f"{payment_id}:authorize")]

    with Session(test_engine) as session:
        stored_payment = session.get(Payment, payment_id)
        events = session.scalars(
            select(PaymentEvent)
            .where(PaymentEvent.payment_id == payment_id)
            .order_by(PaymentEvent.created_at, PaymentEvent.id)
        ).all()
        assert stored_payment is not None
        assert stored_payment.status == PaymentStatus.AUTHORIZED
        assert [event.new_status for event in events] == [
            PaymentStatus.CREATED,
            PaymentStatus.PENDING,
            PaymentStatus.AUTHORIZED,
        ]
        assert session.scalar(
            select(func.count()).select_from(PaymentEvent).where(PaymentEvent.payment_id == payment_id)
        ) == 3
