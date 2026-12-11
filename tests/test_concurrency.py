"""Concurrency, against a real PostgreSQL: the races happen inside the database."""

import asyncio

import psycopg
import pytest
from httpx import AsyncClient

from app.erp import FakeErpClient
from app.worker import deliver_one
from tests.data import TEST_DATABASE_URL, fetch_row, insert_proposal, set_calendar, upcoming_days

pytestmark = pytest.mark.anyio


async def wait_until_blocked(expected: int) -> None:
    """Wait until `expected` queries in the test database are stuck behind a lock."""
    async with await psycopg.AsyncConnection.connect(
        TEST_DATABASE_URL, autocommit=True
    ) as observer:
        give_up_at = asyncio.get_running_loop().time() + 10
        while asyncio.get_running_loop().time() < give_up_at:
            cursor = await observer.execute(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
            row = await cursor.fetchone()
            if row and row[0] >= expected:
                return
            await asyncio.sleep(0.05)
    raise AssertionError(f"Expected {expected} queries waiting on a lock")


async def test_only_one_of_twenty_simultaneous_approvals_wins(client: AsyncClient) -> None:
    next_month = upcoming_days(30)
    set_calendar("VEN-01", open_days=next_month)
    proposal_id = insert_proposal(next_month[3])
    planners = [
        {"X-User-Id": f"planner-{number}", "X-User-Role": "planner"} for number in range(20)
    ]

    # Lock the row so all 20 approvals pile up behind it, then release them at once.
    async with await psycopg.AsyncConnection.connect(TEST_DATABASE_URL) as blocker:
        await blocker.execute(
            "SELECT 1 FROM order_proposals WHERE id = %s FOR UPDATE", (proposal_id,)
        )
        approvals = [
            asyncio.create_task(client.post(f"/proposals/{proposal_id}/approve", headers=headers))
            for headers in planners
        ]
        await wait_until_blocked(expected=20)
        await blocker.rollback()
        responses = await asyncio.gather(*approvals)

    status_codes = sorted(response.status_code for response in responses)
    assert status_codes == [202] + [409] * 19
    winner = next(response for response in responses if response.status_code == 202)
    assert fetch_row(proposal_id)["approved_by"] == winner.json()["approved_by"]


async def test_parallel_workers_send_every_order_exactly_once(database: None) -> None:
    next_week = upcoming_days(7)[-1]
    proposal_ids = [
        str(insert_proposal(next_week, item_id=f"ITM-{number:05d}", approved=True))
        for number in range(50)
    ]
    erp = FakeErpClient(latency_seconds=0.01)  # slow enough that the workers overlap

    async def run_worker() -> None:
        async with await psycopg.AsyncConnection.connect(
            TEST_DATABASE_URL, autocommit=True
        ) as connection:
            while await deliver_one(connection, erp):
                pass

    await asyncio.gather(run_worker(), run_worker(), run_worker(), run_worker())

    assert sorted(erp.received_order_ids) == sorted(proposal_ids)  # each one exactly once
    assert {fetch_row(proposal_id)["status"] for proposal_id in proposal_ids} == {"sent"}
