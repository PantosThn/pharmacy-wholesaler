"""The seed dataset, and the database rules that keep every row consistent."""

from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import psycopg
import pytest
from psycopg.errors import CheckViolation
from psycopg.rows import dict_row

from app.delivery import is_deliverable
from app.seed import HOLIDAYS, VENDORS, seed
from tests.data import TEST_DATABASE_URL, insert_proposal

SEED_DAY = date(2026, 12, 11)  # a Friday; the window after it includes Christmas and New Year
SATURDAY, SUNDAY = 5, 6


def dump(connection: psycopg.Connection[Any]) -> list[Any]:
    proposals = connection.execute("SELECT * FROM order_proposals ORDER BY id").fetchall()
    calendar = connection.execute(
        "SELECT * FROM vendor_calendar ORDER BY vendor_id, calendar_date"
    ).fetchall()
    return [proposals, calendar]


def test_the_seed_is_realistic_and_repeatable(database: None) -> None:
    with psycopg.connect(TEST_DATABASE_URL) as connection:
        seed(connection, today=SEED_DAY)
        first_run = dump(connection)
        connection.execute("TRUNCATE order_proposals, vendor_calendar")
        seed(connection, today=SEED_DAY)
        assert dump(connection) == first_run  # same day, same rows

        statuses: dict[str, int] = dict(
            connection.execute(
                "SELECT status, count(*) FROM order_proposals GROUP BY status"
            ).fetchall()
        )
        assert statuses == {"pending": 1720, "approved": 10, "sent": 240, "erp_rejected": 30}

        per_vendor: dict[str, int] = dict(
            connection.execute(
                "SELECT vendor_id, count(*) FROM order_proposals GROUP BY vendor_id"
            ).fetchall()
        )
        assert set(per_vendor) == set(VENDORS)
        for vendor_id, vendor in VENDORS.items():
            share = per_vendor[vendor_id] / 2000 * 100
            assert abs(share - vendor.item_share) <= 5

        calendars: dict[str, dict[date, bool]] = defaultdict(dict)
        for vendor_id, day, is_open in connection.execute(
            "SELECT vendor_id, calendar_date, is_open FROM vendor_calendar"
        ).fetchall():
            calendars[vendor_id][day] = is_open

        first_day, last_day = SEED_DAY - timedelta(days=7), SEED_DAY + timedelta(days=119)
        for vendor_id, calendar in calendars.items():
            assert len(calendar) == 127
            assert min(calendar) == first_day
            assert max(calendar) == last_day
            for day, is_open in calendar.items():
                if day.weekday() == SUNDAY or (day.month, day.day) in HOLIDAYS:
                    assert not is_open
                if day.weekday() == SATURDAY and vendor_id != "VEN-08":
                    assert not is_open

        last_night = datetime.combine(SEED_DAY - timedelta(days=1), time(22, 0), tzinfo=UTC)
        pending = (
            connection.cursor(row_factory=dict_row)
            .execute(
                "SELECT vendor_id, delivery_date, created_at FROM order_proposals"
                " WHERE status = 'pending'"
            )
            .fetchall()
        )
        last_night_pending = [row for row in pending if row["created_at"] >= last_night]
        not_deliverable = [
            row
            for row in last_night_pending
            if not is_deliverable(calendars[row["vendor_id"]], row["delivery_date"], today=SEED_DAY)
        ]
        assert len(last_night_pending) == 1690
        assert 0.06 <= len(not_deliverable) / len(last_night_pending) <= 0.10
        assert sum(1 for row in pending if row["delivery_date"] < SEED_DAY) >= 10

        items_with_two_vendors = connection.execute(
            "SELECT item_id FROM order_proposals"
            " GROUP BY item_id HAVING count(DISTINCT vendor_id) > 1"
        ).fetchall()
        items_with_two_pending = connection.execute(
            "SELECT item_id FROM order_proposals WHERE status = 'pending'"
            " GROUP BY item_id HAVING count(*) > 1"
        ).fetchall()
        timestamps_out_of_order = connection.execute(
            "SELECT id FROM order_proposals"
            " WHERE approved_at <= created_at OR sent_at <= approved_at"
        ).fetchall()
        assert items_with_two_vendors == []
        assert items_with_two_pending == []
        assert timestamps_out_of_order == []

        stock = connection.execute(
            "SELECT count(*) FILTER (WHERE stock_on_hand IS NULL OR daily_sales IS NULL),"
            " min(daily_sales),"
            " count(*) FILTER (WHERE stock_on_hand < daily_sales * (delivery_date - %s))"
            " FROM order_proposals WHERE status = 'pending'",
            (SEED_DAY,),  # the seed's own day, not the real one, so the test never goes stale
        ).fetchone()
        assert stock is not None
        missing_figures, lowest_daily_sales, runs_out_before_delivery = stock
        assert missing_figures == 0  # the batch sent its numbers for every proposal
        assert lowest_daily_sales >= 1
        assert runs_out_before_delivery > 0  # some are urgent, so the warning has something to show

        on_order = connection.execute(
            "SELECT count(*) FILTER (WHERE on_order > 0),"
            " count(*) FILTER (WHERE on_order > 0 AND on_order_arrives IS NULL),"
            " count(*) FILTER (WHERE on_order IS NULL)"
            " FROM order_proposals"
        ).fetchone()
        assert on_order is not None
        with_earlier_order, without_arrival_date, missing = on_order
        assert 600 <= with_earlier_order <= 1000  # about four in ten of 2,000
        assert without_arrival_date == 0  # units on order always say when they arrive
        assert missing == 0


def test_the_database_refuses_rows_that_break_the_status_rules(database: None) -> None:
    proposal_id = insert_proposal(SEED_DAY)

    sent_without_reference = """
        UPDATE order_proposals
        SET status = 'sent', approved_by = 'maria', approved_at = now(), sent_at = now()
        WHERE id = %s
    """
    with (
        psycopg.connect(TEST_DATABASE_URL) as connection,
        pytest.raises(CheckViolation) as violation,
    ):
        connection.execute(sent_without_reference, (proposal_id,))
    assert violation.value.diag.constraint_name == "erp_reference_matches_status"

    approved_without_next_attempt = """
        UPDATE order_proposals
        SET status = 'approved', approved_by = 'maria', approved_at = now()
        WHERE id = %s
    """
    with (
        psycopg.connect(TEST_DATABASE_URL) as connection,
        pytest.raises(CheckViolation) as violation,
    ):
        connection.execute(approved_without_next_attempt, (proposal_id,))
    assert violation.value.diag.constraint_name == "next_attempt_matches_status"

    with (
        psycopg.connect(TEST_DATABASE_URL) as connection,
        pytest.raises(CheckViolation),
    ):
        connection.execute(
            "UPDATE order_proposals SET stock_on_hand = -1 WHERE id = %s", (proposal_id,)
        )
