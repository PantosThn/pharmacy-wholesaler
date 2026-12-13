"""The worker, against a real PostgreSQL and a scripted fake ERP."""

import asyncio
from typing import Any

import psycopg
import pytest
from httpx import AsyncClient

from app.erp import ErpOrder, ErpReceipt, FakeErpClient, Outcome, StoredFakeErpClient
from app.worker import backoff_seconds, deliver_one
from tests.data import (
    TEST_DATABASE_URL,
    fetch_row,
    insert_proposal,
    make_due,
    set_calendar,
    upcoming_days,
)

pytestmark = pytest.mark.anyio

Connection = psycopg.AsyncConnection[Any]
NEXT_WEEK = upcoming_days(7)[-1]


async def test_a_receipt_marks_the_proposal_sent(connection: Connection) -> None:
    proposal_id = insert_proposal(NEXT_WEEK, approved=True)
    erp = FakeErpClient()

    assert await deliver_one(connection, erp) is True

    row = fetch_row(proposal_id)
    assert row["status"] == "sent"
    assert row["delivery_attempts"] == 1
    assert row["erp_reference"] == erp.created_orders[str(proposal_id)].erp_reference
    assert erp.received_order_ids == [str(proposal_id)]  # the order id is the proposal id


async def test_an_order_approved_through_the_api_reaches_the_erp_as_approved(
    client: AsyncClient, connection: Connection
) -> None:
    proposed_day, chosen_day = upcoming_days(2)
    set_calendar("VEN-01", open_days=[proposed_day, chosen_day])
    proposal_id = insert_proposal(proposed_day, quantity=7)

    planner = {"X-User-Id": "maria", "X-User-Role": "planner"}
    body = {"delivery_date": chosen_day.isoformat()}  # the planner picks another open day
    response = await client.post(f"/proposals/{proposal_id}/approve", headers=planner, json=body)
    assert response.status_code == 202

    erp = FakeErpClient()
    assert await deliver_one(connection, erp) is True

    assert erp.received_orders == [
        ErpOrder(
            order_id=str(proposal_id),
            vendor_id="VEN-01",
            item_id="ITM-00001",
            quantity=7,
            delivery_date=chosen_day,
        )
    ]
    assert fetch_row(proposal_id)["status"] == "sent"


@pytest.mark.parametrize(
    "failure",
    [
        Outcome.UNAVAILABLE,
        Outcome.TIMEOUT_BEFORE_PROCESSING,
        Outcome.TIMEOUT_AFTER_PROCESSING,  # the ERP created the order, but the reply got lost
        RuntimeError("something nobody expected"),
    ],
    ids=["unavailable", "timeout_before_processing", "timeout_after_processing", "unexpected"],
)
async def test_failures_are_retried_with_the_same_order_and_never_duplicated(
    connection: Connection, failure: Outcome | Exception
) -> None:
    proposal_id = insert_proposal(NEXT_WEEK, approved=True)
    erp = FakeErpClient(script=[failure])

    await deliver_one(connection, erp)
    row = fetch_row(proposal_id)
    assert row["status"] == "approved"
    assert row["delivery_attempts"] == 1
    assert row["last_error"]
    assert await deliver_one(connection, erp) is False  # still waiting for its backoff

    make_due(proposal_id)
    assert await deliver_one(connection, erp) is True

    row = fetch_row(proposal_id)
    assert row["status"] == "sent"
    assert row["delivery_attempts"] == 2
    assert row["last_error"] is None
    assert erp.received_order_ids == [str(proposal_id), str(proposal_id)]
    assert row["erp_reference"] == "ERP-000001"  # the ERP's first order, never a second one


async def test_the_fake_erp_remembers_its_orders_when_the_worker_restarts(
    connection: Connection,
) -> None:
    first_id = insert_proposal(NEXT_WEEK, approved=True)
    before_restart = StoredFakeErpClient(
        TEST_DATABASE_URL, script=[Outcome.TIMEOUT_AFTER_PROCESSING]
    )
    await deliver_one(connection, before_restart)  # the ERP created the order, the reply got lost
    assert fetch_row(first_id)["status"] == "approved"

    after_restart = StoredFakeErpClient(TEST_DATABASE_URL)  # a new process, empty memory
    make_due(first_id)
    assert await deliver_one(connection, after_restart) is True
    assert fetch_row(first_id)["erp_reference"] == "ERP-1000000"  # the original order

    second_id = insert_proposal(NEXT_WEEK, item_id="ITM-SECOND", approved=True)
    assert await deliver_one(connection, after_restart) is True
    assert fetch_row(second_id)["erp_reference"] == "ERP-1000001"  # numbering carries on


