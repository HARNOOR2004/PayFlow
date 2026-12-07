"""API and database tests for payment idempotency."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.security import hash_api_key
from app.models.idempotency_key import IdempotencyKey, IdempotencyStatus
from app.models.merchant import Merchant
from app.models.payment import Payment
from app.models.payment_event import PaymentEvent


def signup(client: TestClient, name: str, email: str) -> str:
    """Create a merchant and return its API key."""
    response = client.post("/merchants", json={"name": name, "email": email})
    assert response.status_code == 201
    return response.json()["api_key"]


def post_payment(
    client: TestClient, api_key: str, key: str, payload: dict[str, object]
) -> Response:
    """Post one payment request with a chosen idempotency key."""
    return client.post(
        "/payments",
        headers={"Authorization": f"Bearer {api_key}", "Idempotency-Key": key},
        json=payload,
    )


def test_same_key_and_body_replays_once(client: TestClient, db_session: Session) -> None:
    """A retry returns the stored response and writes one payment and event."""
    api_key = signup(client, "Merchant A", "idem-a@example.com")
    payload = {"order_id": "order-1", "amount": 200}
    first = post_payment(client, api_key, "retry-1", payload)
    second = post_payment(client, api_key, "retry-1", payload)

    assert first.status_code == second.status_code == 201
    assert first.json() == second.json()
    assert first.headers["Idempotent-Replayed"] == "false"
    assert second.headers["Idempotent-Replayed"] == "true"
    assert db_session.scalar(select(func.count()).select_from(Payment)) == 1
    assert db_session.scalar(select(func.count()).select_from(PaymentEvent)) == 1


def test_same_key_with_different_amount_is_rejected(client: TestClient, db_session: Session) -> None:
    """A key cannot be reused to create a different payment request."""
    api_key = signup(client, "Merchant A", "idem-a@example.com")
    first = post_payment(client, api_key, "retry-2", {"order_id": "order-1", "amount": 200})
    second = post_payment(client, api_key, "retry-2", {"order_id": "order-1", "amount": 300})

    assert first.status_code == 201
    assert second.status_code == 422
    assert "different request" in second.json()["detail"]
    assert db_session.scalar(select(func.count()).select_from(Payment)) == 1


def test_json_key_order_does_not_change_request_hash(client: TestClient) -> None:
    """Equivalent validated JSON payloads replay even when key order changes."""
    api_key = signup(client, "Merchant A", "idem-a@example.com")
    key = "json-order"
    first = post_payment(
        client, api_key, key, {"order_id": "order-1", "amount": 200, "metadata": {"a": 1, "b": 2}}
    )
    second = post_payment(
        client, api_key, key, {"metadata": {"b": 2, "a": 1}, "amount": 200, "order_id": "order-1"}
    )

    assert first.status_code == second.status_code == 201
    assert first.json() == second.json()
    assert second.headers["Idempotent-Replayed"] == "true"


@pytest.mark.parametrize("key", [None, "   ", "x" * 256])
def test_invalid_header_key_is_rejected(client: TestClient, key: str | None) -> None:
    """Missing, blank, and overlong keys receive a clear client error."""
    api_key = signup(client, "Merchant A", "idem-a@example.com")
    headers = {"Authorization": f"Bearer {api_key}"}
    if key is not None:
        headers["Idempotency-Key"] = key
    response = client.post("/payments", headers=headers, json={"order_id": "o", "amount": 1})

    assert response.status_code == 400
    assert "Idempotency-Key" in response.json()["detail"]


def test_same_key_is_scoped_to_merchant(client: TestClient) -> None:
    """Different merchants can independently use the same key."""
    first_key = signup(client, "Merchant A", "idem-a@example.com")
    second_key = signup(client, "Merchant B", "idem-b@example.com")
    payload = {"order_id": "order-1", "amount": 200}
    first = post_payment(client, first_key, "shared", payload)
    second = post_payment(client, second_key, "shared", payload)

    assert first.status_code == second.status_code == 201
    assert first.headers["Idempotent-Replayed"] == "false"
    assert second.headers["Idempotent-Replayed"] == "false"
    assert first.json()["id"] != second.json()["id"]


def test_different_keys_create_separate_payments(client: TestClient, db_session: Session) -> None:
    """Idempotency depends on the key, not the order identifier."""
    api_key = signup(client, "Merchant A", "idem-a@example.com")
    payload = {"order_id": "same-order", "amount": 200}
    first = post_payment(client, api_key, "key-one", payload)
    second = post_payment(client, api_key, "key-two", payload)

    assert first.status_code == second.status_code == 201
    assert first.json()["id"] != second.json()["id"]
    assert db_session.scalar(select(func.count()).select_from(Payment)) == 2


def test_replay_returns_original_snapshot_after_cancel(client: TestClient) -> None:
    """A replay keeps the creation response even when current payment state changes."""
    api_key = signup(client, "Merchant A", "idem-a@example.com")
    payload = {"order_id": "order-1", "amount": 200}
    first = post_payment(client, api_key, "cancel-replay", payload)
    payment_id = first.json()["id"]
    cancelled = client.post(
        f"/payments/{payment_id}/cancel", headers={"Authorization": f"Bearer {api_key}"}
    )
    replay = post_payment(client, api_key, "cancel-replay", payload)
    current = client.get(f"/payments/{payment_id}", headers={"Authorization": f"Bearer {api_key}"})

    assert cancelled.status_code == 200
    assert replay.json() == first.json()
    assert replay.json()["status"] == "CREATED"
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert current.json()["status"] == "CANCELLED"


def test_invalid_body_does_not_claim_key(client: TestClient) -> None:
    """Body validation happens before any idempotency record is written."""
    api_key = signup(client, "Merchant A", "idem-a@example.com")
    invalid = post_payment(client, api_key, "valid-later", {"order_id": "order-1", "amount": 0})
    valid = post_payment(client, api_key, "valid-later", {"order_id": "order-1", "amount": 10})

    assert invalid.status_code == 422
    assert valid.status_code == 201
    assert valid.headers["Idempotent-Replayed"] == "false"


def test_missing_customer_does_not_store_key(client: TestClient, db_session: Session) -> None:
    """A failed customer check rolls back the claimed key."""
    api_key = signup(client, "Merchant A", "idem-a@example.com")
    response = post_payment(
        client,
        api_key,
        "missing-customer",
        {"order_id": "order-1", "amount": 10, "customer_id": str(uuid4())},
    )

    assert response.status_code == 404
    assert db_session.scalar(select(func.count()).select_from(IdempotencyKey)) == 0


def test_database_rejects_duplicate_merchant_key(db_session: Session) -> None:
    """The database unique constraint protects the merchant and key pair."""
    merchant = Merchant(
        name="Test merchant",
        email="unique@example.com",
        api_key_hash=hash_api_key(str(uuid4())),
    )
    db_session.add(merchant)
    db_session.flush()
    values = {"merchant_id": merchant.id, "key": "duplicate", "request_hash": "a" * 64}
    db_session.add_all([IdempotencyKey(**values), IdempotencyKey(**values)])

    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()
