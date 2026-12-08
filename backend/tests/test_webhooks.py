"""API tests for signed, deduplicated provider webhooks."""

import json
import time
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.webhook_signature import sign_payload
from app.models.ledger import LedgerEntry, LedgerTransaction
from app.models.payment import Payment, PaymentStatus
from app.models.payment_event import PaymentEvent
from app.models.webhook_event import WebhookEvent, WebhookEventStatus
from app.providers.base import ProviderTimeoutError
from app.providers.mock import MockProvider
from test_payment_processing import auth_headers, create_payment, process, signup


def post_webhook(
    client: TestClient,
    event_dict: dict[str, object],
    secret: str | None = None,
    timestamp: int | None = None,
    tamper: bool = False,
):
    """Sign the exact JSON bytes unless a test asks to corrupt the delivery."""
    payload = json.dumps(event_dict, separators=(",", ":")).encode()
    sent_body = payload + (b" " if tamper else b"")
    signed_at = int(time.time()) if timestamp is None else timestamp
    signature = sign_payload(
        secret or get_settings().WEBHOOK_SECRET,
        payload,
        signed_at,
    )
    return client.post(
        "/webhooks/mock",
        content=sent_body,
        headers={
            "Content-Type": "application/json",
            "X-PayFlow-Signature": signature,
        },
    )


def make_event(payment_id: str, event_type: str, event_id: str | None = None) -> dict[str, object]:
    """Build a valid event with a unique delivery identifier."""
    return {
        "event_id": event_id or f"evt_{uuid4().hex}",
        "type": event_type,
        "reference": payment_id,
        "provider_payment_id": "mock_webhook_payment" if event_type == "payment.authorized" else None,
    }


def count_rows(db_session: Session, model: Any) -> int:
    return len(db_session.scalars(select(model)).all())


def age_payment(db_session: Session, payment_id: str) -> None:
    """Make a pending payment old enough for the sync route."""
    db_session.execute(
        text("UPDATE payments SET updated_at = now() - interval '10 minutes' WHERE id = :id"),
        {"id": payment_id},
    )
    db_session.commit()


def test_signature_and_payload_errors_do_not_store_events(
    client: TestClient, db_session: Session
) -> None:
    event = make_event(str(uuid4()), "payment.authorized")
    body = json.dumps(event).encode()
    missing = client.post("/webhooks/mock", content=body)
    invalid_signature = client.post(
        "/webhooks/mock", content=body, headers={"X-PayFlow-Signature": "bad"}
    )
    invalid_body = b"{"
    invalid_json_signature = sign_payload(
        get_settings().WEBHOOK_SECRET, invalid_body, int(time.time())
    )
    invalid_json = client.post(
        "/webhooks/mock",
        content=invalid_body,
        headers={"X-PayFlow-Signature": invalid_json_signature},
    )
    unknown_type = post_webhook(client, {**event, "type": "payment.refunded"})
    missing_provider_id = post_webhook(
        client,
        {
            "event_id": f"evt_{uuid4().hex}",
            "type": "payment.authorized",
            "reference": str(uuid4()),
        },
    )

    assert [missing.status_code, invalid_signature.status_code] == [401, 401]
    assert [invalid_json.status_code, unknown_type.status_code, missing_provider_id.status_code] == [
        400,
        400,
        400,
    ]
    assert count_rows(db_session, WebhookEvent) == 0


def test_authorized_webhook_completes_timeout_payment(
    client: TestClient, db_session: Session
) -> None:
    api_key = signup(client, "Webhook merchant", f"{uuid4().hex}@example.com")
    payment = create_payment(client, api_key)
    assert process(client, api_key, payment["id"], "tok_timeout").status_code == 202

    response = post_webhook(client, make_event(payment["id"], "payment.authorized"))
    stored = db_session.get(Payment, payment["id"])
    events = db_session.scalars(
        select(PaymentEvent).where(PaymentEvent.payment_id == payment["id"])
    ).all()
    webhook = db_session.scalar(select(WebhookEvent))

    assert response.status_code == 200 and response.json() == {"status": "processed"}
    assert stored is not None and stored.status == PaymentStatus.AUTHORIZED
    assert stored.provider_payment_id == "mock_webhook_payment"
    assert [row.new_status for row in events] == [
        PaymentStatus.CREATED,
        PaymentStatus.PENDING,
        PaymentStatus.AUTHORIZED,
    ]
    assert webhook is not None and webhook.status == WebhookEventStatus.PROCESSED


