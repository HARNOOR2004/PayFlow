"""API tests for refund status notifications from the provider."""

from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.ledger import LedgerEntry
from app.models.refund import Refund, RefundStatus
from app.models.webhook_event import WebhookEvent
from app.providers.base import ProviderTimeoutError
from app.providers.mock import MockProvider
from test_payment_processing import auth_headers, signup
from test_refunds import create_captured_payment, post_refund
from test_webhooks import post_webhook


def make_refund_event(
    refund_id: str, event_type: str, event_id: str | None = None
) -> dict[str, object]:
    """Build a refund notification whose reference identifies the refund."""
    return {
        "event_id": event_id or f"evt_{uuid4().hex}",
        "type": event_type,
        "reference": refund_id,
        "provider_refund_id": "mock_ref_webhook" if event_type == "refund.succeeded" else None,
    }


def test_refund_succeeded_webhook_posts_one_reversal_and_deduplicates(
    client: TestClient, db_session: Session, mock_provider: MockProvider
) -> None:
    api_key = signup(client, "Refund webhook", f"{uuid4().hex}@example.com")
    payment = create_captured_payment(client, api_key, 100_000)
    mock_provider.simulate_next_refund = "timeout"
    pending = post_refund(client, api_key, payment["id"], "refund-timeout", 40_000)
    event = make_refund_event(pending.json()["id"], "refund.succeeded")

    first = post_webhook(client, event)
    second = post_webhook(client, event)
    refund = db_session.get(Refund, UUID(pending.json()["id"]))
    webhook = db_session.scalar(
        select(WebhookEvent).where(WebhookEvent.event_id == event["event_id"])
    )
    entries = db_session.scalars(select(LedgerEntry)).all()

    assert pending.status_code == 202
    assert first.json() == {"status": "processed"}
    assert second.json() == {"status": "duplicate"}
    assert refund is not None and refund.status == RefundStatus.SUCCEEDED
    assert webhook is not None and webhook.payment_id == UUID(payment["id"])
    assert len(entries) == 4
    assert client.get("/ledger/balance", headers=auth_headers(api_key)).json() == [
        {"currency": "INR", "balance": 60_000}
    ]


def test_refund_failed_webhook_releases_reservation_and_conflicts_with_success(
    client: TestClient, db_session: Session, mock_provider: MockProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api_key = signup(client, "Refund webhook", f"{uuid4().hex}@example.com")
    payment = create_captured_payment(client, api_key, 100_000)

    def lost_refund_response(**kwargs: object) -> None:
        raise ProviderTimeoutError("response lost without a provider record")

    monkeypatch.setattr(mock_provider, "refund", lost_refund_response)
    pending = post_refund(client, api_key, payment["id"], "refund-pending", 30_000)
    failed_event = make_refund_event(pending.json()["id"], "refund.failed")
    failed = post_webhook(client, failed_event)
    stored = db_session.get(Refund, UUID(pending.json()["id"]))
    entries = db_session.scalars(select(LedgerEntry)).all()

    assert pending.status_code == 202
    assert failed.json() == {"status": "processed"}
    assert stored is not None and stored.status == RefundStatus.FAILED
    assert len(entries) == 2  # The capture entries remain; no reversal was posted.
    assert client.get("/ledger/balance", headers=auth_headers(api_key)).json() == [
        {"currency": "INR", "balance": 100_000}
    ]

    monkeypatch.undo()
    released = post_refund(client, api_key, payment["id"], "released-amount")
    conflict = post_webhook(
        client, make_refund_event(pending.json()["id"], "refund.succeeded")
    )
    failed_row = db_session.scalar(
        select(WebhookEvent).where(WebhookEvent.event_id == failed_event["event_id"])
    )

    assert released.status_code == 201 and released.json()["status"] == "SUCCEEDED"
    assert conflict.json() == {"status": "conflict"}
    assert failed_row is not None and failed_row.payment_id == UUID(payment["id"])
    assert len(db_session.scalars(select(LedgerEntry)).all()) == 4


def test_unknown_refund_is_ignored_and_inline_success_is_ignored_by_new_event(
    client: TestClient, db_session: Session, mock_provider: MockProvider
) -> None:
    api_key = signup(client, "Refund webhook", f"{uuid4().hex}@example.com")
    payment = create_captured_payment(client, api_key, 50_000)

    unknown_event = make_refund_event(str(uuid4()), "refund.succeeded")
    unknown = post_webhook(client, unknown_event)
    inline = post_refund(client, api_key, payment["id"], "inline-refund", 10_000)
    already_done = post_webhook(
        client, make_refund_event(inline.json()["id"], "refund.succeeded")
    )
    unknown_row = db_session.scalar(
        select(WebhookEvent).where(WebhookEvent.event_id == unknown_event["event_id"])
    )

    assert unknown.json() == {"status": "ignored"}
    assert inline.status_code == 201
    assert already_done.json() == {"status": "ignored"}
    assert unknown_row is not None and unknown_row.payment_id is None
    assert len(db_session.scalars(select(LedgerEntry)).all()) == 4


def test_refund_webhook_records_payment_id_when_refund_is_found(
    client: TestClient, db_session: Session, mock_provider: MockProvider
) -> None:
    api_key = signup(client, "Refund webhook", f"{uuid4().hex}@example.com")
    payment = create_captured_payment(client, api_key, 70_000)
    mock_provider.simulate_next_refund = "timeout"
    pending = post_refund(client, api_key, payment["id"], "pending-refund", 20_000)
    event = make_refund_event(pending.json()["id"], "refund.failed")

    response = post_webhook(client, event)
    row = db_session.scalar(
        select(WebhookEvent).where(WebhookEvent.event_id == event["event_id"])
    )

    assert response.json() == {"status": "processed"}
    assert row is not None and row.payment_id == UUID(payment["id"])
