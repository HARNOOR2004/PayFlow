"""Concurrency tests for refund reservations and processing."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.models.ledger import LedgerEntry, LedgerTransaction, LedgerTransactionType
from app.models.merchant import Merchant
from app.models.payment_event import PaymentEvent
from app.models.refund import Refund, RefundStatus
from app.providers.mock import MockProvider
from app.services.refunds import (
    RefundAmountExceededError,
    RefundProcessingOutcome,
    create_refund,
    process_refund,
)
from test_payment_processing import signup
from test_refunds import create_captured_payment


def setup_captured(
    client: TestClient, db_session: Session, api_key_name: str, amount: int
) -> tuple[Merchant, dict[str, object]]:
    """Create one captured payment and load its merchant for service calls."""
    email = f"{uuid4().hex}@example.com"
    api_key = signup(client, api_key_name, email)
    payment = create_captured_payment(client, api_key, amount)
    merchant = db_session.scalar(select(Merchant).where(Merchant.email == email))
    assert merchant is not None
    return merchant, payment


def test_concurrent_different_keys_cannot_over_refund(
    client: TestClient,
    test_engine: Engine,
    db_session: Session,
    mock_provider: MockProvider,
) -> None:
    merchant, payment = setup_captured(client, db_session, "Refund race", 100_000)
    payment_id = UUID(payment["id"])
    barrier = Barrier(5)

    def reserve(index: int) -> tuple[str, object]:
        with Session(test_engine) as session:
            barrier.wait()
            try:
                refund, replayed = create_refund(
                    session,
                    merchant,
                    payment_id,
                    60_000,
                    None,
                    f"race-key-{index}",
                )
                return "created", (refund.id, replayed)
            except RefundAmountExceededError as exc:
                return "exceeded", exc

    with ThreadPoolExecutor(max_workers=5) as executor:
        results = list(executor.map(reserve, range(5)))

    created = [value for kind, value in results if kind == "created"]
    exceeded = [value for kind, value in results if kind == "exceeded"]
    refunds = db_session.scalars(select(Refund).where(Refund.payment_id == payment_id)).all()
    reserved = sum(
        refund.amount
        for refund in refunds
        if refund.status in {RefundStatus.PENDING, RefundStatus.SUCCEEDED}
    )

    assert len(created) == 1
    assert len(exceeded) == 4
    assert len(refunds) == 1
    assert reserved <= 100_000


def test_concurrent_same_key_creates_one_refund_and_four_replays(
    client: TestClient,
    test_engine: Engine,
    db_session: Session,
    mock_provider: MockProvider,
) -> None:
    merchant, payment = setup_captured(client, db_session, "Refund same key", 100_000)
    payment_id = UUID(payment["id"])
    barrier = Barrier(5)

    def reserve() -> tuple[UUID, bool]:
        with Session(test_engine) as session:
            barrier.wait()
            refund, replayed = create_refund(
                session,
                merchant,
                payment_id,
                20_000,
                "same request",
                "shared-refund-key",
            )
            return refund.id, replayed

    with ThreadPoolExecutor(max_workers=5) as executor:
        results = list(executor.map(lambda _: reserve(), range(5)))
    refunds = db_session.scalars(select(Refund).where(Refund.payment_id == payment_id)).all()

    assert len(refunds) == 1
    assert len({refund_id for refund_id, _ in results}) == 1
    assert sum(not replayed for _, replayed in results) == 1
    assert sum(replayed for _, replayed in results) == 4


def test_concurrent_processing_posts_one_refund_ledger_transaction(
    client: TestClient,
    test_engine: Engine,
    db_session: Session,
    mock_provider: MockProvider,
) -> None:
    merchant, payment = setup_captured(client, db_session, "Refund process race", 100_000)
    payment_id = UUID(payment["id"])
    with Session(test_engine) as session:
        refund, replayed = create_refund(
            session, merchant, payment_id, 40_000, None, "pending-process-refund"
        )
        refund_id = refund.id
        assert replayed is False

    barrier = Barrier(2)

    def process_one() -> RefundProcessingOutcome:
        with Session(test_engine) as session:
            barrier.wait()
            return process_refund(session, mock_provider, merchant.id, refund_id)

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(lambda _: process_one(), range(2)))

    stored = db_session.get(Refund, refund_id)
    refund_transactions = db_session.scalars(
        select(LedgerTransaction).where(
            LedgerTransaction.payment_id == payment_id,
            LedgerTransaction.type == LedgerTransactionType.REFUND,
        )
    ).all()
    refund_entries = db_session.scalars(
        select(LedgerEntry)
        .join(LedgerTransaction)
        .where(
            LedgerTransaction.payment_id == payment_id,
            LedgerTransaction.type == LedgerTransactionType.REFUND,
        )
    ).all()
    payment_events = db_session.scalar(
        select(func.count()).select_from(PaymentEvent).where(PaymentEvent.payment_id == payment_id)
    )

    assert len(outcomes) == 2 and all(outcome.outcome_known for outcome in outcomes)
    assert stored is not None and stored.status == RefundStatus.SUCCEEDED
    assert len(refund_transactions) == 1
    assert len(refund_entries) == 2
    assert payment_events == 4
    assert mock_provider.calls.count(("refund", f"{refund_id}:refund")) in {1, 2}
