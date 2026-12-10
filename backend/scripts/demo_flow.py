"""Run a payment, webhook, ledger, and refund demo against PayFlow."""

import argparse
import json
import re
import sys
import time
import uuid
from typing import Any

import httpx

from app.core.config import get_settings
from app.core.webhook_signature import sign_payload


def print_step(number: int, message: str) -> None:
    """Print a numbered heading for the demo output."""
    print(f"\n{number}. {message}")


def show_response(
    label: str,
    response: httpx.Response,
    fields: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Print a response status and selected JSON values without credentials."""
    try:
        body = response.json()
    except ValueError:
        body = {"body": response.text}
    selected = {key: body.get(key) for key in fields if key in body}
    if "Idempotent-Replayed" in response.headers:
        selected["Idempotent-Replayed"] = response.headers["Idempotent-Replayed"]
    if response.status_code >= 400:
        selected["detail"] = body.get("detail")
    print(f"{label}: HTTP {response.status_code} {json.dumps(selected, ensure_ascii=False)}")
    return body


def signed_webhook(
    client: httpx.Client,
    event: dict[str, object],
    *,
    secret: str,
    tamper: bool = False,
) -> httpx.Response:
    """Post a webhook with an HMAC over its exact request bytes."""
    body = json.dumps(event, separators=(",", ":")).encode()
    timestamp = int(time.time())
    signature = sign_payload(secret, body, timestamp)
    if tamper:
        signature = f"t={timestamp},v1={'0' * 64}"
    return client.post(
        "/webhooks/mock",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-PayFlow-Signature": signature,
        },
    )


def recover_with_sync(
    client: httpx.Client,
    payment_id: str,
    auth: dict[str, str],
    minimum_age_seconds: int,
) -> httpx.Response:
    """Use the opt-in sync path, waiting until the configured age is reached."""
    print(
        "Optional sync path selected. The default minimum age is 60 seconds; "
        f"this server is configured for {minimum_age_seconds} seconds."
    )
    response = client.post(f"/payments/{payment_id}/sync", headers=auth)
    if response.status_code == 409:
        match = re.search(r"wait (\d+) seconds", response.json().get("detail", ""))
        wait_seconds = int(match.group(1)) if match else minimum_age_seconds
        print(f"Sync is too early; waiting {wait_seconds + 1} seconds.")
        time.sleep(wait_seconds + 1)
        response = client.post(f"/payments/{payment_id}/sync", headers=auth)
    return response


def main() -> int:
    """Run the documented HTTP demo against an already-running server."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument(
        "--with-sync",
        action="store_true",
        help="Use provider lookup for Payment A authorization (waits for its age threshold).",
    )
    args = parser.parse_args()
    base_url = args.base_url.rstrip("/")

    try:
        with httpx.Client(base_url=base_url, timeout=10.0) as health_client:
            health = health_client.get("/health")
            health.raise_for_status()
    except httpx.HTTPError as exc:
        print(
            f"PayFlow is not reachable at {base_url}. Start uvicorn first ({type(exc).__name__}).",
            file=sys.stderr,
        )
        return 1

    settings = get_settings()
    nonce = uuid.uuid4().hex
    payment_a_body: dict[str, object] = {
        "order_id": f"demo-webhook-{nonce}",
        "amount": 200_000,
        "currency": "INR",
    }
    payment_b_body: dict[str, object] = {
        "order_id": f"demo-refund-{nonce}",
        "amount": 200_000,
        "currency": "INR",
    }

    try:
        with httpx.Client(base_url=base_url, timeout=10.0) as client:
            print_step(1, "Sign up a fresh merchant")
            signup = client.post(
                "/merchants",
                json={"name": "PayFlow Demo", "email": f"demo-{nonce}@example.com"},
            )
            show_response("Merchant signup", signup, ("id", "name"))
            if signup.status_code != 201:
                return 1
            merchant = signup.json()
            auth = {"Authorization": f"Bearer {merchant['api_key']}"}

            print_step(2, "Create Payment A for 200000 paise")
            payment_a_headers = {
                **auth,
                "Idempotency-Key": f"demo-payment-a-{nonce}",
            }
            created_a = client.post(
                "/payments", headers=payment_a_headers, json=payment_a_body
            )
            payment_a = show_response(
                "Payment A creation", created_a, ("id", "amount", "currency", "status")
            )
            if created_a.status_code != 201:
                return 1
            payment_a_id = payment_a["id"]
            print(f"Payment A id: {payment_a_id}")

            print_step(3, "Replay Payment A with the same key and body")
            replay = client.post(
                "/payments", headers=payment_a_headers, json=payment_a_body
            )
            replay_body = show_response("Payment A replay", replay, ("id", "status"))
            if replay_body.get("id") != payment_a_id:
                print("The replay did not return Payment A's id.", file=sys.stderr)
                return 1

            print_step(4, "Reuse Payment A's key with a different amount")
            changed = client.post(
                "/payments",
                headers=payment_a_headers,
                json={**payment_a_body, "amount": 200_001},
            )
            show_response("Payment A changed-body request", changed)

            print_step(5, "Process Payment A with tok_timeout")
            pending = client.post(
                f"/payments/{payment_a_id}/process",
                headers=auth,
                json={"payment_method": "tok_timeout"},
            )
            pending_body = show_response(
                "Payment A authorization", pending, ("id", "status")
            )
            if pending.status_code != 202 or pending_body.get("status") != "PENDING":
                print("Expected Payment A to remain PENDING after timeout.", file=sys.stderr)
                return 1

            print_step(6, "Authorize Payment A and confirm it with signed webhooks")
            if args.with_sync:
                synced = recover_with_sync(
                    client,
                    payment_a_id,
                    auth,
                    settings.PENDING_SYNC_MIN_AGE_SECONDS,
                )
                sync_body = show_response(
                    "Payment A provider lookup", synced, ("id", "status")
                )
                if synced.status_code != 200 or sync_body.get("status") != "AUTHORIZED":
                    print("Payment A sync did not recover authorization.", file=sys.stderr)
                    return 1

            authorized_event = {
                "event_id": f"evt-authorized-{nonce}",
                "type": "payment.authorized",
                "reference": payment_a_id,
                "provider_payment_id": f"mock_demo_{uuid.uuid4().hex}",
            }
            auth_event_response = signed_webhook(
                client, authorized_event, secret=settings.WEBHOOK_SECRET
            )
            auth_event_body = show_response(
                "Payment A authorization webhook", auth_event_response, ("status",)
            )
            expected_auth_outcome = "ignored" if args.with_sync else "processed"
            if (
                auth_event_response.status_code != 200
                or auth_event_body.get("status") != expected_auth_outcome
            ):
                print("Payment A authorization webhook had an unexpected result.", file=sys.stderr)
                return 1

            payment_a_read = client.get(f"/payments/{payment_a_id}", headers=auth)
            payment_a_read_body = show_response(
                "Payment A after authorization", payment_a_read, ("id", "status")
            )
            if payment_a_read_body.get("status") != "AUTHORIZED":
                print("Payment A is not AUTHORIZED after recovery.", file=sys.stderr)
                return 1

            repeated_auth = signed_webhook(
                client, authorized_event, secret=settings.WEBHOOK_SECRET
            )
            repeated_auth_body = show_response(
                "Payment A repeated authorization event", repeated_auth, ("status",)
            )
            if repeated_auth_body.get("status") != "duplicate":
                print("The repeated authorization event was not deduplicated.", file=sys.stderr)
                return 1

            forged_event = signed_webhook(
                client,
                {**authorized_event, "event_id": f"evt-forged-{nonce}"},
                secret=settings.WEBHOOK_SECRET,
                tamper=True,
            )
            show_response("Payment A wrong-signature webhook", forged_event)
            if forged_event.status_code != 401:
                print("The wrong-signature webhook was not rejected.", file=sys.stderr)
                return 1

            print_step(7, "Confirm Payment A capture through a signed webhook")
            print("The provider confirmed the capture; the webhook closes it.")
            captured_event = {
                "event_id": f"evt-captured-{nonce}",
                "type": "payment.captured",
                "reference": payment_a_id,
                "provider_payment_id": None,
            }
            capture_event_response = signed_webhook(
                client, captured_event, secret=settings.WEBHOOK_SECRET
            )
            capture_event_body = show_response(
                "Payment A capture webhook", capture_event_response, ("status",)
            )
            if (
                capture_event_response.status_code != 200
                or capture_event_body.get("status") != "processed"
            ):
                print("Payment A capture webhook was not processed.", file=sys.stderr)
                return 1
            payment_a_read = client.get(f"/payments/{payment_a_id}", headers=auth)
            payment_a_read_body = show_response(
                "Payment A after capture webhook", payment_a_read, ("id", "status")
            )
            if payment_a_read_body.get("status") != "CAPTURED":
                print("Payment A is not CAPTURED after its webhook.", file=sys.stderr)
                return 1

            print_step(8, "Read Payment A ledger entries and merchant balance")
            ledger_a = client.get(f"/payments/{payment_a_id}/ledger", headers=auth)
            entries_a = ledger_a.json()
            print(f"Payment A ledger: HTTP {ledger_a.status_code}")
            for entry in entries_a:
                print(
                    f"  {entry['direction']} {entry['account_type']} "
                    f"{entry['amount']} {entry['currency']}"
                )
            balance = client.get("/ledger/balance", headers=auth)
            print(f"Merchant balance: HTTP {balance.status_code} {json.dumps(balance.json())}")

            print_step(9, "Create Payment B for the refund examples")
            payment_b_headers = {
                **auth,
                "Idempotency-Key": f"demo-payment-b-{nonce}",
            }
            created_b = client.post(
                "/payments", headers=payment_b_headers, json=payment_b_body
            )
            payment_b = show_response(
                "Payment B creation", created_b, ("id", "amount", "currency", "status")
            )
            if created_b.status_code != 201:
                return 1
            payment_b_id = payment_b["id"]
            print(f"Payment B id: {payment_b_id}")

            print_step(10, "Authorize and capture Payment B through the API")
            process_b = client.post(
                f"/payments/{payment_b_id}/process",
                headers=auth,
                json={"payment_method": "tok_success"},
            )
            process_b_body = show_response(
                "Payment B authorization", process_b, ("id", "status")
            )
            if process_b_body.get("status") != "AUTHORIZED":
                print("Payment B did not become AUTHORIZED.", file=sys.stderr)
                return 1
            capture_b = client.post(f"/payments/{payment_b_id}/capture", headers=auth)
            capture_b_body = show_response(
                "Payment B API capture", capture_b, ("id", "status")
            )
            if capture_b_body.get("status") != "CAPTURED":
                print("Payment B did not become CAPTURED.", file=sys.stderr)
                return 1

            print_step(11, "Refund Payment B by 50000, then demonstrate the remaining limit")
            refund = client.post(
                f"/payments/{payment_b_id}/refunds",
                headers={**auth, "Idempotency-Key": f"demo-refund-{nonce}"},
                json={"amount": 50_000},
            )
            show_response("Payment B partial refund", refund, ("id", "amount", "status"))
            if refund.status_code != 201:
                print("Payment B refund did not succeed.", file=sys.stderr)
                return 1
            over_refund = client.post(
                f"/payments/{payment_b_id}/refunds",
                headers={**auth, "Idempotency-Key": f"demo-over-refund-{nonce}"},
                json={"amount": 200_000},
            )
            show_response("Payment B over-refund attempt", over_refund)

            print_step(12, "Read Payment B event history and final merchant balance")
            events_b = client.get(f"/payments/{payment_b_id}/events", headers=auth)
            print(f"Payment B events: HTTP {events_b.status_code}")
            for event in events_b.json():
                print(f"  {event['new_status']}: {event['reason']}")
            final_balance = client.get("/ledger/balance", headers=auth)
            print(
                "Final merchant balance: "
                f"HTTP {final_balance.status_code} {json.dumps(final_balance.json())}"
            )
            return 0
    except httpx.HTTPError as exc:
        print(f"The demo request failed ({type(exc).__name__}).", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
