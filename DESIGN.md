# Design

How the service works, why it is built this way, and where its limits are. How to run it is in
`README.md`. The open questions, assumptions and what was not built are in `ASSUMPTIONS.md`.

## The shape

One Docker image runs as two processes: `api` (list, get, approve) and `worker` (delivers
approved proposals to the ERP). PostgreSQL holds all state. A one-shot `seed` stands in for
the nightly batch.

```text
auth gateway ─(X-User-Id, X-User-Role)─▶ api ─▶ PostgreSQL ◀─ seed (one-shot)
                                                    ▲
                                   worker ─claim / record
                                     └─send_order─▶ ERP (a fake here)
```

The proposal row is the delivery queue. There is no separate outbox table: approving sets the
row to `approved` and gives it a `next_attempt_at`, and the worker picks up due rows from the
same table.

| Module | What it does |
|---|---|
| `app/main.py` | The API: list, get, approve; paging cursors |
| `app/identity.py` | Reads the two identity headers |
| `app/delivery.py` | The delivery-date rule and `next_open_day`; pure functions, no I/O |
| `app/worker.py` | One delivery step (claim, send, record), backoff, and the loop |
| `app/erp.py` | The ERP contract from the brief, and the fake ERP |
| `app/schema.sql` | Tables, CHECK constraints, indexes; safe to re-run |
| `app/seed.py` | The demo dataset |
| `app/demo.py`, `demo.html` | The demo page, an extra |

## Status lifecycle

| From | Event | To |
|---|---|---|
| (none) | The batch inserts a proposal | `pending` |
| `pending` | A planner approves, with a deliverable date | `approved` |
| `approved` | The ERP returns a receipt | `sent` |
| `approved` | The ERP rejects the order | `erp_rejected` |
| `approved` | Unavailable, timeout or unexpected error | `approved`, retried later |

`sent` and `erp_rejected` are final. CHECK constraints tie the other columns to the status: for
example `approved_by` is set exactly when the status is not `pending`, `erp_reference` exactly
when it is `sent`, and `next_attempt_at` exactly when it is `approved`. A test breaks two of
these rules and checks that the database refuses the rows.

## Approve

1. Read the proposal, without a lock. Missing: 404. Not `pending`: 409, with who approved it.
2. Check the delivery date: the planner's date if given, else the proposal's. It must be after
   today (UTC) and an open day in the vendor's calendar; a day missing from the calendar counts
   as closed. If not: 422 with the next open day, or none if the calendar has no open day
   from then on.
3. One conditional update: `... SET status = 'approved' ... WHERE id = ... AND status = 'pending'`.
   No row matched: another planner was first, 409. One row: 202.

Two planners can both pass steps 1 and 2, but only one update matches; the other waits for the
row lock, sees the status is no longer `pending`, and gets 409. The connection is in autocommit
mode, so the approval is saved before the response goes out. Approve doesn't wait on the
worker: the worker only locks `approved` rows, and step 1 answers 409 for those without
locking. One narrow exception: if a second planner's update is already waiting behind the
first approval when the worker claims the row, that planner gets the 409 only after the ERP
call.

The answer is 202, not 200: the order reaches the ERP later, through the worker.

## Listing

Filters: vendor, status, a text search (part of the id, item code or approver), and "empty
before delivery". Sorting by any of ten columns, both directions.

**Paging uses a cursor.** Rows are ordered by `(sort column, id)`; the cursor holds the last
row's values, and the next page starts strictly after them. So approving rows on page 1 does not
make page 2 skip rows, as page numbers would. The limit: if a row's own sort value changes
between pages (sorted by status while it gets approved, say), it can move past the cursor and be
missed or shown twice. Snapshot paging would fix that; a review queue doesn't need it.

**Empty before delivery.** The batch sends each proposal's stock, daily sales, and any earlier
order with its arrival date. A proposal is flagged when its stock runs out before its delivery
date. Days are counted from the day the batch counted the stock, not from today, so the sales
since then are taken into account. An earlier order only helps if it arrives before this one,
and only if the stock lasts until it does. These are the batch's numbers, not live ones.

## Delivery

Each worker step runs in one transaction:

1. Claim the approved row that has been due the longest:
   `WHERE status = 'approved' AND next_attempt_at <= now() ... FOR UPDATE SKIP LOCKED LIMIT 1`.
   If none is due, the worker sleeps for 1 second.
2. Send it to the ERP with `order_id` = the proposal id, still holding the row lock, inside a
   30-second safety deadline.
3. Record the outcome on the same row, inside a savepoint.

| ERP outcome | Status | Retry |
|---|---|---|
| Receipt | `sent`, with `erp_reference` and `sent_at` | No |
| Rejected | `erp_rejected`, with the reason | No |
| Unavailable | stays `approved`, with `last_error` | After a wait |
| Timeout, or the safety deadline | stays `approved`, with `last_error` | After a wait |
| Any other error | stays `approved`, logged with a traceback | After a wait |

The wait doubles: 2, 4, 8 seconds and so on, at most 5 minutes, with no limit on attempts. It is
counted from the end of the failed attempt (`clock_timestamp()`), not from the start of the step.
If recording the outcome itself fails, the savepoint rolls back and the step stores only the
error, the attempt count and the next attempt time, so one bad row can't be retried on every
poll or block the queue.

