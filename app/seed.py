"""Fill the database with a realistic, repeatable dataset.

This stands in for the nightly batch that writes order proposals.

    python -m app.seed            # seeds only if there are no proposals yet
    python -m app.seed --reset    # deletes everything and seeds again

Dates are relative to the day it runs, and the random generator has a fixed
seed, so two runs on the same day produce exactly the same rows.
"""

import random
import sys
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import psycopg

from app.database import DATABASE_URL, apply_schema
from app.delivery import next_open_day

RANDOM_SEED = 42


@dataclass(frozen=True)
class Vendor:
    item_share: int  # % of all items this vendor supplies
    delivery_weekdays: frozenset[int]  # Monday is 0


MONDAY_TO_FRIDAY = frozenset({0, 1, 2, 3, 4})
VENDORS = {
    "VEN-01": Vendor(item_share=25, delivery_weekdays=MONDAY_TO_FRIDAY),
    "VEN-02": Vendor(item_share=20, delivery_weekdays=MONDAY_TO_FRIDAY),
    "VEN-03": Vendor(item_share=15, delivery_weekdays=MONDAY_TO_FRIDAY),
    "VEN-04": Vendor(item_share=12, delivery_weekdays=MONDAY_TO_FRIDAY),
    "VEN-05": Vendor(item_share=10, delivery_weekdays=frozenset({0, 2, 4})),
    "VEN-06": Vendor(item_share=8, delivery_weekdays=frozenset({0, 2, 4})),
    "VEN-07": Vendor(item_share=6, delivery_weekdays=frozenset({1, 3})),
    "VEN-08": Vendor(item_share=4, delivery_weekdays=MONDAY_TO_FRIDAY | {5}),
}
HOLIDAYS = {(1, 1), (5, 1), (12, 25), (12, 26)}  # (month, day): closed for every vendor
CALENDAR_DAYS_BEFORE_TODAY = 7
CALENDAR_DAYS_AFTER_TODAY = 119
CLOSURE_DAYS_PER_VENDOR = 3  # e.g. stock-taking days

ITEM_COUNT = 2500
PACK_SIZES = [1, 5, 10, 12, 20, 24, 50, 100]
PLANNERS = ["planner-01", "planner-02", "planner-03"]
REJECTION_REASONS = [
    "item is blocked for this vendor",
    "quantity is above the vendor's order limit",
    "vendor account is on hold",
]

# How many proposals of each kind to create (2,000 in total).
LAST_NIGHT_PENDING = 1690
EARLIER_SENT = 240
EARLIER_REJECTED = 30
EARLIER_APPROVED = 10
EARLIER_PENDING = 30
SHARE_MOVED_TO_CLOSED_DAY = 0.08


@dataclass(frozen=True)
class Item:
    item_id: str
    vendor_id: str
    pack_size: int


@dataclass
class Proposal:
    id: uuid.UUID
    vendor_id: str
    item_id: str
    quantity: int
    delivery_date: date
    created_at: datetime
    status: str = "pending"
    approved_by: str | None = None
    approved_at: datetime | None = None
    erp_reference: str | None = None
    erp_rejection_reason: str | None = None
    delivery_attempts: int = 0
    next_attempt_at: datetime | None = None
    last_error: str | None = None
    sent_at: datetime | None = None
    stock_on_hand: int | None = None
    daily_sales: int | None = None
    on_order: int | None = None
    on_order_arrives: date | None = None


Calendar = dict[date, bool]


def build_calendars(rng: random.Random, today: date) -> dict[str, Calendar]:
    first_day = today - timedelta(days=CALENDAR_DAYS_BEFORE_TODAY)
    day_count = CALENDAR_DAYS_BEFORE_TODAY + CALENDAR_DAYS_AFTER_TODAY + 1
    days = [first_day + timedelta(days=offset) for offset in range(day_count)]

    calendars = {}
    for vendor_id, vendor in VENDORS.items():
        upcoming_delivery_days = [
            day for day in days if day > today and day.weekday() in vendor.delivery_weekdays
        ]
        closures = set(rng.sample(upcoming_delivery_days, CLOSURE_DAYS_PER_VENDOR))
        calendars[vendor_id] = {
            day: day.weekday() in vendor.delivery_weekdays
            and (day.month, day.day) not in HOLIDAYS
            and day not in closures
            for day in days
        }
    return calendars