async def test_a_rejection_is_final(connection: Connection) -> None:
    proposal_id = insert_proposal(NEXT_WEEK, approved=True)
    erp = FakeErpClient(script=[Outcome.REJECT])

    await deliver_one(connection, erp)

    row = fetch_row(proposal_id)
    assert row["status"] == "erp_rejected"
    assert row["erp_rejection_reason"] == "item is blocked for this vendor"
    assert row["delivery_attempts"] == 1
    assert await deliver_one(connection, erp) is False
    assert len(erp.received_order_ids) == 1


async def test_an_erp_call_that_hangs_counts_as_a_timeout(connection: Connection) -> None:
    proposal_id = insert_proposal(NEXT_WEEK, approved=True)
    slow_erp = FakeErpClient(latency_seconds=1)

    await deliver_one(connection, slow_erp, deadline_seconds=0.05)

    row = fetch_row(proposal_id)
    assert row["status"] == "approved"
    assert row["delivery_attempts"] == 1
    assert row["last_error"].startswith("TimeoutError")
    assert await deliver_one(connection, slow_erp) is False  # still waiting for its backoff


class ErpWithoutReference:
    """Answers with a receipt that has no reference. The database refuses to save a
    `sent` row without one, so recording the outcome fails."""

    async def send_order(self, order: ErpOrder) -> ErpReceipt:
        return ErpReceipt(None)  # type: ignore[arg-type]  # deliberately broken


async def test_a_failure_to_record_the_outcome_does_not_block_the_queue(
    connection: Connection,
) -> None:
    proposal_id = insert_proposal(NEXT_WEEK, approved=True)

    assert await deliver_one(connection, ErpWithoutReference()) is True

    row = fetch_row(proposal_id)
    assert row["status"] == "approved"
    assert row["delivery_attempts"] == 1
    assert "erp_reference_matches_status" in row["last_error"]
    # It waits for its backoff instead of being re-sent on every poll.
    assert await deliver_one(connection, ErpWithoutReference()) is False


async def test_a_proposal_approved_after_an_empty_poll_is_picked_up(
    connection: Connection,
) -> None:
    erp = FakeErpClient()
    assert await deliver_one(connection, erp) is False

    proposal_id = insert_proposal(NEXT_WEEK, approved=True)

    assert await deliver_one(connection, erp) is True
    assert fetch_row(proposal_id)["status"] == "sent"


class ErpThatHangsAfterCreatingTheOrder:
    """Creates the order, then never answers, so the test can interrupt the worker mid-call."""

    def __init__(self) -> None:
        self.erp = FakeErpClient()
        self.order_created = asyncio.Event()

    async def send_order(self, order: ErpOrder) -> ErpReceipt:
        receipt = await self.erp.send_order(order)  # the ERP has the order now...
        self.order_created.set()
        await asyncio.sleep(3600)  # ...but its reply never comes back
        return receipt


async def test_a_worker_interrupted_mid_call_leaves_the_order_safe_to_resend(
    connection: Connection,
) -> None:
    proposal_id = insert_proposal(NEXT_WEEK, approved=True)
    hanging_erp = ErpThatHangsAfterCreatingTheOrder()

    # The worker is cancelled while waiting for the ERP, after the ERP created the order.
    # This is an interruption inside the process. If the whole process died instead,
    # PostgreSQL would notice the closed connection and roll back the same way; that
    # case relies on PostgreSQL and is not tested here.
    delivery = asyncio.create_task(deliver_one(connection, hanging_erp))
    await hanging_erp.order_created.wait()
    delivery.cancel()
    with pytest.raises(asyncio.CancelledError):
        await delivery

    # Nothing was recorded: the step's transaction rolled back.
    row = fetch_row(proposal_id)
    assert row["status"] == "approved"
    assert row["delivery_attempts"] == 0

    # A new worker can claim it, so the row lock was released, and it resends the same
    # order id. The ERP answers with the order it already has.
    erp = hanging_erp.erp
    async with await psycopg.AsyncConnection.connect(
        TEST_DATABASE_URL, autocommit=True
    ) as new_worker_connection:
        assert await deliver_one(new_worker_connection, erp) is True

    row = fetch_row(proposal_id)
    assert row["status"] == "sent"
    assert row["erp_reference"] == "ERP-000001"  # the first order, not a second one
    assert erp.received_order_ids == [str(proposal_id), str(proposal_id)]


def test_backoff_doubles_and_stops_at_five_minutes() -> None:
    assert [backoff_seconds(attempt) for attempt in [1, 2, 3, 8]] == [2, 4, 8, 256]
    assert backoff_seconds(9) == 300
    assert backoff_seconds(10_000) == 300
