"""Concurrent service-level tests for idempotent payment creation."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core.security import hash_api_key
from app.models.idempotency_key import IdempotencyKey, IdempotencyStatus
from app.models.merchant import Merchant
from app.models.payment import Payment
from app.models.payment_event import PaymentEvent
from app.schemas.payment import PaymentCreate
from app.services.idempotency import IdempotentPaymentResult
from app.services.payments import create_payment_idempotent


def test_concurrent_same_key_creates_one_payment(test_engine: Engine) -> None:
    """Five separate sessions converge on one payment and one stored response."""
    with Session(test_engine) as setup_session:
        merchant = Merchant(
            name="Concurrent merchant",
            email="concurrent@example.com",
            api_key_hash=hash_api_key(str(uuid4())),
        )
        setup_session.add(merchant)
        setup_session.commit()
        merchant_id = merchant.id

    barrier = Barrier(5)
    payload = PaymentCreate(order_id="concurrent-order", amount=500)

    def create() -> IdempotentPaymentResult:
        with Session(test_engine) as session:
            merchant_record = session.get(Merchant, merchant_id)
            assert merchant_record is not None
            barrier.wait(timeout=10)
            return create_payment_idempotent(session, merchant_record, payload, "concurrent-key")

    with ThreadPoolExecutor(max_workers=5) as executor:
        results = [future.result(timeout=30) for future in [executor.submit(create) for _ in range(5)]]

    with Session(test_engine) as session:
        assert session.scalar(select(func.count()).select_from(Payment)) == 1
        assert session.scalar(select(func.count()).select_from(PaymentEvent)) == 1
        rows = session.scalars(select(IdempotencyKey)).all()
        assert len(rows) == 1
        assert rows[0].status == IdempotencyStatus.COMPLETED

    payment_ids = {result.body["id"] for result in results}
    assert len(payment_ids) == 1
    assert sum(not result.replayed for result in results) == 1
    assert sum(result.replayed for result in results) == 4
