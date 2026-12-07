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
    result = MockProvider().authorize(
        amount=100,
        currency="INR",
        payment_method=token,
        reference="payment-1",
        idempotency_key="authorize-1",
    )

    assert result.status == ProviderStatus.DECLINED
    assert result.failure_code == failure_code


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
    with pytest.raises(ProviderError):
        provider.capture(provider_payment_id=second_id, amount=100, idempotency_key="capture-after-void")
    with pytest.raises(ProviderError):
        provider.void(provider_payment_id="missing", idempotency_key="void-missing")
