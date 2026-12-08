"""Deterministic in-memory provider for local use and tests."""

from dataclasses import dataclass
from threading import Lock
from uuid import uuid4

from app.providers.base import (
    PaymentProvider,
    ProviderError,
    ProviderResult,
    ProviderStatus,
    ProviderTimeoutError,
)


@dataclass
class _InternalPayment:
    status: ProviderStatus
    provider_payment_id: str | None
    failure_code: str | None = None
    failure_message: str | None = None


class MockProvider(PaymentProvider):
    name = "mock"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self._payments: dict[str, ProviderStatus] = {}
        self._results: dict[str, ProviderResult] = {}
        self._references: dict[str, _InternalPayment] = {}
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
        del amount, currency
        with self._lock:
            self.calls.append(("authorize", idempotency_key))
            stored = self._results.get(idempotency_key)
            if stored is not None:
                return stored

            if payment_method == "tok_lost":
                raise ProviderTimeoutError("Provider request did not arrive")
            if payment_method == "tok_success" or payment_method == "tok_timeout":
                provider_payment_id = f"mock_pay_{uuid4().hex}"
                result = ProviderResult(ProviderStatus.AUTHORIZED, provider_payment_id)
                self._payments[provider_payment_id] = ProviderStatus.AUTHORIZED
                self._references[reference] = _InternalPayment(
                    ProviderStatus.AUTHORIZED, provider_payment_id
                )
            elif payment_method == "tok_decline":
                result = ProviderResult(
                    ProviderStatus.DECLINED,
                    None,
                    failure_code="card_declined",
                    failure_message="Card was declined",
                )
                self._references[reference] = _InternalPayment(
                    result.status, None, result.failure_code, result.failure_message
                )
            else:
                result = ProviderResult(
                    ProviderStatus.DECLINED,
                    None,
                    failure_code="invalid_payment_method",
                    failure_message="Payment method is invalid",
                )
                self._references[reference] = _InternalPayment(
                    result.status, None, result.failure_code, result.failure_message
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
            for record in self._references.values():
                if record.provider_payment_id == provider_payment_id:
                    record.status = ProviderStatus.CAPTURED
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
            for record in self._references.values():
                if record.provider_payment_id == provider_payment_id:
                    record.status = ProviderStatus.VOIDED
            return result

    def lookup(self, *, reference: str) -> ProviderResult | None:
        """Return the latest provider result for a payment reference."""
        with self._lock:
            self.calls.append(("lookup", reference))
            record = self._references.get(reference)
            if record is None:
                return None
            return ProviderResult(
                record.status,
                record.provider_payment_id,
                record.failure_code,
                record.failure_message,
            )
