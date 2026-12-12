# Data Science Spec 1: Order Approval and ERP Publishing

> **Scope note.** This project has no model, label or training data. This spec owns the data and domain side: what the rows mean, the rules they must obey, the seed dataset, and the invariants the tests must prove. Template sections that only apply to ML say N/A. `tech-spec.md` owns how the service implements all of this.

## Overview

A nightly batch writes order proposals: one vendor, one item, a quantity and a requested delivery date. Planners review and approve them during the day, and every approved proposal must become exactly one order in the ERP. This spec defines the proposal lifecycle, the delivery-date rule against `vendor_calendar`, the seed dataset, and the acceptance invariants.

## Problem Framing

Human-in-the-loop decision support. The batch proposes, a planner decides, and the service carries the decision to the ERP. Planners browse and approve; viewers only browse. The output is one ERP order per approved proposal, and the review queue shows its ERP reference or rejection reason.

## Goals

- Planners filter, sort and page the queue without skipped or repeated rows, even while rows change status.
- An approved proposal creates exactly one ERP order despite timeouts, outages, crashes and parallel workers.
- No proposal is approved with a delivery date that is today or earlier, or a day the vendor cannot deliver.
- A deterministic, realistic seed dataset exercises every rule above.

## Non-Goals

- Generating proposals (the nightly batch). `seed.py` stands in for it.
- Rejecting, editing, cancelling or bulk-approving proposals. The only edit is the delivery date, at approval time.
- Reconciling with the ERP beyond the documented `send_order`.
- Forecasting or optimising quantities.

## Target / Label / Outcome Definition

N/A as a model target. The outcome tracked per proposal: it ends `sent` with an `erp_reference`, or `erp_rejected` with a reason, and each `sent` proposal matches exactly one ERP order.

## Unit Of Analysis

One proposal is one ERP order: one vendor, one item, one quantity, one delivery date. `ErpOrder.order_id` is the proposal `id` and never changes across retries.

## Data Sources

| Source | Owner/System | Grain | Refresh | Access | Notes |
|---|---|---|---|---|---|
| `order_proposals` | Nightly batch (here: `seed.py`) | Proposal | Inserted nightly; status updated by this service | Read/write | Starts `pending`. Also carries the batch's stock figures: stock on hand, daily sales, units on order and their arrival date |
| `vendor_calendar` | Unknown (Open Question 5) | Vendor × date | Assumed static during a day | Read | `is_open` = vendor delivers that day; a missing row counts as closed |
| Caller identity | Upstream auth gateway | Request | Per request | `X-User-Id`, `X-User-Role` headers | Roles: `planner`, `viewer` |
| ERP | ERP team (here: `FakeErpClient`) | Order | Per call | `ErpClient.send_order` | Receipt, rejection, unavailable, timeout |

## Dataset Definition

`python -m app.seed` builds the dataset relative to the UTC date it runs on ("today"), with a fixed RNG seed. Every timestamp is derived from that date, never from the current time.

**Vendors.** 8 vendors, `VEN-01` to `VEN-08`, with skewed sizes (share of items: 25, 20, 15, 12, 10, 8, 6, 4 %) and different delivery days:

| Vendors | Delivery weekdays |
|---|---|
| VEN-01 to VEN-04 | Mon–Fri |
| VEN-05, VEN-06 | Mon, Wed, Fri |
| VEN-07 | Tue, Thu |
| VEN-08 | Mon–Sat |

**Calendar.** One row per vendor per date from today − 7 to today + 119 (127 days, 1,016 rows). A day is closed when it is not a delivery weekday for that vendor, a fixed holiday (1 Jan, 1 May, 25 Dec, 26 Dec), or one of 3 random closure days per vendor (stock-take).

**Stock figures.** For each proposal, the seed records what the batch saw:
- **Daily sales:** the quantity divided by 7 to 21 days. Each order covers one to three weeks.
- **Stock on hand:** enough for 0.3 to 1.5 times the days until delivery, so some proposals run out first.
- **On order:** about 40 % of items have earlier orders, arriving 1 to (days until delivery + 5) days after the batch.

