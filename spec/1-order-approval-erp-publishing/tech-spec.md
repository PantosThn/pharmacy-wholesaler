# Tech Spec 1: Order Approval and ERP Publishing

## Overview

A FastAPI service on PostgreSQL. One Docker image runs as two processes: `api` (list, get, approve) and `worker` (delivers approved proposals to the ERP).

The proposal row is the delivery queue:
1. Approving flips the row to `approved` with one conditional update.
2. The worker claims due rows with `SELECT … FOR UPDATE SKIP LOCKED`.
3. It calls the ERP and records the outcome on the same row.

`FakeErpClient` produces every outcome the ERP contract allows.

## Goals

- Meet the brief's quality bar: typed, ruff-clean, mypy-strict, parameterised SQL only, concurrency tests on real PostgreSQL, and one command to start.
- Fit the ~4-hour budget with the fewest modules that do the job.
- Make every failure scenario explainable from one table (Architecture: Failure scenarios).
- Ship a small demo page, marked as an extra beyond the brief, so every scenario can be shown live (Demo).

## Non-Goals

Not built. `ASSUMPTIONS.md` §3 lists the ones a reviewer is likely to ask about, with what to do next:
- A separate outbox or event table, a per-attempt history table, and `LISTEN/NOTIFY` wake-up.
- Alembic migrations. One idempotent `schema.sql` is enough until the schema changes after a first deploy.
- Metrics, alerts and tracing.
- Real authentication, and rate limiting towards the ERP.
- Reject, edit, cancel and bulk approve; total counts in list responses.

## System Context

- **Nightly batch** (out of scope) inserts `pending` proposals; `app/seed.py` stands in for it.
- **Web UI** (out of scope) calls this API through an **auth gateway** that sets `X-User-Id` and `X-User-Role`.
- **ERP** is reached through `ErpClient.send_order`. The real client is unavailable: the worker runs `StoredFakeErpClient`, and the tests use the in-memory `FakeErpClient`.
- **PostgreSQL 17** holds all state.

## Architecture

```text
Web UI ─▶ auth gateway ─(X-User-Id, X-User-Role)─▶ api (FastAPI) ─▶ PostgreSQL ◀─ seed (one-shot)
                                                                       ▲
                                              worker ─claim / record───┘
                                                └─send_order─▶ ErpClient (StoredFakeErpClient)
```

| Module | Responsibility |
|---|---|
| `app/main.py` | FastAPI app, connection pool on `app.state` (opened in the lifespan), the three routes, cursor encoding |
| `app/identity.py` | The identity dependency: reads `X-User-Id` and `X-User-Role`, used by the API and the demo |
| `app/database.py` | `DATABASE_URL`, `apply_schema()`, and the per-request `Connection` dependency (an autocommit connection from the pool) |
| `app/delivery.py` | Pure date rule (takes `today`) and `next_open_day`; no I/O |
| `app/erp.py` | ERP contract from the brief, plus `FakeErpClient` and `StoredFakeErpClient` |
| `app/worker.py` | Single-step claim → send → record, outcome mapping, backoff, loop; `python -m app.worker` |
| `app/seed.py` | Applies `schema.sql` and builds the seed dataset; `python -m app.seed [--reset]` |
| `app/schema.sql` | Tables, constraints and indexes; safe to re-run |
| `app/demo.py` | Demo extra: the `/demo` page and the fake-ERP mode switch |
| `app/demo.html` | Demo extra: one static page, plain HTML and JavaScript |

### Approve

1. Read the proposal without locking it. Missing → 404. Not `pending` → 409 with the current status.
2. Load the vendor's calendar from tomorrow onward and apply the date rule to the target date. Not deliverable → 422 with `next_open_day`, and nothing changes.
3. Run one conditional update, `WHERE id = :id AND status = 'pending'`. It sets `approved`, `approved_by`, `approved_at = now()`, `delivery_date = target` and `next_attempt_at = now()`. If no row matches, another planner won: 409. If one row matches, return 202. The pool's connections are in autocommit mode, so the update is committed as soon as it runs, before the response.

Nothing is committed by a `yield` dependency, because FastAPI runs that exit code after the response has been sent.

Concurrent approvals can all pass steps 1 and 2, but only one conditional update matches. The others wait for its row lock, re-check `status = 'pending'`, match nothing and get 409. Approve never waits on the worker: the worker only locks `approved` rows, and step 1 answers 409 for those without taking a lock.

### Deliver (worker single step)

The worker uses an autocommit connection and opens one explicit transaction per step. So `now()` is fresh on every poll, and the idle sleep happens outside any transaction.

1. Begin the step's transaction and claim one row: `status = 'approved' AND next_attempt_at <= now()`, oldest `next_attempt_at` first, `FOR UPDATE SKIP LOCKED`, `LIMIT 1`. No row → end the transaction; the loop sleeps 1 s.
2. Call `send_order(ErpOrder(order_id=str(id), …))` inside a safety deadline (default 30 s), still holding the row lock.
3. Inside a savepoint, record the outcome as in the table below, setting `delivery_attempts` to n = previous + 1.
4. If recording itself fails (a bug, or bad data such as a NUL byte), roll back to the savepoint. Then store only `last_error`, `delivery_attempts = n` and the backoff, so the row can neither be re-sent on every poll nor block the queue.
5. Commit.

