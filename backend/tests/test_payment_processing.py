"""API tests for payment processing, capture, and provider-backed cancellation."""

from uuid import UUID, uuid4
from typing import NoReturn

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.idempotency_key import IdempotencyKey
from app.models.payment import Payment, PaymentStatus
from app.models.payment_event import PaymentEvent
from app.providers.base import ProviderTimeoutError
from app.providers.mock import MockProvider


def signup(client: TestClient, name: str, email: str) -> str:
    """Create a merchant and return its API key."""
    response = client.post("/merchants", json={"name": name, "email": email})
    assert response.status_code == 201
    return response.json()["api_key"]


def create_payment(client: TestClient, api_key: str, amount: int = 100) -> dict[str, object]:
    """Create a payment with a new idempotency key."""
    response = client.post(
        "/payments",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Idempotency-Key": str(uuid4()),
        },
        json={"order_id": "processing-order", "amount": amount},
    )
    assert response.status_code == 201
    return response.json()


def auth_headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


def events_for(db_session: Session, payment_id: str) -> list[PaymentEvent]:
    """Return one payment's events in state transition order."""
    return db_session.scalars(
        select(PaymentEvent)
        .where(PaymentEvent.payment_id == UUID(payment_id))
        .order_by(PaymentEvent.created_at, PaymentEvent.id)
    ).all()


def process(
    client: TestClient, api_key: str, payment_id: str, payment_method: str
):
    return client.post(
        f"/payments/{payment_id}/process",
        headers=auth_headers(api_key),
        json={"payment_method": payment_method},
    )


def test_process_authorizes_and_records_all_transitions(
    client: TestClient, db_session: Session, mock_provider: MockProvider
) -> None:
    """Successful processing stores provider details and three ordered events."""
    api_key = signup(client, "Merchant A", "process@example.com")
    created = create_payment(client, api_key)
    payment_id = created["id"]

    response = process(client, api_key, payment_id, "tok_success")
    stored = db_session.get(Payment, UUID(payment_id))
    events = events_for(db_session, payment_id)

    assert response.status_code == 200
    assert response.json()["status"] == "AUTHORIZED"
    assert stored is not None
    assert stored.status == PaymentStatus.AUTHORIZED
    assert stored.provider_name == "mock"
    assert stored.provider_payment_id is not None
    assert stored.provider_payment_id.startswith("mock_pay_")
    assert [event.new_status for event in events] == [
        PaymentStatus.CREATED,
        PaymentStatus.PENDING,
        PaymentStatus.AUTHORIZED,
    ]
    assert [event.reason for event in events] == [
        "Payment created",
        "Processing started",
        "Authorized by provider",
    ]
    assert stored.version == 3
    assert mock_provider.calls == [("authorize", f"{payment_id}:authorize")]


def test_process_decline_marks_payment_failed(
    client: TestClient, db_session: Session, mock_provider: MockProvider
) -> None:
    """A provider decline becomes FAILED with its failure reason in the event."""
    api_key = signup(client, "Merchant A", "decline@example.com")
    payment = create_payment(client, api_key)

    response = process(client, api_key, payment["id"], "tok_decline")
    events = events_for(db_session, payment["id"])

    assert response.status_code == 200
    assert response.json()["status"] == "FAILED"
    stored = db_session.get(Payment, UUID(payment["id"]))
    assert stored is not None and stored.provider_payment_id is None
    assert events[-1].reason == "card_declined: Card was declined"
    assert mock_provider.calls == [("authorize", f"{payment['id']}:authorize")]


def test_process_timeout_leaves_payment_pending(
    client: TestClient, db_session: Session, mock_provider: MockProvider
) -> None:
    """An unknown provider outcome stays PENDING and returns HTTP 202."""
    api_key = signup(client, "Merchant A", "timeout@example.com")
    payment = create_payment(client, api_key)

    response = process(client, api_key, payment["id"], "tok_timeout")
    events = events_for(db_session, payment["id"])

    assert response.status_code == 202
    assert response.json()["status"] == "PENDING"
    assert [event.new_status for event in events] == [PaymentStatus.CREATED, PaymentStatus.PENDING]
    assert mock_provider.calls == [("authorize", f"{payment['id']}:authorize")]


