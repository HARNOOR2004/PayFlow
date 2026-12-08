"""API tests for captured-payment ledger entries and merchant balances."""

from typing import NoReturn
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from test_payment_processing import auth_headers, create_payment, process, signup

from app.models.ledger import LedgerEntry, LedgerTransaction
from app.models.payment import Payment, PaymentStatus
from app.models.payment_event import PaymentEvent
from app.providers.base import ProviderError, ProviderTimeoutError
from app.providers.mock import MockProvider


def capture_payment(
    client: TestClient, api_key: str, amount: int = 100
) -> dict[str, object]:
    """Create, authorize, and capture one payment."""
    payment = create_payment(client, api_key, amount=amount)
    assert process(client, api_key, payment["id"], "tok_success").status_code == 200
    captured = client.post(
        f"/payments/{payment['id']}/capture", headers=auth_headers(api_key)
    )
    assert captured.status_code == 200
    return payment


def read_entries(client: TestClient, api_key: str, payment_id: str):
    return client.get(
        f"/payments/{payment_id}/ledger", headers=auth_headers(api_key)
    )


def test_capture_posts_two_balanced_ledger_entries(client: TestClient) -> None:
    """A captured payment creates one debit and one matching payable credit."""
    api_key = signup(client, "Merchant A", "ledger-pair@example.com")
    payment = capture_payment(client, api_key, amount=525)

    response = read_entries(client, api_key, payment["id"])
    entries = response.json()
    balance = client.get("/ledger/balance", headers=auth_headers(api_key))

    assert response.status_code == 200
    assert len(entries) == 2
    assert {(entry["account_type"], entry["direction"]) for entry in entries} == {
        ("PSP_CLEARING", "DEBIT"),
        ("MERCHANT_PAYABLE", "CREDIT"),
    }
    assert all(entry["amount"] == payment["amount"] for entry in entries)
    assert all(entry["currency"] == payment["currency"] for entry in entries)
    assert balance.json() == [{"currency": "INR", "balance": 525}]


def test_balance_sums_captures_and_is_scoped_per_merchant(client: TestClient) -> None:
    """Balances add captured amounts and do not cross merchant boundaries."""
    merchant_a = signup(client, "Merchant A", "ledger-a@example.com")
    merchant_b = signup(client, "Merchant B", "ledger-b@example.com")
    payment_a1 = capture_payment(client, merchant_a, amount=120)
    capture_payment(client, merchant_a, amount=280)
    payment_b = capture_payment(client, merchant_b, amount=75)

    balance_a = client.get("/ledger/balance", headers=auth_headers(merchant_a))
    balance_b = client.get("/ledger/balance", headers=auth_headers(merchant_b))
    other_payment = read_entries(client, merchant_a, payment_b["id"])

    assert balance_a.json() == [{"currency": "INR", "balance": 400}]
    assert balance_b.json() == [{"currency": "INR", "balance": 75}]
    assert other_payment.status_code == 404
    assert read_entries(client, merchant_a, payment_a1["id"]).status_code == 200


def test_uncaptured_and_non_authorized_payments_have_no_entries(client: TestClient) -> None:
    """Only captures post ledger rows, including for terminal or pending payments."""
    api_key = signup(client, "Merchant A", "ledger-no-posts@example.com")
    headers = auth_headers(api_key)
    authorized = create_payment(client, api_key)
    assert process(client, api_key, authorized["id"], "tok_success").status_code == 200
    created_then_cancelled = create_payment(client, api_key)
    assert client.post(
        f"/payments/{created_then_cancelled['id']}/cancel", headers=headers
    ).status_code == 200
    declined = create_payment(client, api_key)
    assert process(client, api_key, declined["id"], "tok_decline").status_code == 200
    pending = create_payment(client, api_key)
    assert process(client, api_key, pending["id"], "tok_timeout").status_code == 202

    for payment in (authorized, created_then_cancelled, declined, pending):
        response = read_entries(client, api_key, payment["id"])
        assert response.status_code == 200
        assert response.json() == []

    assert client.get("/ledger/balance", headers=headers).json() == []


