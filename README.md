# InvoiceFlow

A small-business invoicing prototype with exact monetary arithmetic, tenant-scoped data and idempotent payment events.

InvoiceFlow is a FastAPI + SQLAlchemy 2 service that lets a business create customers and invoices, issue them with gapless numbers, take payments (from its own client or from a payment provider's webhook), issue credit notes, and reconcile its books. It is deliberately small, but the three parts that invoicing systems most often get wrong are built properly and covered by tests:

- **Exact money.** Integer minor units, ISO 4217 exponents, one documented rounding policy, no floats anywhere.
- **Tenancy.** Every query is tenant-scoped by construction; other tenants' data is invisible (404), not forbidden (403).
- **Idempotency.** Retried payments and redelivered webhooks are applied exactly once, even under concurrency.

Author: Ayush Gawai. License: MIT.

## Why these three things matter

**Exact money.** `0.1 + 0.2 != 0.3` in binary floating point. On an invoice that shows up as a total that is one cent off the sum of its lines, a tax figure that disagrees with the accountant's spreadsheet, or a balance of `0.0000000001` that never reaches "paid". InvoiceFlow stores every amount as an `int` count of the currency's minor unit (cents, yen, fils), does fractional math in `Decimal`, and rounds exactly once per step with a written policy. Splitting an amount (an invoice-level discount across lines) uses the largest-remainder method, so the parts always add back up to the whole.

**Tenancy.** In a multi-tenant SaaS a single forgotten `WHERE tenant_id = ?` leaks one customer's invoices to another. InvoiceFlow does not rely on every developer remembering that filter: the session refuses to run a query on a tenant-owned table unless a tenant is bound, and injects the filter itself. Cross-tenant lookups return 404, so an attacker guessing IDs cannot even learn that an invoice exists.

**Idempotency.** Networks fail after the server has committed but before the client hears back, so clients retry. Payment providers deliver webhooks at least once, often more. Without idempotency a retry double-charges the books. InvoiceFlow stores the outcome of each payment request under the client's `Idempotency-Key` and dedupes provider events by their event id, both inside the same transaction as the money movement and backed by unique constraints.

## Architecture

```mermaid
flowchart LR
  subgraph Clients
    App[Business app / curl]
    PSP[Payment provider webhook]
  end
  subgraph API["FastAPI (api.py)"]
    Auth[X-API-Key -> tenant]
    Routes[Routes + one error schema]
    Idem[Idempotency-Key handling]
  end
  subgraph Domain["Pure domain (no I/O)"]
    Money[money.py: Money, allocate]
    Pricing[pricing.py: line totals, tax, discounts]
    States[states.py: lifecycle]
  end
  Services[services.py: invoices, payments, credit notes, events, reconcile]
  Repo[tenancy.py: Repository]
  Guard[db.py: tenant-scope guard + flush guards]
  DB[(PostgreSQL with RLS / SQLite in tests)]

  App --> Auth
  PSP --> Auth
  Auth --> Routes --> Idem --> Services
  Routes --> Services
  Services --> Money & Pricing & States
  Services --> Repo --> Guard --> DB
```

The domain modules (`money`, `pricing`, `states`) are plain Python with no database or HTTP code, which is why they can be property-tested with Hypothesis. Everything that touches tenant data goes through `Repository`, which binds the SQLAlchemy session to a tenant.

### Invoice lifecycle

```mermaid
stateDiagram-v2
  [*] --> draft
  draft --> issued: issue (assigns INV-YYYY-NNNN)
  draft --> void
  issued --> partially_paid: payment < balance
  issued --> paid: payments + credits >= total
  issued --> void: only if no ledger entries
  partially_paid --> paid
  paid --> [*]
  void --> [*]
```

The allowed transitions live in one table, `ALLOWED_TRANSITIONS` in [`states.py`](src/invoiceflow/states.py); anything else raises `IllegalTransitionError` (HTTP 409 `illegal_transition`). After every ledger change the status is recomputed from the ledger by `settled_status()`, the same function reconciliation uses. Credit notes reduce the balance but are not payments, so an issued invoice with only a partial credit stays `issued`.

Only drafts can be edited (`PATCH /v1/invoices/{id}`). Once issued, an invoice's amounts, lines, customer, memo and due date are frozen; the API returns 409 `invoice_immutable`, and an ORM `before_flush` hook raises `ImmutableRecordError` if any code path tries anyway. Corrections go through credit notes.

## Data model

```mermaid
erDiagram
  tenants ||--o{ api_keys : has
  tenants ||--o{ customers : owns
  customers ||--o{ invoices : billed
  invoices ||--|{ invoice_lines : contains
  invoices ||--o{ ledger_entries : "settled by"
  invoices ||--o{ credit_notes : "credited by"
  credit_notes ||--|| ledger_entries : "recorded as"
  payment_events ||--o| ledger_entries : "applied as"
  tenants ||--o{ number_counters : numbers
  tenants ||--o{ idempotency_keys : remembers
```

| Table | Purpose |
|-------|---------|
| `tenants` | One row per business. The only table without `tenant_id` (it *is* the tenant). |
| `api_keys` | SHA-256 hash and display prefix of each key; plaintext is never stored. |
| `customers`, `invoices`, `invoice_lines` | Billing documents. Line amounts are computed once and stored. |
| `ledger_entries` | Append-only record of money applied to an invoice (`payment` or `credit_note`). |
| `credit_notes` | Numbered `CN-YYYY-NNNN`, append-only. |
| `payment_events` | Provider webhooks, unique per `(tenant, provider, provider_event_id)`. |
| `idempotency_keys` | Stored responses, unique per `(tenant, key)`. |
| `number_counters` | Gapless sequence per `(tenant, series, year)`. |

Notes:

- Every tenant-owned table has `tenant_id`, and child rows reference parents with **composite** foreign keys `(tenant_id, invoice_id) -> invoices(tenant_id, id)`. Even raw SQL cannot attach a line, payment or credit note to another tenant's invoice.
- The invoice balance is **derived**, never stored: `balance_due = total - sum(ledger_entries)`. There is no `amount_paid` column to drift.
- Quantities are stored as integer ten-thousandths (`BIGINT`), not `NUMERIC`/`REAL`, so SQLite and Postgres store them identically and exactly.

## Rounding policy

All amounts are integers in the currency's minor unit, using the ISO 4217 exponent table in [`money.py`](src/invoiceflow/money.py) (USD 2, EUR 2, JPY 0, KRW 0, KWD 3, BHD 3, ...). `Money.from_decimal("1.005", "USD")` raises instead of guessing.

Each line is priced independently, rounding **half to even** (banker's rounding) to one minor unit at each step:

1. `subtotal = round(quantity x unit_price)`, quantity is a `Decimal` with up to 4 decimal places
2. `line_discount = round(subtotal x discount_bps / 10000)`
3. The invoice-level fixed discount is split across lines in proportion to `subtotal - line_discount` by **largest remainder**: every line gets the floor of its exact share, and the leftover minor units go to the largest fractional remainders (ties to the earlier line). This step is exact; the shares always sum to the discount.
4. `net = subtotal - line_discount - allocated_discount`
5. `tax = round(net x tax_bps / 10000)` (tax rate per line, in basis points: 825 = 8.25%)
6. `line_total = net + tax`

Invoice totals are plain sums of the rounded line values, so the document always adds up. Half-to-even avoids the upward bias of half-up across many lines (`0.5 -> 0`, `1.5 -> 2`, `2.5 -> 2`).

Worked example (the invoice from the curl section below, USD, `$10.00` invoice discount):

| Line | qty x price | subtotal | discount share | tax 8.25% | total |
|------|-------------|---------:|---------------:|----------:|------:|
| Design sprint | 12.5 x 150.00 | 1875.00 | 9.74 | 0.00 | 1865.26 |
| Hosting | 1 x 49.99 | 49.99 | 0.26 | 4.10 (410.27 cents) | 53.83 |
| **Invoice** | | 1924.99 | 10.00 | 4.10 | **1919.09** |

The discount split is `1000 x 187500 / 192499 = 974.03` and `1000 x 4999 / 192499 = 25.97`: floors 974 + 25, and the one leftover cent goes to the larger remainder (0.97), giving 974 + 26 = 1000 exactly.

The API accepts quantities as JSON strings (`"12.5"`) or integers. A JSON float such as `12.5` is rejected with 422, because it has already been through binary floating point by the time the server sees it. A test parses every module in the package and fails on any `float(` call or float literal.

## Idempotency design

### Client payments: `POST /v1/invoices/{id}/payments` with `Idempotency-Key`

```mermaid
sequenceDiagram
  participant C as Client
  participant A as API
  participant D as Database
  C->>A: POST /payments (Idempotency-Key: K, body B)
  A->>D: BEGIN; SELECT idempotency_keys WHERE tenant, key = K
  alt key exists, same fingerprint
    D-->>A: stored status + body
    A-->>C: replay stored response (Idempotent-Replayed: true)
  else key exists, different fingerprint
    A-->>C: 422 idempotency_key_reused
  else new key
    A->>D: lock invoice row, check balance, INSERT ledger entry, update status
    A->>D: INSERT idempotency_keys (K, fingerprint, 201, response)
    A->>D: COMMIT
    alt unique (tenant, key) violated by a concurrent twin
      A->>D: ROLLBACK (payment undone), re-read K
      A-->>C: replay the winner's response
    else committed
      A-->>C: 201 (Idempotent-Replayed: false)
    end
  end
```

- The fingerprint is SHA-256 of the canonical JSON of the request path and validated body, so the same key on a different invoice or with a different amount is a 422, not a silent replay.
- The key, the ledger entry and the status change commit in **one transaction**. Two concurrent first attempts can both run the payment, but only one can insert the key; the other's whole transaction (including its ledger entry) rolls back and it replays the winner's stored response. Tests cover 8 concurrent identical requests and also force the exact race interleaving deterministically.
- Only successful responses are stored. A request rejected for overpayment or validation can be fixed and retried with the same key.
- Keys are scoped per tenant.

### Provider webhooks: `POST /v1/payment-events`

Deduplicated by `(tenant, provider, provider_event_id)` with a unique constraint and the same insert-or-replay pattern. The first delivery returns 201; redeliveries return 200 with the stored event and apply nothing. The same event id with a different payload returns 422 `event_conflict`.

### Overpayment handling

The two entry points differ on purpose:

- **Client payments are rejected** if `amount > balance_due` (422 `overpayment`, `details.balance_due_minor` tells the client the right amount). The client controls the amount and can retry.
- **Provider events are never rejected**, because the money has already moved. The event applies `min(amount, balance_due)` to the ledger and records the rest as `unapplied_minor` with outcome `overpaid`. Events for unknown invoices, other tenants' invoices, drafts, voided invoices or the wrong currency are stored as `unmatched` with the full amount unapplied. Unapplied money is visible for a human to refund or reallocate; it is never silently dropped.

### Ledger and reconciliation

`ledger_entries` is append-only: the ORM refuses updates and deletes, and on Postgres a trigger rejects them too. `GET /v1/reconciliation` (function `services.reconcile`) cross-checks, per tenant:

- stored status vs. the status implied by the ledger
- payments + credits never exceeding the invoice total
- no ledger entries on draft or void invoices
- line totals summing to the invoice total
- each payment event's `applied + unapplied = amount`, and `applied` matching its ledger entry

The reconciliation test tampers with the database through raw SQL in each of these ways and asserts every problem is reported.

## Tenancy design

Defence in depth, from the edge inward:

1. **API key -> tenant.** `X-API-Key` is hashed with SHA-256 and looked up; only the hash and a short prefix are stored. Keys are 256-bit random tokens, so a fast hash is appropriate (there is nothing to brute-force, unlike passwords). Missing, unknown or revoked keys get 401.
2. **Repository.** Routes only receive a `Repository(session, tenant_id)`, which binds the session to the tenant. `repo.get()` raises 404 when a row is not visible.
3. **Session guard** ([`db.py`](src/invoiceflow/db.py)). A `do_orm_execute` hook adds `WHERE tenant_id = :tenant` (via `with_loader_criteria`) to every ORM SELECT/UPDATE/DELETE on a tenant-owned model, including relationship loads and aggregates. With no tenant bound it raises `UnscopedQueryError` instead of reading everything. A `before_flush` hook stamps new rows with the session's tenant and raises `CrossTenantWriteError` on writes to another tenant's rows. The only deliberate bypass is the API-key lookup, which opts out explicitly.
4. **Composite foreign keys** stop cross-tenant references at the database level.
5. **Postgres row-level security** ([`migrations/versions/0002_postgres_rls.py`](migrations/versions/0002_postgres_rls.py)). Every tenant-owned table gets `ENABLE` + `FORCE ROW LEVEL SECURITY` and a policy `tenant_id = current_setting('app.tenant_id')::uuid` for both `USING` and `WITH CHECK`. The app sets `app.tenant_id` with `set_config(..., true)` (transaction-local) at the start of each transaction. An unset tenant matches no rows. docker-compose runs migrations as the schema owner and the API as `invoiceflow_app`, a role without `SUPERUSER` or `BYPASSRLS`, so the policies actually apply. `tenants` and `api_keys` are excluded because authentication happens before a tenant is known.

Cross-tenant access returns **404, never 403**: tests use tenant A's key against tenant B's real invoice IDs (and random UUIDs) to read, edit, issue, void, credit and pay, and assert 404 and that B's data is unchanged. A webhook naming B's invoice under A's key is stored as `unmatched` for A and never touches B.

### Gapless invoice numbering

`INV-2026-0001` is per tenant, per year. Issuing runs `INSERT ... ON CONFLICT DO NOTHING` for the `(tenant, series, year)` counter row, then `UPDATE number_counters SET last_value = last_value + 1 ... RETURNING last_value` **in the same transaction** that marks the invoice issued.

- On Postgres the `UPDATE` takes a row lock held until commit, so concurrent issuers for the same tenant queue on that row (other tenants are unaffected). If the transaction rolls back, the increment rolls back with it, so numbers are never skipped or reused. The invoice row is also locked with `SELECT ... FOR UPDATE` before issuing, voiding, paying or crediting it, so two concurrent payments cannot both pass the balance check.
- On SQLite every transaction starts with `BEGIN IMMEDIATE` (single writer), which gives the same guarantee. Tests issue invoices sequentially, after a failed issue, and from 12 threads at once, and assert the numbers are exactly `0001..0012`.

The trade-off: gapless numbering serialises issuance per tenant. That is the point (auditors require it) and fine at small-business volumes.

## API

All routes are under `/v1`, authenticated with `X-API-Key`. Interactive docs at `/docs`, schema at `/openapi.json`.

| Method | Path | Notes |
|--------|------|-------|
| POST / GET | `/v1/customers` | create; list (cursor pagination) |
| GET | `/v1/customers/{id}` | |
| POST | `/v1/invoices` | create a draft with lines |
| GET | `/v1/invoices` | `?limit=&cursor=&status=`, newest first |
| GET | `/v1/invoices/{id}` | includes ledger entries |
| PATCH | `/v1/invoices/{id}` | drafts only |
| POST | `/v1/invoices/{id}/issue` | assigns number |
| POST | `/v1/invoices/{id}/void` | draft or issued with no ledger entries |
| POST | `/v1/invoices/{id}/payments` | requires `Idempotency-Key` |
| POST | `/v1/invoices/{id}/credit-notes` | amount up to the balance due |
| POST | `/v1/payment-events` | provider webhook, deduped by event id |
| GET | `/v1/reconciliation` | consistency report |
| GET | `/healthz` | |

Pagination is keyset on `(created_at, id)`; `next_cursor` is opaque and `null` on the last page.

Every error, including framework 404/405 and validation failures, has the same shape:

```json
{"error": {"code": "overpayment", "message": "payment exceeds the balance due", "details": {"balance_due_minor": 141909}}}
```

## curl examples

These were run against a local server; the outputs shown are real.

```bash
export B=http://127.0.0.1:8000
export H="X-API-Key: $API_KEY"     # from `invoiceflow create-tenant` or `make seed`

curl -s -X POST $B/v1/customers -H "$H" -H 'Content-Type: application/json' \
  -d '{"name": "Acme Corp", "email": "ap@acme.example"}'

curl -s -X POST $B/v1/invoices -H "$H" -H 'Content-Type: application/json' -d '{
  "customer_id": "<customer id>", "currency": "USD", "invoice_discount_minor": 1000,
  "lines": [
    {"description": "Design sprint (hours)", "quantity": "12.5", "unit_price_minor": 15000},
    {"description": "Hosting", "quantity": "1", "unit_price_minor": 4999, "tax_bps": 825}
  ]}'
# -> "status": "draft", "subtotal_minor": 192499, "discount_minor": 1000,
#    "tax_minor": 410, "total_minor": 191909

curl -s -X POST $B/v1/invoices/$INVOICE_ID/issue -H "$H"
# -> "number": "INV-2026-0001", "status": "issued"

# Pay $500 twice with the same key: applied once, second call replays.
curl -si -X POST $B/v1/invoices/$INVOICE_ID/payments -H "$H" \
  -H 'Idempotency-Key: pay-001' -H 'Content-Type: application/json' \
  -d '{"amount_minor": 50000, "currency": "USD", "reference": "wire 8812"}'
# -> HTTP/1.1 201 Created, idempotent-replayed: false   (second call: true)

# Same key, different body:
# -> {"error":{"code":"idempotency_key_reused", ...}}  (HTTP 422)

# Provider webhook for more than the balance: applied up to the balance, rest kept.
curl -s -X POST $B/v1/payment-events -H "$H" -H 'Content-Type: application/json' -d '{
  "provider": "stripe", "provider_event_id": "evt_123", "invoice_id": "'$INVOICE_ID'",
  "amount_minor": 200000, "currency": "USD"}'
# -> 201, "applied_minor": 141909, "unapplied_minor": 58091, "outcome": "overpaid"
# Redelivery -> 200 with the identical body, nothing re-applied.

curl -s $B/v1/reconciliation -H "$H"
# -> {"ok":true,"discrepancies":[]}
```

## How to run

Requires Python 3.12+.

**Local (SQLite):**

```bash
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
make migrate        # alembic upgrade head -> ./invoiceflow.db
make seed           # demo tenant, customer, issued + partially paid invoice; prints an API key
make run            # http://127.0.0.1:8000/docs
```

Create more tenants with `invoiceflow create-tenant "Name"` (prints the tenant id and an API key once).

**Docker (PostgreSQL with RLS):**

```bash
docker compose up --build
docker compose exec api invoiceflow seed-demo
```

The compose file is for local development only; its default passwords are throwaway values that you can override in `.env` (see [`.env.example`](.env.example)).

| Variable | Default | Purpose |
|----------|---------|---------|
| `DATABASE_URL` | `sqlite:///./invoiceflow.db` | Database the API and CLI use |
| `MIGRATION_DATABASE_URL` | falls back to `DATABASE_URL` | Owner connection for `alembic upgrade` |
| `POSTGRES_PASSWORD`, `APP_DB_PASSWORD` | dev-only values | docker-compose roles |

**Checks:**

```bash
make check          # ruff check + ruff format --check + mypy --strict + pytest (coverage gate 90%)
```

CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs the same on Python 3.12, plus a separate `postgres` job (see Tests).

## Tests

The suite runs on SQLite with the application-layer tenant guard. It includes Hypothesis property tests for allocation (parts always sum exactly, no negative parts for non-negative totals, each part within one minor unit of its exact share, currency mismatch raises) and for invoice pricing (totals always add up). Other tests cover tenant isolation over HTTP, threaded gapless numbering, concurrent idempotent payments and webhooks, the forced race-loser path, tamper detection in reconciliation, migration-vs-model drift (Alembic `compare_metadata`), and the CLI.

Latest local run (`pytest`, Python 3.15 on macOS, no Postgres available):

```
136 passed, 6 skipped in 2.25s
```

Coverage: **98.77%** total (line + branch, `src/invoiceflow`), against a 90% gate in `pyproject.toml`. The 6 skipped tests are the Postgres tests below; they do not count toward coverage.

ruff and `mypy --strict` report no issues.

### Postgres tests

[`tests/test_postgres.py`](tests/test_postgres.py) is marked `postgres` and skipped unless `PG_TEST_URL` is set to a URL for a role with `CREATEDB` and `CREATEROLE` (a superuser works). It creates a scratch database, creates `invoiceflow_app` with the SQL from [`docker/init-app-role.sh`](docker/init-app-role.sh) (or resets that role's password if it already exists, since roles are server-wide), runs `alembic upgrade head` as the owner, and then connects as `invoiceflow_app` for every test. The scratch database is dropped at the end. It checks that:

- the app role is neither superuser nor `BYPASSRLS`
- a session bound to tenant A that runs raw `SELECT ... FROM <table>` with no `WHERE` clause sees only A's rows, B sees only B's, and an unbound session sees none
- `UPDATE` and `DELETE` on `ledger_entries` are rejected by the append-only trigger and the row is unchanged
- issuing 8 invoices from 8 threads at once yields exactly `INV-YYYY-0001..0008`
- 8 concurrent payments with the same `Idempotency-Key` produce one ledger entry, one non-replayed response and seven replays

```bash
PG_TEST_URL=postgresql+psycopg2://postgres:secret@localhost:5432/postgres \
  pytest -m postgres --no-cov     # needs the [postgres] extra; use a throwaway server
```

The `postgres` CI job runs this against a `postgres:16` service container. These tests were written without a Postgres server available and have **not** been run yet; the first CI run of the `postgres` job will be the first real execution.

## Project layout

```
src/invoiceflow/
  money.py        Money value type, ISO 4217 exponents, banker's rounding, allocation
  pricing.py      line and invoice pricing (rounding policy)
  states.py       invoice state machine
  db.py           engine, custom types, tenant-scope and cross-tenant write guards
  models.py       schema, append-only and immutability guards
  tenancy.py      API keys, Repository, cursor pagination
  idempotency.py  Idempotency-Key store and replay
  services.py     invoices, numbering, payments, credit notes, webhooks, reconciliation
  schemas.py      request/response models
  errors.py       error type and schema
  api.py          FastAPI app and routes
  cli.py          create-tenant, seed-demo
migrations/       Alembic: 0001 schema, 0002 Postgres RLS + append-only triggers
tests/            pytest + hypothesis
```

## Limitations

This is a prototype. Known gaps, stated plainly:

- **Postgres-specific paths are covered only by the `postgres` CI job**, which has not run yet (see Tests). The default suite runs on SQLite. The Docker setup itself was not run as part of this build.
- Webhooks authenticate with the tenant API key. A real integration would verify the provider's signature (for example Stripe's `Stripe-Signature` HMAC) instead.
- Idempotency keys and stored responses are kept indefinitely; production would expire them (for example after 24 hours).
- Credit notes are amount-based against the invoice balance; they do not carry their own line items or tax breakdown.
- One currency per invoice, no FX. Reconciliation loads a tenant's invoices in memory (fine for small businesses; would need batching at scale).

## License

[MIT](LICENSE) (c) 2026 Ayush Gawai