| ERP outcome | New status | Recorded | Retry |
|---|---|---|---|
| `ErpReceipt` | `sent` | `erp_reference`, `sent_at`; clears `last_error` and `next_attempt_at` | No |
| `ErpRejected` | `erp_rejected` | `erp_rejection_reason`; clears `next_attempt_at` | No |
| `ErpUnavailable` | `approved` | `last_error` | Yes, with backoff |
| `ErpTimeout` or safety deadline | `approved` | `last_error` | Yes, with backoff (safe under A1) |
| Any other exception | `approved` | `last_error`, logged at ERROR with a traceback | Yes, with backoff |

**Backoff.** Python computes the delay, min(2ⁿ, 300) seconds, capping n before it exponentiates. The database sets `next_attempt_at = clock_timestamp() + delay`, so time spent waiting on the ERP does not eat into the delay.

**`last_error`.** Truncated, and stripped of NUL bytes, which PostgreSQL text cannot store.

### Failure scenarios

| Scenario | What happens | Why it is safe |
|---|---|---|
| Worker dies before calling the ERP | Transaction rolls back, the lock is released, the row is retried | Nothing was sent |
| Worker dies after the ERP created the order, before commit | Row is still `approved`; retried with the same `order_id` | The ERP returns the original receipt (A1) |
| `ErpTimeout` | Retried with backoff | Same as the row above |
| `ErpUnavailable` | Retried with backoff | No connection was made, so nothing was received |
| `ErpRejected` | `erp_rejected`, never retried | The ERP refused; a resend would be refused too |
| Recording the outcome fails | Savepoint rolls back; the step stores `last_error`, attempts and backoff | The row cannot hot-loop or block the queue |
| Database unavailable while recording a receipt | Transaction lost, row retried | A1 |
| ERP client hangs past its own deadline | The safety deadline fires and counts as a timeout | The row lock is released; A1 |
| Worker process freezes holding the lock | PostgreSQL ends the session after 60 s idle in transaction | The lock is released; A1 |
| Two workers | Each claims different rows (`SKIP LOCKED`) | One send in flight per proposal while the claiming session lives; otherwise A1 |
| Two planners approve the same row | Conditional update: one 202, the rest 409 | One approval |
| Planner approves a row the worker is sending | The unlocked read sees `approved`: 409 at once | Approve never waits on the worker |
| Approve response lost, UI retries | 409 with status `approved` | The approval is already recorded |
| Calendar changes after approval | The worker sends the approved date (A13) | The ERP may reject; visible as `erp_rejected` |
| Worker stopped (SIGTERM) during an ERP call | `init: true` delivers the signal, the process exits and the transaction rolls back; the row is retried | A1 |

### Listing (keyset paging)

Rows are ordered by `(sort column, id)` in the requested direction; `id` breaks ties, so every row has a unique position. The cursor carries the last row's sort value and id, plus the `sort` and `order` it was made for. The next page is the rows strictly after that position, so rows that leave the filter on earlier pages (approved rows leaving the pending queue) cannot shift later pages. This holds while a row's own sort value stays the same. If it changes between pages (sorting by `status`, `delivery_attempts`, `delivery_date`, `sent_at` or `approved_at` while planners or the worker update rows), that row can move past the cursor and be missed or shown twice. Snapshot paging would prevent it; it isn't needed for a review queue. The service fetches `limit + 1` rows to know whether a next page exists. Sort columns are NOT NULL, so row comparison never drops rows. The exceptions are `sent_at` and `approved_at`, which are empty until a proposal is sent or approved: each is compared as `COALESCE(column, 'infinity')` going up and `'-infinity'` going down, so proposals without the date always come last.

## Dependencies And Technologies

| Responsibility | Technology / Library / SDK | Version/Source | Existing/New | Rationale |
|---|---|---|---|---|
| Language/runtime | Python 3.12 (`python:3.12-slim`) | Brief requires 3.12+ | New | The brief's minimum; the same version locally (`.python-version`) and in Docker |
| Package/environment tooling | uv: `pyproject.toml` + `uv.lock` | https://docs.astral.sh/uv/ | New | One tool for the venv, the lock file and the Docker install |
| HTTP API | FastAPI, uvicorn | Brief | New | Required |
| Validation and serialisation | Pydantic v2 | FastAPI dependency | New (transitive) | No extra dependency |
| Database driver | psycopg 3 (`psycopg[binary]`), `psycopg-pool` | https://www.psycopg.org/psycopg3/docs/ | New | Few layers and plain SQL. Async, server-side parameters, `psycopg.sql.Identifier` for whitelisted sort columns, `class_row` for typed rows |
| Database | PostgreSQL 17 (`postgres:17`) | Brief | New | `FOR UPDATE SKIP LOCKED`, built-in `gen_random_uuid()` |
| Tests | pytest, the anyio pytest plugin (asyncio backend), httpx `ASGITransport` | anyio ships with Starlette | New (dev) | Async tests without adding pytest-asyncio |
| Lint and format | ruff | Brief | New (dev) | Linter and formatter in one tool |
| Type-check | mypy (`strict = true`) | Brief | New (dev) | Pure Python, so it runs in the slim image (pyright runs on Node.js) |
| Containers | Docker Compose | Brief | New | `docker compose up --build` starts everything |

