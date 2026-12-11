# How I used AI tools

> DRAFT. The factual parts below describe what happened. Sections marked **[to write]** must be
> in my own words before I submit.

I used Claude Code (Anthropic) throughout this assignment.

## Where it helped

- **Understanding the brief.** I used it to talk through the business context: what a pharmacy
  wholesaler's replenishment flow looks like, and where this service fits.
- **Specs before code.** It drafted a technical spec and a data/domain spec, and asked me to
  decide the questions that change the design most:
  - whether the ERP deduplicates on `order_id`,
  - what happens with a closed delivery date,
  - synchronous vs asynchronous approval,
  - the database layer.

  I chose the options in `ASSUMPTIONS.md`.
- **Review.** A separate AI review of the first spec draft found five real problems, which were
  fixed before any code was written:
  - a worker transaction that would freeze `now()`,
  - committing an approval after the response was sent,
  - missing NOT NULL constraints,
  - no creation of the test database,
  - a database healthcheck that could pass too early.
- **Implementation.** It wrote the code, tests and docs from the specs. I asked for simple,
  readable code with descriptive names and no single-letter variables, because I need to
  explain every line.
- **Checking the tests.** It broke the two safeguards on purpose (the status check in the
  approve update, and `SKIP LOCKED` in the worker) and confirmed the concurrency tests fail
  without them.

## Where I corrected or rejected its output

**[to write]**

## What I checked myself

**[to write]**
