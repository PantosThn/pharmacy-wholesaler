"""Delivery-date rules.

Pure functions: no database and no clock. A calendar maps each day to whether
the vendor delivers that day; a day missing from the calendar counts as closed.
"""

from collections.abc import Mapping
from datetime import date, timedelta


def next_open_day(calendar: Mapping[date, bool], from_date: date) -> date | None:
    """The first open day on or after `from_date`, or None if the calendar has none."""
    open_days = [day for day, is_open in calendar.items() if is_open and day >= from_date]
    return min(open_days, default=None)


def is_deliverable(calendar: Mapping[date, bool], delivery_date: date, today: date) -> bool:
    """Deliveries must be after today, on a day the vendor is open."""
    return delivery_date > today and calendar.get(delivery_date, False)


def suggest_delivery_date(
    calendar: Mapping[date, bool], requested_date: date, today: date
) -> date | None:
    """The first open day on or after the requested date, and never before tomorrow."""
    tomorrow = today + timedelta(days=1)
    return next_open_day(calendar, max(requested_date, tomorrow))