def test_repeated_delivery_is_deduplicated_without_more_payment_events(
    client: TestClient, db_session: Session
) -> None:
    api_key = signup(client, "Webhook merchant", f"{uuid4().hex}@example.com")
    payment = create_payment(client, api_key)
    process(client, api_key, payment["id"], "tok_timeout")
    event = make_event(payment["id"], "payment.authorized")

    responses = [post_webhook(client, event) for _ in range(3)]

    assert [response.status_code for response in responses] == [200, 200, 200]
    assert [response.json()["status"] for response in responses] == [
        "processed",
        "duplicate",
        "duplicate",
    ]
    assert count_rows(db_session, WebhookEvent) == 1
    assert count_rows(db_session, PaymentEvent) == 3


def test_declined_webhook_fails_pending_payment(client: TestClient, db_session: Session) -> None:
    api_key = signup(client, "Webhook merchant", f"{uuid4().hex}@example.com")
    payment = create_payment(client, api_key)
    process(client, api_key, payment["id"], "tok_timeout")

    response = post_webhook(client, make_event(payment["id"], "payment.declined"))

    assert response.json() == {"status": "processed"}
    stored = db_session.get(Payment, payment["id"])
    assert stored is not None and stored.status == PaymentStatus.FAILED


def test_captured_webhook_posts_ledger_and_new_event_is_ignored(
    client: TestClient, db_session: Session
) -> None:
    api_key = signup(client, "Webhook merchant", f"{uuid4().hex}@example.com")
    payment = create_payment(client, api_key, amount=825)
    process(client, api_key, payment["id"], "tok_success")

    first = post_webhook(client, make_event(payment["id"], "payment.captured"))
    second = post_webhook(client, make_event(payment["id"], "payment.captured"))
    entries = db_session.scalars(select(LedgerEntry)).all()
    transaction = db_session.scalar(select(LedgerTransaction))

    assert first.json() == {"status": "processed"}
    assert second.json() == {"status": "ignored"}
    assert len(entries) == 2
    assert transaction is not None and sum(row.amount for row in entries) == 1650
    assert client.get("/ledger/balance", headers=auth_headers(api_key)).json() == [
        {"currency": "INR", "balance": 825}
    ]


def test_capture_timeout_can_be_completed_by_webhook(
    client: TestClient, mock_provider: MockProvider
) -> None:
    api_key = signup(client, "Webhook merchant", f"{uuid4().hex}@example.com")
    payment = create_payment(client, api_key)
    process(client, api_key, payment["id"], "tok_success")

    def timeout_capture(*, provider_payment_id: str, amount: int, idempotency_key: str):
        raise ProviderTimeoutError("lost response")

    mock_provider.capture = timeout_capture  # type: ignore[method-assign]
    capture_response = client.post(
        f"/payments/{payment['id']}/capture", headers=auth_headers(api_key)
    )
    webhook_response = post_webhook(
        client, make_event(payment["id"], "payment.captured")
    )

    assert capture_response.status_code == 202
    assert webhook_response.json() == {"status": "processed"}
    stored = client.get(f"/payments/{payment['id']}", headers=auth_headers(api_key))
    entries = client.get(f"/payments/{payment['id']}/ledger", headers=auth_headers(api_key))
    assert stored.json()["status"] == "CAPTURED"
    assert len(entries.json()) == 2


