# How I used AI tools

I used Claude Code (Anthropic) for most of the work: talking through the business, the design,
the code, the tests and the docs. At the end I asked OpenAI Codex for two independent reviews.

## Where they helped

- **Understanding the problem.** How a pharmacy wholesaler replenishes stock, and where this
  service sits between the night batch, the planners and the ERP.
- **Design before code.** Claude listed the decisions that change the design most, and I chose:
  the ERP deduplicates on `order_id`; a closed or past delivery date is refused and the next open
  day suggested; approve answers 202 and a worker delivers; plain SQL with psycopg, no ORM.
- **Code, tests and CI.** It wrote them from that design. CI starts the project with
  `docker compose up --build` on a clean machine, which my laptop's network didn't allow.
- **Reviews.** AI reviews found real problems: a worker transaction that would have frozen
  `now()`, an approval that would have been committed after the response was sent, an HTTP 500
  on a NUL byte, and the database port open to the network. To check the tests, the safeguards
  (the status check in approve, `SKIP LOCKED`, the savepoint, the paging comparison) were broken
  on purpose, to see the matching test fail.
- **Codex's reviews** found that the demo's fake-ERP switch had no auth, that the fake ERP forgot
  its orders when the worker restarted (so a retried order could be created twice), a seed test
  that would have failed from 25 December, an "empty before delivery" rule that counted days from
  today instead of from the batch's stock count, and docs that had drifted from the code. All are
  fixed; the code fixes have tests.

## Where I corrected or rejected its output

- **Readability.** I asked for simple code with descriptive names and no single-letter
  variables, because I have to explain every line.
- **Bugs I found by using it.** A sent time showed the day in UTC but the hour in my time zone,
  and the seeded planners approved proposals at 1 a.m. Both are fixed.
- **What a planner needs.** The first list showed only vendor, item, quantity and date. I asked
  for stock, daily sales and units already on order, and a filter for proposals whose shelf
  empties before delivery.
- **Scope.** I turned down further retry features (jitter, a circuit breaker, a "needs
  attention" flag) and listed them under "Not built" in `ASSUMPTIONS.md`.
- **Docs.** The generated specs grew to about 860 lines and drifted from the code. I replaced
  them with a short `DESIGN.md`, checked against the code, and replaced performance claims
  nobody had measured with numbers I measured.

## What I checked myself

- On the demo page: approving, the refusal of past and closed dates with the suggested day, the
  409 on a second approval and the 403 for a viewer.
- With the fake ERP set to "Down", an approved order retried with growing waits, and was sent on
  the 7th attempt after I switched it back to "Normal".
- Individual proposals by ID, comparing status, attempts and times. That is how I found the time
  zone bug and the 1 a.m. approvals.
- That the project starts with `docker compose up --build` on my own Windows PC.
