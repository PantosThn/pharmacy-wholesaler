# Order approval and ERP publishing

The backend behind a pharmacy wholesaler's review queue. Every night a batch writes order
proposals. During the day, planners browse them and approve the right ones. A worker then
delivers each approved order to the ERP: reliably, and without creating it twice, as long as
the ERP deduplicates on `order_id` (`ASSUMPTIONS.md`, Q1).

![The demo page: the planners' review queue of pending proposals](docs/demo.png)

*The [demo page](#demo-page): the planners' review queue, with filters, stock figures and an
Approve button on each proposal.*

## Run it with Docker (recommended)

You need Docker Desktop (Windows or macOS) or Docker Engine with Compose (Linux). Nothing else:
Python, PostgreSQL and the demo data all come with it. From the project folder:

```bash
docker compose up --build
```

The first start builds the image and seeds the database, which takes a minute or two. Then:

- API: http://localhost:8000. Interactive docs are at http://localhost:8000/docs.
- Demo page: http://localhost:8000/demo (see [Demo page](#demo-page)).

| Service | What it does |
|---|---|
| `db` | PostgreSQL 17, published on localhost:5433 (5432 is often taken by a local PostgreSQL) |
| `seed` | Creates the tables and about 2,000 proposals, then exits. It skips seeding if data already exists |
| `api` | The HTTP API |
| `worker` | Sends approved proposals to the fake ERP |

Stop it with Ctrl+C, or `docker compose down`. The data stays in a Docker volume;
`docker compose down -v` deletes it too.

The seed's dates are relative to the day it runs. To rebuild them later (this also empties
the fake ERP's orders):

```bash
docker compose run --rm seed python -m app.seed --reset
```

## Run it without Docker

The service needs a real PostgreSQL: it relies on PostgreSQL features (row locks with
`SKIP LOCKED`, CHECK constraints), so there is no file-database fallback. What you need:

1. **Python 3.12 or newer and [uv](https://docs.astral.sh/uv/).** uv installs everything else.
2. **PostgreSQL**, in one of two ways:
   - **Only the database in Docker:** `docker compose up -d db`. It listens on localhost:5433
     with the user and password the code expects by default, so there is nothing to configure.
   - **PostgreSQL installed on your machine** (tested with version 17):
     - Windows: the installer from https://www.postgresql.org/download/windows/. It runs as a
       service on port 5432. Remember the password you choose for the `postgres` user.
     - macOS: `brew install postgresql@17`, then `brew services start postgresql@17`.
     - Linux: your package manager, for example `sudo apt install postgresql`.

     Then create the app's user and database. Open `psql` as the admin user (Windows: "SQL
     Shell (psql)" in the Start menu; macOS: `"$(brew --prefix postgresql@17)/bin/psql" postgres`,
     because Homebrew doesn't put this version's `psql` on the PATH; Linux: `sudo -u postgres psql`)
     and run:

     ```sql
     CREATE ROLE app LOGIN PASSWORD 'app' CREATEDB;
     CREATE DATABASE app OWNER app;
     ```

     `CREATEDB` lets the tests create their own `app_test` database.
3. **Settings.** They are environment variables:

   | Variable | Default | Set it to |
   |---|---|---|
   | `DEMO_ENABLED` | off | `true`, to serve the demo page |
   | `DATABASE_URL` | `postgresql://app:app@localhost:5433/app` | With your own PostgreSQL: `postgresql://app:app@localhost:5432/app` |
   | `TEST_DATABASE_URL` | `postgresql://app:app@localhost:5433/app_test` | With your own PostgreSQL: `postgresql://app:app@localhost:5432/app_test` |

   Set them in every terminal you use. macOS and Linux:

   ```bash
   export DEMO_ENABLED=true DATABASE_URL=postgresql://app:app@localhost:5432/app TEST_DATABASE_URL=postgresql://app:app@localhost:5432/app_test
   ```

   Windows PowerShell:

   ```powershell
   $env:DEMO_ENABLED = "true"
   $env:DATABASE_URL = "postgresql://app:app@localhost:5432/app"
   $env:TEST_DATABASE_URL = "postgresql://app:app@localhost:5432/app_test"
   ```

   With the database in Docker, only `DEMO_ENABLED` is needed.

Then, from the project folder, install, create the tables and the demo data, and start the API:

```bash
uv sync
```

```bash
uv run python -m app.seed
```

```bash
uv run uvicorn app.main:app --port 8000 --loop asyncio:SelectorEventLoop
```

In a second terminal, with the same settings, start the worker:

```bash
uv run python -m app.worker
```

The `--loop` option is for Windows: the PostgreSQL driver's async mode can't use the event loop
Windows picks by default. On macOS and Linux it changes nothing.

To rebuild the demo data later: `uv run python -m app.seed --reset`.

## Demo page

An extra, not part of the brief: one HTML page, served by the API at http://localhost:8000/demo,
so every scenario can be clicked through. It calls the real API, sending the identity headers
that an auth gateway would normally set. It is on only when `DEMO_ENABLED=true`, which
`compose.yaml` sets; otherwise every `/demo` address answers 404.

What you can do:
- **Choose who you are.** Top right: a name and a role. These become the `X-User-Id` and
  `X-User-Role` headers. A viewer can browse, but can't approve or switch the fake ERP.
- **Find proposals.** Search by id, item or approver; filter by status, vendor, or "Empty before
  delivery only" (stock runs out before the order arrives); sort by clicking a column header;
  choose rows per page and page through.
- **Approve.** A refused date shows the vendor's next open day, with a button to approve for
  that day. A second approval shows who approved first.
- **Watch the delivery.** The page refreshes every 2 seconds. An approved row turns into sent
  (with the ERP reference) or rejected (with the reason). While the ERP fails, the attempts and
  the last error show the retries.
- **Switch the fake ERP.** Normal: mostly accepts, with occasional failures and refusals, so
  retries show up. Down: every call fails. Rejects all: new orders are refused.

Something to try: switch the fake ERP to Down, approve a proposal, and open the Approved tab. The
attempts go up, with waits of 2, 4, 8 ... seconds (at most 5 minutes). Switch back to Normal:
at its next attempt the row usually turns Sent (Normal still fails or refuses about one call in
five).

| Endpoint | What it does |
|---|---|
| `GET /demo` | The page |
| `GET /demo/erp-mode` | The fake ERP's mode, for any known user |
| `PUT /demo/erp-mode` | Change it, for planners only. Body: `{"mode": "normal"}`, `"down"` or `"reject_all"` |

## Try the API

Every request needs the two headers the auth gateway would normally set:

```bash
curl -H "X-User-Id: maria" -H "X-User-Role: planner" \
  "localhost:8000/proposals?status=pending&vendor_id=VEN-01&sort=delivery_date&limit=5"
```

```bash
curl -X POST -H "X-User-Id: maria" -H "X-User-Role: planner" \
  localhost:8000/proposals/<proposal-id>/approve
```

In Windows PowerShell, type `curl.exe` instead of `curl` and put each command on one line. Or use
the interactive docs at http://localhost:8000/docs.

| Endpoint | What it does |
|---|---|
| `GET /proposals` | List proposals. Filters: `vendor_id`, `status`, `search` (part of the id, item code or approver), and `empty_before_delivery=true` (only proposals whose stock runs out before they arrive). Sorting: `sort` and `order`. Paging: `limit`, plus the `cursor` returned as `next_cursor` |
| `GET /proposals/{id}` | Get one proposal |
| `POST /proposals/{id}/approve` | Approve a proposal, for planners only. Optional body: `{"delivery_date": "YYYY-MM-DD"}` |

## Tests

The tests run against a real PostgreSQL, in a separate `app_test` database. With Docker:

```bash
docker compose run --build --rm api pytest
```

Lint and type checks:

```bash
docker compose run --build --rm api sh -c "ruff check . && ruff format --check . && mypy ."
```

Without Docker, with the database and settings from [Run it without Docker](#run-it-without-docker):

```bash
uv run pytest
```

## Continuous integration

`.github/workflows/ci.yml` runs on every push, on a clean GitHub machine:
1. ruff, mypy and the tests, against a real PostgreSQL.
2. `docker compose up --build`, exactly as above. It then checks that the seed created 2,000 proposals, that the API answers, and that the worker delivered the seeded approved orders.
3. The README's test command, inside the image.

## How it works

- **The proposal row is the delivery queue.** Approving is one conditional update
  (`WHERE status = 'pending'`), so when two planners approve at once, only one wins.
- **The worker locks what it sends.** It claims one due row with `FOR UPDATE SKIP LOCKED`, calls
  the ERP, and records the outcome on the same row. While a worker's database session holds the
  row, no other worker can send that order.
- **Retries reuse the same order id.** Every retry sends the same `order_id`, which is the
  proposal id. The ERP is assumed to deduplicate on it, so a lost reply doesn't turn into a second
  order (`ASSUMPTIONS.md`, Q1).
- **Delivery dates are checked.** A delivery date must be after today and an open day in the
  vendor's calendar. Otherwise the approval is refused and the response suggests the next open day.

| Status | Meaning |
|---|---|
| `pending` | Waiting for a planner |
| `approved` | Approved and queued. While the ERP is unreachable, `delivery_attempts` and `last_error` show the retries |
| `sent` | The ERP accepted it; see `erp_reference` |
| `erp_rejected` | The ERP refused it; see `erp_rejection_reason` |

How it works in more detail, the failure scenarios and the trade-offs are in `DESIGN.md`.
The open questions and assumptions are in `ASSUMPTIONS.md`.

## Layout

```text
app/
  main.py       HTTP API
  identity.py   who is calling: the X-User-Id and X-User-Role headers
  worker.py     delivers approved proposals to the ERP
  erp.py        the ERP client contract and the fake ERP
  delivery.py   delivery-date rules: pure functions
  seed.py       the demo dataset; stands in for the nightly batch
  database.py   database settings
  schema.sql    tables, constraints, indexes
  demo.py, demo.html   the demo page (extra)
tests/          real-PostgreSQL tests, including the concurrency tests
docs/demo.png   the demo page screenshot above
```
