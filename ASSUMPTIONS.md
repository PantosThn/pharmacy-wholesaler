# Assumptions and open questions

The brief leaves gaps on purpose. Below are the questions I would ask, what I assumed instead,
and what changes if I'm wrong. They are ranked by how much the answer would change the design.

## 1. Open questions, assumptions, and what happens if I'm wrong

### Q1. ERP team: if we send the same `order_id` twice, do you create one order or two? What does the second call return, and for how long do you remember an `order_id`?

**Assumed:** One order. The second call returns the original receipt, for as long as we might
still resend the order.

**Why:** This is the only way to deliver both "reliably" and "never twice". When `send_order`
times out, we can't know whether the order was created. Retrying with the same `order_id` is
safe only if the ERP deduplicates on it. The contract calls `order_id` "your identifier for the
order", which suggests the ERP stores it.

**If wrong:** Several paths resend an order whose outcome we don't know: a timeout (the
client's, or our own 30 s deadline), an unexpected error from the client, a receipt we got but
failed to save, and a worker that died during the call. Without deduplication, each of these can
create a duplicate. The fix:
- Record each attempt before calling the ERP, in its own committed transaction. Today a crash
  during the call rolls the whole step back and leaves no trace. This means replacing the row
  lock held during the call with a short claim (a `claimed_until` lease) and short transactions.
- Never resend an order whose outcome is unknown: move it to a `delivery_unknown` state instead.
- Reconcile those, through an ERP lookup if one exists, otherwise by hand.

That is two to three days of work plus an ops process. Every resend decision is made in
`app/worker.py`, so the API would only learn one new status. If the ERP *rejects* a resend as
a duplicate, we would wrongly mark a delivered order as rejected. Treating "rejected after an
earlier timeout" as needs-review would take a few hours. If the ERP forgets an `order_id` after
some time, retries must stop before then: a cap on attempts or on age. Low cost.

### Q2. Product owner: what does the nightly batch do with proposals that are still pending, or approved but not yet sent, from earlier nights?

**Assumed:** It only inserts new rows. It never changes or deletes existing ones, and never
proposes an item that already has a pending or approved proposal.

**Why:** The brief only says the batch generates proposals. Changing rows that planners are
working on, or that are on their way to the ERP, would surprise them. And a batch that proposed
items still waiting for review again would add a copy to the queue every night, so it most
likely skips them already.

**If wrong:**
- **It proposes an item that is already open.** A planner could approve both: a business
  duplicate that `order_id` deduplication can't see. That needs a supersede rule, a rule of one
  open proposal per item (the database can enforce it with a partial unique index), and
  coordination with the batch window. Medium to high cost: it touches the data model and
  another team's job.
- **It changes or deletes rows in place.** A planner could approve figures they never saw,
  because approve only checks that the row is still `pending`; approve would then send the
  version the planner saw and answer 409 if it changed. An approved row not yet sent would go
  to the ERP with figures nobody approved, or not at all; the batch must only touch pending
  rows. Low cost.

### Q3. Product owner / ERP team: after the ERP rejects an order, can planners fix it and resubmit?

**Assumed:** No. A rejection is final here and is handled outside this system.

**Why:** The brief only asks for approving. Resubmitting needs an edit flow and a new order
identity, which is a product decision, not something to guess.

**If wrong:** We need an edit-and-resubmit flow. Each resubmission also needs a new `order_id`,
because the ERP has already seen the old one, which changes the rule that `order_id` is the
proposal id. Medium cost.

### Q4. Planners: do you need the ERP reference immediately after approving?

**Assumed:** No. Approving answers right away (202), and the worker sends the order within
seconds. The planner sees `sent` with the ERP reference, or the rejection reason, on the next
refresh.

**Why:** The brief says approving "makes the order go to the ERP", not that the planner waits
for it. With a worker, a slow or unavailable ERP never blocks a planner, and retries happen in
one place.

**If wrong:** Approve would try one send inline and fall back to the worker. That means two send
paths, both of which must hold the row lock. Medium cost.

### Q5. Planners: what do you need next to each proposal to decide? Where do stock and incoming orders come from?

**Assumed:** With each proposal, the night batch sends what it saw:
- units in stock,
- average units sold per day,
- units ordered earlier that haven't arrived yet, as one total with one arrival date.

**Why:** The brief's data model has no stock figures, but a planner can't judge a quantity
without them. The batch already works out each proposal from these numbers, so it can store
them at the same time.

The screen shows how many days the stock lasts, and shows it in red when the shelf will be
empty before this delivery arrives, taking the earlier order into account. These are the
batch's numbers, not live ones, so the days are counted from the day the batch ran, not from
today.

**If wrong:**
- **Planners need live numbers.** The API must read stock and open orders from the ERP or
  warehouse system whenever it shows the list. That is a new connection to another system, with
  its own failures and caching. Medium cost.
- **Several earlier orders arrive on different days.** One total with one date can't describe
  them, and the red warning can be too optimistic. Exact figures need one row per open order.
  Low to medium cost.
- **The batch can't send them.** The columns stay empty and the screen shows a dash. Nothing
  breaks.

