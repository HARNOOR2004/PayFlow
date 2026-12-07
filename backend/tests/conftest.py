"""PostgreSQL-backed fixtures shared by API tests."""

from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.providers import get_payment_provider
from app.providers.mock import MockProvider


TEST_DATABASE = "payflow_test"


@pytest.fixture
def mock_provider() -> Generator[MockProvider, None, None]:
    """Use a fresh provider instance for one API test."""
    provider = MockProvider()
    app.dependency_overrides[get_payment_provider] = lambda: provider
    try:
        yield provider
    finally:
        app.dependency_overrides.pop(get_payment_provider, None)


@pytest.fixture(scope="session")
def test_engine() -> Generator[Engine, None, None]:
    """Create the test schema once and remove it after the test session."""
    test_url = make_url(get_settings().DATABASE_URL).set(database=TEST_DATABASE)
    engine = create_engine(test_url)
    assert engine.url.database == TEST_DATABASE, "Tests must use the payflow_test database"

    Base.metadata.create_all(engine)
    yield engine
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture(autouse=True)
def clean_test_database(request: pytest.FixtureRequest) -> None:
    """Clear every model table for tests that use the database."""
    if "test_engine" not in request.fixturenames:
        return
    test_engine: Engine = request.getfixturevalue("test_engine")
    assert test_engine.url.database == TEST_DATABASE, "Tests must use the payflow_test database"
    table_names = ", ".join(
        test_engine.dialect.identifier_preparer.format_table(table)
        for table in Base.metadata.sorted_tables
    )
    with test_engine.begin() as connection:
        connection.execute(text(f"TRUNCATE TABLE {table_names} RESTART IDENTITY CASCADE"))


@pytest.fixture
def db_session(test_engine: Engine) -> Generator[Session, None, None]:
    """Provide a database session for checking persisted test data."""
    with Session(test_engine) as session:
        yield session


@pytest.fixture
def client(test_engine: Engine, clean_test_database: None) -> Generator[TestClient, None, None]:
    """Use the isolated PostgreSQL test database for API requests."""
    assert test_engine.url.database == TEST_DATABASE, "Tests must use the payflow_test database"

    def override_get_db() -> Generator[Session, None, None]:
        with Session(test_engine) as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(get_db, None)
