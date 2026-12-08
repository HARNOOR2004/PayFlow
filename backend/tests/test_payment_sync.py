"""API tests for recovering payments from provider state."""

from typing import NoReturn
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.main import app
from app.models.payment import Payment, PaymentStatus
from app.models.payment_event import PaymentEvent
from app.providers import get_payment_provider
from app.providers.base import ProviderError, ProviderResult, ProviderTimeoutError
from app.providers.mock import MockProvider
from app.services.payments import transition_payment


class TimeoutLookupProvider(MockProvider):
    """Mock provider that times out while looking up a payment."""

    def lookup(self, *, reference: str) -> ProviderResult | None:
        self.calls.append(("lookup", reference))
        raise ProviderTimeoutError("lookup timed out")


class ErrorLookupProvider(MockProvider):
    """Mock provider that returns a permanent lookup error."""

    def lookup(self, *, reference: str) -> ProviderResult | None:
        self.calls.append(("lookup", reference))
        raise ProviderError("internal provider details")


class ErrorAuthorizeProvider(MockProvider):
    """Mock provider that raises an unexpected authorization error."""

    def authorize(
        self,
        *,
        amount: int,
        currency: str,
        payment_method: str,
        reference: str,
        idempotency_key: str,
    ) -> ProviderResult:
        self.calls.append(("authorize", idempotency_key))
        raise RuntimeError("boom")


class RacingLookupProvider(MockProvider):
    """Change the payment through another session before returning no record."""

    def __init__(self, engine: Engine) -> None:
        super().__init__()
        self.engine = engine

    def lookup(self, *, reference: str) -> ProviderResult | None:
        self.calls.append(("lookup", reference))
        payment_id = UUID(reference)
        with Session(self.engine) as session:
            payment = session.get(Payment, payment_id)
            assert payment is not None
            transition_payment(
                session,
                payment_id,
                payment.merchant_id,
                PaymentStatus.AUTHORIZED,
                reason="Authorized by provider",
                provider_payment_id="mock_race_authorization",
                expected_status=PaymentStatus.PENDING,
            )
        return None


def signup(client: TestClient, name: str, email: str) -> str:
    """Create a merchant and return its API key."""
    response = client.post("/merchants", json={"name": name, "email": email})
    assert response.status_code == 201
    return response.json()["api_key"]


def create_payment(client: TestClient, api_key: str) -> dict[str, object]:
    """Create one payment under a fresh idempotency key."""
    response = client.post(
        "/payments",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Idempotency-Key": str(uuid4()),
        },
        json={"order_id": "sync-order", "amount": 400},
    )
    assert response.status_code == 201
    return response.json()


def age_payment(db_session: Session, payment_id: str) -> None:
    """Make a payment old enough for the provider lookup safety window."""
    db_session.execute(
        text("UPDATE payments SET updated_at = now() - interval '10 minutes' WHERE id = :payment_id"),
        {"payment_id": UUID(payment_id)},
    )
    db_session.commit()


def process(
    client: TestClient, api_key: str, payment_id: str, token: str = "tok_timeout"
) -> Response:
    return client.post(
        f"/payments/{payment_id}/process",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"payment_method": token},
    )


def sync(client: TestClient, api_key: str, payment_id: str) -> Response:
    return client.post(
        f"/payments/{payment_id}/sync",
        headers={"Authorization": f"Bearer {api_key}"},
    )


def payment_events(db_session: Session, payment_id: str) -> list[PaymentEvent]:
    """Load payment events in creation order."""
    return db_session.scalars(
        select(PaymentEvent)
        .where(PaymentEvent.payment_id == UUID(payment_id))
        .order_by(PaymentEvent.created_at, PaymentEvent.id)
    ).all()


def override_provider(provider: MockProvider) -> None:
    app.dependency_overrides[get_payment_provider] = lambda: provider


