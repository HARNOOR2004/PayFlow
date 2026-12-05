"""Tests for merchant signup and API-key authentication."""

from uuid import UUID

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.security import hash_api_key
from app.models.merchant import Merchant


def test_signup_returns_key_once_and_stores_only_hash(
    client: TestClient, db_session: Session
) -> None:
    """Signup returns a usable key while persisting only its digest."""
    response = client.post(
        "/merchants",
        json={"name": "Acme", "email": "owner@example.com"},
    )

    assert response.status_code == 201
    data = response.json()
    assert data["api_key"].startswith("pk_test_")
    assert "api_key_hash" not in data

    merchant = db_session.get(Merchant, UUID(data["id"]))
    assert merchant is not None
    assert merchant.api_key_hash == hash_api_key(data["api_key"])
    assert merchant.api_key_hash != data["api_key"]


def test_duplicate_merchant_email_returns_conflict(client: TestClient) -> None:
    """An email address can be registered only once."""
    payload = {"name": "Acme", "email": "owner@example.com"}
    assert client.post("/merchants", json=payload).status_code == 201

    response = client.post("/merchants", json=payload)

    assert response.status_code == 409
    assert "email already exists" in response.json()["detail"]


def test_invalid_merchant_email_returns_unprocessable_entity(client: TestClient) -> None:
    """EmailStr rejects malformed email addresses."""
    response = client.post("/merchants", json={"name": "Acme", "email": "not-an-email"})

    assert response.status_code == 422


def test_merchant_profile_requires_valid_api_key(client: TestClient) -> None:
    """Only the matching bearer key can read a merchant profile."""
    signup = client.post(
        "/merchants",
        json={"name": "Acme", "email": "owner@example.com"},
    )
    api_key = signup.json()["api_key"]

    profile = client.get("/merchants/me", headers={"Authorization": f"Bearer {api_key}"})
    missing = client.get("/merchants/me")
    wrong = client.get("/merchants/me", headers={"Authorization": "Bearer wrong-key"})
    malformed = client.get("/merchants/me", headers={"Authorization": "Basic abc"})

    assert profile.status_code == 200
    assert profile.json()["email"] == "owner@example.com"
    assert "api_key" not in profile.json()
    for response in (missing, wrong, malformed):
        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid or missing API key"}
        assert response.headers["www-authenticate"] == "Bearer"
