# Double-Entry Ledger & Payment Webhook Service

[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Redis 7](https://img.shields.io/badge/Redis-7-DC382D?logo=redis&logoColor=white)](https://redis.io/)
[![SQLAlchemy 2.0](https://img.shields.io/badge/SQLAlchemy-2.0_Async-D71F00)](https://www.sqlalchemy.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

An asynchronous, ACID-compliant financial ledger and payment webhook ingestion service built with **FastAPI**, **SQLAlchemy 2.0 (Async)**, **PostgreSQL**, and **Redis**. Engineered around core fintech primitives—append-only double-entry accounting, deterministic row-level locking, idempotent mutation semantics, and cryptographic webhook verification—to prevent overdrafts, race conditions, and duplicate money movement under concurrent load.

---

## Table of Contents

- [Architectural Principles & Guarantees](#architectural-principles--guarantees)
- [System Architecture & Transfer Flow](#system-architecture--transfer-flow)
- [Data Model & Ledger Invariants](#data-model--ledger-invariants)
- [Tech Stack](#tech-stack)
- [Repository Structure](#repository-structure)
- [Getting Started](#getting-started)
- [Configuration](#configuration)
- [API Reference](#api-reference)
- [End-to-End Verification Examples](#end-to-end-verification-examples)
- [Testing & Concurrency Verification](#testing--concurrency-verification)
- [Scope & Production Considerations](#scope--production-considerations)

---

## Architectural Principles & Guarantees

| Financial Primitive | Implementation Strategy | Failure Mode Prevented |
| :--- | :--- | :--- |
| **Double-Entry Bookkeeping** | Every `DEPOSIT` and `TRANSFER` generates balanced `DEBIT` and `CREDIT` rows in `ledger_entries`, utilizing a per-currency system clearing account for external inflows. | Unbalanced books, silent fund creation/destruction, and untracked external deposits. |
| **Integer Minor-Unit Arithmetic** | All monetary amounts and balances are stored and computed in integer minor units (`BIGINT`, e.g., kobo or cents) rather than floating-point types. | IEEE-754 floating-point rounding drift and precision loss. |
| **Derived Account Balances** | Account balances are computed from immutable ledger entries (`COALESCE(SUM(CREDIT - DEBIT), 0)`) rather than overwritten on a mutable balance column. | State drift between an account's reported balance and its auditable transaction history. |
| **Deadlock-Free Pessimistic Locking** | Multi-account transfers acquire PostgreSQL row locks (`SELECT ... FOR UPDATE`) in deterministic ascending account ID order (`sorted([src_id, dst_id])`). | Concurrent overdrafts (TOCTOU race conditions) and cyclic `A -> B` / `B -> A` database deadlocks. |
| **Idempotency & Payload Fingerprinting** | Mutations require an `Idempotency-Key` backed by a Redis distributed lock (`SET NX`) and stored SHA-256 request payload fingerprint. | Double-charging on network retries (`200 OK` replay) or key reuse with altered parameters (`422` rejection). |
| **Cryptographic Webhook Ingestion** | Inbound webhooks verify HMAC-SHA256 signatures via constant-time `hmac.compare_digest` and enforce uniqueness on `event_id`. | Spoofed deposit callbacks and duplicate ledger credits from provider webhook retries. |

---

## System Architecture & Transfer Flow

```mermaid
sequenceDiagram
    autonumber
    participant Client
    participant API as FastAPI Service
    participant Redis as Redis Lock & Cache
    participant PG as PostgreSQL (ACID + FOR UPDATE)

    Client->>API: POST /api/v1/transfers (Idempotency-Key, JSON)
    API->>Redis: Lookup cached response by Idempotency-Key
    alt Cache hit & matching request_hash
        Redis-->>API: Cached TransferResponse
        API-->>Client: 200 OK (idempotent_replay=true)
    else Cache hit & mismatched request_hash
        API-->>Client: 422 Unprocessable Content
    else Cache miss
        API->>Redis: Acquire NX lock (idemp:lock:<key>)
        API->>PG: BEGIN TRANSACTION
        API->>PG: SELECT Account WHERE id IN sorted([src, dst]) ORDER BY id FOR UPDATE
        API->>PG: SELECT COALESCE(SUM(CREDIT - DEBIT), 0) FOR source_account
        alt Insufficient funds / invalid state / currency mismatch
            PG-->>API: ROLLBACK
            API-->>Client: 400 Bad Request
        else Valid transfer
            API->>PG: INSERT INTO transactions (COMPLETED, response_payload)
            API->>PG: INSERT INTO ledger_entries (DEBIT source, CREDIT destination)
            PG-->>API: COMMIT
            API->>Redis: Store response_payload + request_hash
            API->>Redis: Release NX lock
            API-->>Client: 201 Created
        end
    end
```

---

## Data Model & Ledger Invariants

The schema (managed via **Alembic** in `app/alembic/`) enforces strict relational integrity across four core entities:

1. **`accounts` (`app/models/account.py`)**
   - Represents user wallets and internal system clearing accounts (`owner_id`, `currency`, `status`, timestamps).
   - Serves as the locking target (`FOR UPDATE`) during balance-mutating transactions.
2. **`transactions` (`app/models/transaction.py`)**
   - Records the business intent (`DEPOSIT` or `TRANSFER`), lifecycle status (`COMPLETED`), currency, `idempotency_key`, `request_hash`, and serialized `response_payload` for deterministic replay.
3. **`ledger_entries` (`app/models/ledger_entry.py`)**
   - Append-only double-entry journal linking each `transaction_id` to an `account_id`, `direction` (`DEBIT` or `CREDIT`), and positive integer `amount_minor` (`BIGINT`).
   - **Global Zero-Sum Invariant:** Across all accounts in the ledger (including system clearing accounts), the sum of all credits always equals the sum of all debits:
     $$\sum \text{amount\_minor}_{\text{CREDIT}} - \sum \text{amount\_minor}_{\text{DEBIT}} = 0$$
4. **`webhook_events` (`app/models/webhooks.py`)**
   - Persists external payment processor events (`provider`, `event_id`, payload metadata, processing state) with a unique constraint on `event_id` to guarantee at-most-once settlement.

---

## Tech Stack

- **Runtime & Framework:** Python 3.12, FastAPI, Uvicorn, Pydantic v2 (`pydantic-settings`)
- **Database & Migrations:** PostgreSQL 16, SQLAlchemy 2.0 (Async), `asyncpg`, Alembic
- **Caching & Concurrency Coordination:** Redis 7 (`redis.asyncio`)
- **Dependency & Container Tooling:** `uv` (`pyproject.toml` + `uv.lock`), Multi-Stage Docker (`prod` & `test` targets), Docker Compose
- **Testing:** `pytest`, `pytest-asyncio`, `httpx` (`ASGITransport`)

---

## Repository Structure

```text
fintech-wallet/
├── app/
│   ├── alembic/                  # Async Alembic migration environment & revisions
│   │   ├── versions/
│   │   ├── env.py
│   │   ├── README
│   │   └── script.py.mako
│   ├── core/                     # Application settings & async SQLAlchemy engine/session setup
│   │   ├── config.py
│   │   └── database.py
│   ├── models/                   # SQLAlchemy ORM models (Account, Transaction, LedgerEntry, WebhookEvent)
│   │   ├── __init__.py
│   │   ├── account.py
│   │   ├── ledger_entry.py
│   │   ├── transaction.py
│   │   └── webhooks.py
│   ├── schemas/                  # Pydantic v2 request/response contracts & validation
│   │   ├── __init__.py
│   │   ├── account.py
│   │   ├── ledger_entry.py
│   │   ├── transaction.py
│   │   └── webhooks.py
│   ├── services/                 # Core transactional ledger & HMAC webhook domain logic
│   │   ├── __init__.py
│   │   ├── ledger.py
│   │   └── webhooks.py
│   └── tests/                    # Async integration & high-concurrency race condition test suite
│       ├── __init__.py
│       └── test_concurrency.py
├── .env.example                  # Template environment variables
├── .gitignore
├── alembic.ini                   # Alembic configuration pointing to app/alembic
├── docker/
│   ├── .dockerignore            # Docker build-context exclusions
│   ├── docker-compose.yml        # Multi-service orchestration (api, postgres, redis)
│   └── Dockerfile                # Multi-stage build (prod vs test targets)
├── LICENSE
├── main.py                       # FastAPI application entrypoint & HTTP routes
├── pyproject.toml                # Project metadata & dependency groups
├── README.md
└── uv.lock                       # Deterministic dependency lockfile
```

---

## Getting Started

### Prerequisites

- [Docker & Docker Compose](https://docs.docker.com/get-docker/)
- *(Optional for local non-Docker development)* Python 3.12+ and [`uv`](https://docs.astral.sh/uv/)

### 1. Configure Environment Variables

Copy the example environment file and adjust credentials as needed:

```powershell
Copy-Item .env.example .env
```

> **Security Note:** Never commit `.env` to version control. Use strong, randomly generated values for `WEBHOOK_SECRET` and database credentials outside local development.

### 2. Build and Start the Stack

The `docker/Dockerfile` defines two targets:
- **`prod`** (default): Minimal runtime image without test dependencies.
- **`test`**: Includes the `dev` dependency group (`pytest`, `pytest-asyncio`, `httpx`) pre-installed in `/opt/venv` for fast offline test execution.

**Linux / macOS (bash/zsh):**
```bash
DOCKERFILE_TARGET=test docker compose --env-file .env -f docker/docker-compose.yml up --build -d
```

**Windows (PowerShell):**
```powershell
$env:DOCKERFILE_TARGET="test"
docker compose --env-file .env -f docker/docker-compose.yml up --build -d
```

### 3. Apply Database Migrations

Run Alembic migrations to initialize the schema in PostgreSQL:

```bash
docker compose --env-file .env -f docker/docker-compose.yml exec api alembic upgrade head
```

### 4. Verify Health & Interactive Docs

- **Health Check:** `GET http://localhost:8000/health`
- **Swagger UI:** `http://localhost:8000/docs`
- **ReDoc:** `http://localhost:8000/redoc`

---

## Configuration

| Variable | Description | Example Value |
| :--- | :--- | :--- |
| `DATABASE_URL` | Async PostgreSQL connection URI (`asyncpg` driver) | `postgresql+asyncpg://fintech:fintech@postgres:5432/ledger_db` |
| `REDIS_URL` | Redis connection URI for idempotency locks and response caching | `redis://redis:6379/0` |
| `WEBHOOK_SECRET` | Shared HMAC-SHA256 secret used to verify inbound webhook signatures | `whsec_change_me_in_production` |
| `DOCKERFILE_TARGET` | Docker multi-stage build target (`prod` or `test`) | `prod` |

---

## API Reference

| Method | Endpoint | Headers | Description |
| :--- | :--- | :--- | :--- |
| `GET` | `/health` | — | Service liveness check for container orchestration. |
| `POST` | `/api/v1/accounts` | `Content-Type: application/json` | Create a new currency wallet account (`owner_id`, `currency`). |
| `GET` | `/api/v1/accounts/{account_id}/balance` | — | Compute the current derived balance in minor units (`balance_minor`). |
| `POST` | `/api/v1/transfers` | `Idempotency-Key: <unique-key>` | Execute an atomic, double-entry peer-to-peer transfer between two accounts. |
| `POST` | `/api/v1/webhooks/payments` | `X-Webhook-Signature: sha256=<hex>` | Ingest an HMAC-signed payment deposit event and credit the target account. |

---

## End-to-End Verification Examples

### 1. Create Source & Destination Accounts

```bash
curl -s -X POST http://localhost:8000/api/v1/accounts \
  -H "Content-Type: application/json" \
  -d '{"owner_id": "user_alice", "currency": "NGN"}'

curl -s -X POST http://localhost:8000/api/v1/accounts \
  -H "Content-Type: application/json" \
  -d '{"owner_id": "user_bob", "currency": "NGN"}'
```

### 2. Credit Source Account via HMAC-Signed Webhook

**Linux / macOS (bash):**
```bash
SECRET="your-webhook-secret"
BODY='{"event_id":"evt_demo_001","provider":"stripe","account_id":"<ALICE_ACCOUNT_UUID>","amount_minor":50000,"currency":"NGN"}'
SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$SECRET" | sed 's/^.* //')

curl -s -X POST http://localhost:8000/api/v1/webhooks/payments \
  -H "Content-Type: application/json" \
  -H "X-Webhook-Signature: sha256=$SIG" \
  -d "$BODY"
```

**Windows (PowerShell):**
```powershell
$secret = "your-webhook-secret"
$body = '{"event_id":"evt_demo_001","provider":"stripe","account_id":"<ALICE_ACCOUNT_UUID>","amount_minor":50000,"currency":"NGN"}'
$hmac = [System.Security.Cryptography.HMACSHA256]::new([System.Text.Encoding]::UTF8.GetBytes($secret))
$sig = ([System.BitConverter]::ToString($hmac.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($body))) -replace '-', '').ToLower()

curl.exe -s -X POST http://localhost:8000/api/v1/webhooks/payments `
  -H "Content-Type: application/json" `
  -H "X-Webhook-Signature: sha256=$sig" `
  -d $body
```

### 3. Execute an Idempotent Transfer

```bash
curl -s -X POST http://localhost:8000/api/v1/transfers \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: transfer-alice-bob-001" \
  -d '{
    "source_account_id": "<ALICE_ACCOUNT_UUID>",
    "destination_account_id": "<BOB_ACCOUNT_UUID>",
    "amount_minor": 15000,
    "currency": "NGN"
  }'
```

Re-sending the exact same request with `Idempotency-Key: transfer-alice-bob-001` returns `200 OK` with the original transaction payload without debiting Alice a second time. Re-sending with the same key but a different `amount_minor` returns `422`.

### 4. Audit Global Ledger Zero-Sum Invariant

```bash
docker compose --env-file .env -f docker/docker-compose.yml exec postgres psql -U fintech -d ledger_db -c \
  "SELECT direction, SUM(amount_minor) FROM ledger_entries GROUP BY direction;"
```

Both `CREDIT` and `DEBIT` totals will match identically (`SUM(CREDIT) - SUM(DEBIT) = 0`).

---

## Testing & Concurrency Verification

Run the automated test suite directly inside the `api` container (built with `DOCKERFILE_TARGET=test`):

```bash
docker compose --env-file .env -f docker/docker-compose.yml exec api pytest -v
```

### What `app/tests/test_concurrency.py` Verifies

1. **Idempotent Transfer Replay & Payload Conflict Detection (`test_idempotent_transfer_replay_and_payload_mismatch`):** Verifies that identical retries return the cached response without duplicate ledger entries, while payload tampering on an existing `Idempotency-Key` is rejected.
2. **Concurrent Overdraft & Race Condition Prevention (`test_ten_concurrent_transfers_cannot_overdraw`):** Seeds an account with `90,000` minor units and fires `10` concurrent `30,000` minor-unit transfers via `asyncio.gather`. Asserts that strictly `3` succeed (`201`), `7` fail with insufficient funds (`400`), the sender ends at `0` (never negative), and the global ledger imbalance remains `0`.
3. **Webhook Signature Verification & Deduplication (`test_webhook_hmac_signature_and_event_deduplication`):** Rejects invalid/tampered HMAC signatures (`401`) and ensures duplicate `event_id` deliveries are acknowledged idempotently without crediting the destination account twice.

---

## Scope & Production Considerations

- **Payment Rail Simulation:** External payment processor ingestion is modeled via local HMAC-SHA256 webhook verification and `event_id` deduplication rather than connecting to live third-party gateway credentials.
- **Boundary of Core Service:** This repository focuses on core ledger integrity, pessimistic concurrency control, and idempotency semantics. Deploying to an external production environment requires layering on API authentication/RBAC (e.g., OAuth2/JWT or mTLS), edge rate limiting, TLS termination, and managed secret rotation.