# How I used AI tools

I used Claude Code (Anthropic) throughout this assignment, for the specs, the code, the tests
and the docs.

## Where it helped

- **Understanding the brief.** I used it to talk through the business: how a pharmacy
  wholesaler replenishes stock, and where this service fits between the night batch, the
  planners and the ERP.
- **Specs before code.** It drafted a technical spec and a data/domain spec. First it listed
  the decisions that change the design most, and I chose:
  - to assume the ERP deduplicates on `order_id`,
  - to refuse a closed or past delivery date and suggest the next open day,
  - an asynchronous approve with a separate worker,
  - psycopg with plain SQL instead of SQLAlchemy, which is more machinery than this task needs.
- **Implementation.** It wrote the code, tests and docs from the specs.
- **One short design note at the end.** By the end the two specs had grown to about 860
  lines, and some of it had drifted from the code. I had them condensed into `DESIGN.md`,
  checked against the code, and removed the specs. They are still in the Git history.
- **Review.** Before any code was written, a separate AI review of the first spec draft found
  five real problems. Among them: a worker transaction that would have frozen `now()`, and an
  approval committed after the response was sent. A later multi-reviewer pass over the code
  found more, smaller issues, which were fixed. Among them were an HTTP 500 on a NUL byte in a
  filter, and a database port open to the whole network.
- **Checking the tests.** It broke the safeguards on purpose and confirmed that the matching
  tests then fail: the status check in the approve update, `SKIP LOCKED`, the savepoint, the
  fake ERP's deduplication, and the paging comparison.
- **CI.** It set up GitHub Actions. CI runs `docker compose up --build` on a clean machine, which
  I could not do on my own laptop because of its network.

## Where I corrected or rejected its output

- **Readability.** I asked for the code to be simple and readable, with descriptive names and
  no single-letter variables, because I have to explain every line.
- **A time zone bug.** An order sent just after midnight on a Saturday showed as "Fri 11 Dec,
  00:46". The page printed the day in UTC but the time in my local time zone. I pointed it out,
  and it was fixed.
- **Unrealistic seed data.** I noticed that the seeded planners approved proposals at about
  1 a.m. The seed now places approvals in working hours the day after the batch.
- **Information the planner needs.** The first version showed only vendor, item, quantity and
  date, which gives a planner nothing to judge a proposal by. I asked for stock on hand, daily
  sales and units already on order. Then I asked for a filter that brings the proposals whose
  shelf empties before delivery to the top. The rule for that now lives in one place in the API.
- **The demo page.** The first page looked dated, and I asked for a cleaner design. I also
  asked for:
  - rows per page and previous/next paging,
  - search,
  - sortable column headers,
  - an ID column,
  - clearer stock wording.

  I asked it to fix a layout where the table stretched the whole page.
- **Verification.** The AI could not run Docker on my laptop, and I asked how we would know it
  works. That led to the CI job that starts the project with one command on a clean machine.
- **Port clash.** I moved the database's published port to 5433, so it doesn't clash with a
  local PostgreSQL on 5432.
- **Scope.** It suggested further retry improvements: jitter, a "needs attention" flag, a circuit
  breaker, and stopping once the delivery date has passed. I chose to list them under "Not built"
  in `ASSUMPTIONS.md` instead of building them, and to add only CI and a test that interrupts the worker mid-delivery.

- **A second opinion from another tool.** When the work was done, I gave the repository to
  OpenAI Codex for an independent review. It found three real problems, and I had them fixed:
  - The demo's fake-ERP switch had no auth: anyone, even a viewer or a caller with no headers,
    could take the ERP down. Now the demo is off unless `DEMO_ENABLED=true`, the switch needs
    the identity headers, and only a planner can change it.
  - A seed test compared with the real current date, so it would have started failing on
    25 December 2026. It now uses the seed's own fixed day.
  - The fake ERP kept its orders in the worker's memory. After a worker restart, a retried order
    whose reply had been lost would be created a second time, and ERP numbers restarted at 1.
    The fake ERP now keeps its orders in a database table, and a test restarts it mid-delivery.
  I checked each finding against the code before fixing it, and each fix has a test.
- **A second Codex review** of the whole repository found that the code held up, but that the
  documentation had drifted from it. Its findings, all fixed:
  - The "empty before delivery" warning treated the batch's stock count as if it were
    today's. A count from two days ago has already lost two days of sales. Days are now
    counted from the day of the count, with a test for an older count.
  - The tech spec still described the old in-memory fake ERP in one place. I then had the rest
    of the docs checked against the code, which found eight more out-of-date statements, such
    as a missing setting, wrong table counts and a test that covered less than the spec said.
    All were corrected, and the missing test case was added.
  - A test I called a crash test interrupts the worker inside the process; it doesn't kill
    the process. I renamed it and described it as what it is.
  - The paging promise was broader than the code: a row whose own sort value changes
    between pages can still move past the cursor. The docs now say so.
  It also advised me not to state numbers I hadn't measured. I timed the list requests and
  replaced the performance claim with what I measured.

## What I checked myself

- I ran the service locally and used the demo page to approve proposals. I checked the
  refusal for past and closed delivery dates, and the suggested next open day. I also checked
  the 409 on a second approval and the 403 for a viewer.
- I switched the fake ERP to "Down", approved an order, and watched it retry. When I switched
  back to "Normal", it was delivered on the 7th attempt. Then I asked how many attempts there
  are and how long the waits are.
- I looked up individual proposals by ID and compared the status, attempts, "Sent at" and
  "Approved by" times, which is how I found the time zone bug and the 1 a.m. approvals.
- I read the stock figures on the page until they made sense to me, and asked for clearer
  wording where they didn't.
- I checked how to see the CI results for my repository on GitHub.
