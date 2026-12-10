# PayFlow

[![CI](https://github.com/OWNER/REPO/actions/workflows/ci.yml/badge.svg)](https://github.com/OWNER/REPO/actions/workflows/ci.yml)

PayFlow is a learning-oriented payment processing backend built with FastAPI, PostgreSQL, SQLAlchemy 2.x, and Alembic. It models merchant-scoped payments, provider authorization and capture, idempotent requests, signed webhook delivery, refunds, and an append-only double-entry ledger. The included provider is an in-memory mock; no real payment service is connected.

## What it does

- Signs up merchants and authenticates them with generated bearer API keys; only SHA-256 hashes are stored.
- Creates INR payments with request idempotency, payment event history, and merchant-scoped customer association.
- Processes, captures, cancels, and syncs payments through a provider interface and a deterministic mock provider.
- Posts balanced capture and refund entries atomically with the corresponding state change.
- Accepts timestamped HMAC-signed payment and refund webhooks and deduplicates provider event IDs in PostgreSQL.
- Reserves pending refund amounts and serializes refund creation per payment to prevent over-refunding.

## Architecture

```mermaid
flowchart LR
    merchant[Client or merchant] -->|API key requests| api[FastAPI application]
    api <--> db[(PostgreSQL)]
    api --> adapter[PaymentProvider interface]
    adapter --> mock[MockProvider]
    mock -->|signed webhook event| api
    api -->|persist event and apply guarded transition| db
```

```mermaid
stateDiagram-v2
    [*] --> CREATED
    CREATED --> PENDING
    CREATED --> CANCELLED
    CREATED --> FAILED
    PENDING --> AUTHORIZED
    PENDING --> FAILED
    PENDING --> CANCELLED
    AUTHORIZED --> CAPTURED
    AUTHORIZED --> CANCELLED
    AUTHORIZED --> FAILED
    CAPTURED --> [*]
    FAILED --> [*]
    CANCELLED --> [*]
```

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> SUCCEEDED
    PENDING --> FAILED
    SUCCEEDED --> [*]
    FAILED --> [*]
```

### Create, authorize, capture, and post ledger entries

```mermaid
sequenceDiagram
    participant C as Client
    participant A as FastAPI
    participant D as PostgreSQL
    participant P as MockProvider
    C->>A: POST /payments with Idempotency-Key
    A->>D: Claim key, insert payment and CREATED event
    D-->>A: Commit and return payment
    C->>A: POST /payments/{id}/process
    A->>D: Commit PENDING before provider request
    A->>P: authorize with provider idempotency key
    P-->>A: AUTHORIZED
    A->>D: CAS to AUTHORIZED and add payment event
    C->>A: POST /payments/{id}/capture
    A->>P: capture outside database transaction
    P-->>A: CAPTURED
    A->>D: CAS status, append event and two ledger entries
    D-->>A: Commit balanced ledger transaction
```

### Recover an unknown authorization outcome

```mermaid
sequenceDiagram
    participant C as Client
    participant A as FastAPI
    participant P as MockProvider
    participant D as PostgreSQL
    C->>A: POST /payments/{id}/process
    A->>D: Commit PENDING
    A->>P: authorize
    P--xA: Response times out
    A-->>C: 202 PENDING; outcome unknown
    alt Provider delivers a signed event
        P->>A: POST /webhooks/mock with signed payment event
        A->>D: Persist event, CAS payment, commit result
    else Merchant requests sync after the age threshold
        C->>A: POST /payments/{id}/sync
        A->>P: lookup(reference)
        P-->>A: Current provider record
        A->>D: CAS payment and append event
    end
```

## Engineering problems solved

| Problem | How it is handled | Where in code | Test that proves it |
|---|---|---|---|
| Double-click or duplicate payment request | Merchant-scoped `Idempotency-Key` claim and stored response replay | `app/services/payments.py:create_payment_idempotent` | `tests/test_idempotency.py::test_same_key_and_body_replays_once` |
| Same key with a different body | Canonical validated-payload hash comparison | `app/services/idempotency.py:hash_request` | `tests/test_idempotency.py::test_same_key_with_different_amount_is_rejected` |
| Concurrent identical payment requests | PostgreSQL `INSERT ... ON CONFLICT DO NOTHING` claim | `app/services/payments.py:create_payment_idempotent` | `tests/test_idempotency_concurrency.py::test_concurrent_same_key_creates_one_payment` |
| Invalid payment state transition | Explicit payment transition table | `app/services/payment_state.py:can_transition` | `tests/test_payment_transitions.py::test_invalid_transition_changes_nothing` |
| Two workers updating one payment | Status compare-and-swap update and version increment | `app/services/payments.py:transition_payment` | `tests/test_payment_transitions.py::test_concurrent_transitions_write_only_one_event` |
| Provider timeout during authorization | Keep the payment `PENDING`; resolve later through lookup or webhook | `app/services/payment_processing.py:process_payment` | `tests/test_payment_processing.py::test_process_timeout_leaves_payment_pending` |
| Provider outcome arrives after request or DB update is lost | Authorization sync uses provider lookup; provider webhooks can apply guarded transitions | `app/services/payment_processing.py:sync_payment`, `app/services/webhooks.py:handle_webhook` | `tests/test_payment_sync.py::test_sync_recovers_timeout_authorization_then_capture_works`; `tests/test_webhooks.py::test_authorized_webhook_completes_timeout_payment` |
| Duplicate webhooks | Unique provider/event key and terminal-event replay response | `app/services/webhooks.py:handle_webhook` | `tests/test_webhooks.py::test_repeated_delivery_is_deduplicated_without_more_payment_events` |
| Forged or replayed webhooks | HMAC over raw body plus timestamp tolerance; constant-time digest comparison | `app/core/webhook_signature.py:verify_signature` | `tests/test_webhook_signature.py::test_wrong_secret_fails_signature`; `tests/test_webhook_signature.py::test_changing_header_timestamp_invalidates_signature` |
| Out-of-order webhook delivery | Decision table stores retryable events as `FAILED` and returns HTTP 409 | `app/services/webhooks.py:_decision` | `tests/test_webhooks.py::test_out_of_order_capture_can_be_retried_after_authorization` |
| Unbalanced or edited ledger entries | Deferred PostgreSQL balance trigger; row-level UPDATE and DELETE triggers reject mutation | `app/db/ledger_sql.py` | `tests/test_ledger_db_constraints.py::test_unbalanced_ledger_transaction_fails_at_commit`; `tests/test_ledger_db_constraints.py::test_ledger_rows_cannot_be_updated_or_deleted` |
| Payment status changes without its capture ledger entries | Capture transition, event, and ledger inserts share one DB transaction | `app/services/payments.py:transition_payment` | `tests/test_ledger.py::test_ledger_hook_failure_rolls_back_capture_and_event` |
| Over-refunding under concurrency | Lock payment row, count pending/succeeded reservations, then commit a refund reservation | `app/services/refunds.py:create_refund` | `tests/test_refund_concurrency.py::test_concurrent_different_keys_cannot_over_refund` |
| One merchant reading another merchant’s data | Queries include the authenticated merchant ID | `app/api/routes/refunds.py`, `app/services/ledger.py` | `tests/test_refunds.py::test_refund_routes_are_merchant_scoped_and_list_newest_first` |
| Secrets and payment tokens being persisted or logged | API keys are stored as hashes; webhook signature is not persisted; payment tokens are transient inputs | `app/core/security.py`, `app/api/routes/webhooks.py` | `tests/test_merchants.py::test_signup_returns_key_once_and_stores_only_hash`; `tests/test_payment_processing.py::test_payment_method_is_not_persisted`; `tests/test_webhooks.py::test_signature_and_secret_are_not_stored_or_logged` |

## Data model

As of this code snapshot, SQLAlchemy metadata contains **9 tables**:

| Table | Purpose |
|---|---|
| `merchants` | Merchant profile and unique API-key hash. |
| `customers` | Customer records owned by a merchant. |
| `payments` | Payment amount, state, provider reference, and request metadata. |
| `payment_events` | Append-only application history of payment status changes. |
| `idempotency_keys` | Payment creation request hash and saved response for replay. |
| `ledger_transactions` | Capture or refund ledger grouping and unique reference. |
| `ledger_entries` | Debit and credit rows, guarded by PostgreSQL checks and triggers. |
| `webhook_events` | Provider event payload, deduplication key, status, and processing detail. |
| `refunds` | Reserved refund amount, provider result, and refund state. |

The test fixture currently collects **158 tests** (`python -m pytest --collect-only -q`); this is a repository snapshot count and changes when tests change.

## API overview

As of this code snapshot, the OpenAPI schema describes **20 operations**. “Merchant key” means `Authorization: Bearer <api-key>`; payment and refund creation also require an `Idempotency-Key` header. The webhook route uses its HMAC signature instead of a merchant key.

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/merchants` | Public | Create merchant and return its API key once. |
| GET | `/merchants/me` | Merchant key | Read the current merchant. |
| POST | `/customers` | Merchant key | Create a merchant-owned customer. |
| GET | `/customers/{customer_id}` | Merchant key | Read an owned customer. |
| POST | `/payments` | Merchant key + idempotency key | Create a payment or replay the saved response. |
| GET | `/payments` | Merchant key | List merchant payments with pagination and optional status filter. |
| GET | `/payments/{payment_id}` | Merchant key | Read an owned payment. |
| GET | `/payments/{payment_id}/events` | Merchant key | Read the payment status history. |
| POST | `/payments/{payment_id}/process` | Merchant key | Request provider authorization. |
| POST | `/payments/{payment_id}/capture` | Merchant key | Capture an authorized payment and post ledger entries. |
| POST | `/payments/{payment_id}/cancel` | Merchant key | Cancel a created payment or void its authorization. |
| POST | `/payments/{payment_id}/sync` | Merchant key | Resolve an old pending authorization through provider lookup. |
| GET | `/payments/{payment_id}/ledger` | Merchant key | Read entries for an owned payment. |
| GET | `/ledger/balance` | Merchant key | Compute merchant payable balance by currency. |
| POST | `/payments/{payment_id}/refunds` | Merchant key + idempotency key | Reserve and process a full or partial refund. |
| GET | `/payments/{payment_id}/refunds` | Merchant key | List an owned payment’s refunds, newest first. |
| GET | `/refunds/{refund_id}` | Merchant key | Read an owned refund. |
| POST | `/webhooks/mock` | Signed webhook | Verify and process a mock provider event. |
| GET | `/health` | Public | Check that the API process responds. |
| GET | `/health/db` | Public | Check the database connection. |

## Getting started

Prerequisites: Python 3.14, Docker Compose, and a terminal. Commands for pytest, Alembic, and Uvicorn below must run from `backend/`.

From the repository root, start PostgreSQL. The API service has the `app` profile, so the plain command starts only the database:

```powershell
docker compose up -d
```

Create the test database once:

```powershell
docker exec -it payflow_db psql -U payflow -d payflow -c "CREATE DATABASE payflow_test;"
```

Then configure and run the backend:

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
.\.venv\Scripts\alembic.exe upgrade head
python -m uvicorn app.main:app --reload
```

Open <http://127.0.0.1:8000/docs>. Run the test suite in another terminal from `backend/`:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

The tests assert that they use the database named `payflow_test`. To start both PostgreSQL and the API container instead, run this from the repository root:

```powershell
docker compose --profile app up --build
```

The API container applies Alembic migrations at startup. The Compose API service overrides `DATABASE_URL` to use the `db` service hostname.

## Demo

Start Uvicorn from `backend/`, then run in another `backend/` terminal:

```powershell
python -m scripts.demo_flow
```

The script prints numbered steps, labels the two payments, and does not print the merchant API key or webhook signature. By default it processes Payment A with `tok_timeout`, then applies a signed authorization webhook and a signed capture webhook; the capture webhook completes the payment and posts its ledger entries. Payment B is authorized and captured through the API, then used for the refund examples and event history. `--base-url` can point it to a different server:

```powershell
python -m scripts.demo_flow --base-url http://127.0.0.1:8000
```

The default demo does not call `/sync` and does not wait for the sync age threshold. To demonstrate lookup recovery instead, pass `--with-sync`; the script prints the configured wait threshold and waits if the payment is too recent. The default `PENDING_SYNC_MIN_AGE_SECONDS` is 60 seconds:

```powershell
python -m scripts.demo_flow --with-sync
```

The authorization webhook demo uses a provider payment ID supplied by the signed event, as an external provider would. The API returns Payment A to `AUTHORIZED`; its capture webhook then closes the payment and posts the ledger entries. The separate Payment B path uses the mock provider’s API calls for authorization and capture before demonstrating refunds.

To send a signed event manually, use `scripts.send_mock_webhook` from `backend/`:

```powershell
python -m scripts.send_mock_webhook --payment-id <payment-id> --type payment.authorized --provider-payment-id <provider-payment-id>
python -m scripts.send_mock_webhook --payment-id <payment-id> --type refund.succeeded --refund-id <refund-id>
```

## Design decisions and trade-offs

- **Integer paise:** Payment and ledger amounts use integer `BigInteger` values. INR requests are represented without floating-point rounding; no balance is stored in a mutable column.
- **SHA-256 API-key hashes:** Signup generates a high-entropy random API key and stores its deterministic SHA-256 digest. The plaintext key is returned once so a presented key can be hashed and looked up directly.
- **Provider calls outside DB transactions:** Network calls can take an unknown amount of time. Services commit state before the call and release database transactions while waiting.
- **Commit `PENDING` first:** A payment becomes `PENDING` before authorization starts, so another request cannot start another authorization while the provider call is outstanding.
- **CAS for state changes, row lock for refund sums:** Payment and refund status changes compare the expected status in one update. Refund allowance spans multiple refund rows, so `create_refund` locks the parent payment while it sums and reserves amounts.
- **Database ledger triggers:** PostgreSQL checks that each inserted ledger transaction has at least two entries and matching debit/credit totals at commit. Row triggers reject ledger row updates and deletes.
- **Effectively-once, not exactly-once:** Idempotency keys, webhook event uniqueness, provider idempotency keys, CAS updates, and unique ledger references make retries safe for implemented operations. They cannot create one atomic transaction across PostgreSQL and an external provider; provider behavior and later recovery still matter.
- **Modular monolith:** Routes, schemas, providers, and services are separated into Python packages, but requests are handled by one FastAPI application and one PostgreSQL database. This keeps the current project deployable without queue or service infrastructure.

## Known limitations and roadmap

- Webhooks are processed synchronously in the request; there is no message queue or transactional outbox.
- There is no Redis cache, scheduled reconciliation job, or refund sync endpoint.
- The provider adapter is only the in-memory `MockProvider`; no Razorpay or other real PSP test-mode adapter is implemented.
- The mock provider's state is process-local and is lost on restart; it is not shared between multiple API workers.
- A `payment.captured` webhook does not include or validate a captured amount. The event changes state and posts ledger entries for the payment's stored amount.
- There is no webhook rate limiting or request body size limit.
- The system has no fees, payouts, or frontend.
- Capture timeouts have no automatic sync recovery endpoint; a provider capture webhook can complete the payment. The sync route currently resolves pending authorization results.
- The built-in webhook secret is for development only. Production settings now reject it and reject secrets shorter than 32 characters; deployment must provide a custom secret through environment configuration.
- The demo uses sync before its authorization notification because the timed-out provider ID is private to the API process. A durable shared provider record or an operator-visible recovery contract would make that demonstration path cleaner.

## CI

The GitHub Actions workflow runs PostgreSQL-backed tests on pushes and pull requests to `main`. The badge URL at the top is a placeholder; replace `OWNER/REPO` with the GitHub owner and repository name.
