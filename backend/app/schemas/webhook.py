"""Validated mock-provider webhook payloads."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class MockWebhookEvent(BaseModel):
    """Payload shape accepted from the mock provider."""

    event_id: str = Field(min_length=1, max_length=255)
    type: Literal[
        "payment.authorized",
        "payment.declined",
        "payment.captured",
        "payment.voided",
        "refund.succeeded",
        "refund.failed",
    ]
    reference: UUID
    provider_payment_id: str | None = None
    # For refund events, reference is the PayFlow refund id.
    provider_refund_id: str | None = None

    model_config = ConfigDict(extra="ignore")

    @model_validator(mode="after")
    def require_authorization_id(self) -> "MockWebhookEvent":
        """Require the provider's ID when reporting an authorization."""
        if self.type == "payment.authorized" and not self.provider_payment_id:
            raise ValueError("provider_payment_id is required for authorization")
        return self