A separate random generator keeps every other seeded value unchanged.

**Items.** 2,500 items, `ITM-00001` to `ITM-02500`. Each is supplied by exactly one vendor and sold in one fixed pack size from {1, 5, 10, 12, 20, 24, 50, 100}.

**Proposals.** Exactly 2,000:

| Slice | Rows | Status | `created_at` | `delivery_date` |
|---|---|---|---|---|
| Last night's batch, awaiting review | 1,690 | `pending` | Yesterday 22:00 UTC + up to 30 min | First open day ≥ today + lead, lead 1–14 days. About 8 % are moved onto a closed day within today + 1 to today + 21 (calendar changed after the batch) |
| Last night's batch, approved but not yet delivered | 10 | `approved` | As above | A deliverable date |
| Earlier nights, delivered | 240 | `sent` | 2–3 days ago | An open day after creation |
| Earlier nights, refused | 30 | `erp_rejected` | 2–3 days ago | An open day after creation |
| Earlier nights, never reviewed | 30 | `pending` | 2–3 days ago | At least 10 of them before today (stale) |

Quantity = pack size × packs, with packs from 1 to 40, skewed toward small values.

Every non-pending row carries `approved_by` (one of 3 planner ids) and an `approved_at` 30–60 minutes after `created_at`. By status:
- **`approved` (10 rows):** `delivery_attempts = 0` and `next_attempt_at = approved_at`, so the worker delivers them as soon as it starts.
- **`sent`:** `sent_at` after `approved_at`, an `erp_reference` (`ERP-` and 6 digits), and 1–3 `delivery_attempts`.
- **`erp_rejected`:** a reason from a fixed list, and 1–3 `delivery_attempts`.

## Data Processing

### Status lifecycle

| From | Event | To | Fields set |
|---|---|---|---|
| (none) | Batch insert | `pending` | |
| `pending` | Planner approves with a deliverable date | `approved` | `approved_by`, `approved_at`, `delivery_date`, `next_attempt_at` |
| `approved` | ERP returns a receipt | `sent` | `erp_reference`, `sent_at`; clears `next_attempt_at` |
| `approved` | ERP rejects | `erp_rejected` | `erp_rejection_reason`; clears `next_attempt_at` |
| `approved` | Unavailable, timeout or unexpected error | `approved` | `delivery_attempts` + 1, `last_error`, `next_attempt_at` (backoff) |

`sent` and `erp_rejected` are terminal. No other transition exists.

### Delivery-date rule

A date is deliverable for a vendor when it is later than `today` and `vendor_calendar` has `is_open = true` for that vendor and date. A missing row counts as closed. `today` is the UTC date, computed by the caller and passed in, so the rule stays a pure function.

At approval, the target date is the planner's `delivery_date` if given, else the proposal's. If the target is not deliverable, approval is refused and the response suggests `next_open_day(calendar, max(target, today + 1))`, or no date when the calendar has none.

### Empty-before-delivery rule

A proposal is urgent (`runs_out_before_delivery`) when its stock won't last until its delivery date. "Today" is the UTC date, and days of stock are stock on hand ÷ daily sales.

An earlier order counts only if both hold:
- it arrives before this delivery, and
- the stock lasts until it arrives.

In that case stock plus that order must last until this delivery. Without the batch's stock figures, a proposal is never urgent.

### Invariants

1. `approved_by` and `approved_at` are set exactly when the status is not `pending`.
2. `erp_reference` and `sent_at` are set exactly when the status is `sent`; `erp_rejection_reason` exactly when it is `erp_rejected`.
3. `next_attempt_at` is set exactly when the status is `approved`, so every approved row can be claimed.
4. Every column from the brief except `approved_by` and `approved_at` is NOT NULL, `quantity > 0`, and `(vendor_id, calendar_date)` is unique.
5. At most one `pending` proposal per item. The seed guarantees this; what the real batch does is Open Question 2.
6. Each proposal is approved at most once and, in effect, sent at most once.

