"""Shared types for payment provider adapters."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum


class ProviderStatus(str, Enum):
    AUTHORIZED = "AUTHORIZED"
    CAPTURED = "CAPTURED"
    VOIDED = "VOIDED"
    DECLINED = "DECLINED"
    REFUNDED = "REFUNDED"


@dataclass(frozen=True)
class ProviderResult:
    status: ProviderStatus
    provider_payment_id: str | None
    failure_code: str | None = None
    failure_message: str | None = None
    provider_refund_id: str | None = None


class ProviderTimeoutError(Exception):
    """Raised when a provider response is lost and the outcome is unknown.

    A timeout means the provider may or may not have processed the request.
    """


class ProviderError(Exception):
    """Raised for a permanent provider problem, such as an unknown payment id."""


class PaymentProvider(ABC):
    """Interface implemented by payment provider adapters."""

    name: str

    @abstractmethod
    def authorize(
        self,
        *,
        amount: int,
        currency: str,
        payment_method: str,
        reference: str,
        idempotency_key: str,
    ) -> ProviderResult:
        """Authorize a payment method."""

    @abstractmethod
    def capture(
        self, *, provider_payment_id: str, amount: int, idempotency_key: str
    ) -> ProviderResult:
        """Capture an authorized payment."""

    @abstractmethod
    def void(self, *, provider_payment_id: str, idempotency_key: str) -> ProviderResult:
        """Void an authorized payment."""

    @abstractmethod
    def lookup(self, *, reference: str) -> ProviderResult | None:
        """Return the provider record associated with a payment reference.

        None means the provider never saw the request. Only act on that result
        after enough time has passed for any in-flight request to finish.
        """

    @abstractmethod
    def refund(
        self,
        *,
        provider_payment_id: str,
        amount: int,
        reference: str,
        idempotency_key: str,
    ) -> ProviderResult:
        """Refund part or all of a captured provider payment."""
