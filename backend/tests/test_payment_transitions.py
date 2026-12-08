"""Database service tests for atomic payment state transitions."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core.security import hash_api_key
from app.models.merchant import Merchant
from app.models.payment import Payment, PaymentStatus
from app.models.payment_event import PaymentEvent
from app.schemas.payment import PaymentCreate
from app.services.payments import (
    ConcurrentUpdateError,
    InvalidTransitionError,
    create_payment,
    transition_payment,
)


def create_test_payment(db: Session) -> tuple[Merchant, Payment]:
    """Create a merchant and a payment using the service layer."""
    merchant = Merchant(
        name="Test merchant",
        email="service@example.com",
        api_key_hash=hash_api_key(str(uuid4())),
    )
    db.add(merchant)
    db.commit()
    db.refresh(merchant)
    payment = create_payment(
        db,
        merchant,
        PaymentCreate(order_id="service-order", amount=100),
    )
    return merchant, payment


def test_service_walks_payment_through_all_valid_states(db_session: Session) -> None:
    """Valid transitions increment the version and append one event each."""
    merchant, payment = create_test_payment(db_session)
    path = [
        PaymentStatus.PENDING,
        PaymentStatus.AUTHORIZED,
        PaymentStatus.CAPTURED,
    ]

    for expected_version, new_status in enumerate(path, start=2):
        payment = transition_payment(
            db_session,
            payment.id,
            merchant.id,
            new_status,
            reason=f"Moved to {new_status.value}",
        )
        assert payment.status == new_status
        assert payment.version == expected_version

    events = db_session.scalars(
        select(PaymentEvent)
        .where(PaymentEvent.payment_id == payment.id)
        .order_by(PaymentEvent.created_at.asc())
    ).all()
    assert [(event.previous_status, event.new_status) for event in events] == [
        (None, PaymentStatus.CREATED),
        (PaymentStatus.CREATED, PaymentStatus.PENDING),
        (PaymentStatus.PENDING, PaymentStatus.AUTHORIZED),
        (PaymentStatus.AUTHORIZED, PaymentStatus.CAPTURED),
    ]


def test_invalid_transition_changes_nothing(db_session: Session) -> None:
    """A rejected transition preserves status, version, and event history."""
    merchant, payment = create_test_payment(db_session)

    with pytest.raises(InvalidTransitionError):
        transition_payment(
            db_session,
            payment.id,
            merchant.id,
            PaymentStatus.CAPTURED,
            reason="not allowed",
        )

    db_session.refresh(payment)
    event_count = db_session.scalar(
        select(func.count()).select_from(PaymentEvent).where(PaymentEvent.payment_id == payment.id)
    )
    assert payment.status == PaymentStatus.CREATED
    assert payment.version == 1
    assert event_count == 1


def test_wrong_expected_status_changes_nothing(db_session: Session) -> None:
    """A stale caller decision is rejected before changing state or adding an event."""
    merchant, payment = create_test_payment(db_session)

    with pytest.raises(ConcurrentUpdateError):
        transition_payment(
            db_session,
            payment.id,
            merchant.id,
            PaymentStatus.PENDING,
            reason="Stale transition",
            expected_status=PaymentStatus.AUTHORIZED,
        )

    db_session.refresh(payment)
    event_count = db_session.scalar(
        select(func.count()).select_from(PaymentEvent).where(PaymentEvent.payment_id == payment.id)
    )
    assert payment.status == PaymentStatus.CREATED
    assert payment.version == 1
    assert event_count == 1


def test_concurrent_transitions_write_only_one_event(test_engine: Engine) -> None:
    """Two racing state changes result in one winner and one audit event."""
    with Session(test_engine) as setup_session:
        merchant, payment = create_test_payment(setup_session)
        payment_id = payment.id
        merchant_id = merchant.id

    barrier = Barrier(2)

    def attempt_transition(new_status: PaymentStatus) -> tuple[str, str]:
        with Session(test_engine) as session:
            barrier.wait(timeout=10)
            try:
                transition_payment(
                    session,
                    payment_id,
                    merchant_id,
                    new_status,
                    reason="Concurrent test transition",
                )
                return "success", new_status.value
            except (ConcurrentUpdateError, InvalidTransitionError) as exc:
                return "failure", type(exc).__name__

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(attempt_transition, PaymentStatus.PENDING),
            executor.submit(attempt_transition, PaymentStatus.CANCELLED),
        ]
        results = [future.result(timeout=20) for future in futures]

    assert sum(result[0] == "success" for result in results) == 1
    failures = [result[1] for result in results if result[0] == "failure"]
    assert len(failures) == 1
    assert failures[0] in {"ConcurrentUpdateError", "InvalidTransitionError"}

    with Session(test_engine) as session:
        final_payment = session.get(Payment, payment_id)
        event_count = session.scalar(
            select(func.count())
            .select_from(PaymentEvent)
            .where(PaymentEvent.payment_id == payment_id)
        )
        assert final_payment is not None
        assert final_payment.version == 2
        assert event_count == 2
