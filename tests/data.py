"""Small helpers that put rows straight into the test database and read them back."""

import os
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://app:app@localhost:5433/app_test"
)

TODAY = datetime.now(UTC).date()  # the same "today" the API uses


def upcoming_days(count: int) -> list[date]:
    """Tomorrow and the days after it."""
    return [TODAY + timedelta(days=offset) for offset in range(1, count + 1)]


def insert_proposal(
    delivery_date: date,
    *,
    vendor_id: str = "VEN-01",
    item_id: str = "ITM-00001",
    quantity: int = 10,
    approved: bool = False,
    sent_minutes_ago: int | None = None,
    stock_on_hand: int | None = None,
    daily_sales: int | None = None,
    on_order: int | None = None,
    on_order_arrives: date | None = None,
    created_days_ago: int = 0,
) -> UUID:
    """Insert a pending proposal, an approved one that is due for delivery, or a sent one."""
    with psycopg.connect(TEST_DATABASE_URL) as connection:
        cursor = connection.execute(
            "INSERT INTO order_proposals (vendor_id, item_id, quantity, delivery_date,"
            " stock_on_hand, daily_sales, on_order, on_order_arrives, created_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now() - make_interval(days => %s))"
            " RETURNING id",
            (
                vendor_id,
                item_id,
                quantity,
                delivery_date,
                stock_on_hand,
                daily_sales,
                on_order,
                on_order_arrives,
                created_days_ago,
            ),
        )
        row = cursor.fetchone()
        assert row is not None
        proposal_id: UUID = row[0]
        if approved:
            connection.execute(
                "UPDATE order_proposals SET status = 'approved', approved_by = 'planner-test',"
                " approved_at = now(), next_attempt_at = now() WHERE id = %s",
                (proposal_id,),
            )
        if sent_minutes_ago is not None:
            connection.execute(
                "UPDATE order_proposals SET status = 'sent', approved_by = 'planner-test',"
                " approved_at = now() - interval '1 day', erp_reference = 'ERP-TEST',"
                " sent_at = now() - make_interval(mins => %s) WHERE id = %s",
                (sent_minutes_ago, proposal_id),
            )
    return proposal_id


def set_calendar(
    vendor_id: str, open_days: Iterable[date] = (), closed_days: Iterable[date] = ()
) -> None:
    rows = [(vendor_id, day, True) for day in open_days]
    rows += [(vendor_id, day, False) for day in closed_days]
    with psycopg.connect(TEST_DATABASE_URL) as connection:
        connection.cursor().executemany(
            "INSERT INTO vendor_calendar (vendor_id, calendar_date, is_open) VALUES (%s, %s, %s)",
            rows,
        )


def make_due(proposal_id: UUID) -> None:
    """Skip the backoff wait, so the worker can retry right away."""
    with psycopg.connect(TEST_DATABASE_URL) as connection:
        connection.execute(
            "UPDATE order_proposals SET next_attempt_at = now() WHERE id = %s", (proposal_id,)
        )


def fetch_row(proposal_id: UUID | str) -> dict[str, Any]:
    with psycopg.connect(TEST_DATABASE_URL, row_factory=dict_row) as connection:
        row = connection.execute(
            "SELECT * FROM order_proposals WHERE id = %s", (proposal_id,)
        ).fetchone()
    assert row is not None
    return row