def test_processing_a_second_time_does_not_call_provider_again(
    client: TestClient, mock_provider: MockProvider
) -> None:
    """A non-created payment is rejected before another provider call."""
    api_key = signup(client, "Merchant A", "twice@example.com")
    payment = create_payment(client, api_key)
    first = process(client, api_key, payment["id"], "tok_success")
    calls_after_first = list(mock_provider.calls)
    second = process(client, api_key, payment["id"], "tok_success")

    assert first.status_code == 200
    assert second.status_code == 409
    assert "AUTHORIZED" in second.json()["detail"]
    assert mock_provider.calls == calls_after_first


def test_payment_method_is_not_persisted(
    client: TestClient, db_session: Session, mock_provider: MockProvider
) -> None:
    """The submitted payment token does not appear in any payment table."""
    token = "tok_sensitive_example_123"
    api_key = signup(client, "Merchant A", "token@example.com")
    payment = create_payment(client, api_key)

    response = process(client, api_key, payment["id"], token)
    rows = [
        *db_session.scalars(select(Payment)).all(),
        *db_session.scalars(select(PaymentEvent)).all(),
        *db_session.scalars(select(IdempotencyKey)).all(),
    ]
    serialized = " ".join(
        repr({column.name: getattr(row, column.name) for column in row.__table__.columns})
        for row in rows
    )

    assert response.status_code == 200
    assert token not in serialized
    assert token not in repr(mock_provider.calls)


def test_capture_requires_authorization_and_extends_events(
    client: TestClient, db_session: Session, mock_provider: MockProvider
) -> None:
    """Only authorized payments are sent to capture."""
    api_key = signup(client, "Merchant A", "capture@example.com")
    payment = create_payment(client, api_key)
    headers = auth_headers(api_key)
    unauthorized = client.post(f"/payments/{payment['id']}/capture", headers=headers)
    assert unauthorized.status_code == 409
    assert mock_provider.calls == []

    authorized = process(client, api_key, payment["id"], "tok_success")
    captured = client.post(f"/payments/{payment['id']}/capture", headers=headers)
    repeated = client.post(f"/payments/{payment['id']}/capture", headers=headers)
    events = events_for(db_session, payment["id"])

    assert authorized.status_code == 200
    assert captured.status_code == 200
    assert captured.json()["status"] == "CAPTURED"
    assert repeated.status_code == 409
    assert [event.new_status for event in events] == [
        PaymentStatus.CREATED,
        PaymentStatus.PENDING,
        PaymentStatus.AUTHORIZED,
        PaymentStatus.CAPTURED,
    ]
    assert mock_provider.calls == [
        ("authorize", f"{payment['id']}:authorize"),
        ("capture", f"{payment['id']}:capture"),
    ]