## Feature Design

N/A.

## Model / Method Design

No learned model. Two deterministic methods:

1. **`next_open_day(calendar, from_date)`.** A pure function. `calendar` maps dates to `is_open` for one vendor. It returns the earliest open date on or after `from_date`, searching up to the last date in the calendar, or `None` if there is none. Dates absent from the calendar count as closed. Weekends and holidays are data in the calendar, not code.
2. **Effectively-once delivery.** At-least-once sending plus ERP deduplication on `order_id` (assumption A1). This system guarantees one approval per proposal and no resend after a receipt or rejection is recorded. While the claiming database session lives, it also allows only one send in flight per proposal. Two gaps remain that this system cannot close alone:
   - The ERP created the order, but the receipt never reached the database.
   - The session died while its ERP call was still running.

   A1 closes both, because every retry carries the same `order_id`.

## Baselines

N/A (greenfield). Instead, each acceptance test must fail against a naive design:
- **Approve that reads, then updates without re-checking the status:** several planners approve the same row (ER-1).
- **Worker that reads, then sends without a row lock:** the same order is sent twice (ER-2).
- **Offset paging:** rows are skipped when approvals shift the list (ER-6).

## Evaluation Plan

Acceptance is ER-1 to ER-6 passing against a real PostgreSQL. Each baseline above must make its test fail; this is checked once by hand during implementation. The tech spec says how the tests run.

## Experiment Tracking And Reproducibility

The RNG seed is fixed, including for the proposal UUIDs, and every timestamp is derived from the UTC run date. Two runs on the same day give identical rows. `--reset` rebuilds the data, for example when a persisted volume has gone stale overnight.

## Monitoring And Drift

No model drift. Useful data checks, not built:
- Approved rows still not sent after 15 minutes.
- `erp_rejected` share per vendor.
- Calendar horizon shorter than 60 days ahead.

## Assumptions

Confirmed by the user on 2026-12-11:
- **A1** The ERP deduplicates on `order_id` and answers a resend with the original receipt. Timeouts and unavailability are therefore retried.
- **A2** A closed or past delivery date blocks approval and suggests the next open day. The planner may approve again with an explicit date, which must pass the same rule.
- **A3** Approval is asynchronous: the API answers 202 and a worker delivers.

Proposed by the agent, accepted by the user without objection on 2026-12-11:
- **A4** Approve is the only planner action.
- **A5** Identity comes from trusted gateway headers.
- **A6** Paging is keyset (cursor) based.
- **A7** `ErpRejected` is final.
- **A8** The seed is deterministic and relative to today.

Agent decisions, cheap to reverse. They are flagged for user review and also go into `ASSUMPTIONS.md`:
- **A9** "Today" is the UTC date, and the earliest deliverable date is tomorrow.
- **A10** A missing calendar row means closed.
- **A11** Approving a non-pending proposal returns 409, including a repeated approve by the same planner.
- **A12** Transient failures retry with no attempt limit. The wait is 2 s, 4 s, 8 s and so on, capped at 5 minutes, counted from the end of the failed attempt.
- **A13** The worker does not re-check the delivery date before sending.

## Open Questions

Ranked by how much the answer would change the design. No product owner, ERP team or planners are available, so each one stays open with the stated assumption. Reason open for all: the assignment asks for documented assumptions instead of answers. `ASSUMPTIONS.md` repeats this list with costs.

1. **ERP team: does `send_order` deduplicate on `order_id`, and what does a resend return?** Assumed A1.
   - If wrong: a lost receipt, or a crash after sending, creates a duplicate order. The fix is to stop retrying timeouts and add a `delivery_unknown` state with a reconciliation path (an ERP lookup or a manual check). That is about a day, plus an ops process.
   - If the ERP rejects a resend as a duplicate, we would mark a delivered order as rejected. Treating "rejected after an earlier timeout" as needs-review costs a few hours.