def test_voided_webhook_cancels_authorized_payment_without_ledger(
    client: TestClient, db_session: Session
) -> None:
    api_key = signup(client, "Webhook merchant", f"{uuid4().hex}@example.com")
    payment = create_payment(client, api_key)
    process(client, api_key, payment["id"], "tok_success")

    response = post_webhook(client, make_event(payment["id"], "payment.voided"))

    assert response.json() == {"status": "processed"}
    stored = db_session.get(Payment, payment["id"])
    assert stored is not None and stored.status == PaymentStatus.CANCELLED
    assert count_rows(db_session, LedgerEntry) == 0


def test_out_of_order_capture_can_be_retried_after_authorization(
    client: TestClient, db_session: Session
) -> None:
    api_key = signup(client, "Webhook merchant", f"{uuid4().hex}@example.com")
    payment = create_payment(client, api_key)
    process(client, api_key, payment["id"], "tok_timeout")
    captured_event = make_event(payment["id"], "payment.captured")

    early = post_webhook(client, captured_event)
    authorized = post_webhook(client, make_event(payment["id"], "payment.authorized"))
    retried = post_webhook(client, captured_event)
    stored_event = db_session.scalar(
        select(WebhookEvent).where(WebhookEvent.event_id == captured_event["event_id"])
    )

    assert early.status_code == 409 and early.json() == {"status": "retry"}
    assert authorized.json() == {"status": "processed"}
    assert retried.json() == {"status": "processed"}
    assert stored_event is not None and stored_event.status == WebhookEventStatus.PROCESSED
    assert count_rows(db_session, WebhookEvent) == 2
    assert count_rows(db_session, LedgerEntry) == 2


def test_conflicting_and_unknown_payment_events_are_persisted(
    client: TestClient, db_session: Session
) -> None:
    api_key = signup(client, "Webhook merchant", f"{uuid4().hex}@example.com")
    failed = create_payment(client, api_key)
    process(client, api_key, failed["id"], "tok_decline")

    conflict = post_webhook(client, make_event(failed["id"], "payment.captured"))
    unknown = post_webhook(client, make_event(str(uuid4()), "payment.authorized"))
    rows = db_session.scalars(select(WebhookEvent).order_by(WebhookEvent.event_id)).all()

    assert conflict.json() == {"status": "conflict"}
    assert unknown.json() == {"status": "ignored"}
    assert {row.status for row in rows} == {
        WebhookEventStatus.CONFLICT,
        WebhookEventStatus.IGNORED,
    }
    assert count_rows(db_session, LedgerEntry) == 0


def test_signature_and_secret_are_not_stored_or_logged(
    client: TestClient, db_session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    api_key = signup(client, "Webhook merchant", f"{uuid4().hex}@example.com")
    payment = create_payment(client, api_key)
    process(client, api_key, payment["id"], "tok_timeout")
    event = make_event(payment["id"], "payment.authorized")
    secret = get_settings().WEBHOOK_SECRET
    body = json.dumps(event, separators=(",", ":")).encode()
    signature = sign_payload(secret, body, int(time.time()))

    response = client.post(
        "/webhooks/mock",
        content=body,
        headers={"Content-Type": "application/json", "X-PayFlow-Signature": signature},
    )
    row = db_session.scalar(select(WebhookEvent))
    serialized = repr(row) + repr(row.payload) if row is not None else ""

    assert response.status_code == 200
    assert signature not in serialized and secret not in serialized
    assert signature not in caplog.text and secret not in caplog.text


def test_sync_then_webhook_uses_current_payment_state(
    client: TestClient, db_session: Session
) -> None:
    api_key = signup(client, "Webhook merchant", f"{uuid4().hex}@example.com")
    payment = create_payment(client, api_key)
    process(client, api_key, payment["id"], "tok_timeout")
    age_payment(db_session, payment["id"])

    sync_response = client.post(
        f"/payments/{payment['id']}/sync", headers=auth_headers(api_key)
    )
    webhook_response = post_webhook(
        client, make_event(payment["id"], "payment.authorized")
    )

    assert sync_response.status_code == 200
    assert webhook_response.json() == {"status": "ignored"}
    stored = db_session.get(Payment, payment["id"])
    assert stored is not None and stored.status == PaymentStatus.AUTHORIZED
