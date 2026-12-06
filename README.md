# Double-Entry Ledger & Payment Webhook Service

A production-style financial ledger and webhook ingestion service built with **FastAPI**, **Async SQLAlchemy 2.0**, **PostgreSQL**, and **Redis**. Designed to demonstrate money safety, deadlock-free row locking, idempotency guarantees, and cryptographic webhook verification.

## Repository Structure

```
fintech-wallet/
├── app/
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
│   ├── tests/
│   │   ├── __init__.py
│   │   └── test_concurrency.py
│   └── main.py
├── .gitignore
├── docker-compose.yml
├── Dockerfile
├── LICENSE
├── pyproject.toml
├── README.md
└── uv.lock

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

