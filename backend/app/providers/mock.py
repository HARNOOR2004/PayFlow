"""Deterministic in-memory provider for local use and tests."""

from threading import Lock
from uuid import uuid4

from app.providers.base import (
    PaymentProvider,
    ProviderError,
    ProviderResult,
    ProviderStatus,
    ProviderTimeoutError,
)


class MockProvider(PaymentProvider):
    name = "mock"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self._payments: dict[str, ProviderStatus] = {}
        self._results: dict[str, ProviderResult] = {}
        self._lock = Lock()

    def authorize(
        self,
        *,
        amount: int,
        currency: str,
        payment_method: str,
        reference: str,
        idempotency_key: str,
    ) -> ProviderResult:
        """Return a stable result for one authorization key."""
        del amount, currency, reference
        with self._lock:
            self.calls.append(("authorize", idempotency_key))
            stored = self._results.get(idempotency_key)
            if stored is not None:
                return stored

            if payment_method == "tok_success" or payment_method == "tok_timeout":
                provider_payment_id = f"mock_pay_{uuid4().hex}"
                result = ProviderResult(ProviderStatus.AUTHORIZED, provider_payment_id)
                self._payments[provider_payment_id] = ProviderStatus.AUTHORIZED
            elif payment_method == "tok_decline":
                result = ProviderResult(
                    ProviderStatus.DECLINED,
                    None,
                    failure_code="card_declined",
                    failure_message="Card was declined",
                )
            else:
                result = ProviderResult(
                    ProviderStatus.DECLINED,
                    None,
                    failure_code="invalid_payment_method",
                    failure_message="Payment method is invalid",
                )

            self._results[idempotency_key] = result
            if payment_method == "tok_timeout":
                raise ProviderTimeoutError("Provider response timed out")
            return result

    def capture(
        self, *, provider_payment_id: str, amount: int, idempotency_key: str
    ) -> ProviderResult:
        """Capture a payment once and replay results by key."""
        del amount
        with self._lock:
            self.calls.append(("capture", idempotency_key))
            stored = self._results.get(idempotency_key)
            if stored is not None:
                return stored
            current = self._payments.get(provider_payment_id)
            if current is None:
                raise ProviderError("Unknown provider payment id")
            if current == ProviderStatus.VOIDED:
                raise ProviderError("Cannot capture a voided payment")
            self._payments[provider_payment_id] = ProviderStatus.CAPTURED
            result = ProviderResult(ProviderStatus.CAPTURED, provider_payment_id)
            self._results[idempotency_key] = result
            return result

    def void(self, *, provider_payment_id: str, idempotency_key: str) -> ProviderResult:
        """Void an authorization once and replay results by key."""
        with self._lock:
            self.calls.append(("void", idempotency_key))
            stored = self._results.get(idempotency_key)
            if stored is not None:
                return stored
            current = self._payments.get(provider_payment_id)
            if current is None:
                raise ProviderError("Unknown provider payment id")
            if current == ProviderStatus.CAPTURED:
                raise ProviderError("Cannot void a captured payment")
            self._payments[provider_payment_id] = ProviderStatus.VOIDED
            result = ProviderResult(ProviderStatus.VOIDED, provider_payment_id)
            self._results[idempotency_key] = result
            return result
