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

You need **Python 3.12 or newer** and **[uv](https://docs.astral.sh/uv/)** (uv installs the rest),
plus a real **PostgreSQL**: the service relies on PostgreSQL features (row locks with
`SKIP LOCKED`, CHECK constraints), so there is no file-database fallback.

Pick **one** of the two options below and follow only its steps.

The `--loop asyncio:SelectorEventLoop` option is for Windows: the PostgreSQL driver's async mode
can't use the event loop Windows picks by default. On macOS and Linux it changes nothing.

### Option A: only the database in Docker (simplest)

The database listens on **localhost:5433** with the user, password and database name that the
code uses by default, so you don't set any database settings.

1. Start the database. With Docker Compose:

   ```bash
   docker compose up -d db
   ```

   **No Docker Compose?** One command does the same with plain Docker or Podman (use `podman`
   instead of `docker` if that is what you have):

   ```bash
   docker run -d --name pharmacy-db -e POSTGRES_USER=app -e POSTGRES_PASSWORD=app -e POSTGRES_DB=app -p 127.0.0.1:5433:5432 postgres:17
   ```

   After a restart of your computer, start it again with `docker start pharmacy-db`
   (or `podman start pharmacy-db`).

2. In a terminal, turn the demo page on. Make sure no old database settings are left over (they
   would point the app at the wrong port):

   ```bash
   unset DATABASE_URL TEST_DATABASE_URL
   ```

   ```bash
   export DEMO_ENABLED=true
   ```

   Windows PowerShell: `Remove-Item Env:DATABASE_URL, Env:TEST_DATABASE_URL -ErrorAction SilentlyContinue`,
   then `$env:DEMO_ENABLED = "true"`.

3. Install, create the tables and the demo data, and start the API:

   ```bash
   uv sync
   ```

   ```bash
   uv run python -m app.seed
   ```

   ```bash
   uv run uvicorn app.main:app --port 8000 --loop asyncio:SelectorEventLoop
   ```

4. In a **second terminal**, start the worker:

   ```bash
   uv run python -m app.worker
   ```

5. Open http://localhost:8000/demo. Tests: `uv run pytest`.

### Option B: PostgreSQL installed on your machine

1. Install PostgreSQL (tested with version 17). It usually runs on port **5432**.
   - Windows: the installer from https://www.postgresql.org/download/windows/. Remember the
     password you choose for the `postgres` user.
   - macOS: `brew install postgresql@17`, then `brew services start postgresql@17`.
   - Linux: your package manager, for example `sudo apt install postgresql`.

2. Create the app's user and database. Open `psql` as the admin user (Windows: "SQL Shell (psql)"
   in the Start menu; macOS: `"$(brew --prefix postgresql@17)/bin/psql" postgres`, because
   Homebrew doesn't put this version's `psql` on the PATH; Linux: `sudo -u postgres psql`) and run:

   ```sql
   CREATE ROLE app LOGIN PASSWORD 'app' CREATEDB;
   CREATE DATABASE app OWNER app;
   ```

   `CREATEDB` lets the tests create their own `app_test` database.

3. In **every** terminal you use (the API's and the worker's), point the app at port 5432 and turn
   the demo on:

   ```bash
   export DEMO_ENABLED=true DATABASE_URL=postgresql://app:app@localhost:5432/app TEST_DATABASE_URL=postgresql://app:app@localhost:5432/app_test
   ```

   Windows PowerShell:

   ```powershell
   $env:DEMO_ENABLED = "true"
   $env:DATABASE_URL = "postgresql://app:app@localhost:5432/app"
   $env:TEST_DATABASE_URL = "postgresql://app:app@localhost:5432/app_test"
   ```

4. Then the same commands as Option A, steps 3 to 5: `uv sync`, the seed, the API, and the worker
   in a second terminal.

### If something goes wrong

| You see | Why | Fix |
|---|---|---|
| `port 5432 failed: Connection refused` | You set the Option B values, but your database runs in Docker (port 5433) | `unset DATABASE_URL TEST_DATABASE_URL`, then start again |
| `port 5433 failed: Connection refused` | The database container isn't running | `docker compose up -d db`, or `docker start pharmacy-db` / `podman start pharmacy-db` |
| `/demo` answers 404 | `DEMO_ENABLED` isn't set in the API's terminal | `export DEMO_ENABLED=true`, then restart the API |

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

