"""Tests for customer ownership and merchant isolation."""

from fastapi.testclient import TestClient


def signup(client: TestClient, name: str, email: str) -> tuple[str, str]:
    """Create a merchant in the test database and return its ID and API key."""
    response = client.post("/merchants", json={"name": name, "email": email})
    assert response.status_code == 201
    body = response.json()
    return body["id"], body["api_key"]


def test_merchant_can_create_and_fetch_own_customer(client: TestClient) -> None:
    """A merchant can create and retrieve a customer it owns."""
    merchant_id, api_key = signup(client, "Merchant A", "a@example.com")
    headers = {"Authorization": f"Bearer {api_key}"}
    created = client.post(
        "/customers",
        headers=headers,
        json={"name": "Taylor", "email": "taylor@example.com"},
    )

    assert created.status_code == 201
    customer = created.json()
    assert customer["merchant_id"] == merchant_id

    fetched = client.get(f"/customers/{customer['id']}", headers=headers)
    assert fetched.status_code == 200
    assert fetched.json() == customer


def test_other_merchant_cannot_fetch_customer(client: TestClient) -> None:
    """A customer owned by another merchant appears not to exist."""
    _, merchant_a_key = signup(client, "Merchant A", "a@example.com")
    _, merchant_b_key = signup(client, "Merchant B", "b@example.com")
    created = client.post(
        "/customers",
        headers={"Authorization": f"Bearer {merchant_a_key}"},
        json={"name": "Taylor", "email": "taylor@example.com"},
    )

    hidden = client.get(
        f"/customers/{created.json()['id']}",
        headers={"Authorization": f"Bearer {merchant_b_key}"},
    )

    assert hidden.status_code == 404
    assert hidden.json() == {"detail": "Customer not found"}


def test_customer_creation_requires_api_key(client: TestClient) -> None:
    """Unauthenticated requests cannot create customers."""
    response = client.post(
        "/customers",
        json={"name": "Taylor", "email": "taylor@example.com"},
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid or missing API key"}
