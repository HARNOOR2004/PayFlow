"""Pure unit tests for webhook request signing."""

import pytest

from app.core.webhook_signature import (
    WebhookSignatureError,
    sign_payload,
    verify_signature,
)


def test_valid_signature_passes() -> None:
    body = b'{"event_id":"evt_1"}'
    signature = sign_payload("secret", body, 1000)

    assert verify_signature("secret", body, signature, 300, now=1000) is None


def test_wrong_secret_fails_signature() -> None:
    body = b"{}"
    signature = sign_payload("secret", body, 1000)

    with pytest.raises(WebhookSignatureError):
        verify_signature("wrong", body, signature, 300, now=1000)


@pytest.mark.parametrize(
    ("secret", "body", "header", "tolerance", "now"),
    [
        ("secret", b"{ }", None, 300, 1000),
        ("secret", b"{}", "bad-header", 300, 1000),
        ("secret", b"{}", "t=1,v1=" + "0" * 64, 300, 1000),
        ("secret", b"{}", "t=2000,v1=" + "0" * 64, 300, 1000),
    ],
)
def test_invalid_signature_cases_fail(
    secret: str, body: bytes, header: str | None, tolerance: int, now: int
) -> None:
    with pytest.raises(WebhookSignatureError):
        verify_signature(secret, body, header, tolerance, now=now)


def test_changing_header_timestamp_invalidates_signature() -> None:
    body = b"{}"
    signature = sign_payload("secret", body, 1000)

    with pytest.raises(WebhookSignatureError):
        verify_signature("secret", body, signature.replace("t=1000", "t=1001"), 300, now=1000)


def test_tampered_body_fails_signature() -> None:
    signature = sign_payload("secret", b"{}", 1000)

    with pytest.raises(WebhookSignatureError):
        verify_signature("secret", b"{ }", signature, 300, now=1000)