Library versions are pinned by `uv.lock`, and images by their tags.

Patterns used:
- Transactional outbox, with the proposal row as the outbox: https://microservices.io/patterns/data/transactional-outbox.html
- `SKIP LOCKED` for queue-like tables: https://www.postgresql.org/docs/current/sql-select.html#SQL-FOR-UPDATE-SHARE
- Keyset paging: https://use-the-index-luke.com/no-offset
- Idempotency keys: https://stripe.com/blog/idempotency
- psycopg SQL composition: https://www.psycopg.org/psycopg3/docs/api/sql.html
- FastAPI async tests: https://fastapi.tiangolo.com/advanced/async-tests/

## Interfaces And Contracts

### HTTP API

Every route requires `X-User-Id` (non-empty) and `X-User-Role` (`planner` or `viewer`); otherwise it returns 401. The headers are optional at the framework level and checked by the identity dependency, because a required or `Literal` `Header()` would make FastAPI answer 422.

**`GET /proposals`** (planner, viewer)

| Query param | Values | Default | Rule |
|---|---|---|---|
| `vendor_id` | String | None | Exact match |
| `status` | `pending`, `approved`, `sent`, `erp_rejected` | None | Exact match |
| `search` | Text, up to 100 characters | None | Case-insensitive match on part of the `id`, `item_id` or `approved_by`. `%` and `_` count as plain text. Blank means no search |
| `sort` | `id`, `vendor_id`, `item_id`, `quantity`, `delivery_date`, `status`, `delivery_attempts`, `sent_at`, `approved_at`, `created_at` | `delivery_date` | Whitelist. Proposals without a `sent_at` or `approved_at` come last, in either direction |
| `order` | `asc`, `desc` | `asc` | |
| `empty_before_delivery` | `true` or `false` | `false` | Only proposals whose shelf will be empty before their delivery arrives (the `runs_out_before_delivery` rule) |
| `limit` | Integer | 50 | 1 to 200 |
| `cursor` | Opaque string | None | From the previous `next_cursor`. 400 if malformed or made for another `sort`/`order` |

Response 200: `{"items": [Proposal], "next_cursor": string or null}`. An invalid enum value or limit returns 422.

**`GET /proposals/{id}`** (planner, viewer): 200 with a `Proposal`; 404 if absent; 422 if `id` is not a UUID.

**`POST /proposals/{id}/approve`** (planner only). Optional JSON body: `{"delivery_date": "YYYY-MM-DD"}`. A missing body or a `null` date keeps the proposal's date.

| Status | When | Body |
|---|---|---|
| 202 | Approved and queued | `Proposal` |
| 401 | Identity missing or unknown | `{"detail": "..."}` |
| 403 | Caller is a viewer | `{"detail": "..."}` |
| 404 | No such proposal | `{"detail": "..."}` |
| 409 | Not `pending` | `{"detail": {"code": "not_pending", "status": "<current>", "approved_by": "<planner id>"}}` |
| 422 | Target date not deliverable | `{"detail": {"code": "delivery_date_not_open", "delivery_date": "<target>", "next_open_day": "YYYY-MM-DD or null"}}` |
| 422 | `id` is not a UUID, or the body's `delivery_date` is not a date | FastAPI's standard validation body (`detail` is a list) |

Clients tell the two kinds of 422 apart by `detail.code`.

`Proposal` fields: `id`, `vendor_id`, `item_id`, `quantity`, `delivery_date`, `status`, `approved_by`, `approved_at`, `created_at`, `erp_reference`, `erp_rejection_reason`, `delivery_attempts`, `last_error`, `next_attempt_at`, `sent_at`, `stock_on_hand`, `daily_sales`, `on_order`, `on_order_arrives`, and `runs_out_before_delivery`. That last field is worked out by the database with one SQL expression (`RUNS_OUT_BEFORE_DELIVERY` in `main.py`), shared by the list, get and approve queries and by the `empty_before_delivery` filter, so the rule exists in one place.

### ERP client

`app/erp.py` reproduces the brief's appendix:
- Frozen dataclasses `ErpOrder` and `ErpReceipt`.
- Exceptions `ErpRejected` (with `reason`), `ErpUnavailable` and `ErpTimeout`.
- `ErpClient` as a `typing.Protocol` with `async def send_order(order) -> ErpReceipt`.

`FakeErpClient` keeps ERP-side state (orders by `order_id`) and a log of every call. Each call takes its next scripted outcome; the running service draws a seeded random one instead. Transport failures apply first. A call that reaches the ERP with an `order_id` it already stores is answered from that stored order:

