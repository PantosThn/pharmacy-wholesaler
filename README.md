# Order approval and ERP publishing

The backend behind a pharmacy wholesaler's review queue. Every night a batch writes order
proposals. During the day, planners browse them and approve the right ones. A worker then
delivers each approved order to the ERP: reliably, and never twice.

## Run it

```bash
docker compose up --build
```

- API: http://localhost:8000. Interactive docs are at http://localhost:8000/docs.
- Demo page: http://localhost:8000/demo. It is an extra, not part of the brief. It is on only
  when `DEMO_ENABLED=true`, which `compose.yaml` sets; anywhere else `/demo` answers 404.

| Service | What it does |
|---|---|
| `db` | PostgreSQL 17 |
| `seed` | Creates the tables and about 2,000 proposals, then exits. It skips seeding if data already exists |
| `api` | The HTTP API |
| `worker` | Sends approved proposals to the fake ERP |

The seed's dates are relative to the day it runs. To rebuild them later (this also empties
the fake ERP's orders):

```bash
docker compose run --rm seed python -m app.seed --reset
```

## Try it

Every request needs the two headers the auth gateway would normally set:

```bash
curl -H "X-User-Id: maria" -H "X-User-Role: planner" \
  "localhost:8000/proposals?status=pending&vendor_id=VEN-01&sort=delivery_date&limit=5"
```

```bash
curl -X POST -H "X-User-Id: maria" -H "X-User-Role: planner" \
  localhost:8000/proposals/<proposal-id>/approve
```

| Endpoint | What it does |
|---|---|
| `GET /proposals` | List proposals. Filters: `vendor_id`, `status`, `search` (part of the id, item code or approver), and `empty_before_delivery=true` (only proposals whose stock runs out before they arrive). Sorting: `sort` and `order`. Paging: `limit`, plus the `cursor` returned as `next_cursor` |
| `GET /proposals/{id}` | Get one proposal |
| `POST /proposals/{id}/approve` | Approve a proposal, for planners only. Optional body: `{"delivery_date": "YYYY-MM-DD"}` |

## Tests

The tests run against a real PostgreSQL, the compose `db` service, in a separate `app_test`
database:

```bash
docker compose run --build --rm api pytest
```

Lint and type checks:

```bash
docker compose run --build --rm api sh -c "ruff check . && ruff format --check . && mypy ."
```

Without Docker for the app, you need Python 3.12+, [uv](https://docs.astral.sh/uv/), and the
database running on localhost:5433 (the compose `db` service publishes it there, because 5432 is often taken):

```bash
docker compose up -d db
```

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
  the ERP, and records the outcome on the same row. Two workers never send the same order at the
  same time.
- **Retries reuse the same order id.** Every retry sends the same `order_id`, which is the
  proposal id. The ERP is assumed to deduplicate on it, so a lost reply never turns into a second
  order (`ASSUMPTIONS.md`, question 1).
- **Delivery dates are checked.** A delivery date must be after today and an open day in the
  vendor's calendar. Otherwise the approval is refused and the response suggests the next open day.

| Status | Meaning |
|---|---|
| `pending` | Waiting for a planner |
| `approved` | Approved and queued. While the ERP is unreachable, `delivery_attempts` and `last_error` show the retries |
| `sent` | The ERP accepted it; see `erp_reference` |
| `erp_rejected` | The ERP refused it; see `erp_rejection_reason` |

Design notes, the failure-scenario table and the requirements are in
`spec/1-order-approval-erp-publishing/`. The open questions and assumptions are in
`ASSUMPTIONS.md`.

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
```
