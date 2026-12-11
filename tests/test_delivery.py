"""The pure delivery-date rules: no database needed."""

from datetime import date

from app.delivery import is_deliverable, next_open_day, suggest_delivery_date

FRIDAY = date(2026, 12, 11)
SATURDAY = date(2026, 12, 12)
SUNDAY = date(2026, 12, 13)
MONDAY = date(2026, 12, 14)
TUESDAY = date(2026, 12, 15)


def test_an_open_day_is_its_own_next_open_day() -> None:
    assert next_open_day({MONDAY: True}, MONDAY) == MONDAY


def test_a_weekend_is_skipped() -> None:
    calendar = {SATURDAY: False, SUNDAY: False, MONDAY: True}
    assert next_open_day(calendar, SATURDAY) == MONDAY


def test_holidays_across_a_month_and_year_boundary() -> None:
    new_years_eve = date(2026, 12, 31)
    new_years_day = date(2027, 1, 1)
    second_of_january = date(2027, 1, 2)
    calendar = {new_years_eve: False, new_years_day: False, second_of_january: True}
    assert next_open_day(calendar, new_years_eve) == second_of_january


def test_no_open_day_in_the_calendar() -> None:
    assert next_open_day({SATURDAY: False, SUNDAY: False}, SATURDAY) is None
    assert next_open_day({}, SATURDAY) is None


def test_starting_after_the_last_calendar_day() -> None:
    assert next_open_day({MONDAY: True}, TUESDAY) is None


def test_days_missing_from_the_calendar_count_as_closed() -> None:
    calendar = {SATURDAY: True, MONDAY: True}  # Sunday is missing
    assert next_open_day(calendar, SUNDAY) == MONDAY
    assert not is_deliverable(calendar, SUNDAY, today=FRIDAY)


def test_deliverable_means_after_today_and_open() -> None:
    calendar = {FRIDAY: True, SATURDAY: False, MONDAY: True}
    assert is_deliverable(calendar, MONDAY, today=FRIDAY)
    assert not is_deliverable(calendar, FRIDAY, today=FRIDAY)  # today is too late
    assert not is_deliverable(calendar, FRIDAY, today=MONDAY)  # in the past
    assert not is_deliverable(calendar, SATURDAY, today=FRIDAY)  # closed


def test_the_suggestion_is_never_before_tomorrow() -> None:
    calendar = {FRIDAY: True, SATURDAY: True}
    assert suggest_delivery_date(calendar, requested_date=FRIDAY, today=FRIDAY) == SATURDAY
