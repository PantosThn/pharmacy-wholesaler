"""The HTTP API, against a real PostgreSQL."""

from datetime import date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from httpx import AsyncClient

from tests.data import TODAY, fetch_row, insert_proposal, set_calendar, upcoming_days

pytestmark = pytest.mark.anyio

PLANNER = {"X-User-Id": "maria", "X-User-Role": "planner"}
OTHER_PLANNER = {"X-User-Id": "nikos", "X-User-Role": "planner"}
VIEWER = {"X-User-Id": "director", "X-User-Role": "viewer"}
NEXT_MONTH = upcoming_days(30)


async def approve(
    client: AsyncClient,
    proposal_id: UUID | str,
    headers: dict[str, str] = PLANNER,
    delivery_date: date | None = None,
) -> httpx.Response:
    body = {"delivery_date": delivery_date.isoformat()} if delivery_date else None
    return await client.post(f"/proposals/{proposal_id}/approve", headers=headers, json=body)


async def read_all_pages(client: AsyncClient, params: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    while True:
        page = (await client.get("/proposals", params=params, headers=VIEWER)).json()
        rows += page["items"]
        if page["next_cursor"] is None:
            return rows
        params = {**params, "cursor": page["next_cursor"]}


async def test_requests_without_a_known_identity_get_401(client: AsyncClient) -> None:
    assert (await client.get("/proposals")).status_code == 401
    unknown_role = {"X-User-Id": "maria", "X-User-Role": "admin"}
    assert (await client.get("/proposals", headers=unknown_role)).status_code == 401
    assert (await client.post(f"/proposals/{uuid4()}/approve")).status_code == 401


async def test_viewers_can_list_but_not_approve(client: AsyncClient) -> None:
    set_calendar("VEN-01", open_days=NEXT_MONTH)
    proposal_id = insert_proposal(NEXT_MONTH[0])

    assert (await client.get("/proposals", headers=VIEWER)).status_code == 200
    assert (await approve(client, proposal_id, headers=VIEWER)).status_code == 403
    assert fetch_row(proposal_id)["status"] == "pending"


async def test_list_filters_by_vendor_and_status(client: AsyncClient) -> None:
    wanted = insert_proposal(NEXT_MONTH[0], vendor_id="VEN-01")
    insert_proposal(NEXT_MONTH[0], vendor_id="VEN-02")
    insert_proposal(NEXT_MONTH[0], vendor_id="VEN-01", approved=True)

    params = {"vendor_id": "VEN-01", "status": "pending"}
    response = await client.get("/proposals", params=params, headers=VIEWER)
    assert [item["id"] for item in response.json()["items"]] == [str(wanted)]


def sort_key(item: dict[str, Any], sort: str) -> tuple[Any, UUID]:
    value = item[sort]
    if sort in ("created_at", "sent_at", "approved_at"):
        value = datetime.fromisoformat(value)
    return value, UUID(item["id"])  # the id breaks ties, like in the API


def expected_order(rows: list[dict[str, Any]], sort: str, order: str) -> list[dict[str, Any]]:
    reverse = order == "desc"
    if sort not in ("sent_at", "approved_at"):
        return sorted(rows, key=lambda row: sort_key(row, sort), reverse=reverse)
    # Proposals without that date come last, in either direction.
    with_date = [row for row in rows if row[sort] is not None]
    without_date = [row for row in rows if row[sort] is None]
    by_date = sorted(with_date, key=lambda row: sort_key(row, sort), reverse=reverse)
    return by_date + sorted(without_date, key=lambda row: UUID(row["id"]), reverse=reverse)


@pytest.mark.parametrize(
    "sort",
    [
        "id",
        "vendor_id",
        "item_id",
        "quantity",
        "delivery_date",
        "status",
        "delivery_attempts",
        "sent_at",
        "approved_at",
        "created_at",
    ],
)
@pytest.mark.parametrize("order", ["asc", "desc"])
async def test_paging_returns_every_row_once_in_order(
    client: AsyncClient, sort: str, order: str
) -> None:
    for number in range(7):  # repeated values, so ties have to be broken by id
        insert_proposal(
            NEXT_MONTH[number % 3],
            vendor_id=f"VEN-0{number % 2 + 1}",
            item_id=f"ITM-{number % 4:05d}",
            quantity=10 * (number % 3 + 1),
            approved=number % 3 == 0,  # a mix of statuses, so sorting by status has ties to break
            sent_minutes_ago=number * 5 if number % 3 == 1 else None,  # most are not sent
        )

    rows = await read_all_pages(client, {"sort": sort, "order": order, "limit": 3})

    assert len(rows) == 7  # no row returned twice...
    assert len({row["id"] for row in rows}) == 7  # ...and none missing
    assert rows == expected_order(rows, sort, order)


async def test_approving_while_paging_skips_nothing(client: AsyncClient) -> None:
    set_calendar("VEN-01", open_days=NEXT_MONTH)
    pending_ids = {
        str(insert_proposal(NEXT_MONTH[number % 20], item_id=f"ITM-{number:05d}"))
        for number in range(120)
    }

    # Approve every row of each page before asking for the next one.
    # With offset paging, every page after the first would skip 50 rows.
    seen_ids = []
    params: dict[str, Any] = {"status": "pending", "limit": 50}
    while True:
        page = (await client.get("/proposals", params=params, headers=PLANNER)).json()
        for item in page["items"]:
            seen_ids.append(item["id"])
            assert (await approve(client, item["id"])).status_code == 202
        if page["next_cursor"] is None:
            break
        params["cursor"] = page["next_cursor"]

    assert sorted(seen_ids) == sorted(pending_ids)


async def test_bad_cursors_get_400(client: AsyncClient) -> None:
    for number in range(3):
        insert_proposal(NEXT_MONTH[0], item_id=f"ITM-{number:05d}")

    garbage = await client.get("/proposals", params={"cursor": "not-a-cursor"}, headers=VIEWER)
    assert garbage.status_code == 400

    first_page = (await client.get("/proposals", params={"limit": 1}, headers=VIEWER)).json()
    other_sort = {"limit": 1, "sort": "quantity", "cursor": first_page["next_cursor"]}
    assert (await client.get("/proposals", params=other_sort, headers=VIEWER)).status_code == 400


async def test_empty_before_delivery_rule_and_filter(client: AsyncClient) -> None:
    def in_days(days: int) -> date:
        return TODAY + timedelta(days=days)

    # 10 sold a day, this delivery arrives in 7 days.
    cases: dict[str, tuple[bool, dict[str, Any]]] = {
        "stock lasts 5 days, nothing else on order": (True, {"stock_on_hand": 50}),
        "stock lasts 10 days": (False, {"stock_on_hand": 100}),
        "lasts 5 days, 100 more arrive in 3": (
            False,
            {"stock_on_hand": 50, "on_order": 100, "on_order_arrives": in_days(3)},
        ),
        "lasts 2 days, more arrive in 3: a gap": (
            True,
            {"stock_on_hand": 20, "on_order": 100, "on_order_arrives": in_days(3)},
        ),
        "the earlier order arrives after this one": (
            True,
            {"stock_on_hand": 50, "on_order": 100, "on_order_arrives": in_days(9)},
        ),
        "counted 3 days ago: lasts 8 days from then, delivery is 10 days from then": (
            True,
            {"stock_on_hand": 80, "created_days_ago": 3},
        ),
    }
    expected_ids = {}
    for number, (expected, figures) in enumerate(cases.values()):
        proposal_id = insert_proposal(
            in_days(7), item_id=f"ITM-{number:05d}", daily_sales=10, **figures
        )
        expected_ids[str(proposal_id)] = expected
    no_figures = str(insert_proposal(in_days(7), item_id="ITM-09999"))  # the batch sent none
    expected_ids[no_figures] = False

    everything = (await client.get("/proposals", params={"limit": 50}, headers=VIEWER)).json()
    answers = {item["id"]: item["runs_out_before_delivery"] for item in everything["items"]}
    assert answers == expected_ids

    params = {"empty_before_delivery": "true"}
    only_urgent = (await client.get("/proposals", params=params, headers=VIEWER)).json()
    urgent_ids = {proposal_id for proposal_id, urgent in expected_ids.items() if urgent}
    assert {item["id"] for item in only_urgent["items"]} == urgent_ids

    one = (await client.get(f"/proposals/{no_figures}", headers=VIEWER)).json()
    assert one["runs_out_before_delivery"] is False


async def test_search_finds_part_of_an_id_item_or_approver(client: AsyncClient) -> None:
    pending_id = insert_proposal(NEXT_MONTH[0], item_id="ITM-00042")
    approved_id = insert_proposal(NEXT_MONTH[0], item_id="ITM-00077", approved=True)

    async def search(text: str, **filters: str) -> set[str]:
        params = {"search": text, **filters}
        response = await client.get("/proposals", params=params, headers=VIEWER)
        assert response.status_code == 200
        return {item["id"] for item in response.json()["items"]}

    assert await search("ITM-00042") == {str(pending_id)}
    assert await search("itm-0007") == {str(approved_id)}  # part of it, any capitals
    assert await search(str(pending_id)[:8]) == {str(pending_id)}
    assert await search("planner-test") == {str(approved_id)}  # who approved it
    assert await search("ITM-0", status="approved") == {str(approved_id)}  # with another filter
    assert await search("nothing like this") == set()
    assert await search("%") == set()  # a percent sign is just text, not "match everything"
    assert await search("   ") == {str(pending_id), str(approved_id)}  # blank means no search


@pytest.mark.parametrize(
    "params",
    [{"sort": "price"}, {"order": "sideways"}, {"status": "lost"}, {"limit": 0}, {"limit": 201}],
)
async def test_invalid_list_parameters_get_422(client: AsyncClient, params: dict[str, Any]) -> None:
    assert (await client.get("/proposals", params=params, headers=VIEWER)).status_code == 422


async def test_sql_in_parameters_is_just_text(client: AsyncClient) -> None:
    proposal_id = insert_proposal(NEXT_MONTH[0])

    sneaky_vendor = {"vendor_id": "VEN-01' OR '1'='1"}
    response = await client.get("/proposals", params=sneaky_vendor, headers=VIEWER)
    assert response.status_code == 200
    assert response.json()["items"] == []

    sneaky_search = {"search": "x' OR '1'='1"}
    response = await client.get("/proposals", params=sneaky_search, headers=VIEWER)
    assert response.status_code == 200
    assert response.json()["items"] == []

    sneaky_sort = {"sort": "quantity; DROP TABLE order_proposals"}
    assert (await client.get("/proposals", params=sneaky_sort, headers=VIEWER)).status_code == 422
    assert fetch_row(proposal_id)["status"] == "pending"  # the table is still there

    nul_byte = {"vendor_id": "VEN\x00"}  # PostgreSQL text can't hold it
    assert (await client.get("/proposals", params=nul_byte, headers=VIEWER)).status_code == 400


async def test_get_one_proposal(client: AsyncClient) -> None:
    proposal_id = insert_proposal(NEXT_MONTH[0])

    response = await client.get(f"/proposals/{proposal_id}", headers=VIEWER)
    assert response.status_code == 200
    assert response.json()["id"] == str(proposal_id)
    # This proposal came without the batch's stock numbers: they are simply empty.
    assert response.json()["stock_on_hand"] is None
    assert response.json()["daily_sales"] is None
    assert response.json()["on_order"] is None
    assert response.json()["on_order_arrives"] is None
    assert (await client.get(f"/proposals/{uuid4()}", headers=VIEWER)).status_code == 404
    assert (await client.get("/proposals/not-a-uuid", headers=VIEWER)).status_code == 422
    assert (await approve(client, uuid4())).status_code == 404


async def test_an_approval_is_saved_and_visible_right_away(client: AsyncClient) -> None:
    set_calendar("VEN-01", open_days=NEXT_MONTH)
    proposal_id = insert_proposal(NEXT_MONTH[2])

    response = await approve(client, proposal_id)

    assert response.status_code == 202
    assert response.json()["status"] == "approved"
    row = fetch_row(proposal_id)
    assert row["status"] == "approved"
    assert row["approved_by"] == "maria"
    assert row["next_attempt_at"] is not None


async def test_a_second_approval_is_a_conflict(client: AsyncClient) -> None:
    set_calendar("VEN-01", open_days=NEXT_MONTH)
    proposal_id = insert_proposal(NEXT_MONTH[2])

    assert (await approve(client, proposal_id)).status_code == 202
    response = await approve(client, proposal_id, headers=OTHER_PLANNER)

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "not_pending",
        "status": "approved",
        "approved_by": "maria",
    }
    assert fetch_row(proposal_id)["approved_by"] == "maria"