2. **Product owner: what does the nightly batch do with proposals that are still pending, or approved but not yet sent, from earlier nights?** Assumed: it only inserts new rows and never touches existing ones.
   - If wrong: the same item can be proposed and approved twice. That is a business duplicate that `order_id` deduplication cannot see.
   - Fix: a supersede rule, a uniqueness rule for open proposals per item, and coordination with the batch window. Medium to high cost.
3. **Product owner / ERP team: after a rejection, can planners fix and resubmit?** Assumed: no, it is handled outside this system.
   - If wrong: we need an edit-and-resubmit flow. Each resubmission also needs a new `order_id`, because the ERP has seen the old one, which changes the identity rule (DSR-2). Medium cost.
4. **ERP team: which rejection reasons are permanent, what is the client deadline, and is there a rate limit?** Assumed: every rejection is permanent, the deadline is under 30 s, and there is no rate limit.
   - If wrong: temporary rejections strand orders as `erp_rejected` until reasons are classified and retried. Low to medium cost.
5. **Planners: is `vendor_calendar` complete and authoritative, is there a per-vendor lead time, and which timezone defines "today"?** Assumed A9 and A10.
   - If wrong: add a lead-time column and a business timezone. Low cost.
6. **Planners: do they need the ERP reference immediately after approving?** Assumed no (A3).
   - If wrong: try one send inline and fall back to the worker. That means two send paths, both under the row lock. Medium cost.
7. **Planners: what do they need next to each proposal to decide, and where do stock and incoming orders come from?** Assumed: the batch sends a snapshot (stock, daily sales, units on order and their arrival). If wrong: live numbers mean reading the ERP or warehouse system from the API. Medium cost.
8. **Product owner: may any planner approve any proposal, and do large orders need a second approver?** Assumed: any planner may approve any proposal, with no second approver.
   - If wrong: scope planners to vendors and add an approval-count rule. Low to medium cost.

## Risks And Failure Modes

- **A1 is wrong.** Duplicates after a lost receipt. This is the highest-impact risk (Open Question 1).
- **The batch re-proposes an item that is already approved.** A business duplicate (Open Question 2).
- **The calendar changes after approval.** The worker sends the approved date anyway (A13), and the ERP may reject it.
- **The database drops a worker's connection while its ERP call is still in flight.** The lock is released, so a second worker can send the same order. A1 covers this.
- **Around midnight local time, the UTC "today" can be off by a day** (A9).
- **The seed distributions are invented.** They are fine for functional tests and demos, not for performance or demand conclusions.

## Integration With Tech Spec

| Contract | Data Science Owner | Tech Owner | Referenced Requirements |
|---|---|---|---|
| Status lifecycle and invariants | Data Processing: Status lifecycle, Invariants | Data Access And Storage; Architecture: Deliver | DSR-1, DR-7, TR-1, TR-2, TR-4 |
| ERP order identity (`order_id` = proposal id) | Unit Of Analysis; Method 2 | Architecture: Deliver step 2; Interfaces: ERP client | DSR-2, MR-2, TR-3, IR-4 |
| Delivery-date rule and `next_open_day` | Data Processing: Delivery-date rule; Method 1 | Architecture: Approve; Interfaces: approve | DSR-3, DSR-4, MR-1, TR-2, IR-3 |
| Delivery outcomes and retries | Status lifecycle; A7, A12 | Architecture: Deliver (outcome table) | DSR-5, DSR-6, TR-4, TR-5, TR-6 |
| Seed dataset | Dataset Definition | Interfaces: CLIs; Runtime | DR-1 to DR-6, TR-7, OR-1 |
| Keyset paging | Goals; A6 | Architecture: Listing | ER-6, IR-1, TR-8 |
| Acceptance invariants | Baselines; Evaluation Plan | Testing Strategy | ER-1 to ER-6, OR-2 |

## Data Science Requirements

#### DSR-1: Only the lifecycle transitions exist
Statuses are `pending`, `approved`, `sent` and `erp_rejected`, and only the transitions in the lifecycle table occur. `sent` and `erp_rejected` never change.
**Verify:** A database CHECK restricts the status values. Tests drive each transition, assert that approving a non-pending row returns 409, and assert the worker never claims a terminal row.

