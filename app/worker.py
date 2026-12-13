"""Delivers approved proposals to the ERP, one at a time, until stopped.

    python -m app.worker

Each step claims the approved proposal that has been due the longest, sends it
to the ERP and records the outcome on the same row. The row stays locked while we wait for
the ERP, so while this worker's database session lives, no other worker can send the same
proposal.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any
from uuid import UUID

import psycopg
from psycopg.rows import class_row

from app.database import DATABASE_URL
from app.erp import (
    ErpClient,
    ErpOrder,
    ErpRejected,
    ErpTimeout,
    ErpUnavailable,
    StoredFakeErpClient,
)

POLL_SECONDS = 1
SAFETY_DEADLINE_SECONDS = 30  # in case the ERP client never gives up on its own
MAX_BACKOFF_SECONDS = 300

log = logging.getLogger("worker")


@dataclass
class DueProposal:
    id: UUID
    vendor_id: str
    item_id: str
    quantity: int
    delivery_date: date
    delivery_attempts: int


CLAIM_NEXT_DUE = """
    SELECT id, vendor_id, item_id, quantity, delivery_date, delivery_attempts
    FROM order_proposals
    WHERE status = 'approved' AND next_attempt_at <= now()
    ORDER BY next_attempt_at
    LIMIT 1
    FOR UPDATE SKIP LOCKED
"""

MARK_SENT = """
    UPDATE order_proposals
    SET status = 'sent',
        erp_reference = %(erp_reference)s,
        sent_at = clock_timestamp(),
        delivery_attempts = %(attempt)s,
        next_attempt_at = NULL,
        last_error = NULL
    WHERE id = %(id)s
"""

MARK_REJECTED = """
    UPDATE order_proposals
    SET status = 'erp_rejected',
        erp_rejection_reason = %(reason)s,
        delivery_attempts = %(attempt)s,
        next_attempt_at = NULL
    WHERE id = %(id)s
"""

# clock_timestamp() is the time right now, unlike now(), which is when the step's
# transaction started. That way time spent waiting on the ERP doesn't shorten the wait.
SCHEDULE_RETRY = """
    UPDATE order_proposals
    SET delivery_attempts = %(attempt)s,
        last_error = %(error)s,
        next_attempt_at = clock_timestamp() + %(wait)s
    WHERE id = %(id)s
"""


def backoff_seconds(attempts: int) -> int:
    """Wait 2, 4, 8 ... seconds between attempts, at most 5 minutes."""
    # Capping the exponent only keeps the number small: 2 ** 30 seconds is 34 years,
    # far above any cap, so MAX_BACKOFF_SECONDS alone decides the longest wait.
    seconds: int = 2 ** min(attempts, 30)
    return min(seconds, MAX_BACKOFF_SECONDS)


def describe(error: BaseException) -> str:
    text = f"{type(error).__name__}: {error}"
    return text.replace("\x00", "")[:500]  # PostgreSQL text can't hold NUL bytes


async def deliver_one(
    connection: psycopg.AsyncConnection[Any],
    erp: ErpClient,
    deadline_seconds: float = SAFETY_DEADLINE_SECONDS,
) -> bool:
    """Deliver the proposal that has been due the longest. Returns False if none is due.

    `connection` must be in autocommit mode, so each call runs in its own
    transaction and nothing stays open while the worker sleeps.
    """
    async with connection.transaction():
        cursor = connection.cursor(row_factory=class_row(DueProposal))
        await cursor.execute(CLAIM_NEXT_DUE)
        proposal = await cursor.fetchone()
        if proposal is None:
            return False

        attempt = proposal.delivery_attempts + 1
        try:
            # A savepoint: if anything unexpected fails (the ERP client, or saving the
            # outcome), only that part is undone. The row stays claimed and we retry later.
            async with connection.transaction():
                await send_and_record(connection, erp, proposal, attempt, deadline_seconds)
        except Exception as error:
            log.exception("proposal_id=%s unexpected error, will retry", proposal.id)
            await schedule_retry(connection, proposal.id, attempt, error)
    return True


async def send_and_record(
    connection: psycopg.AsyncConnection[Any],
    erp: ErpClient,
    proposal: DueProposal,
    attempt: int,
    deadline_seconds: float,
) -> None:
    order = ErpOrder(
        order_id=str(proposal.id),
        vendor_id=proposal.vendor_id,
        item_id=proposal.item_id,
        quantity=proposal.quantity,
        delivery_date=proposal.delivery_date,
    )
    try:
        async with asyncio.timeout(deadline_seconds):
            receipt = await erp.send_order(order)
    except ErpRejected as rejection:
        await connection.execute(
            MARK_REJECTED, {"id": proposal.id, "attempt": attempt, "reason": rejection.reason}
        )
        log.info(
            "proposal_id=%s attempt=%d outcome=rejected reason=%r",
            proposal.id,
            attempt,
            rejection.reason,
        )
    except (ErpUnavailable, ErpTimeout, TimeoutError) as error:
        # The ERP didn't answer (TimeoutError is our own safety deadline).
        # Resending later is safe if the ERP deduplicates on order_id, as assumed
        # (ASSUMPTIONS.md, Q1).
        await schedule_retry(connection, proposal.id, attempt, error)
    else:
        await connection.execute(
            MARK_SENT,
            {"id": proposal.id, "attempt": attempt, "erp_reference": receipt.erp_reference},
        )
        log.info(
            "proposal_id=%s attempt=%d outcome=sent erp_reference=%s",
            proposal.id,
            attempt,
            receipt.erp_reference,
        )


async def schedule_retry(
    connection: psycopg.AsyncConnection[Any], proposal_id: UUID, attempt: int, error: Exception
) -> None:
    wait = timedelta(seconds=backoff_seconds(attempt))
    await connection.execute(
        SCHEDULE_RETRY,
        {"id": proposal_id, "attempt": attempt, "error": describe(error), "wait": wait},
    )
    log.warning(
        "proposal_id=%s attempt=%d outcome=retry wait_seconds=%d error=%s",
        proposal_id,
        attempt,
        wait.seconds,
        describe(error),
    )


async def read_fake_erp_mode(connection: psycopg.AsyncConnection[Any]) -> str:
    """Demo only: the fake ERP behaviour chosen on the demo page."""
    cursor = await connection.execute("SELECT mode FROM fake_erp_mode")
    row = await cursor.fetchone()
    return str(row[0]) if row else "normal"


async def run_forever() -> None:
    # The real ERP is not available to us. The fake one keeps its orders in the database.
    erp = StoredFakeErpClient(DATABASE_URL, random_failures=True)
    log.info("worker started")
    while True:
        try:
            async with await psycopg.AsyncConnection.connect(
                DATABASE_URL, autocommit=True
            ) as connection:
                # If this process ever hangs while holding a row lock,
                # PostgreSQL closes the session and the lock is released.
                await connection.execute("SET idle_in_transaction_session_timeout = '60s'")
                while True:
                    erp.mode = await read_fake_erp_mode(connection)
                    # Known limit: one row at a time, with the row lock held during the ERP
                    # call. Fine for a few thousand orders a day; for much more, run
                    # more workers or move to a lease column and short transactions.
                    if not await deliver_one(connection, erp):
                        await asyncio.sleep(POLL_SECONDS)
        except Exception:
            log.exception("worker lost its database connection; retrying in 5 seconds")
            await asyncio.sleep(5)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # psycopg's async mode needs the selector loop; Windows defaults to another one.
    asyncio.run(run_forever(), loop_factory=asyncio.SelectorEventLoop)
