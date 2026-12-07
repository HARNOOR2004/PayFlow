"""Helpers and result types for idempotent payment requests."""

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from app.schemas.payment import PaymentCreate


def hash_request(data: PaymentCreate) -> str:
    """Hash a stable representation of a validated payment payload."""
    # Hash validated fields so accepted payloads stay stable across raw JSON formatting and aliases.
    canonical_json = json.dumps(
        data.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


class IdempotencyKeyReuseError(Exception):
    """Raised when a key is reused for a different request."""


class IdempotencyInProgressError(Exception):
    """Raised when a key has an unfinished request."""


@dataclass(frozen=True)
class IdempotentPaymentResult:
    status_code: int
    body: dict[str, Any]
    replayed: bool