#### DSR-2: One proposal, one ERP order, stable identity
Every send of a proposal uses `ErpOrder.order_id = str(proposal.id)` with the proposal's current vendor, item, quantity and delivery date.
**Verify:** Worker tests assert the fake ERP received `order_id == str(id)` on every attempt, retries included.

#### DSR-3: Deliverable date rule
A date is deliverable for a vendor if and only if it is after `today` (the UTC date, passed in) and the vendor's calendar row for it has `is_open = true`. A missing row is closed.
**Verify:** Unit tests with a fixed `today` cover today, yesterday, a closed day, a missing day and an open day.

#### DSR-4: Approval enforces the rule and suggests the next open day
Approving with a non-deliverable target date changes nothing and returns `next_open_day(calendar, max(target, today + 1))`, or `null`. A planner-supplied date is held to the same rule.
**Verify:** API tests:
- A closed date returns 422 with a suggestion.
- Approving again with the suggestion returns 202 and updates `delivery_date`.
- A vendor with no open day returns 422 with `null`.

#### DSR-5: ERP rejection is final and visible
`ErpRejected` sets `erp_rejected` and stores `reason`. The proposal is never sent again.
**Verify:** Worker test: after a rejection, the status and reason are stored, and a further worker pass makes no ERP call.

#### DSR-6: Transient failures retry the same order
`ErpUnavailable`, `ErpTimeout`, the safety deadline and unexpected exceptions keep the proposal `approved`. They increment `delivery_attempts`, store `last_error` and schedule the next attempt with A12's backoff.
**Verify:** Part of ER-4's parametrised test: each failure type asserts `delivery_attempts`, `last_error` and `next_attempt_at`, and a later success leads to `sent`.

## Data Requirements

#### DR-1: Size and shape
Exactly 2,000 proposals across all 8 vendors: 1,720 `pending`, 10 `approved`, 240 `sent` and 30 `erp_rejected`, in the slices of Dataset Definition.
**Verify:** The seed smoke test checks the exact status counts and that all 8 vendors appear. Vendor shares must be within ±5 percentage points of the targets.

#### DR-2: Calendar coverage
Every vendor has exactly one row per date from today − 7 to today + 119.
**Verify:** The seed smoke test finds 127 rows per vendor and no gaps; the primary key prevents duplicates.

#### DR-3: Realistic closed days
Closed days include each vendor's non-delivery weekdays, the fixed holidays inside the window, and 3 closure days per vendor.
**Verify:** The seed smoke test checks:
- No vendor is open on a Sunday.
- Only VEN-08 is ever open on a Saturday.
- Every fixed holiday inside the window is closed for all vendors.

#### DR-4: The validation path gets exercised
Between 6 % and 10 % of the 1,690 pending proposals from last night's batch have a non-deliverable delivery date. At least 10 stale pending proposals have a date before today.
**Verify:** The seed smoke test applies the DSR-3 rule to the seeded rows.

#### DR-5: Deterministic
Two seed runs on the same UTC date produce identical rows, ids and timestamps included.
**Verify:** The seed smoke test reseeds twice and compares ordered dumps of both tables.

#### DR-6: Consistent items and timestamps
- `quantity > 0`.
- Each `item_id` belongs to one `vendor_id` across all proposals.
- No item has two `pending` proposals.
- Seeded timestamps are ordered: `created_at` < `approved_at` < `sent_at`.

**Verify:** SQL assertions in the seed smoke test.

#### DR-7: The database enforces invariants 1 to 4
Invariants 1 to 4 are NOT NULL, CHECK and primary-key constraints, so no code path can violate them.
**Verify:** Inspect `schema.sql`. One test asserts the database refuses a `sent` row without `erp_reference`, and an `approved` row without `next_attempt_at`.

## Model Requirements