def build_items(rng: random.Random) -> list[Item]:
    vendor_ids = list(VENDORS)
    shares = [vendor.item_share for vendor in VENDORS.values()]
    return [
        Item(
            item_id=f"ITM-{number:05d}",
            vendor_id=rng.choices(vendor_ids, weights=shares)[0],
            pack_size=rng.choice(PACK_SIZES),
        )
        for number in range(1, ITEM_COUNT + 1)
    ]


def first_open_day(calendar: Calendar, from_date: date) -> date:
    day = next_open_day(calendar, from_date)
    if day is None:
        raise RuntimeError(f"No open day after {from_date}; the calendar is too short")
    return day


def new_proposal(
    rng: random.Random, item: Item, created_at: datetime, delivery_date: date
) -> Proposal:
    packs = round(rng.triangular(1, 40, 1))  # mostly small orders, now and then a big one
    return Proposal(
        id=uuid.UUID(int=rng.getrandbits(128), version=4),
        vendor_id=item.vendor_id,
        item_id=item.item_id,
        quantity=item.pack_size * packs,
        delivery_date=delivery_date,
        created_at=created_at,
    )


def approve(rng: random.Random, proposal: Proposal) -> datetime:
    # Planners review the batch the next day: 07:00-15:00 UTC is 09:00-17:00 in Greece in winter.
    next_day = proposal.created_at.date() + timedelta(days=1)
    approved_at = datetime.combine(next_day, time(7, 0), tzinfo=UTC)
    approved_at += timedelta(minutes=rng.randint(0, 8 * 60))
    proposal.status = "approved"
    proposal.approved_by = rng.choice(PLANNERS)
    proposal.approved_at = approved_at
    proposal.next_attempt_at = approved_at
    return approved_at


def mark_sent(rng: random.Random, proposal: Proposal) -> None:
    approved_at = approve(rng, proposal)
    proposal.status = "sent"
    proposal.next_attempt_at = None
    proposal.delivery_attempts = rng.randint(1, 3)
    proposal.erp_reference = f"ERP-{rng.randint(0, 999_999):06d}"
    proposal.sent_at = approved_at + timedelta(seconds=rng.randint(1, 120))


def mark_rejected(rng: random.Random, proposal: Proposal) -> None:
    approve(rng, proposal)
    proposal.status = "erp_rejected"
    proposal.next_attempt_at = None
    proposal.delivery_attempts = rng.randint(1, 3)
    proposal.erp_rejection_reason = rng.choice(REJECTION_REASONS)


def build_proposals(
    rng: random.Random, today: date, items: list[Item], calendars: dict[str, Calendar]
) -> list[Proposal]:
    last_night_count = LAST_NIGHT_PENDING
    earlier_count = EARLIER_SENT + EARLIER_REJECTED + EARLIER_APPROVED + EARLIER_PENDING
    # One proposal per item, so no item ever has two pending proposals.
    picked_items = rng.sample(items, last_night_count + earlier_count)
    last_night_items = picked_items[:last_night_count]
    earlier_items = picked_items[last_night_count:]

    last_night = datetime.combine(today - timedelta(days=1), time(22, 0), tzinfo=UTC)
    proposals = []

    for item in last_night_items:
        calendar = calendars[item.vendor_id]
        lead_days = rng.randint(1, 14)
        delivery_date = first_open_day(calendar, today + timedelta(days=lead_days))
        created_at = last_night + timedelta(minutes=rng.randint(0, 30))
        proposal = new_proposal(rng, item, created_at, delivery_date)

        if rng.random() < SHARE_MOVED_TO_CLOSED_DAY:
            # The vendor's calendar changed after the batch ran.
            closed_days = [
                day
                for day, is_open in calendar.items()
                if not is_open and today < day <= today + timedelta(days=21)
            ]
            proposal.delivery_date = rng.choice(closed_days)
        proposals.append(proposal)

    for position, item in enumerate(earlier_items):
        calendar = calendars[item.vendor_id]
        nights_earlier = rng.choice([1, 2])
        created_at = last_night - timedelta(days=nights_earlier)
        created_at += timedelta(minutes=rng.randint(0, 30))
        lead_days = rng.randint(1, 7)
        delivery_date = first_open_day(calendar, created_at.date() + timedelta(days=lead_days))
        proposal = new_proposal(rng, item, created_at, delivery_date)

        sent_and_rejected = EARLIER_SENT + EARLIER_REJECTED
        if position < EARLIER_SENT:
            mark_sent(rng, proposal)
        elif position < sent_and_rejected:
            mark_rejected(rng, proposal)
        elif position < sent_and_rejected + EARLIER_APPROVED:
            # Approved yesterday or the day before, not delivered yet (say, the ERP was
            # down): the worker sends these as soon as it starts.
            approve(rng, proposal)
            proposal.delivery_date = first_open_day(
                calendar, today + timedelta(days=rng.randint(1, 7))
            )
        elif position < sent_and_rejected + EARLIER_APPROVED + EARLIER_PENDING // 2:
            # Never reviewed, and the delivery date has already passed.
            proposal.delivery_date = created_at.date() + timedelta(days=1)
        proposals.append(proposal)

    return proposals


