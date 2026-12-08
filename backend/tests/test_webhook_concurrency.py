"""Service-level race tests for concurrent webhook deliveries."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.ledger import LedgerEntry, LedgerTransaction
from app.models.payment import Payment, PaymentStatus
from app.models.payment_event import PaymentEvent
from app.models.webhook_event import WebhookEvent
from app.schemas.webhook import MockWebhookEvent
from app.services.webhooks import WebhookResult, handle_webhook
from test_payment_processing import create_payment, process, signup


def test_concurrent_capture_webhooks_post_one_ledger_transaction(
    client, test_engine, db_session: Session
) -> None:
    """Concurrent copies of one capture notification apply the transition once."""
    api_key = signup(client, "Webhook concurrency", f"{uuid4().hex}@example.com")
    created = create_payment(client, api_key)
    payment_id = UUID(created["id"])
    process(client, api_key, created["id"], "tok_success")

    event_payload = {
        "event_id": f"evt_{uuid4().hex}",
        "type": "payment.captured",
        "reference": str(payment_id),
    }
    event = MockWebhookEvent.model_validate(event_payload)
    barrier = Barrier(5)

    def deliver() -> WebhookResult:
        with Session(test_engine) as session:
            barrier.wait()
            return handle_webhook(session, "mock", event, event_payload)

    errors: list[BaseException] = []
    results: list[WebhookResult] = []
    with ThreadPoolExecutor(max_workers=5) as executor:
        futures = [executor.submit(deliver) for _ in range(5)]
        for future in futures:
            try:
                results.append(future.result())
            except BaseException as exc:
                errors.append(exc)

    stored = db_session.get(Payment, payment_id)
    event_count = db_session.scalar(
        select(func.count()).select_from(PaymentEvent).where(PaymentEvent.payment_id == payment_id)
    )
    transaction_count = db_session.scalar(
        select(func.count())
        .select_from(LedgerTransaction)
        .where(LedgerTransaction.payment_id == payment_id)
    )
    entry_count = db_session.scalar(
        select(func.count())
        .select_from(LedgerEntry)
        .join(LedgerTransaction)
        .where(LedgerTransaction.payment_id == payment_id)
    )

    assert errors == []
    assert len(results) == 5
    assert stored is not None and stored.status == PaymentStatus.CAPTURED
    assert event_count == 4
    assert transaction_count == 1
    assert entry_count == 2
    assert db_session.scalar(select(func.count()).select_from(WebhookEvent)) == 1