def test_sync_recovers_timeout_authorization_then_capture_works(
    client: TestClient, db_session: Session, mock_provider: MockProvider
) -> None:
    """A timed-out authorization is recovered from lookup and can then be captured."""
    api_key = signup(client, "Merchant A", "sync-authorized@example.com")
    payment = create_payment(client, api_key)
    payment_id = payment["id"]
    assert process(client, api_key, payment_id).status_code == 202
    age_payment(db_session, payment_id)

    response = sync(client, api_key, payment_id)
    events = payment_events(db_session, payment_id)
    stored = db_session.get(Payment, UUID(payment_id))
    captured = client.post(
        f"/payments/{payment_id}/capture",
        headers={"Authorization": f"Bearer {api_key}"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "AUTHORIZED"
    assert stored is not None and stored.provider_payment_id is not None
    assert [event.new_status for event in events] == [
        PaymentStatus.CREATED,
        PaymentStatus.PENDING,
        PaymentStatus.AUTHORIZED,
    ]
    assert captured.status_code == 200
    assert captured.json()["status"] == "CAPTURED"
    assert mock_provider.calls == [
        ("authorize", f"{payment_id}:authorize"),
        ("lookup", payment_id),
        ("capture", f"{payment_id}:capture"),
    ]


def test_sync_fails_payment_when_provider_never_saw_request(
    client: TestClient, db_session: Session, mock_provider: MockProvider
) -> None:
    """An aged lost request with no provider record becomes FAILED."""
    api_key = signup(client, "Merchant A", "sync-lost@example.com")
    payment = create_payment(client, api_key)
    payment_id = payment["id"]
    assert process(client, api_key, payment_id, "tok_lost").status_code == 202
    age_payment(db_session, payment_id)

    response = sync(client, api_key, payment_id)
    events = payment_events(db_session, payment_id)

    assert response.status_code == 200
    assert response.json()["status"] == "FAILED"
    assert "provider has no record" in events[-1].reason
    assert mock_provider.calls[-1] == ("lookup", payment_id)


def test_sync_refuses_to_check_a_recent_pending_payment(
    client: TestClient, db_session: Session, mock_provider: MockProvider
) -> None:
    """A recent pending payment remains unchanged and does not call lookup."""
    api_key = signup(client, "Merchant A", "sync-recent@example.com")
    payment = create_payment(client, api_key)
    payment_id = payment["id"]
    process(client, api_key, payment_id)

    response = sync(client, api_key, payment_id)
    stored = db_session.get(Payment, UUID(payment_id))

    assert response.status_code == 409
    assert "seconds" in response.json()["detail"]
    assert stored is not None and stored.status == PaymentStatus.PENDING
    assert mock_provider.calls == [("authorize", f"{payment_id}:authorize")]


def test_sync_skips_lookup_when_payment_is_already_authorized(
    client: TestClient, mock_provider: MockProvider
) -> None:
    """A payment that already has a known result is returned without lookup."""
    api_key = signup(client, "Merchant A", "sync-known@example.com")
    payment = create_payment(client, api_key)
    processed = process(client, api_key, payment["id"], "tok_success")

    response = sync(client, api_key, payment["id"])

    assert processed.status_code == response.status_code == 200
    assert response.json()["status"] == "AUTHORIZED"
    assert mock_provider.calls == [("authorize", f"{payment['id']}:authorize")]


def test_second_sync_returns_the_saved_result_without_another_event(
    client: TestClient, db_session: Session, mock_provider: MockProvider
) -> None:
    """Only the first sync adds the final authorization event."""
    api_key = signup(client, "Merchant A", "sync-repeat@example.com")
    payment = create_payment(client, api_key)
    payment_id = payment["id"]
    process(client, api_key, payment_id)
    age_payment(db_session, payment_id)

    first = sync(client, api_key, payment_id)
    second = sync(client, api_key, payment_id)
    events = payment_events(db_session, payment_id)

    assert first.status_code == second.status_code == 200
    assert first.json()["status"] == second.json()["status"] == "AUTHORIZED"
    assert len(events) == 3
    assert mock_provider.calls.count(("lookup", payment_id)) == 1


def test_lookup_timeout_returns_accepted_and_leaves_payment_pending(
    client: TestClient, db_session: Session, mock_provider: MockProvider
) -> None:
    """An unavailable lookup leaves the pending state unchanged."""
    provider = TimeoutLookupProvider()
    override_provider(provider)
    api_key = signup(client, "Merchant A", "sync-timeout@example.com")
    payment = create_payment(client, api_key)
    payment_id = payment["id"]
    assert process(client, api_key, payment_id).status_code == 202
    age_payment(db_session, payment_id)

    response = sync(client, api_key, payment_id)

    assert response.status_code == 202
    assert response.json()["status"] == "PENDING"
    assert provider.calls[-1] == ("lookup", payment_id)


def test_lookup_provider_error_is_generic_502(
    client: TestClient, db_session: Session, mock_provider: MockProvider
) -> None:
    """Permanent lookup errors return a generic gateway response."""
    provider = ErrorLookupProvider()
    override_provider(provider)
    api_key = signup(client, "Merchant A", "sync-provider-error@example.com")
    payment = create_payment(client, api_key)
    payment_id = payment["id"]
    process(client, api_key, payment_id)
    age_payment(db_session, payment_id)

    response = sync(client, api_key, payment_id)

    assert response.status_code == 502
    assert response.json() == {"detail": "Payment provider error"}
    assert "internal provider details" not in response.text


def test_capture_provider_error_is_generic_502(
    client: TestClient, mock_provider: MockProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Capture provider details are not returned to API clients."""
    api_key = signup(client, "Merchant A", "capture-provider-error@example.com")
    payment = create_payment(client, api_key)
    assert process(client, api_key, payment["id"], "tok_success").status_code == 200

    def raise_provider_error(
        *, provider_payment_id: str, amount: int, idempotency_key: str
    ) -> NoReturn:
        raise ProviderError("internal provider details")

    monkeypatch.setattr(mock_provider, "capture", raise_provider_error)
    response = client.post(
        f"/payments/{payment['id']}/capture",
        headers={"Authorization": f"Bearer {api_key}"},
    )

    assert response.status_code == 502
    assert response.json() == {"detail": "Payment provider error"}
    assert "internal provider details" not in response.text


def test_sync_is_merchant_scoped_and_requires_authentication(
    client: TestClient, mock_provider: MockProvider
) -> None:
    """Only the owning authenticated merchant can sync a payment."""
    owner_key = signup(client, "Owner", "sync-owner@example.com")
    other_key = signup(client, "Other", "sync-other@example.com")
    payment = create_payment(client, owner_key)
    process(client, owner_key, payment["id"])

    other = sync(client, other_key, payment["id"])
    missing_auth = client.post(f"/payments/{payment['id']}/sync")

    assert other.status_code == 404
    assert missing_auth.status_code == 401
    assert mock_provider.calls == [("authorize", f"{payment['id']}:authorize")]


def test_unexpected_authorize_error_returns_unknown_without_leaking_token(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    """Unexpected provider exceptions leave PENDING and do not expose the token."""
    provider = ErrorAuthorizeProvider()
    override_provider(provider)
    api_key = signup(client, "Merchant A", "sync-boom@example.com")
    payment = create_payment(client, api_key)
    token = "secret_payment_method_token"

    response = process(client, api_key, payment["id"], token)

    assert response.status_code == 202
    assert response.json()["status"] == "PENDING"
    assert token not in response.text
    assert token not in caplog.text
    assert "RuntimeError" in caplog.text
    assert provider.calls == [("authorize", f"{payment['id']}:authorize")]


def test_sync_does_not_overwrite_a_concurrent_authorization(
    client: TestClient,
    db_session: Session,
    mock_provider: MockProvider,
    test_engine: Engine,
) -> None:
    """A stale lookup result cannot replace a payment changed by another session."""
    provider = RacingLookupProvider(test_engine)
    override_provider(provider)
    api_key = signup(client, "Merchant A", "sync-race@example.com")
    payment = create_payment(client, api_key)
    payment_id = payment["id"]
    assert process(client, api_key, payment_id).status_code == 202
    age_payment(db_session, payment_id)

    response = sync(client, api_key, payment_id)
    events = payment_events(db_session, payment_id)

    assert response.status_code == 200
    assert response.json()["status"] == "AUTHORIZED"
    assert [event.new_status for event in events] == [
        PaymentStatus.CREATED,
        PaymentStatus.PENDING,
        PaymentStatus.AUTHORIZED,
    ]
    assert provider.calls[-1] == ("lookup", payment_id)