#### MR-1: `next_open_day` contract
A pure function with no I/O in its own module: `next_open_day(calendar: Mapping[date, bool], from_date: date) -> date | None`, behaving as in Method 1.
**Verify:** `tests/test_delivery.py` covers:
- `from_date` is open → returns `from_date`.
- Saturday and Sunday closed → Monday.
- 31 Dec closed and 1 Jan a holiday → 2 Jan (crosses a month and a year).
- No open day → `None`.
- `from_date` after the last calendar date → `None`.
- A gap in the calendar is treated as closed.

#### MR-2: Effectively-once delivery
With the fake ERP deduplicating on `order_id`, every approved proposal ends with exactly one ERP-side order, whatever failures or crashes happen before the receipt is recorded.
**Verify:** ER-2 and ER-3.

## Evaluation Requirements

#### ER-1: Concurrent approvals
20 concurrent approve requests from different planners for one pending proposal, against real PostgreSQL, give exactly one 202 and nineteen 409s. The row's `approved_by` is the winner's id. To force real contention, a test connection holds a lock on the row while the 20 requests queue up, then releases it.
**Verify:** `tests/test_concurrency.py`. Check once by hand that the test fails against the read-then-update baseline.

#### ER-2: Concurrent workers
4 worker loops, each on its own connection, drain 50 approved proposals concurrently, with fake ERP latency forcing overlap. Each `order_id` reaches the fake ERP exactly once, and all 50 end `sent`.
**Verify:** `tests/test_concurrency.py`. Check once by hand that the test fails against the read-then-send baseline.

#### ER-3: Lost receipt
The fake ERP stores the order, then raises `ErpTimeout`; the next attempt returns the original receipt. The ERP ends with exactly one order, and the proposal is `sent` with that reference.
**Verify:** `tests/test_worker.py`.

#### ER-4: Every ERP outcome is handled
A parametrised test for unavailable, both timeouts and an arbitrary exception (with DSR-6's checks), plus one test each for receipt, rejection and the safety deadline. Each outcome produces the DSR-5 or DSR-6 state:
- receipt
- rejection
- unavailable
- timeout before processing
- timeout after processing
- an arbitrary exception raised by the fake
- safety deadline

**Verify:** `tests/test_worker.py`.

#### ER-5: Date-rule edge cases
The MR-1, DSR-3 and DSR-4 cases pass.
**Verify:** `tests/test_delivery.py` and the approve tests in `tests/test_api.py`.

#### ER-6: Paging is complete under change
Paging `status=pending` with `limit=50`, while approving every row of each page as it arrives, visits every originally pending row exactly once. Paging without changes returns all rows in the requested order, for each sort key in both directions.
**Verify:** `tests/test_api.py`. Check once by hand that the first case fails with offset paging.

## Data Science Completeness Checklist

- [x] **Data science assumptions confirmed** — the blocking ones (A1 to A3) were confirmed by the user and A4 to A8 accepted. A9 to A13 are cheap to reverse and flagged for review. The remaining Open Questions are deliberately left for `ASSUMPTIONS.md`, each with an assumption (Assumptions, Open Questions).
- [x] **Problem framing** — Problem Framing, Goals, Unit Of Analysis.
- [x] **Data definition** — Data Sources, Dataset Definition. The calendar's owner is Open Question 5.
- [x] **Target/label validity** — N/A for a model. The per-proposal outcome is defined in Target / Label / Outcome Definition.
- [x] **Leakage controls** — N/A: no training or evaluation split.
- [x] **Model/method choice** — Model / Method Design, Baselines.
- [x] **Evaluation plan** — Baselines, Evaluation Plan, ER-1 to ER-6.
- [x] **Reproducibility** — Experiment Tracking And Reproducibility, DR-5.
- [x] **Bias, fairness, and privacy** — N/A for fairness. The only personal data is planner ids (tech spec: Security And Privacy).
- [x] **Monitoring and drift** — No model drift. Data checks are listed as not built (Monitoring And Drift).
- [x] **Cross-spec consistency** — reviewed in `critique-consolidated-v-1.md`, and the requirement-ID cross-check is clean.
