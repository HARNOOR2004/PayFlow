"""API tests for refund reservation, provider processing, and ledger reversal."""

from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.ledger import LedgerEntry, LedgerTransaction
from app.models.payment import Payment, PaymentStatus
from app.models.payment_event import PaymentEvent
from app.models.refund import Refund, RefundStatus
from app.providers.base import ProviderError
from app.providers.mock import MockProvider
from test_payment_processing import auth_headers, create_payment, process, signup


def create_captured_payment(
    client: TestClient, api_key: str, amount: int
) -> dict[str, object]:
    """Create and capture one payment at a chosen integer amount."""
    payment = create_payment(client, api_key, amount=amount)
    assert process(client, api_key, payment["id"], "tok_success").status_code == 200
    response = client.post(
        f"/payments/{payment['id']}/capture", headers=auth_headers(api_key)
    )
    assert response.status_code == 200
    return payment


def post_refund(
    client: TestClient,
    api_key: str,
    payment_id: str,
    key: str,
    amount: int | None = None,
    *,
    include_amount: bool = True,
):
    """Post a refund with an explicit replay key."""
    body: dict[str, object] = {}
    if include_amount:
        body["amount"] = amount
    return client.post(
        f"/payments/{payment_id}/refunds",
        headers={**auth_headers(api_key), "Idempotency-Key": key},
        json=body,
    )


def balance(client: TestClient, api_key: str) -> list[dict[str, object]]:
    return client.get("/ledger/balance", headers=auth_headers(api_key)).json()


def test_full_refund_reverses_ledger_without_changing_payment_or_events(
    client: TestClient, db_session: Session, mock_provider: MockProvider
) -> None:
    api_key = signup(client, "Refund merchant", f"{uuid4().hex}@example.com")
    payment = create_captured_payment(client, api_key, 200_000)
    before_events = db_session.scalars(
        select(PaymentEvent).where(PaymentEvent.payment_id == payment["id"])
    ).all()

    response = post_refund(
        client, api_key, payment["id"], "full-refund", include_amount=False
    )
    stored_payment = db_session.get(Payment, UUID(payment["id"]))
    entries = client.get(
        f"/payments/{payment['id']}/ledger", headers=auth_headers(api_key)
    ).json()
    after_events = db_session.scalars(
        select(PaymentEvent).where(PaymentEvent.payment_id == payment["id"])
    ).all()

    assert response.status_code == 201
    assert response.json()["status"] == "SUCCEEDED"
    assert response.json()["amount"] == 200_000
    assert stored_payment is not None and stored_payment.status == PaymentStatus.CAPTURED
    assert len(entries) == 4
    assert {(entry["account_type"], entry["direction"]) for entry in entries[2:]} == {
        ("MERCHANT_PAYABLE", "DEBIT"),
        ("PSP_CLEARING", "CREDIT"),
    }
    assert balance(client, api_key) == [{"currency": "INR", "balance": 0}]
    assert [event.id for event in after_events] == [event.id for event in before_events]


def test_partial_refunds_respect_remaining_amount(
    client: TestClient, mock_provider: MockProvider
) -> None:
    api_key = signup(client, "Refund merchant", f"{uuid4().hex}@example.com")
    payment = create_captured_payment(client, api_key, 200_000)

    first = post_refund(client, api_key, payment["id"], "partial-a", 50_000)
    second = post_refund(client, api_key, payment["id"], "partial-b", 30_000)
    assert balance(client, api_key) == [{"currency": "INR", "balance": 120_000}]
    excessive = post_refund(client, api_key, payment["id"], "partial-c", 130_000)
    last = post_refund(client, api_key, payment["id"], "partial-d", 120_000)

    assert first.status_code == second.status_code == last.status_code == 201
    assert excessive.status_code == 422
    assert "120000" in excessive.json()["detail"]
    assert balance(client, api_key) == [{"currency": "INR", "balance": 0}]