## Try the API: a worked example

| Endpoint | What it does |
|---|---|
| `GET /proposals` | List proposals. Filters: `vendor_id`, `status`, `search` (part of the id, item code or approver), and `empty_before_delivery=true` (only proposals whose stock runs out before they arrive). Sorting: `sort` and `order`. Paging: `limit`, plus the `cursor` returned as `next_cursor` |
| `GET /proposals/{id}` | Get one proposal |
| `POST /proposals/{id}/approve` | Approve a proposal, for planners only. Optional body: `{"delivery_date": "YYYY-MM-DD"}` |

The steps below follow one order from the list to the ERP, then show a retry while the ERP is
down. Run them in order after `docker compose up --build`. The answers are real, from a run on
13 December 2026, shortened where marked. Your ids, dates and times will differ: use the ids
from your own list.

On Windows, run the commands in Git Bash or WSL. Or use the interactive docs at
http://localhost:8000/docs: each endpoint has "Try it out", with fields for the two headers.

**1. Every request needs the two headers that the auth gateway would normally set.**

```bash
curl localhost:8000/proposals
```

```text
{"detail":"Missing or unknown X-User-Id / X-User-Role headers"}      (HTTP 401)
```

**2. List the pending proposals of one vendor, two per page.** The default sort is the delivery
date, so the oldest come first: proposals from earlier nights that nobody approved, whose date has
already passed.

```bash
curl -H "X-User-Id: director" -H "X-User-Role: viewer" \
  "localhost:8000/proposals?status=pending&vendor_id=VEN-01&limit=2"
```

```text
{"items": [
   {"id": "284c3ab4-e5b2-4f55-8aea-5bfb3f70a1b2", "vendor_id": "VEN-01", "item_id": "ITM-02137",
    "quantity": 75, "delivery_date": "2026-12-11", "status": "pending", "delivery_attempts": 0,
    "stock_on_hand": 3, "daily_sales": 8, "runs_out_before_delivery": true, ...},
   {"id": "36a7581e-4f17-4a4e-a2d9-79705115898b", "item_id": "ITM-00542", ...}],
 "next_cursor": "eyJzb3J0IjoiZGVsaXZlcnlfZGF0ZSIs..."}                (shortened)
```

Keep the first two ids from your list for the next steps:

```bash
ID=284c3ab4-e5b2-4f55-8aea-5bfb3f70a1b2
```

```bash
ID2=36a7581e-4f17-4a4e-a2d9-79705115898b
```

The next page is `&cursor=` plus the `next_cursor` you got. It starts right after the last row
you saw, so approving rows on this page doesn't make the next one skip any.

**3. A viewer can look but not approve.**

```bash
curl -X POST -H "X-User-Id: director" -H "X-User-Role: viewer" localhost:8000/proposals/$ID/approve
```

```text
{"detail":"Only planners can approve proposals"}                     (HTTP 403)
```

**4. A day the vendor doesn't deliver is refused, with the next open day.** VEN-01 delivers
Monday to Friday. Use any coming Saturday:

```bash
curl -X POST -H "X-User-Id: maria" -H "X-User-Role: planner" -H "Content-Type: application/json" \
  -d '{"delivery_date": "2026-12-19"}' localhost:8000/proposals/$ID/approve
```

```text
{"detail":{"code":"delivery_date_not_open","delivery_date":"2026-12-19",
           "next_open_day":"2026-12-21"}}                            (HTTP 422)
```

**5. Approve for the suggested day.** The answer is 202: the approval is saved, and the worker
sends the order next.

```bash
curl -X POST -H "X-User-Id: maria" -H "X-User-Role: planner" -H "Content-Type: application/json" \
  -d '{"delivery_date": "2026-12-21"}' localhost:8000/proposals/$ID/approve
```

```text
{"id":"284c3ab4-...","delivery_date":"2026-12-21","status":"approved","approved_by":"maria",
 "approved_at":"2026-12-13T20:18:24.307505Z","delivery_attempts":0,
 "next_attempt_at":"2026-12-13T20:18:24.307505Z",...}                (HTTP 202, shortened)
```