INSERT_CALENDAR_DAY = """
    INSERT INTO vendor_calendar (vendor_id, calendar_date, is_open)
    VALUES (%(vendor_id)s, %(calendar_date)s, %(is_open)s)
"""


def add_stock_figures(proposals: list[Proposal]) -> None:
    """Record what the batch saw: stock, sales per day, and units already on order.

    The order covers one to three weeks of sales, and the stock lasts roughly until
    the delivery: sometimes a bit longer, sometimes it runs out first. About four in
    ten items also have an earlier order on its way, arriving before or after this one.
    """
    rng = random.Random(RANDOM_SEED + 1)  # its own generator, so the other rows don't change
    for proposal in proposals:
        days_until_delivery = max((proposal.delivery_date - proposal.created_at.date()).days, 1)
        proposal.daily_sales = max(1, round(proposal.quantity / rng.randint(7, 21)))
        proposal.stock_on_hand = round(
            proposal.daily_sales * days_until_delivery * rng.uniform(0.3, 1.5)
        )
        proposal.on_order = 0
        if rng.random() < 0.4:
            proposal.on_order = proposal.daily_sales * rng.randint(3, 10)
            arrives_in_days = rng.randint(1, days_until_delivery + 5)
            proposal.on_order_arrives = proposal.created_at.date() + timedelta(days=arrives_in_days)


INSERT_PROPOSAL = """
    INSERT INTO order_proposals (
        id, vendor_id, item_id, quantity, delivery_date, created_at, status,
        approved_by, approved_at, erp_reference, erp_rejection_reason,
        delivery_attempts, next_attempt_at, last_error, sent_at, stock_on_hand, daily_sales,
        on_order, on_order_arrives
    )
    VALUES (
        %(id)s, %(vendor_id)s, %(item_id)s, %(quantity)s, %(delivery_date)s, %(created_at)s,
        %(status)s, %(approved_by)s, %(approved_at)s, %(erp_reference)s,
        %(erp_rejection_reason)s, %(delivery_attempts)s, %(next_attempt_at)s,
        %(last_error)s, %(sent_at)s, %(stock_on_hand)s, %(daily_sales)s,
        %(on_order)s, %(on_order_arrives)s
    )
"""


def seed(connection: psycopg.Connection[Any], today: date) -> None:
    rng = random.Random(RANDOM_SEED)
    calendars = build_calendars(rng, today)
    items = build_items(rng)
    proposals = build_proposals(rng, today, items, calendars)
    add_stock_figures(proposals)

    calendar_rows = [
        {"vendor_id": vendor_id, "calendar_date": day, "is_open": is_open}
        for vendor_id, calendar in calendars.items()
        for day, is_open in calendar.items()
    ]
    with connection.cursor() as cursor:
        cursor.executemany(INSERT_CALENDAR_DAY, calendar_rows)
        cursor.executemany(INSERT_PROPOSAL, [asdict(proposal) for proposal in proposals])


def main() -> None:
    reset = "--reset" in sys.argv[1:]
    with psycopg.connect(DATABASE_URL) as connection:
        apply_schema(connection)
        if reset:
            connection.execute(
                "TRUNCATE order_proposals, vendor_calendar, fake_erp_orders RESTART IDENTITY"
            )

        has_proposals = connection.execute("SELECT 1 FROM order_proposals LIMIT 1").fetchone()
        if has_proposals:
            print("Proposals already exist; run with --reset to rebuild them.")
            return

        seed(connection, today=datetime.now(UTC).date())
        print("Seeded 2,000 proposals and the vendor calendars.")


if __name__ == "__main__":
    main()