def test_uncaptured_payment_states_and_invalid_amounts_are_rejected(
    client: TestClient, db_session: Session, mock_provider: MockProvider
) -> None:
    api_key = signup(client, "Refund merchant", f"{uuid4().hex}@example.com")
    created = create_payment(client, api_key)
    authorized = create_payment(client, api_key)
    assert process(client, api_key, authorized["id"], "tok_success").status_code == 200
    cancelled = create_payment(client, api_key)
    assert client.post(
        f"/payments/{cancelled['id']}/cancel", headers=auth_headers(api_key)
    ).status_code == 200

    responses = [
        post_refund(client, api_key, payment["id"], f"not-captured-{index}", 10)
        for index, payment in enumerate((created, authorized, cancelled))
    ]
    zero = post_refund(client, api_key, created["id"], "zero-refund", 0)
    negative = post_refund(client, api_key, created["id"], "negative-refund", -1)

    assert [response.status_code for response in responses] == [409, 409, 409]
    assert zero.status_code == negative.status_code == 422
    assert db_session.scalars(select(Refund)).all() == []


def test_refund_idempotency_replay_key_reuse_and_header_validation(
    client: TestClient, db_session: Session, mock_provider: MockProvider
) -> None:
    api_key = signup(client, "Refund merchant", f"{uuid4().hex}@example.com")
    payment = create_captured_payment(client, api_key, 100_000)

    first = post_refund(client, api_key, payment["id"], "same-refund", 25_000)
    replay = post_refund(client, api_key, payment["id"], "same-refund", 25_000)
    changed = post_refund(client, api_key, payment["id"], "same-refund", 30_000)
    missing = client.post(
        f"/payments/{payment['id']}/refunds", headers=auth_headers(api_key), json={}
    )
    blank = client.post(
        f"/payments/{payment['id']}/refunds",
        headers={**auth_headers(api_key), "Idempotency-Key": "  "},
        json={},
    )
    too_long = client.post(
        f"/payments/{payment['id']}/refunds",
        headers={**auth_headers(api_key), "Idempotency-Key": "x" * 256},
        json={},
    )

    assert first.status_code == 201
    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert first.headers["Idempotent-Replayed"] == "false"
    assert changed.status_code == 422
    assert missing.status_code == blank.status_code == too_long.status_code == 400
    assert len(db_session.scalars(select(Refund)).all()) == 1
    assert mock_provider.calls.count(("refund", f"{first.json()['id']}:refund")) == 1
    assert len(db_session.scalars(select(LedgerTransaction).where(LedgerTransaction.type == "REFUND")).all()) == 1


def test_same_idempotency_key_is_scoped_to_each_merchant(
    client: TestClient, mock_provider: MockProvider
) -> None:
    merchant_a = signup(client, "Refund A", f"{uuid4().hex}@example.com")
    merchant_b = signup(client, "Refund B", f"{uuid4().hex}@example.com")
    payment_a = create_captured_payment(client, merchant_a, 10_000)
    payment_b = create_captured_payment(client, merchant_b, 10_000)

    refund_a = post_refund(client, merchant_a, payment_a["id"], "merchant-key", 1_000)
    refund_b = post_refund(client, merchant_b, payment_b["id"], "merchant-key", 1_000)

    assert refund_a.status_code == refund_b.status_code == 201
    assert refund_a.json()["id"] != refund_b.json()["id"]


def test_replay_works_after_the_payment_has_been_fully_refunded(
    client: TestClient, mock_provider: MockProvider
) -> None:
    api_key = signup(client, "Refund merchant", f"{uuid4().hex}@example.com")
    payment = create_captured_payment(client, api_key, 100_000)

    first = post_refund(
        client, api_key, payment["id"], "full-key", include_amount=False
    )
    replay = post_refund(
        client, api_key, payment["id"], "full-key", include_amount=False
    )

    assert first.status_code == 201
    assert replay.status_code == 200
    assert replay.json()["id"] == first.json()["id"]


def test_failed_validation_does_not_keep_the_idempotency_key(
    client: TestClient, mock_provider: MockProvider
) -> None:
    api_key = signup(client, "Refund merchant", f"{uuid4().hex}@example.com")
    payment = create_captured_payment(client, api_key, 100)

    invalid = post_refund(client, api_key, payment["id"], "retryable-key", 101)
    valid = post_refund(client, api_key, payment["id"], "retryable-key", 100)

    assert invalid.status_code == 422
    assert valid.status_code == 201
    assert valid.headers["Idempotent-Replayed"] == "false"


def test_provider_decline_releases_reserved_amount(
    client: TestClient, mock_provider: MockProvider
) -> None:
    api_key = signup(client, "Refund merchant", f"{uuid4().hex}@example.com")
    payment = create_captured_payment(client, api_key, 100_000)
    mock_provider.simulate_next_refund = "decline"

    declined = post_refund(client, api_key, payment["id"], "declined-refund")
    next_refund = post_refund(client, api_key, payment["id"], "successful-refund")

    assert declined.status_code == 201
    assert declined.json()["status"] == "FAILED"
    assert declined.json()["failure_code"] == "refund_declined"
    assert next_refund.status_code == 201
    assert next_refund.json()["status"] == "SUCCEEDED"
    assert balance(client, api_key) == [{"currency": "INR", "balance": 0}]