def test_capture_timeout_returns_accepted_with_unchanged_state(
    client: TestClient,
    db_session: Session,
    mock_provider: MockProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lost capture response leaves AUTHORIZED state unchanged."""
    api_key = signup(client, "Merchant A", "capture-timeout@example.com")
    payment = create_payment(client, api_key)
    process(client, api_key, payment["id"], "tok_success")

    def timeout_capture(
        *, provider_payment_id: str, amount: int, idempotency_key: str
    ) -> NoReturn:
        mock_provider.calls.append(("capture", idempotency_key))
        raise ProviderTimeoutError("lost response")

    monkeypatch.setattr(mock_provider, "capture", timeout_capture)
    response = client.post(
        f"/payments/{payment['id']}/capture", headers=auth_headers(api_key)
    )
    stored = db_session.get(Payment, UUID(payment["id"]))

    assert response.status_code == 202
    assert response.json()["status"] == "AUTHORIZED"
    assert stored is not None and stored.status == PaymentStatus.AUTHORIZED


def test_void_timeout_returns_accepted_with_unchanged_state(
    client: TestClient,
    db_session: Session,
    mock_provider: MockProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lost void response leaves AUTHORIZED state unchanged."""
    api_key = signup(client, "Merchant A", "void-timeout@example.com")
    payment = create_payment(client, api_key)
    process(client, api_key, payment["id"], "tok_success")

    def timeout_void(*, provider_payment_id: str, idempotency_key: str) -> NoReturn:
        mock_provider.calls.append(("void", idempotency_key))
        raise ProviderTimeoutError("lost response")

    monkeypatch.setattr(mock_provider, "void", timeout_void)
    response = client.post(
        f"/payments/{payment['id']}/cancel", headers=auth_headers(api_key)
    )
    stored = db_session.get(Payment, UUID(payment["id"]))

    assert response.status_code == 202
    assert response.json()["status"] == "AUTHORIZED"
    assert stored is not None and stored.status == PaymentStatus.AUTHORIZED


def test_cancel_created_payment_skips_provider(
    client: TestClient, mock_provider: MockProvider
) -> None:
    """A created payment can be cancelled without contacting the provider."""
    api_key = signup(client, "Merchant A", "cancel-created@example.com")
    payment = create_payment(client, api_key)

    response = client.post(f"/payments/{payment['id']}/cancel", headers=auth_headers(api_key))

    assert response.status_code == 200
    assert response.json()["status"] == "CANCELLED"
    assert mock_provider.calls == []


def test_cancel_authorized_payment_voids_provider_authorization(
    client: TestClient, mock_provider: MockProvider
) -> None:
    """An authorized payment is voided before it becomes cancelled."""
    api_key = signup(client, "Merchant A", "cancel-authorized@example.com")
    payment = create_payment(client, api_key)
    processed = process(client, api_key, payment["id"], "tok_success")

    response = client.post(f"/payments/{payment['id']}/cancel", headers=auth_headers(api_key))

    assert processed.status_code == 200
    assert response.status_code == 200
    assert response.json()["status"] == "CANCELLED"
    assert mock_provider.calls == [
        ("authorize", f"{payment['id']}:authorize"),
        ("void", f"{payment['id']}:void"),
    ]


def test_pending_and_captured_payments_cannot_be_cancelled(
    client: TestClient, mock_provider: MockProvider
) -> None:
    """Pending and terminal payments are rejected without an unsafe provider call."""
    api_key = signup(client, "Merchant A", "cancel-states@example.com")
    headers = auth_headers(api_key)
    pending = create_payment(client, api_key)
    process(client, api_key, pending["id"], "tok_timeout")
    pending_cancel = client.post(f"/payments/{pending['id']}/cancel", headers=headers)
    calls_after_pending = list(mock_provider.calls)
    assert pending_cancel.status_code == 409
    assert "being processed" in pending_cancel.json()["detail"]
    assert mock_provider.calls == calls_after_pending

    captured = create_payment(client, api_key)
    process(client, api_key, captured["id"], "tok_success")
    client.post(f"/payments/{captured['id']}/capture", headers=headers)
    calls_before_cancel = list(mock_provider.calls)
    captured_cancel = client.post(f"/payments/{captured['id']}/cancel", headers=headers)

    assert captured_cancel.status_code == 409
    assert mock_provider.calls == calls_before_cancel


def test_payment_routes_are_merchant_scoped_and_authenticated(
    client: TestClient, mock_provider: MockProvider
) -> None:
    """Other merchants and unauthenticated callers cannot process a payment."""
    owner_key = signup(client, "Owner", "owner-processing@example.com")
    other_key = signup(client, "Other", "other-processing@example.com")
    payment = create_payment(client, owner_key)
    other_headers = auth_headers(other_key)

    process_response = client.post(
        f"/payments/{payment['id']}/process",
        headers=other_headers,
        json={"payment_method": "tok_success"},
    )
    capture_response = client.post(f"/payments/{payment['id']}/capture", headers=other_headers)
    cancel_response = client.post(f"/payments/{payment['id']}/cancel", headers=other_headers)
    missing_auth = client.post(
        f"/payments/{payment['id']}/process", json={"payment_method": "tok_success"}
    )

    assert [process_response.status_code, capture_response.status_code, cancel_response.status_code] == [404] * 3
    assert missing_auth.status_code == 401
    assert mock_provider.calls == []


def test_process_requires_nonblank_payment_method(client: TestClient) -> None:
    """Missing and whitespace-only payment methods fail request validation."""
    api_key = signup(client, "Merchant A", "method-required@example.com")
    payment = create_payment(client, api_key)
    headers = auth_headers(api_key)

    missing = client.post(f"/payments/{payment['id']}/process", headers=headers, json={})
    blank = client.post(
        f"/payments/{payment['id']}/process", headers=headers, json={"payment_method": "  "}
    )

    assert missing.status_code == blank.status_code == 422