async def test_a_closed_day_is_refused_with_the_next_open_day(client: AsyncClient) -> None:
    closed_day, another_closed_day, open_day = upcoming_days(3)
    set_calendar("VEN-01", open_days=[open_day], closed_days=[closed_day, another_closed_day])
    proposal_id = insert_proposal(closed_day)

    refused = await approve(client, proposal_id)
    assert refused.status_code == 422
    assert refused.json()["detail"] == {
        "code": "delivery_date_not_open",
        "delivery_date": closed_day.isoformat(),
        "next_open_day": open_day.isoformat(),
    }
    assert fetch_row(proposal_id)["status"] == "pending"

    accepted = await approve(client, proposal_id, delivery_date=open_day)
    assert accepted.status_code == 202
    assert fetch_row(proposal_id)["delivery_date"] == open_day


async def test_a_past_date_gets_a_suggestion_from_tomorrow(client: AsyncClient) -> None:
    yesterday = TODAY - timedelta(days=1)
    tomorrow = TODAY + timedelta(days=1)
    set_calendar("VEN-01", open_days=[yesterday, tomorrow])
    proposal_id = insert_proposal(yesterday)

    response = await approve(client, proposal_id)

    assert response.status_code == 422
    assert response.json()["detail"]["next_open_day"] == tomorrow.isoformat()