def test_provider_timeout_keeps_amount_reserved_and_replay_does_not_call_again(
    client: TestClient, mock_provider: MockProvider
) -> None:
    api_key = signup(client, "Refund merchant", f"{uuid4().hex}@example.com")
    payment = create_captured_payment(client, api_key, 100_000)
    mock_provider.simulate_next_refund = "timeout"

    timed_out = post_refund(client, api_key, payment["id"], "timeout-refund", 70_000)
    calls_after_first = list(mock_provider.calls)
    too_large = post_refund(client, api_key, payment["id"], "remaining-too-large", 30_001)
    replay = post_refund(client, api_key, payment["id"], "timeout-refund", 70_000)

    assert timed_out.status_code == 202 and timed_out.json()["status"] == "PENDING"
    assert too_large.status_code == 422
    assert replay.status_code == 200 and replay.json()["status"] == "PENDING"
    assert mock_provider.calls == calls_after_first


def test_provider_error_is_generic_and_does_not_post_ledger(
    client: TestClient, mock_provider: MockProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    api_key = signup(client, "Refund merchant", f"{uuid4().hex}@example.com")
    payment = create_captured_payment(client, api_key, 10_000)

    def provider_error(**kwargs: object):
        raise ProviderError("private provider details")

    monkeypatch.setattr(mock_provider, "refund", provider_error)
    response = post_refund(client, api_key, payment["id"], "provider-error", 1_000)
    entries = client.get(
        f"/payments/{payment['id']}/ledger", headers=auth_headers(api_key)
    ).json()

    assert response.status_code == 502
    assert response.json()["detail"] == "Payment provider error"
    assert len(entries) == 2
    assert "private provider details" not in response.text


def test_refund_ledger_hook_failure_rolls_back_success_state(
    client: TestClient,
    db_session: Session,
    mock_provider: MockProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.refunds as refund_service

    api_key = signup(client, "Refund merchant", f"{uuid4().hex}@example.com")
    payment = create_captured_payment(client, api_key, 10_000)

    def fail_posting(session: Session, refund: Refund) -> None:
        raise RuntimeError("ledger hook failed")

    monkeypatch.setattr(refund_service, "post_refund_entries", fail_posting)
    with pytest.raises(RuntimeError, match="ledger hook failed"):
        post_refund(client, api_key, payment["id"], "atomic-refund", 1_000)

    refund = db_session.scalar(select(Refund))
    entries = db_session.scalars(select(LedgerEntry)).all()
    assert refund is not None and refund.status == RefundStatus.PENDING
    assert len(entries) == 2  # Only the original capture entries remain.


def test_refund_routes_are_merchant_scoped_and_list_newest_first(
    client: TestClient, mock_provider: MockProvider
) -> None:
    owner = signup(client, "Refund owner", f"{uuid4().hex}@example.com")
    other = signup(client, "Other merchant", f"{uuid4().hex}@example.com")
    payment = create_captured_payment(client, owner, 100_000)
    first = post_refund(client, owner, payment["id"], "list-a", 10_000)
    second = post_refund(client, owner, payment["id"], "list-b", 20_000)

    cross_create = post_refund(client, other, payment["id"], "cross-create", 1_000)
    cross_list = client.get(
        f"/payments/{payment['id']}/refunds", headers=auth_headers(other)
    )
    cross_get = client.get(
        f"/refunds/{first.json()['id']}", headers=auth_headers(other)
    )
    listing = client.get(
        f"/payments/{payment['id']}/refunds", headers=auth_headers(owner)
    )
    direct = client.get(f"/refunds/{second.json()['id']}", headers=auth_headers(owner))
    no_auth = client.post(f"/payments/{payment['id']}/refunds", json={})

    assert [cross_create.status_code, cross_list.status_code, cross_get.status_code] == [404] * 3
    assert no_auth.status_code == 401
    assert listing.status_code == direct.status_code == 200
    assert [item["id"] for item in listing.json()] == [second.json()["id"], first.json()["id"]]
    assert direct.json()["id"] == second.json()["id"]
