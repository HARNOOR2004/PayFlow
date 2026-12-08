"""Unit tests for the in-memory mock payment provider."""

import pytest

from app.providers.base import ProviderError, ProviderStatus, ProviderTimeoutError
from app.providers.mock import MockProvider


def test_success_token_authorizes() -> None:
    """A success token receives a stable provider payment id."""
    provider = MockProvider()
    result = provider.authorize(
        amount=100,
        currency="INR",
        payment_method="tok_success",
        reference="payment-1",
        idempotency_key="authorize-1",
    )

    assert result.status == ProviderStatus.AUTHORIZED
    assert result.provider_payment_id is not None
    assert result.provider_payment_id.startswith("mock_pay_")


@pytest.mark.parametrize(
    ("token", "failure_code"),
    [("tok_decline", "card_declined"), ("unknown", "invalid_payment_method")],
)
def test_decline_tokens(token: str, failure_code: str) -> None:
    """Decline and unknown tokens return stable failure codes."""
    provider = MockProvider()
    result = provider.authorize(
        amount=100,
        currency="INR",
        payment_method=token,
        reference="reference-decline",
        idempotency_key="authorize-1",
    )
    lookup = provider.lookup(reference="reference-decline")

    assert result.status == ProviderStatus.DECLINED
    assert result.failure_code == failure_code
    assert lookup is not None and lookup.status == ProviderStatus.DECLINED
    assert lookup.failure_code == failure_code


def test_authorize_is_idempotent_per_key() -> None:
    """Repeated authorization uses one stored result and one internal payment."""
    provider = MockProvider()
    args = {
        "amount": 100,
        "currency": "INR",
        "payment_method": "tok_success",
        "reference": "payment-1",
        "idempotency_key": "authorize-1",
    }

    first = provider.authorize(**args)
    second = provider.authorize(**args)

    assert second is first
    assert len(provider._payments) == 1
    assert provider.calls == [("authorize", "authorize-1")] * 2


def test_timeout_retry_returns_the_stored_authorization() -> None:
    """A lost authorization response can be retried with the same key."""
    provider = MockProvider()
    args = {
        "amount": 100,
        "currency": "INR",
        "payment_method": "tok_timeout",
        "reference": "payment-1",
        "idempotency_key": "authorize-timeout",
    }

    with pytest.raises(ProviderTimeoutError):
        provider.authorize(**args)
    result = provider.authorize(**args)

    assert result.status == ProviderStatus.AUTHORIZED
    assert len(provider._payments) == 1
    assert provider.calls == [("authorize", "authorize-timeout")] * 2


def test_capture_and_void_state_rules() -> None:
    """Capture and void update provider state and reject invalid payment ids."""
    provider = MockProvider()
    authorized = provider.authorize(
        amount=100,
        currency="INR",
        payment_method="tok_success",
        reference="payment-1",
        idempotency_key="authorize-1",
    )
    provider_payment_id = authorized.provider_payment_id
    assert provider_payment_id is not None

    captured = provider.capture(
        provider_payment_id=provider_payment_id,
        amount=100,
        idempotency_key="capture-1",
    )
    repeated_capture = provider.capture(
        provider_payment_id=provider_payment_id,
        amount=100,
        idempotency_key="capture-2",
    )
    assert captured.status == repeated_capture.status == ProviderStatus.CAPTURED

    with pytest.raises(ProviderError):
        provider.void(provider_payment_id=provider_payment_id, idempotency_key="void-after-capture")
    with pytest.raises(ProviderError):
        provider.capture(provider_payment_id="missing", amount=100, idempotency_key="capture-missing")

    second_authorization = provider.authorize(
        amount=100,
        currency="INR",
        payment_method="tok_success",
        reference="payment-2",
        idempotency_key="authorize-2",
    )
    second_id = second_authorization.provider_payment_id
    assert second_id is not None
    voided = provider.void(provider_payment_id=second_id, idempotency_key="void-1")
    assert voided.status == ProviderStatus.VOIDED
    assert provider.void(provider_payment_id=second_id, idempotency_key="void-2").status == ProviderStatus.VOIDED
    void_lookup = provider.lookup(reference="payment-2")
    assert void_lookup is not None and void_lookup.status == ProviderStatus.VOIDED
    with pytest.raises(ProviderError):
        provider.capture(provider_payment_id=second_id, amount=100, idempotency_key="capture-after-void")
    with pytest.raises(ProviderError):
        provider.void(provider_payment_id="missing", idempotency_key="void-missing")


def test_lookup_returns_authorization_by_reference() -> None:
    """Lookup finds successful and timed-out authorizations by reference."""
    provider = MockProvider()
    success = provider.authorize(
        amount=100,
        currency="INR",
        payment_method="tok_success",
        reference="reference-success",
        idempotency_key="authorize-success",
    )
    with pytest.raises(ProviderTimeoutError):
        provider.authorize(
            amount=100,
            currency="INR",
            payment_method="tok_timeout",
            reference="reference-timeout",
            idempotency_key="authorize-timeout",
        )

    success_lookup = provider.lookup(reference="reference-success")
    timeout_lookup = provider.lookup(reference="reference-timeout")

    assert success_lookup is not None and success_lookup.status == ProviderStatus.AUTHORIZED
    assert success_lookup.provider_payment_id == success.provider_payment_id
    assert timeout_lookup is not None and timeout_lookup.status == ProviderStatus.AUTHORIZED
    assert timeout_lookup.provider_payment_id is not None


def test_lookup_returns_declines_and_none_for_lost_or_unknown_requests() -> None:
    """Lookup distinguishes a recorded decline from a request the provider never saw."""
    provider = MockProvider()
    provider.authorize(
        amount=100,
        currency="INR",
        payment_method="tok_decline",
        reference="reference-decline",
        idempotency_key="authorize-decline",
    )
    with pytest.raises(ProviderTimeoutError):
        provider.authorize(
            amount=100,
            currency="INR",
            payment_method="tok_lost",
            reference="reference-lost",
            idempotency_key="authorize-lost",
        )

    declined = provider.lookup(reference="reference-decline")
    assert declined is not None and declined.status == ProviderStatus.DECLINED
    assert declined.failure_code == "card_declined"
    assert declined.failure_message == "Card was declined"
    assert provider.lookup(reference="reference-lost") is None
    assert provider.lookup(reference="not-known") is None


def test_lookup_reflects_capture() -> None:
    """A provider lookup shows a captured status after capture succeeds."""
    provider = MockProvider()
    authorized = provider.authorize(
        amount=100,
        currency="INR",
        payment_method="tok_success",
        reference="reference-capture",
        idempotency_key="authorize-capture",
    )
    assert authorized.provider_payment_id is not None
    provider.capture(
        provider_payment_id=authorized.provider_payment_id,
        amount=100,
        idempotency_key="capture-reference",
    )

    lookup = provider.lookup(reference="reference-capture")

    assert lookup is not None and lookup.status == ProviderStatus.CAPTURED
    assert lookup.provider_payment_id == authorized.provider_payment_id