async def test_a_vendor_with_no_open_days_gets_no_suggestion(client: AsyncClient) -> None:
    set_calendar("VEN-01", closed_days=NEXT_MONTH)
    proposal_id = insert_proposal(NEXT_MONTH[0])

    response = await approve(client, proposal_id)

    assert response.status_code == 422
    assert response.json()["detail"]["next_open_day"] is None


async def test_a_chosen_date_must_be_open_too(client: AsyncClient) -> None:
    open_day, closed_day = upcoming_days(2)
    set_calendar("VEN-01", open_days=[open_day], closed_days=[closed_day])
    proposal_id = insert_proposal(open_day)

    response = await approve(client, proposal_id, delivery_date=closed_day)

    assert response.status_code == 422
    assert fetch_row(proposal_id)["delivery_date"] == open_day


async def test_a_malformed_date_gets_fastapis_422(client: AsyncClient) -> None:
    proposal_id = insert_proposal(NEXT_MONTH[0])
    body = {"delivery_date": "next tuesday"}

    response = await client.post(f"/proposals/{proposal_id}/approve", headers=PLANNER, json=body)

    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)  # FastAPI's own validation error


async def test_demo_is_404_unless_switched_on(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DEMO_ENABLED", raising=False)
    assert (await client.get("/demo")).status_code == 404
    switch = await client.put("/demo/erp-mode", headers=PLANNER, json={"mode": "down"})
    assert switch.status_code == 404


async def test_only_planners_can_switch_the_fake_erp(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEMO_ENABLED", "true")
    down = {"mode": "down"}
    assert (await client.put("/demo/erp-mode", json=down)).status_code == 401
    assert (await client.put("/demo/erp-mode", headers=VIEWER, json=down)).status_code == 403
    assert (await client.get("/demo/erp-mode", headers=VIEWER)).json() == {"mode": "normal"}

    assert (await client.put("/demo/erp-mode", headers=PLANNER, json=down)).status_code == 200
    assert (await client.get("/demo/erp-mode", headers=VIEWER)).json() == down
