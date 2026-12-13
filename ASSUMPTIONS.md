# Assumptions and open questions

The brief leaves gaps on purpose. Below are the questions I would ask, what I assumed instead,
and what changes if I'm wrong. They are ranked by how much the answer would change the design.

## 1. Open questions, assumptions, and what happens if I'm wrong

### Q1. ERP team: if we send the same `order_id` twice, do you create one order or two? And what does the second call return?

**Assumed:** One order. The second call returns the original receipt.

**Why:** This is the only way to deliver both "reliably" and "never twice". When `send_order`
times out, we can't know whether the order was created. Retrying with the same `order_id` is
safe only if the ERP deduplicates on it. The contract calls `order_id` "your identifier for the
order", which suggests the ERP stores it.

**If wrong:** A lost reply, or a crash after sending, creates a duplicate order. The fix:
- Stop retrying after `ErpTimeout`.
- Add a `delivery_unknown` state.
- Reconcile, through an ERP lookup if one exists, otherwise by hand.

That is about a day of work plus an ops process. If the ERP *rejects* a resend as a duplicate,
we would wrongly mark a delivered order as rejected. Treating "rejected after an earlier
timeout" as needs-review would take a few hours.

This is the most expensive assumption, so the design keeps it easy to change: every ERP
outcome is mapped to a status in one function (`send_and_record` in `app/worker.py`).

### Q2. Product owner: what does the nightly batch do with proposals that are still pending, or approved but not yet sent, from earlier nights?

**Assumed:** It only inserts new rows and never touches existing ones.

**Why:** The brief only says the batch generates proposals. Changing rows that planners are
working on, or that are on their way to the ERP, would surprise them.

**If wrong:** The batch could re-propose an item that is already approved. A planner could then
approve both, which is a business duplicate that `order_id` deduplication can't see. It needs a
supersede rule, a uniqueness rule for open proposals per item, and coordination with the batch
window. Medium to high cost: it touches the data model and another team's job. One open
proposal per item could later be enforced by the database with a partial unique index.

### Q3. Product owner / ERP team: after the ERP rejects an order, can planners fix it and resubmit?

**Assumed:** No. A rejection is final here and is handled outside this system.

**Why:** The brief only asks for approving. Resubmitting needs an edit flow and a new order
identity, which is a product decision, not something to guess.

**If wrong:** We need an edit-and-resubmit flow. Each resubmission also needs a new `order_id`,
because the ERP has already seen the old one, which changes the rule that `order_id` is the
proposal id. Medium cost.

### Q4. ERP team: which rejection reasons are permanent, what is the client deadline, and is there a rate limit?

**Assumed:** Every `ErpRejected` is permanent, the client gives up in under 30 s, and there is
no rate limit.

**Why:** The contract says the ERP "received the order and refused it", which reads as a
decision. Passing problems have their own exceptions: `ErpUnavailable` and `ErpTimeout`. A few
thousand orders a day is too few to expect a rate limit.

**If wrong:** A temporary rejection, such as "maintenance, try later", would strand an order as
`erp_rejected`. We would classify reasons and retry the temporary ones. Low to medium cost. A
rate limit would mean throttling the worker, which is low cost.

### Q5. Planners: is the vendor calendar complete and authoritative, is there a lead time per vendor, and which timezone defines "today"?

**Assumed:** A day missing from the calendar counts as closed. The earliest delivery is
tomorrow. "Today" is the UTC date.

**Why:** A missing day can't be confirmed as open, so refusing it is the safe side. An order
approved today can't be delivered today. UTC gives the server one clear date; for planners in
one country it is at most a few hours off.

**If wrong:** We add a lead-time column and a business timezone. Low cost: the date rules are
pure functions in one module, `app/delivery.py`.

### Q6. Planners: do you need the ERP reference immediately after approving?

**Assumed:** No. Approving answers right away (202), and the worker sends the order within
seconds. The planner sees `sent` with the ERP reference, or the rejection reason, on the next
refresh.

**Why:** The brief says approving "makes the order go to the ERP", not that the planner waits
for it. With a worker, a slow or unavailable ERP never blocks a planner, and retries happen in
one place.

**If wrong:** Approve would try one send inline and fall back to the worker. That means two send
paths, both of which must hold the row lock. Medium cost.

### Q7. Planners: what do you need next to each proposal to decide? Where do stock and incoming orders come from?

**Assumed:** With each proposal, the night batch sends what it saw:
- units in stock,
- average units sold per day,
- units ordered earlier that haven't arrived yet, and when they arrive.

**Why:** The brief's data model has no stock figures, but a planner can't judge a quantity
without them. The batch already works out each proposal from these numbers, so it can store
them at the same time.

The screen shows how many days the stock lasts. It shows it in red when the shelf will be empty before this delivery arrives, taking the earlier order into account. These are the batch's numbers, not live ones, so the days are counted from the day the
batch ran, not from today.

**If wrong:**
- **Planners need live numbers.** The API must read stock and open orders from the ERP or warehouse system whenever it shows the list. That is a new connection to another system, with its own failures and caching. Medium cost.
- **The batch can't send them.** The columns stay empty and the screen shows a dash. Nothing breaks.

### Q8. Product owner: may any planner approve any proposal? Do large orders need a second approver?

**Assumed:** Any planner can approve anything, with one approval.

**Why:** The brief has two roles, planner and viewer, and no limits per planner.

**If wrong:** We scope planners to vendors and add an approval-count rule. Low to medium cost.

## 2. Decided without asking (cheap to reverse)

- **Approving again returns 409.** Approving a proposal that is no longer `pending` returns
  409 with its current status, even for a double click by the same planner.
- **Retries never stop.** Transient failures retry with no attempt limit, waiting 2 s, 4 s,
  8 s and so on, at most 5 minutes. Stuck rows are visible through `delivery_attempts` and
  `last_error`.
- **The worker sends the approved date as it is.** It does not re-check the delivery date
  before sending. If the calendar changed after approval, the ERP may reject the order.
- **The worker holds the row lock during the ERP call.** This is the simplest way to guarantee
  one send in flight per order. Each in-flight send holds the worker's database connection, which
  is fine for a few thousand orders a day.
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
