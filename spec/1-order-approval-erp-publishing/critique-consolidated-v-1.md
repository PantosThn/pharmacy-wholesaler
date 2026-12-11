# Consolidated Critique v1

Two sources:
- One independent reviewer, given only the brief and both specs.
- A mechanical requirement-ID cross-check, which found no dangling references.

All fixes below were applied to both specs on 2026-12-11. T = `tech-spec.md`, D = `data-science-spec.md`.

## Blocking issues (all fixed)

| # | Issue | Fix | Where |
|---|---|---|---|
| B1 | **Worker transactions.** On an implicit-transaction connection, an empty poll that sleeps inside an open transaction freezes `now()`, so rows approved later never fall due. Separately, a recording error that repeats every attempt rolls the step back, so the same row is re-sent on every poll and blocks the queue. | Autocommit connection with one explicit transaction per step, and the sleep outside it. Record in a savepoint, with a fallback that stores `last_error`, attempts and backoff. Compute the backoff in Python, from `clock_timestamp()`. | T: Architecture: Deliver, Failure scenarios, TR-3, TR-4 |
| B2 | **Approval commit timing.** A commit in a `yield` dependency runs after FastAPI sends the response, so a 202 could go out before a commit that then fails. | Approve commits inside the handler before returning. | T: Architecture: Approve, TR-2, Implementation Notes |
| B3 | **Missing NOT NULLs.** A CHECK that evaluates to NULL passes, and no NOT NULLs were declared. NULL sort values would also break keyset paging. | NOT NULL on every brief column except `approved_*`, `status` defaults to `'pending'`, `is_open` NOT NULL. A new CHECK: `approved` if and only if `next_attempt_at` is set. | T: Data Access And Storage; D: Invariants, DR-7 |
| B4 | **Test database.** Nothing created `app_test`, so the test command failed on a clean checkout. | A session fixture creates it through the `postgres` maintenance database. | T: Testing Strategy |
| B5 | **Database healthcheck.** `pg_isready` over the Unix socket can pass against the image's temporary init server. The seed's TCP connect then fails, and api and worker never start. | `pg_isready -h 127.0.0.1` | T: Runtime |

## Non-blocking improvements

Applied:
- **Approve without locking.** Approve reads without a lock and then runs a conditional update, so it never waits up to 30 s on the worker's lock (T: Architecture: Approve).
- **"One send in flight" qualified.** It holds only while the claiming session lives; otherwise A1 covers it (D: Method 2; T: Failure scenarios).
- **ER-1 made deterministic.** It gets a naive baseline (read-then-update) and forced contention through a held row lock, and the test pool allows at least 20 connections (D: Baselines, ER-1; T: Testing Strategy).
- **Fake ERP precedence.** Transport failures now apply before the stored-order lookup, and scripts may raise any exception. DSR-6's checks merged into ER-4's parametrised test (T: ERP client, TR-6; D: DSR-6, ER-4).
- **Backoff defined precisely.** n counts the attempt that just failed, and the delay is measured from when that attempt ended (D: A12; T: TR-4).
- **Implementation gotchas** (T: Implementation Notes; D: DSR-3):
  - A session-scoped `anyio_backend` fixture.
  - Pool `open=False`, `check=check_connection`, kept on `app.state`.
  - Optional identity headers, so a missing one gives 401, not 422.
  - `today` taken from Python's UTC date and passed into the rule.
  - `strict = true` for mypy in `pyproject.toml`.
- **Compose.** `--build` on `run`, `restart: unless-stopped`, and `init: true` for the worker (T: Runtime).
- **Seed.**
  - 10 already-approved rows, so OR-1 shows delivery with no manual step.
  - Timestamps derived from the run date and ordered.
  - Exact status counts, and all 8 vendors present.

  (D: Dataset Definition, DR-1, DR-5, DR-6.)
- **References.**
  - DSR-1, SR-2, ER-5 and TR-2 added to the test table.
  - The ERP-identity row now points at Deliver step 2.
  - IR-3 includes FastAPI's own 422.
  - A `--scale worker` caveat for the fake.

Applied differently:
- **SIGTERM handling.** The reviewer suggested a SIGTERM handler. This uses `init: true` instead: one line, and an abrupt stop is already safe (rollback plus A1).
- **Seed tests.** The reviewer suggested keeping only DR-7 and one smoke test, moving the other checks into docstrings. DR-1 to DR-6 stay as assertions inside the single smoke test instead. Each is one query, and a docstring cannot fail.

## Rejected critique points

None. The reviewer's own "considered and rejected" list confirmed these:
- Under READ COMMITTED, a blocked writer re-checks its WHERE clause against the committed row. The conditional update relies on this.
- `SKIP LOCKED` cannot re-send a row that was just sent.
- `idle_in_transaction_session_timeout` ends the session and releases its locks.
- `ASGITransport` skips the lifespan.
- `docker compose run` starts dependencies, not the worker.
- All counts reconcile.

## Remaining open items

None blocking. The Open Questions in D are deliberate: each has a stated assumption, and they feed `ASSUMPTIONS.md`.
