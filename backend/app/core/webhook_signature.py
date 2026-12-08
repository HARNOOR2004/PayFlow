"""Signing helpers for provider webhook requests."""

import hashlib
import hmac
import time


class WebhookSignatureError(Exception):
    """Raised when a webhook signature cannot be trusted."""


def sign_payload(secret: str, body: bytes, timestamp: int) -> str:
    """Sign the timestamp and exact request bytes for a webhook."""
    signed_content = str(timestamp).encode() + b"." + body
    digest = hmac.new(secret.encode(), signed_content, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def verify_signature(
    secret: str,
    body: bytes,
    header: str | None,
    tolerance_seconds: int,
    now: int | None = None,
) -> None:
    """Check the timestamp and HMAC before the request body is parsed."""
    if not header:
        raise WebhookSignatureError("missing signature")

    parts: dict[str, str] = {}
    for item in header.split(","):
        name, separator, value = item.strip().partition("=")
        if not separator or not name or not value or name in parts:
            raise WebhookSignatureError("malformed signature")
        parts[name] = value
    if set(parts) != {"t", "v1"}:
        raise WebhookSignatureError("malformed signature")

    try:
        timestamp = int(parts["t"])
        supplied_digest = parts["v1"]
    except (ValueError, TypeError) as exc:
        raise WebhookSignatureError("malformed signature") from exc

    current_time = int(time.time()) if now is None else now
    if abs(current_time - timestamp) > tolerance_seconds:
        raise WebhookSignatureError("expired signature")

    # Signing the timestamp prevents a valid body signature from being replayed later.
    # Check the raw bytes first so JSON reformatting cannot change what was signed.
    expected = sign_payload(secret, body, timestamp).partition("v1=")[2]
    if not hmac.compare_digest(expected, supplied_digest):
        raise WebhookSignatureError("invalid signature")