## Why an order is not created twice

This system guarantees three things itself: a proposal is approved once, it is not sent again
after a receipt or rejection is recorded, and while the worker's database session lives, only
that worker can be sending it.

Apart from `ErpUnavailable`, where nothing reached the ERP, every retry resends an order whose
outcome we don't know: the ERP may have created it, but the reply was lost, our 30-second deadline fired, the client failed in an unexpected way,
saving the receipt failed, or the worker's session died during the call. No client can close
these gaps alone. They are all covered by one assumption: **the ERP deduplicates on
`order_id`** and answers a repeated one with the original receipt (`ASSUMPTIONS.md`, Q1).
Every retry sends the same `order_id`, so it gets the original order back instead of creating
a second one. If that assumption is wrong, an order whose outcome is unknown must not be
resent, which needs each attempt recorded before the call; `ASSUMPTIONS.md` says what to build.

## Failure scenarios

| What happens | Result | Why it is safe |
|---|---|---|
| Worker stops before calling the ERP | Transaction rolls back, lock released, row retried | Nothing was sent |
| Worker stops after the ERP created the order, before recording it | Row still `approved`, retried with the same `order_id` | The ERP returns the original receipt |
| ERP times out | Retried after a wait | As above |
| ERP unavailable | Retried after a wait | Nothing reached the ERP |
| ERP rejects | `erp_rejected`, not retried | A resend would be rejected too |
| Recording the outcome fails | Savepoint rolls back; error and next attempt stored | The row can't loop or block the queue |
| ERP call hangs | The 30-second deadline counts it as a timeout | Lock released; same `order_id` next time |
| Worker process hangs while holding a lock | PostgreSQL ends the session after 60 s idle in a transaction | Lock released; same `order_id` next time |
| Two workers | The row lock keeps them off the same row; `SKIP LOCKED` lets the second take the next row instead of waiting | One send in flight per proposal while the claiming session lives |
| Two planners approve the same row | One 202, the rest 409 | Conditional update |
| A planner approves a row being sent | 409 straight away, without waiting | The read takes no lock |
| The calendar changes after approval | The approved date is sent as it is | The ERP may reject; visible as `erp_rejected` |
| Worker restarts | The fake ERP's orders are in a table, not in memory | A retried order still finds its original |
| PostgreSQL restarts or is unreachable | The worker's step rolls back and it reconnects every 5 seconds; API requests fail until it is back | Approved rows wait in the table; same `order_id` next time |

## Trade-offs and known limits

- **The row lock is held during the ERP call.** It is the simplest way to have one send in flight
  per order while the worker's database session lives, but each in-flight send holds a database
  connection. Fine for a few thousand orders
  a day. For much more: a lease column (`claimed_until`) and short transactions.
- **The worker polls every second.** `LISTEN/NOTIFY` would wake it at once; not needed at this
  volume.
- **Retries never give up.** A "needs attention" flag after some attempts would be next.
- **Identity is two trusted headers.** The service must only be reachable through the gateway.
  Compose publishes it on 127.0.0.1 only.
- **"Today" is the UTC date.** Around midnight in Greece it can be a day off.
- **The fake ERP.** The worker runs `StoredFakeErpClient`, which keeps its orders in the
  `fake_erp_orders` table, so restarts and extra workers see the same orders, as with a real ERP.
  Most tests use the in-memory `FakeErpClient`, which they script call by call; the restart
  test uses `StoredFakeErpClient`.
- **No total counts** in list responses: one query per page instead of two.
- **Speed, measured once by hand, not by a test.** 10 requests each with
  `curl -w "%{time_total}"` against the 2,000-row seed on a laptop: a list page took 5 to 10 ms
  (median), one proposal about 4 ms. Approve was not timed.
- **On Windows**, psycopg's async mode can't use the default event loop, so the worker and tests
  ask for the selector loop, and the README starts uvicorn with it.

## How it is tested

Every test that needs a database runs against a real PostgreSQL. The ones that matter most:

- **20 simultaneous approvals** of one proposal: exactly one 202 and nineteen 409s.
- **4 workers** draining 50 approved proposals: every `order_id` reaches the ERP exactly once.
- **A worker skips a row another worker is sending** (`SKIP LOCKED`) instead of waiting for it.
- **Approve through the API, then deliver**: the ERP receives exactly the approved order, with
  the delivery date the planner chose.
- **Every ERP outcome**, including a lost reply: the retry gets the original reference.
- **A worker interrupted mid-call**, after the ERP created the order: nothing is recorded, another
  worker can claim the row, and the resend gets the original reference. This cancels the task
  inside the process; a process that dies outright relies on PostgreSQL rolling back the closed
  connection, and is not tested.
- **The fake ERP restarted** mid-delivery: it still knows the order, and numbering carries on.
- **Paging while approving** every row of each page: every pending row is seen once.
- **Delivery-date rules**: weekends, holidays, year boundaries, past dates, an empty calendar.
- **The seed** is repeatable, and the database refuses rows that break the status rules (two
  of them are tested).

Each safeguard was also broken on purpose to see a test fail: the status check in the approve
update, the worker's row lock, `SKIP LOCKED` on its own, the savepoint, the fake ERP's
deduplication, and the paging comparison. CI runs the tests, and also starts the whole project with
`docker compose up --build` on a clean machine.