| Behaviour | ERP state | Result |
|---|---|---|
| Unavailable | Unchanged | `ErpUnavailable`, even for a stored order |
| Timeout, not processed | Unchanged | `ErpTimeout`, even for a stored order |
| Reaches the ERP with a stored `order_id` | Unchanged | The original `ErpReceipt` (A1), or `ErpTimeout` if the script says the response is lost |
| Accept | Order stored | `ErpReceipt(erp_reference)` |
| Reject | Unchanged | `ErpRejected(reason)` |
| Timeout, processed | Order stored | `ErpTimeout` (receipt lost) |
| Script raises any other exception | Unchanged | That exception |

Tests script the outcome of each call and can add latency. The running service uses a fixed mix with a fixed seed: 80 % accept, and 5 % each for reject, unavailable, timeout-not-processed and timeout-processed.

In the running service, the fake's mode comes from the `fake_erp_mode` table and is read at the start of every worker step:
- `normal`: the random mix above.
- `down`: every call raises `ErpUnavailable`.
- `reject_all`: every new order is refused with `ErpRejected("item is blocked for this vendor")`. An order the fake already stored still gets its original receipt (A1).

Tests never read the table; they script outcomes directly.

The worker runs `StoredFakeErpClient`, which keeps the orders it created in the `fake_erp_orders` table, as a real ERP would keep them. So a restarted worker, or a second one, still answers a repeated `order_id` with the original receipt, and ERP numbers never restart. It writes on its own autocommit connection, outside the worker's transaction, so a worker crash that rolls back the proposal row does not erase the ERP's order. Tests use the in-memory `FakeErpClient`, except the restart test.

### CLIs

- `python -m app.seed [--reset]`: applies `schema.sql`, then seeds if `order_proposals` is empty. `--reset` truncates and reseeds.
- `python -m app.worker`: runs the delivery loop until stopped.

### Configuration

- `DATABASE_URL`: used by api, worker and seed.
- `TEST_DATABASE_URL`: used by tests. Defaults to the compose database server, database `app_test`.
- `DEMO_ENABLED`: off unless `true`; then the API serves `/demo`. `compose.yaml` sets it.

Everything else is a named constant: poll interval, safety deadline, backoff cap, fake ERP mix.

## Data Access And Storage

`vendor_calendar`: the brief's columns, with `is_open` NOT NULL and a primary key on `(vendor_id, calendar_date)`.

`order_proposals`: the brief's columns, all NOT NULL except `approved_by` and `approved_at`, with `status` defaulting to `'pending'`. Added columns:

| Column | Type | Purpose |
|---|---|---|
| `erp_reference` | `text` null | Set when `sent` |
| `erp_rejection_reason` | `text` null | Set when `erp_rejected` |
| `delivery_attempts` | `integer` not null, default 0 | ERP calls made |
| `next_attempt_at` | `timestamptz` null | When the worker may try next |
| `last_error` | `text` null | Last transient failure |
| `sent_at` | `timestamptz` null | When the receipt was recorded |
| `stock_on_hand` | `integer` null, ≥ 0 | From the night batch: units in the warehouse |
| `daily_sales` | `integer` null, ≥ 0 | From the night batch: average units sold per day |
| `on_order` | `integer` null, ≥ 0 | From the night batch: units ordered earlier, not arrived yet |
| `on_order_arrives` | `date` null | From the night batch: when the next of those units arrive |

Constraints:
- `id` defaults to `gen_random_uuid()` and `created_at` to `now()`.
- `status` is one of the four values, and `quantity > 0`.
- `approved_by` and `approved_at` are present if and only if the status is not `pending`.
- `erp_reference` and `sent_at` are present if and only if `sent`; `erp_rejection_reason` if and only if `erp_rejected`.
- `next_attempt_at` is present if and only if `approved`, so every approved row can be claimed.

A CHECK that evaluates to NULL passes, which is why the checked columns are NOT NULL.

Indexes:
- A partial index on `next_attempt_at` where `status = 'approved'`, for the worker claim.
- `(status, vendor_id)`, for queue filters.

At a few thousand rows PostgreSQL may still choose sequential scans; re-check with `EXPLAIN` past about 100k rows.

`fake_erp_mode` (demo extra): a single row with `mode` set to `normal`, `down` or `reject_all`, defaulting to `normal`. A CHECK on the primary key keeps it to one row.

