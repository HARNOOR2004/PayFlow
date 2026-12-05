"""Basic tests for the API health endpoints."""

from collections.abc import Generator

from fastapi.testclient import TestClient

from app.db.session import get_db
from app.main import app


class FakeSession:
    """Small session stand-in so this endpoint test does not need PostgreSQL."""

    def execute(self, statement: object) -> None:
        assert str(statement) == "SELECT 1"


def fake_get_db() -> Generator[FakeSession, None, None]:
    yield FakeSession()


def test_health_endpoints() -> None:
    app.dependency_overrides[get_db] = fake_get_db
    try:
        with TestClient(app) as client:
            health_response = client.get("/health")
            database_response = client.get("/health/db")

        assert health_response.status_code == 200
        assert health_response.json() == {"status": "ok", "service": "payflow"}
        assert database_response.status_code == 200
        assert database_response.json() == {"status": "ok", "database": "connected"}
    finally:
        app.dependency_overrides.pop(get_db, None)