### Q6. ERP team: which rejection reasons are permanent, what is the client deadline, and is there a rate limit?

**Assumed:** Every `ErpRejected` is permanent, the client gives up in under 30 s, and there is
no rate limit.

**Why:** The contract says the ERP "received the order and refused it", which reads as a
decision. Passing problems have their own exceptions: `ErpUnavailable` and `ErpTimeout`. A
client deadline is usually a few seconds; the worker's own 30 s deadline
(`SAFETY_DEADLINE_SECONDS`) is only a backstop for a client that never gives up. A few thousand
orders a day is too few to expect a rate limit.

**If wrong:**
- **Some rejections are temporary**, such as "maintenance, try later". They would strand orders
  as `erp_rejected`. We would classify reasons and retry the temporary ones. Low to medium cost.
- **The client needs more than 30 s.** Our deadline would cut slow calls short and resend them,
  relying on Q1. We would raise `SAFETY_DEADLINE_SECONDS`, keeping it below the worker's 60 s
  `idle_in_transaction_session_timeout`. Low cost.
- **There is a rate limit.** We would throttle the worker. Low cost.

### Q7. Product owner: may any planner approve any proposal? Do large orders need a second approver?

**Assumed:** Any planner can approve anything, with one approval.

**Why:** The brief has two roles, planner and viewer, and no limits per planner.

**If wrong:** We scope planners to vendors and add an approval-count rule. Low to medium cost.

### Q8. Planners: is the vendor calendar complete and authoritative, is there a lead time per vendor, and which timezone defines "today"?

**Assumed:** A day missing from the calendar counts as closed. The earliest delivery is
tomorrow. "Today" is the UTC date.

**Why:** A missing day can't be confirmed as open, so refusing it is the safe side. An order
approved today can't be delivered today. UTC gives the server one clear date; for planners in
one country it is at most a few hours off.

**If wrong:** If missing days can be open, planners get a 422 for a day the vendor delivers and
are pushed to a later one. If the calendar isn't the vendor's real one, the ERP rejects orders
we accepted (visible as `erp_rejected`). Lead times and a business timezone need a column and
a setting. All low cost: the date rules are
pure functions in `app/delivery.py`, "today" comes from one function (`today_utc()` in
`app/main.py`), and the batch's day from one SQL expression next to it
(`RUNS_OUT_BEFORE_DELIVERY`).

## 2. Decided without asking (cheap to reverse)

- **Approving again returns 409.** Approving a proposal that is no longer `pending` returns
  409 with its current status, even for a double click by the same planner.
- **A closed or past date is refused, not moved.** Approve answers 422 with the vendor's next
  open day. The planner can approve for another open day instead, which replaces
  `delivery_date`; the batch's original date is not kept.
- **Retries never stop.** `ErpUnavailable`, `ErpTimeout`, our own 30 s deadline and any error
  outside the contract are retried with no attempt limit, waiting 2 s, 4 s, 8 s and so on, at
  most 5 minutes. An unexpected error is treated like a timeout: the order may have reached the
  ERP, so it is resent with the same `order_id`, which is safe under Q1. Stuck rows are visible
  through `delivery_attempts`, `last_error` and the logged traceback.
- **The worker sends the approved date as it is.** It does not re-check the delivery date
  before sending. If the calendar changed after approval, the ERP may reject the order.
- **The worker holds the row lock during the ERP call.** This is the simplest way to keep one
  send in flight per order while the worker's database session lives; if the session dies
  during the call, Q1 covers the resend. Each in-flight send holds the worker's database
  connection, which is fine for a few thousand orders a day.
- **Paging uses a cursor, not page numbers.** With page numbers, approving rows on page 1 would
  make page 2 skip rows. A row whose own sort value changes between pages (say, sorted by status
  while it is approved) can still be missed or shown twice. There are no total counts.
- **Identity is two trusted headers.** The gateway sets `X-User-Id` and `X-User-Role`; the
  service must not be reachable without it.

## 3. Not built, and what I would do next

- **Reject, edit, cancel and bulk approve.** The brief only asks for approve. I would start with
  reject, which keeps the queue clean, then bulk approve.
- **Alerts for stuck deliveries.** For example, a proposal still `approved` after 15 minutes, or
  a spike in rejections for one vendor. I would add metrics and alerts on these.
- **History of each delivery attempt.** Today only the last error is kept. I would add an
  attempts table if operations needs the full history.
- **Faster wake-up.** The worker polls every second. `LISTEN/NOTIFY` would wake it instantly.
  Not needed at this volume.
- **Migrations.** One idempotent `schema.sql` is enough until the first deploy. After that, I
  would use Alembic.
- **Real authentication**, and rate limiting towards the ERP.
- **Smarter retries.** These would be next if the ERP can be down for long:
  - Random jitter in the wait, so stuck orders don't all retry in the same second when the ERP comes back.
  - A "needs attention" flag after, say, 10 attempts, while still retrying.
  - A circuit breaker. After a few "unavailable" answers in a row, pause all sending and probe with one order, instead of every order retrying on its own.
  - Stopping retries once the delivery date has passed. That last one is a product decision.
