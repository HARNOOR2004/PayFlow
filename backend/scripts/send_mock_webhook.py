"""Send a signed test webhook to a running PayFlow server."""

import argparse
import json
import sys
import time
import uuid
from pathlib import Path
from uuid import UUID

import httpx

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import get_settings
from app.core.webhook_signature import sign_payload


EVENT_TYPES = (
    "payment.authorized",
    "payment.declined",
    "payment.captured",
    "payment.voided",
    "refund.succeeded",
    "refund.failed",
)


def main() -> None:
    """Parse command options, sign the event, and post it."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payment-id", required=True)
    parser.add_argument("--type", required=True, choices=EVENT_TYPES)
    parser.add_argument("--provider-payment-id")
    parser.add_argument("--refund-id")
    parser.add_argument("--event-id", default=f"evt_{uuid.uuid4().hex}")
    parser.add_argument("--url", default="http://127.0.0.1:8000/webhooks/mock")
    args = parser.parse_args()

    is_refund = args.type.startswith("refund.")
    if is_refund and args.refund_id is None:
        parser.error("--refund-id is required for refund events")
    if not is_refund and args.refund_id is not None:
        parser.error("--refund-id is only used with refund events")

    reference = args.refund_id if is_refund else args.payment_id
    provider_payment_id = args.provider_payment_id
    if args.type == "payment.authorized" and provider_payment_id is None:
        provider_payment_id = f"mock_pay_{UUID(args.payment_id).hex}"

    payload = {
        "event_id": args.event_id,
        "type": args.type,
        "reference": reference,
        "provider_payment_id": provider_payment_id,
    }
    body = json.dumps(payload, separators=(",", ":")).encode()
    timestamp = int(time.time())
    signature = sign_payload(get_settings().WEBHOOK_SECRET, body, timestamp)
    response = httpx.post(
        args.url,
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-PayFlow-Signature": signature,
        },
        timeout=10.0,
    )
    print(f"event_id: {args.event_id}")
    print(f"status: {response.status_code}")
    print(response.text)


if __name__ == "__main__":
    main()