def test_second_capture_does_not_post_duplicate_entries(
    client: TestClient, db_session: Session, mock_provider: MockProvider
) -> None:
    """A captured payment cannot add a second ledger transaction."""
    api_key = signup(client, "Merchant A", "ledger-no-duplicate@example.com")
    payment = capture_payment(client, api_key)
    second = client.post(
        f"/payments/{payment['id']}/capture", headers=auth_headers(api_key)
    )
    entries = read_entries(client, api_key, payment["id"])
    transaction_count = db_session.scalar(
        select(func.count())
        .select_from(LedgerTransaction)
        .where(LedgerTransaction.payment_id == UUID(payment["id"]))
    )

    assert second.status_code == 409
    assert len(entries.json()) == 2
    assert transaction_count == 1
    assert mock_provider.calls.count(("capture", f"{payment['id']}:capture")) == 1


def test_provider_capture_errors_do_not_post_ledger_entries(
    client: TestClient,
    db_session: Session,
    mock_provider: MockProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider error or timeout leaves the payment authorized and unposted."""
    api_key = signup(client, "Merchant A", "ledger-capture-errors@example.com")
    error_payment = create_payment(client, api_key)
    assert process(client, api_key, error_payment["id"], "tok_success").status_code == 200

    def raise_error(
        *, provider_payment_id: str, amount: int, idempotency_key: str
    ) -> NoReturn:
        raise ProviderError("private provider detail")

    monkeypatch.setattr(mock_provider, "capture", raise_error)
    error_response = client.post(
        f"/payments/{error_payment['id']}/capture", headers=auth_headers(api_key)
    )
    assert error_response.status_code == 502
    assert error_response.json() == {"detail": "Payment provider error"}

    timeout_payment = create_payment(client, api_key)
    assert process(client, api_key, timeout_payment["id"], "tok_success").status_code == 200

    def timeout_capture(
        *, provider_payment_id: str, amount: int, idempotency_key: str
    ) -> NoReturn:
        raise ProviderTimeoutError("lost response")

    monkeypatch.setattr(mock_provider, "capture", timeout_capture)
    timeout_response = client.post(
        f"/payments/{timeout_payment['id']}/capture", headers=auth_headers(api_key)
    )

    assert timeout_response.status_code == 202
    assert timeout_response.json()["status"] == "AUTHORIZED"
    for payment in (error_payment, timeout_payment):
        stored = db_session.get(Payment, UUID(payment["id"]))
        assert stored is not None and stored.status == PaymentStatus.AUTHORIZED
        assert read_entries(client, api_key, payment["id"]).json() == []


def test_ledger_hook_failure_rolls_back_capture_and_event(
    client: TestClient,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed ledger post rolls back the status and event in the same transaction."""
    api_key = signup(client, "Merchant A", "ledger-atomicity@example.com")
    payment = create_payment(client, api_key)
    assert process(client, api_key, payment["id"], "tok_success").status_code == 200

    def fail_post(db: Session, current_payment: Payment) -> None:
        raise RuntimeError("ledger insert failed")

    monkeypatch.setattr("app.services.payment_processing.post_capture_entries", fail_post)
    with pytest.raises(RuntimeError, match="ledger insert failed"):
        client.post(
            f"/payments/{payment['id']}/capture", headers=auth_headers(api_key)
        )

    stored = db_session.get(Payment, UUID(payment["id"]))
    events = db_session.scalars(
        select(PaymentEvent).where(PaymentEvent.payment_id == UUID(payment["id"]))
    ).all()
    ledger_count = db_session.scalar(select(func.count()).select_from(LedgerEntry))
    assert stored is not None and stored.status == PaymentStatus.AUTHORIZED
    assert all(event.new_status != PaymentStatus.CAPTURED for event in events)
    assert ledger_count == 0
