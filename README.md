# Double-Entry Ledger & Payment Webhook Service

A production-style financial ledger and webhook ingestion service built with **FastAPI**, **Async SQLAlchemy 2.0**, **PostgreSQL**, and **Redis**. Designed to demonstrate money safety, deadlock-free row locking, idempotency guarantees, and cryptographic webhook verification.

## Key Engineering Features

* **Double-Entry Accounting & Zero-Sum Invariant:** All monetary movements (`DEPOSIT` and `TRANSFER`) are recorded as balanced `DEBIT` and `CREDIT` ledger entries in integer minor units (`BIGINT`), paired with a system clearing account per currency so global ledger net balance remains zero (`SUM(CREDIT) - SUM(DEBIT) == 0`).
* **Deadlock-Free Pessimistic Locking:** Transfers acquire row locks on involved accounts in deterministic ID order (`SELECT ... FOR UPDATE`) to prevent race conditions, overdrafts, and deadlocks under concurrent load.
* **Idempotent Transfers & Payload Fingerprinting:** `POST /api/v1/transfers` keys responses by `Idempotency-Key` and stores a request payload hash—replaying identical requests safely while rejecting conflicting payloads with `422`.
* **HMAC-Verified & Deduplicated Webhooks:** Incoming payment webhooks validate signatures in constant time (`hmac.compare_digest`) against `WEBHOOK_SECRET` and deduplicate deliveries by `event_id`.
* **Multi-Stage Docker & Alembic Migrations:** Supports `prod` and `test` build targets with `uv`, PostgreSQL 16, Redis 7, Alembic schema migrations, and `pytest` concurrency tests.

## Repository Structure

```text
fintech-wallet/
├── app/
│   ├── alembic/
│   │   ├── versions/
│   │   ├── env.py
│   │   ├── README
│   │   └── script.py.mako
│   ├── core/
│   │   ├── config.py
│   │   └── database.py
│   ├── models/
│   │   ├── __init__.py
│   │   ├── account.py
│   │   ├── ledger_entry.py
│   │   ├── transaction.py
│   │   └── webhooks.py
│   ├── schemas/
│   │   ├── __init__.py
│   │   ├── account.py
│   │   ├── ledger_entry.py
│   │   ├── transaction.py
│   │   └── webhooks.py
│   ├── services/
│   │   ├── __init__.py
│   │   ├── ledger.py
│   │   └── webhooks.py
│   └── tests/
│       ├── __init__.py
│       └── test_concurrency.py
├── .env.example
├── .gitignore
├── alembic.ini
├── docker-compose.yml
├── Dockerfile
├── LICENSE
├── main.py
├── pyproject.toml
├── README.md
└── uv.lock
```

## Architecture & Transfer Flow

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
        API-->>Client: 422 Unprocessable Entity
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

## Getting Started

1. **Configure environment variables:**
   ```powershell
   Copy-Item .env.example .env
   ```
   *(Update secrets and connection URLs in `.env` before running; never commit `.env`.)*

2. **Build and start the services:**
   ```powershell
   $env:DOCKERFILE_TARGET="test"
   docker compose up --build -d
   ```

3. **Apply Alembic database migrations:**
   ```powershell
   docker compose exec api alembic upgrade head
   ```

4. **Run the test suite (using pre-installed test dependencies):**
   ```powershell
   docker compose exec api pytest -v
   ```

## Example: Signed Payment Webhook

Incoming webhooks to `POST /api/v1/webhooks/payments` are verified using HMAC-SHA256 against `WEBHOOK_SECRET`:

```powershell
$secret = "your-webhook-secret"
$body = '{"event_id":"evt_demo_001","provider":"stripe","account_id":"<ACCOUNT_UUID>","amount_minor":50000,"currency":"NGN"}'
$hmac = [System.Security.Cryptography.HMACSHA256]::new([System.Text.Encoding]::UTF8.GetBytes($secret))$sig = ([System.BitConverter]::ToString($hmac.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($body))) -replace '-', '').ToLower()

curl.exe -X POST http://localhost:8000/api/v1/webhooks/payments `
  -H "Content-Type: application/json" `
  -H "X-Webhook-Signature: sha256=$sig" `
  -d $body
```

## Scope & Limitations

* **Simulated External Rails:** Payment provider callbacks are verified locally via HMAC-SHA256 signatures and `event_id` deduplication rather than connecting to live external payment processor sandboxes/production APIs.
* **Service Scope:** Focuses on core double-entry ledger integrity, concurrency control, and idempotency; authentication/authorization, rate limiting, and TLS termination are outside the core service scope.