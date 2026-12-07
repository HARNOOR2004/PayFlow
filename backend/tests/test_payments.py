"""API tests for payment creation, listing, and merchant isolation."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from httpx import Response


def signup(client: TestClient, name: str, email: str) -> str:
    """Create a merchant and return its one-time API key."""
    response = client.post("/merchants", json={"name": name, "email": email})
    assert response.status_code == 201
    return response.json()["api_key"]


def create_payment(
    client: TestClient,
    api_key: str,
    *,
    idempotency_key: str | None = None,
    **fields: object,
) -> Response:
    """Post a payment payload using a merchant API key."""
    return client.post(
        "/payments",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Idempotency-Key": idempotency_key if idempotency_key is not None else str(uuid4()),
        },
        json=fields,
    )


def test_payment_creation_returns_created_status_and_first_event(client: TestClient) -> None:
    """A new payment starts at CREATED and receives its initial event."""
    api_key = signup(client, "Merchant A", "a@example.com")
    created = create_payment(
        client,
        api_key,
        order_id="order-1",
        amount=2500,
        metadata={"source": "checkout"},
    )

    assert created.status_code == 201
    payment = created.json()
    assert payment["status"] == "CREATED"
    assert payment["version"] == 1
    assert payment["currency"] == "INR"
    assert payment["metadata"] == {"source": "checkout"}

    events = client.get(
        f"/payments/{payment['id']}/events",
        headers={"Authorization": f"Bearer {api_key}"},
    )
    assert events.status_code == 200
    history = events.json()
    assert len(history) == 1
    assert history[0]["payment_id"] == payment["id"]
    assert history[0]["previous_status"] is None
    assert history[0]["new_status"] == "CREATED"
    assert history[0]["reason"] == "Payment created"


@pytest.mark.parametrize("amount", [0, -1, None])
def test_invalid_or_missing_amount_returns_422(client: TestClient, amount: int | None) -> None:
    """The API rejects missing and non-positive payment amounts."""
    api_key = signup(client, "Merchant A", "a@example.com")
    payload: dict[str, object] = {"order_id": "order-1"}
    if amount is not None:
        payload["amount"] = amount

    response = create_payment(client, api_key, **payload)

    assert response.status_code == 422


def test_payment_rejects_unsupported_currency_and_normalizes_inr(client: TestClient) -> None:
    """Only INR is accepted, with lowercase input normalized to uppercase."""
    api_key = signup(client, "Merchant A", "a@example.com")
    unsupported = create_payment(
        client, api_key, order_id="order-1", amount=100, currency="USD"
    )
    accepted = create_payment(
        client, api_key, order_id="order-2", amount=100, currency="inr"
    )

    assert unsupported.status_code == 422
    assert accepted.status_code == 201
    assert accepted.json()["currency"] == "INR"


def test_payment_customer_must_belong_to_merchant(client: TestClient) -> None:
    """A customer from another merchant is treated as not found (404)."""
    merchant_a_key = signup(client, "Merchant A", "a@example.com")
    merchant_b_key = signup(client, "Merchant B", "b@example.com")
    customer = client.post(
        "/customers",
        headers={"Authorization": f"Bearer {merchant_b_key}"},
        json={"name": "Taylor", "email": "taylor@example.com"},
    )

    response = create_payment(
        client,
        merchant_a_key,
        order_id="order-1",
        amount=100,
        customer_id=customer.json()["id"],
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Customer not found"}


def test_payment_accepts_customer_of_same_merchant(client: TestClient) -> None:
    """A merchant can attach its own customer to a payment."""
    api_key = signup(client, "Merchant A", "a@example.com")
    headers = {"Authorization": f"Bearer {api_key}"}
    customer = client.post(
        "/customers",
        headers=headers,
        json={"name": "Taylor", "email": "taylor@example.com"},
    )

    response = client.post(
        "/payments",
        headers={**headers, "Idempotency-Key": str(uuid4())},
        json={
            "order_id": "order-1",
            "amount": 100,
            "customer_id": customer.json()["id"],
        },
    )

    assert response.status_code == 201
    assert response.json()["customer_id"] == customer.json()["id"]


def test_payment_creation_requires_api_key(client: TestClient) -> None:
    """Unauthenticated requests cannot create payments."""
    response = client.post("/payments", json={"order_id": "order-1", "amount": 100})

    assert response.status_code == 401


def test_cancel_payment_writes_event_and_rejects_second_cancel(client: TestClient) -> None:
    """Cancelling a created payment changes state once and records history."""
    api_key = signup(client, "Merchant A", "a@example.com")
    headers = {"Authorization": f"Bearer {api_key}"}
    created = client.post(
        "/payments",
        headers={**headers, "Idempotency-Key": str(uuid4())},
        json={"order_id": "order-1", "amount": 100},
    )
    payment_id = created.json()["id"]

    cancelled = client.post(f"/payments/{payment_id}/cancel", headers=headers)
    repeated = client.post(f"/payments/{payment_id}/cancel", headers=headers)
    history = client.get(f"/payments/{payment_id}/events", headers=headers).json()

    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "CANCELLED"
    assert cancelled.json()["version"] == 2
    assert repeated.status_code == 409
    assert "CANCELLED" in repeated.json()["detail"]
    assert [event["previous_status"] for event in history] == [None, "CREATED"]
    assert [event["new_status"] for event in history] == ["CREATED", "CANCELLED"]
    assert history[1]["reason"] == "Cancelled by merchant"


def test_payment_list_supports_pagination_and_status_filter(client: TestClient) -> None:
    """Payment lists are paginated and can filter by status."""
    api_key = signup(client, "Merchant A", "a@example.com")
    headers = {"Authorization": f"Bearer {api_key}"}
    ids = []
    for number in range(3):
        response = client.post(
            "/payments",
            headers={**headers, "Idempotency-Key": str(uuid4())},
            json={"order_id": f"order-{number}", "amount": 100 + number},
        )
        assert response.status_code == 201
        ids.append(response.json()["id"])

    first_page = client.get("/payments?limit=2&offset=0", headers=headers).json()
    second_page = client.get("/payments?limit=2&offset=2", headers=headers).json()
    created_only = client.get("/payments?status=CREATED", headers=headers).json()

    assert len(first_page) == 2
    assert len(second_page) == 1
    assert {payment["id"] for payment in first_page + second_page} == set(ids)
    assert all(payment["status"] == "CREATED" for payment in created_only)
    assert len(created_only) == 3


def test_another_merchant_cannot_read_payment_or_events(client: TestClient) -> None:
    """A payment and its events appear missing to other merchants."""
    merchant_a_key = signup(client, "Merchant A", "a@example.com")
    merchant_b_key = signup(client, "Merchant B", "b@example.com")
    payment = create_payment(
        client,
        merchant_a_key,
        order_id="order-1",
        amount=100,
    ).json()
    headers = {"Authorization": f"Bearer {merchant_b_key}"}

    payment_response = client.get(f"/payments/{payment['id']}", headers=headers)
    events_response = client.get(f"/payments/{payment['id']}/events", headers=headers)

    assert payment_response.status_code == 404
    assert events_response.status_code == 404