`fake_erp_orders` (the fake ERP's own storage): `number` is an identity column that gives the reference `ERP-<number>`, and `order_id` is unique. Numbers start at 1,000,000, because the seed's history uses `ERP-000000` to `ERP-999999`. `seed --reset` empties it.

Migrations: `schema.sql` uses `IF NOT EXISTS`. Columns added later use `ALTER TABLE … ADD COLUMN IF NOT EXISTS`, so a database created earlier picks them up on the next seed run. Only the seed step applies it, so api and worker never race on DDL. Retention: none.

## Pipeline Orchestration

The single step is described in Architecture: Deliver. Constants:
- Poll interval: 1 s.
- Safety deadline: 30 s.
- Backoff cap: 300 s.
- Worker sessions set `idle_in_transaction_session_timeout = 60s`.

The row lock is held across the ERP call, so each in-flight send holds the worker's database connection (the fake ERP also opens a short connection of its own for each lookup or insert). The code marks this with a "Known limit" comment: if ERP latency × concurrency exhausts the pool, switch to a lease column (`claimed_until`) and short transactions.

The loop never exits on ERP or database errors. It logs, waits, and continues with a fresh connection.

`docker compose up --scale worker=N` spreads rows across workers through `SKIP LOCKED`. The fake ERP keeps its orders in `fake_erp_orders`, so A1's deduplication holds across workers and restarts.

## Runtime, Deployment, And Configuration

`compose.yaml` services (all but `db` use the image built from `Dockerfile`):

| Service | Command | Depends on | Notes |
|---|---|---|---|
| `db` | `postgres:17` default | | Healthcheck `pg_isready -h 127.0.0.1`; published on 127.0.0.1 only |
| `seed` | `python -m app.seed` | `db` healthy | One-shot |
| `api` | `uvicorn app.main:app --host 0.0.0.0 --port 8000` | `seed` completed successfully | `restart: unless-stopped`; published on 127.0.0.1 only |
| `worker` | `python -m app.worker` | `seed` completed successfully | `restart: unless-stopped`, `init: true` |

Why these settings:
- **TCP healthcheck.** The image's temporary init server only listens on the Unix socket, so a socket check can pass before the real server accepts TCP connections.
- **`init: true`.** As PID 1, Python ignores SIGTERM. Running under the init lets the worker stop at once; that is safe because the open transaction rolls back (A1).

Commands:
- **Start:** `docker compose up --build`. The API serves seeded data on http://localhost:8000, with OpenAPI docs at `/docs`.
- **Test:** `docker compose run --build --rm api pytest`. The image contains `pyproject.toml`, `uv.lock`, `app/` and `tests/`, and installs dev dependencies. `--build` matters because `run` does not rebuild on its own.
- **Lint and types:** `docker compose run --build --rm api sh -c "ruff check . && ruff format --check . && mypy ."`
- **Stale dates:** a persisted volume keeps yesterday's relative dates. `docker compose run --rm seed python -m app.seed --reset` rebuilds them.

## Demo (extra, not part of the brief)

The brief asks for a backend only. The demo page exists so the scenarios can be shown live. The README labels it as an extra. The core touches it in three places: `main.py` mounts the demo router, `schema.sql` creates the `fake_erp_mode` table, and the worker loop reads that table before each step.

**Page.** `GET /demo` serves `app/demo.html` from the same origin, so no CORS is needed. It is one HTML file with plain JavaScript, no build step and no frontend dependencies. It has:
- A logo mark and favicon, drawn as inline SVG so the page needs no image files.
- A role switch (planner or viewer) and a user-id field. These set the `X-User-Id` and `X-User-Role` headers, standing in for the gateway.
- A search box (matches part of the id, item code or approver; it looks through every status), status tabs, a vendor filter, sort and order (also by clicking a column header: first click ascending, second descending, with an arrow), a rows-per-page choice (20, 50, 100 or 200), and previous/next buttons. Next uses `next_cursor`; previous goes back to a cursor the page already used.
- Stock figures for each proposal, each on two lines: units in stock, with how long they last and the daily sales underneath, and units on order, with their arrival day underneath. A red "Empty before delivery" label appears when the API says `runs_out_before_delivery`. An "Empty before delivery only" button applies the `empty_before_delivery` filter, so those proposals come up together across all pages.
- A table of proposals, coloured by status, showing a short `id` (first 8 characters; clicking copies the full id, which is also the ERP `order_id` and appears in the worker log), `delivery_attempts`, `last_error`, `erp_reference`, `erp_rejection_reason` when it was sent (`sent_at`), and who approved it and when (clicking that header sorts by approval time). Moments in time are shown in the viewer's own time zone.
- An Approve button per row. Results appear as pop-up notifications: a 422 shows the suggested `next_open_day` with a one-click "approve for that day", and a 409 shows who already approved.
- Polling every 2 s, so `approved` visibly turns into `sent` or `erp_rejected`. A row flashes when its status changes.
- A fake-ERP mode switch: normal, down or reject all.

**Endpoints.** Every `/demo` route answers 404 unless `DEMO_ENABLED=true`; `compose.yaml` sets it for local use. The two ERP routes need the same identity headers as the API:
- `GET /demo/erp-mode` returns `{"mode": ...}` to any known user.
- `PUT /demo/erp-mode` with `{"mode": "normal" | "down" | "reject_all"}` updates the row. Planners only; a viewer gets 403.

**What it does not show.** 20 simultaneous approvals, parallel workers and crash recovery are demonstrated by the tests and by `docker compose stop worker` / `start worker`, not by the page.

## Implementation Notes

Gotchas the design depends on:
- **Connections.** Create the API pool with `open=False` and open it with `await pool.open()` in the lifespan. Use `check=AsyncConnectionPool.check_connection` so it survives `docker compose restart db`. Keep it on `app.state` so tests can set it.
- **Event loop.** psycopg's async mode can't use the Proactor loop that Windows picks by default. The worker and the tests ask for the selector loop; outside Docker the README starts uvicorn with `--loop asyncio:SelectorEventLoop`. On macOS and Linux nothing changes.
- **Commit before responding.** The pool's connections are in autocommit mode, so the approve update is saved before the 202 goes out (Architecture: Approve).
- **Worker transactions.** Autocommit connection, one explicit transaction per step, sleep outside it (Architecture: Deliver).
- **Today.** Use `datetime.now(UTC).date()` in Python and pass it into the date rule. Not the database's `current_date`, which follows the session time zone.
- **401, not 422.** Identity headers are optional at the framework level (HTTP API).
- **Async tests.** Add a session-scoped `anyio_backend` fixture that returns `"asyncio"` with the selector event loop (psycopg's async mode can't use the loop Windows picks by default). The plugin's own default would also run the tests on trio, and session-scoped async fixtures need a session-scoped backend.
- **mypy.** Set `strict = true` in `pyproject.toml`, so a plain `mypy .` runs strict.

## Observability

stdlib `logging`, one line per event with key=value fields:
- Approval: `proposal_id`, `approved_by`, `delivery_date`.
- Each delivery attempt: `proposal_id`, `attempt`, `outcome`, and then `erp_reference`, `reason` or `error`.
- Worker start. (With `init: true`, a stop ends the process at once, without a log line.)

The API also exposes delivery state through `delivery_attempts`, `last_error` and `next_attempt_at`. Metrics and alerts are not built (Non-Goals).

## Security And Privacy

- Identity headers are trusted only because the gateway sets them. The service must not be reachable except through the gateway (A5).
- Approve requires the `planner` role; anyone else gets 403.
- SQL uses bound parameters only. The sort column comes from a fixed whitelist mapped to `psycopg.sql.Identifier`. The cursor is decoded, type-checked against the sort column's type and bound as a parameter, never interpolated.
- The only personal data is planner ids.
- The `/demo` routes are off unless `DEMO_ENABLED=true`. When on, switching the fake ERP needs the planner role, like approving. A real deployment leaves the flag off.
- Secrets: `DATABASE_URL` comes from the environment. The compose password is a labelled dev-only value.

## Performance And Scalability

- Measured once by hand, not by a test: 10 requests each with `curl -w "%{time_total}"` against the 2,000-row seed on a laptop. A list page took 5 to 10 ms (median), and one proposal about 4 ms. Approve was not timed; it is one read and one update by primary key. There are no total counts, which saves one query per page.
- The API pool keeps psycopg_pool's default of 4 connections. Each worker process keeps one, and the fake ERP opens a short one per lookup or insert.
- Each worker process has one send in flight. If an ERP call took 200 ms (an assumption, not a measurement), that is about 18,000 orders per hour per worker, far above a few thousand per day.

## Testing Strategy

Every test that touches the database uses a real PostgreSQL, with no database mocks.

Test database setup:
- A session fixture connects to the `postgres` maintenance database with autocommit and creates `app_test` if it is missing.
- It applies `schema.sql` once.
- The test session drops and recreates all four tables once. Before each test, `order_proposals`, `vendor_calendar` and `fake_erp_orders` are emptied (numbering restarts) and `fake_erp_mode` goes back to `normal`.

| File | Covers | Database |
|---|---|---|
| `tests/test_delivery.py` | MR-1, BR-3, ER-5 | No (pure) |
| `tests/test_api.py` | IR-1 to IR-3, SR-1, SR-2, BR-1, BR-4, ER-5, ER-6, TR-2 | Yes |
| `tests/test_worker.py` | ER-3, ER-4, BR-1, BR-2, BR-5, BR-6, TR-3 to TR-5 | Yes |
| `tests/test_concurrency.py` | ER-1 concurrent approvals, ER-2 concurrent workers | Yes |
| `tests/test_seed.py` | One smoke test for DR-1 to DR-6; one test for DR-7 | Yes |

How the tests run:
- **API tests** call the app in-process through httpx `ASGITransport`. It skips the lifespan, so the fixture puts a pool on `app.state` itself. That pool allows at least 20 connections, so ER-1's requests contend inside PostgreSQL rather than waiting in the pool.
- **ER-1** forces contention: a test connection locks the row (`SELECT … FOR UPDATE`) while the 20 requests queue up, then rolls back.
- **Worker tests** call the real single-step function against the database with a scripted `FakeErpClient`. The safety deadline is a parameter, so a test can shorten it.
- **TR-3 regression:** a row approved after the worker has polled an empty queue is claimed on the next step.

The test and lint commands are listed in Runtime, and the README repeats them.

`tests/test_worker.py` also interrupts a worker (cancels its task) while it waits for the ERP, after the ERP has created the order. The test checks that nothing was recorded, that another worker can claim the row (so the lock was released), and that the resend gets the original ERP reference. A worker process that dies outright is not tested: there PostgreSQL rolls back when the connection closes, and `idle_in_transaction_session_timeout` covers a process that hangs.

**CI** (`.github/workflows/ci.yml`) runs on every push, on GitHub's machines:
- One job runs ruff, mypy and pytest against a PostgreSQL service.
- The other runs `docker compose up --build` and waits for 2,000 seeded proposals, an answering API and an empty approved queue. Then it runs the README's in-image test command.

This verifies OR-1 and OR-2 on a clean machine.

## Integration With Domain Spec

| Contract | Tech Owner | Domain Owner | Referenced Requirements |
|---|---|---|---|
| Status lifecycle and invariants | Data Access And Storage; Architecture: Deliver | Data Processing: Status lifecycle, Invariants | TR-1, TR-2, TR-4, BR-1, DR-7 |
| ERP order identity (`order_id` = proposal id) | Architecture: Deliver step 2; Interfaces: ERP client | Unit Of Delivery; Method 2 | TR-3, IR-4, BR-2, MR-2 |
| Delivery-date rule and `next_open_day` | Architecture: Approve; Interfaces: approve | Data Processing: Delivery-date rule; Method 1 | TR-2, IR-3, BR-3, BR-4, MR-1 |
| Delivery outcomes and retries | Architecture: Deliver (outcome table) | Status lifecycle; A7, A12 | TR-4, TR-5, TR-6, BR-5, BR-6 |
| Seed dataset | Interfaces: CLIs; Runtime | Dataset Definition | TR-7, OR-1, DR-1 to DR-6 |
| Keyset paging | Architecture: Listing | Goals; A6 | TR-8, IR-1, ER-6 |
| Acceptance invariants | Testing Strategy | Baselines; Evaluation Plan | OR-2, ER-1 to ER-6 |

## Technical Requirements

#### TR-1: The schema enforces the lifecycle
`schema.sql` creates the two main tables (and the fake ERP's `fake_erp_mode` and `fake_erp_orders`) with the NOT NULLs, added columns, defaults, constraints and indexes listed in Data Access And Storage, and can be applied repeatedly.
**Verify:** Apply the seed step twice without errors. DR-7's test confirms the constraints hold.

#### TR-2: Approval is one conditional update, committed before the response
Approve reads without a lock, validates, then applies one conditional update (`status = 'pending'` in the WHERE clause) and commits before the handler returns. A refused approval (404, 409 or 422) changes nothing.
**Verify:** ER-1. API tests assert:
- The row is unchanged after a 409 or 422.
- A GET right after a 202 already shows `approved`.

#### TR-3: The worker claims with `SKIP LOCKED` and holds the lock through the send
A single-step function, on an autocommit connection, claims at most one due row with `FOR UPDATE SKIP LOCKED` inside its own transaction. It sends the row, records the outcome and commits. The idle sleep happens outside any transaction. The loop and the tests both call this function.
**Verify:** ER-2, plus the regression test that a row approved after an empty poll is claimed on the next step.

#### TR-4: Outcome recording matches the outcome table
Each ERP outcome sets exactly the fields in the outcome table and sets `delivery_attempts` to n = previous + 1. Retries are due min(2ⁿ, 300) seconds after the attempt ends (`clock_timestamp()`). If recording fails, a savepoint rollback leaves only `last_error`, `delivery_attempts` and the backoff.
**Verify:** ER-4. Also, a test where the ERP returns a receipt without an `erp_reference`, which the `erp_reference_matches_status` CHECK refuses: the row stays `approved` with `last_error` set and a future `next_attempt_at`.

#### TR-5: Lock time is bounded
`send_order` runs inside a safety deadline (a parameter, default 30 s), and hitting it counts as a timeout. Worker sessions set `idle_in_transaction_session_timeout` to 60 s.
**Verify:** A worker test uses a fake that sleeps past a shortened deadline; the row stays `approved` with `last_error` set. Inspect the session setting.

#### TR-6: The fake ERP covers every outcome
`FakeErpClient` produces every behaviour in the fake ERP table, in that order of precedence. It can be scripted per call, adds optional latency and records every call. `StoredFakeErpClient` keeps the same behaviour but stores its orders in `fake_erp_orders`.
**Verify:** ER-2, ER-3, ER-4 and TR-4 use it, and each behaviour appears in at least one test. A worker test sends an order through one `StoredFakeErpClient` whose reply is lost, then retries through a new one: it gets the original reference, and the next order gets the next number.

#### TR-7: Seed CLI
`python -m app.seed` applies the schema and seeds only an empty database; `--reset` truncates and reseeds. The result satisfies DR-1 to DR-6.
**Verify:** The seed smoke test. Running `docker compose up` twice still leaves 2,000 proposals.

#### TR-8: Stable keyset paging
List queries order by `(sort column, id)` and page with a cursor as described in Architecture: Listing.
**Verify:** ER-6.

## Interface Requirements

#### IR-1: List contract
`GET /proposals` accepts exactly the parameters in the HTTP API table and returns `{"items", "next_cursor"}`. Bad input is rejected: 422 for an invalid enum value or limit, 400 for a bad cursor.
**Verify:** `tests/test_api.py` covers each filter, each sort in both directions, the limit bounds, and malformed and mismatched cursors.

#### IR-2: Single proposal
`GET /proposals/{id}` returns the `Proposal` shape, or 404.
**Verify:** `tests/test_api.py`.

#### IR-3: Approve contract
`POST /proposals/{id}/approve` returns the status codes and bodies in the approve table, including FastAPI's own 422 for a malformed id or date.
**Verify:** `tests/test_api.py`, one case per row.

#### IR-4: The ERP contract is unchanged
`app/erp.py` keeps the appendix's names, fields and exception types. The worker's single-step functions depend only on the `ErpClient` protocol; only the loop builds the `StoredFakeErpClient` and sets its demo mode.
**Verify:** mypy passes with `FakeErpClient` used where an `ErpClient` is expected. Compare the module against the appendix.

## Operational Requirements

#### OR-1: One command to start
`docker compose up --build` starts db, seed, api and worker. Within about a minute, `GET /proposals` returns seeded rows, and the 10 seeded `approved` rows reach `sent` or `erp_rejected` with no manual step.
**Verify:** Run it by hand; the README documents the steps.

#### OR-2: Documented commands
The README says how to start, test, lint and type-check, and those commands pass.
**Verify:** Run the README commands on a clean checkout.

#### OR-3: Typed and linted
`ruff check`, `ruff format --check` and mypy (with `strict = true`) pass on `app/` and `tests/`.
**Verify:** The lint and types command.

#### OR-4: Every delivery attempt is logged
One log line per attempt, with proposal id, attempt number and outcome.
**Verify:** Inspect the worker logs during the OR-1 run.

#### OR-5: The worker survives outages
The worker loop does not exit on ERP or database errors, and it continues once the database is back. Compose restarts api and worker if they crash.
**Verify:** Run `docker compose restart db` while the worker runs. Approved rows still reach a final state.

#### OR-6: Deliverables
The repository contains `README.md`, `ASSUMPTIONS.md` and `AI_USAGE.md`, plus the `.git` history.
- `ASSUMPTIONS.md` has three sections: ranked open questions, each with the assumption made and the cost if wrong; decisions made without asking; and what was not built.
- `AI_USAGE.md` is an honest account of how AI tools were used: where they helped, and where their output was corrected or rejected.

**Verify:** Review this list before submitting.

#### OR-7: Demo page (extra)
After `docker compose up --build`, http://localhost:8000/demo lets a user list, filter, sort, page and approve proposals, switch between planner and viewer, and switch the fake ERP between normal, down and reject all. The README marks the page as an extra beyond the brief.
**Verify:** Run by hand:
- A normal approval turns `sent`.
- A closed-day approval shows the suggestion and succeeds on the suggested day.
- A double approve shows 409.
- A viewer approve shows 403.
- In `down` mode, attempts grow; switching back to `normal` lets the row reach `sent`.

## Security Requirements

#### SR-1: Identity and roles
Requests without a valid `X-User-Id` and `X-User-Role` get 401, not FastAPI's 422, and viewers get 403 on approve. `approved_by` is always the caller's `X-User-Id`.
**Verify:** `tests/test_api.py`.

#### SR-2: No string-built SQL
All values are bound parameters. The only dynamic identifiers are whitelisted sort columns composed with `psycopg.sql.Identifier`. Cursor contents are parsed and bound, never interpolated.
**Verify:** Code review (no f-strings or `%` formatting in SQL). Tests send SQL-like values in `vendor_id`, `search` and `sort`, a NUL byte in `vendor_id`, and a malformed `cursor`, and get normal 200, 400 or 422 answers.

#### SR-3: Secrets
The only credentials in code are dev-only defaults that match `compose.yaml`. `DATABASE_URL` from the environment replaces them, and compose publishes its ports on 127.0.0.1 only.
**Verify:** Inspection.

## Tech Completeness Checklist

- [x] **Architecture and ownership** — System Context, Architecture (module table, approve, deliver, listing).
- [x] **Technologies and dependencies** — Dependencies And Technologies. Versions are pinned at implementation by `uv.lock` and image tags.
- [x] **Interfaces and contracts** — Interfaces And Contracts (HTTP, ERP, CLIs, configuration).
- [x] **Data access and storage** — Data Access And Storage. Retention: none; migrations: idempotent `schema.sql`.
- [x] **Pipeline and runtime** — Pipeline Orchestration, Runtime, Deployment, And Configuration, Implementation Notes, Failure scenarios.
- [x] **Testing strategy** — Testing Strategy. There are no project conventions to follow; the repository is new.
- [x] **Security and privacy** — Security And Privacy, SR-1 to SR-3.
- [x] **Performance and cost** — Performance And Scalability.
- [x] **Observability** — Observability. Metrics and alerts are deliberately not built.
- [x] **Cross-spec consistency** — reviewed in `critique-consolidated-v-1.md`, and the requirement-ID cross-check is clean.