**6. A second planner is too late.** Only one approval can win; the answer says who won.

```bash
curl -X POST -H "X-User-Id: nikos" -H "X-User-Role: planner" localhost:8000/proposals/$ID/approve
```

```text
{"detail":{"code":"not_pending","status":"approved","approved_by":"maria"}}   (HTTP 409)
```

**7. A second later, the order is in the ERP.**

```bash
curl -H "X-User-Id: director" -H "X-User-Role: viewer" localhost:8000/proposals/$ID
```

```text
{"id":"284c3ab4-...","status":"sent","erp_reference":"ERP-1000010","delivery_attempts":1,
 "sent_at":"2026-12-13T20:18:25.145535Z","last_error":null,...}      (shortened)
```

The fake ERP's normal mode also fails or refuses about one call in five, so you may see
`delivery_attempts: 2`, or `erp_rejected` with a reason.

**8. Take the fake ERP down, then approve the second proposal.** (This switch is part of the demo;
only planners can use it.)

```bash
curl -X PUT -H "X-User-Id: maria" -H "X-User-Role: planner" -H "Content-Type: application/json" \
  -d '{"mode": "down"}' localhost:8000/demo/erp-mode
```

```bash
curl -X POST -H "X-User-Id: maria" -H "X-User-Role: planner" -H "Content-Type: application/json" \
  -d '{"delivery_date": "2026-12-21"}' localhost:8000/proposals/$ID2/approve
```

About 10 seconds later, it is still approved and the worker is retrying:

```bash
curl -H "X-User-Id: director" -H "X-User-Role: viewer" localhost:8000/proposals/$ID2
```

```text
{"status":"approved","delivery_attempts":3,
 "last_error":"ErpUnavailable: fake ERP: connection refused","erp_reference":null,...}
```

**9. Bring the ERP back.** Within a few seconds, at its next attempt, the order goes out with the
same `order_id`:

```bash
curl -X PUT -H "X-User-Id: maria" -H "X-User-Role: planner" -H "Content-Type: application/json" \
  -d '{"mode": "normal"}' localhost:8000/demo/erp-mode
```

A few seconds later:

```bash
curl -H "X-User-Id: director" -H "X-User-Role: viewer" localhost:8000/proposals/$ID2
```

```text
{"status":"sent","delivery_attempts":4,"last_error":null,"erp_reference":"ERP-1000011",...}
```

The worker's log (`docker compose logs worker`) shows the waits doubling:

```text
proposal_id=284c3ab4-... attempt=1 outcome=sent erp_reference=ERP-1000010
proposal_id=36a7581e-... attempt=1 outcome=retry wait_seconds=2 error=ErpUnavailable: fake ERP: connection refused
proposal_id=36a7581e-... attempt=2 outcome=retry wait_seconds=4 error=ErpUnavailable: fake ERP: connection refused
proposal_id=36a7581e-... attempt=3 outcome=retry wait_seconds=8 error=ErpUnavailable: fake ERP: connection refused
proposal_id=36a7581e-... attempt=4 outcome=sent erp_reference=ERP-1000011
```

Normal mode still fails now and then, and a second run showed the case that matters most: a
lost reply. The ERP created the order, but its answer never arrived. The worker sent the same
`order_id` again and got the same reference back, so the ERP has one order, not two:

```text
proposal_id=36a7581e-... attempt=4 outcome=retry wait_seconds=16 error=ErpTimeout: fake ERP: order created but the response was lost
proposal_id=36a7581e-... attempt=5 outcome=sent erp_reference=ERP-1000009
```

**10. Search, and the urgent filter.**

```bash
curl -H "X-User-Id: director" -H "X-User-Role: viewer" "localhost:8000/proposals?search=maria&status=sent"
```

```bash
curl -H "X-User-Id: director" -H "X-User-Role: viewer" "localhost:8000/proposals?status=pending&empty_before_delivery=true"
```

The first finds the two orders Maria just approved. The second lists only the pending proposals
whose shelf will be empty before their delivery arrives.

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
