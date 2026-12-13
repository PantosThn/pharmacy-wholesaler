"""HTTP API behind the planners' review queue.

    uvicorn app.main:app

GET  /proposals                       list, filter, sort and page through proposals
GET  /proposals/{id}                  one proposal
POST /proposals/{id}/approve          approve it; the worker then sends it to the ERP
"""

import base64
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Annotated, Any
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query
from psycopg import sql
from psycopg.rows import class_row
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

from app import demo
from app.database import DATABASE_URL, Connection
from app.delivery import is_deliverable, suggest_delivery_date

log = logging.getLogger("api")


class Status(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    SENT = "sent"
    ERP_REJECTED = "erp_rejected"


class SortBy(StrEnum):
    # Paging compares each row with the last one, and an empty value can't be compared.
    # So these are columns that are never empty, except two dates (see `empty_date`).
    ID = "id"
    VENDOR_ID = "vendor_id"
    ITEM_ID = "item_id"
    QUANTITY = "quantity"
    DELIVERY_DATE = "delivery_date"
    STATUS = "status"
    DELIVERY_ATTEMPTS = "delivery_attempts"
    SENT_AT = "sent_at"
    APPROVED_AT = "approved_at"
    CREATED_AT = "created_at"


class SortOrder(StrEnum):
    ASC = "asc"
    DESC = "desc"


# Empty until the proposal is sent, or approved.
DATES_THAT_CAN_BE_EMPTY = (SortBy.SENT_AT, SortBy.APPROVED_AT)


def empty_date(order: SortOrder) -> str:
    """Stands in for a missing date when sorting, e.g. the `sent_at` of an unsent proposal.

    Later than any date going up, earlier than any date going down: either way,
    the proposals without a date come last.
    """
    return "infinity" if order is SortOrder.ASC else "-infinity"


class Proposal(BaseModel):
    id: UUID
    vendor_id: str
    item_id: str
    quantity: int
    delivery_date: date
    status: Status
    approved_by: str | None
    approved_at: datetime | None
    created_at: datetime
    erp_reference: str | None
    erp_rejection_reason: str | None
    delivery_attempts: int
    last_error: str | None
    next_attempt_at: datetime | None
    sent_at: datetime | None
    stock_on_hand: int | None  # from the night batch: units in the warehouse
    daily_sales: int | None  # from the night batch: average units sold per day
    on_order: int | None  # from the night batch: units ordered earlier, not arrived yet
    on_order_arrives: date | None  # when the next of those units arrive
    runs_out_before_delivery: bool  # worked out by the database, see RUNS_OUT_BEFORE_DELIVERY


class ProposalPage(BaseModel):
    items: list[Proposal]
    next_cursor: str | None


class ApproveRequest(BaseModel):
    delivery_date: date | None = None  # leave out to keep the proposed date


class PageCursor(BaseModel):
    """Where the previous page ended. The client only sees it as an opaque string."""

    sort: SortBy
    order: SortOrder
    last_value: str  # the last row's value in the sort column
    last_id: UUID  # the last row's id, which breaks ties between equal values

    def encode(self) -> str:
        return base64.urlsafe_b64encode(self.model_dump_json().encode()).decode()

    @classmethod
    def decode(cls, text: str, sort: SortBy, order: SortOrder) -> "PageCursor":
        try:
            cursor = cls.model_validate_json(base64.urlsafe_b64decode(text))
            cursor.typed_last_value()  # fails early if the value doesn't fit the column
        except ValueError:
            raise HTTPException(400, "Invalid cursor") from None
        if cursor.sort != sort or cursor.order != order:
            raise HTTPException(400, "This cursor belongs to a different sort or order")
        return cursor

    def typed_last_value(self) -> date | datetime | int | str:
        if self.sort is SortBy.DELIVERY_DATE:
            return date.fromisoformat(self.last_value)
        if self.sort is SortBy.CREATED_AT:
            return datetime.fromisoformat(self.last_value)
        if self.sort in (SortBy.QUANTITY, SortBy.DELIVERY_ATTEMPTS):
            return int(self.last_value)
        if self.sort in DATES_THAT_CAN_BE_EMPTY and self.last_value not in (
            "infinity",
            "-infinity",
        ):
            datetime.fromisoformat(self.last_value)  # fails early if it isn't a date and time
        return self.last_value


@dataclass(frozen=True)
class User:
    id: str
    is_planner: bool


def current_user(
    user_id: Annotated[str | None, Header(alias="X-User-Id")] = None,
    user_role: Annotated[str | None, Header(alias="X-User-Role")] = None,
) -> User:
    """The auth gateway in front of this service sets these two headers.

    They are optional here so that a missing header gives 401, not FastAPI's 422.
    """
    if not user_id or user_role not in ("planner", "viewer"):
        raise HTTPException(401, "Missing or unknown X-User-Id / X-User-Role headers")
    return User(id=user_id, is_planner=user_role == "planner")


CurrentUser = Annotated[User, Depends(current_user)]


# Will the shelf be empty before this proposal's delivery arrives? The stock has to last
# until the delivery. An earlier order counts only if it arrives before this one, and only
# if the stock lasts until it comes. Without the batch's figures, the answer is false.
RUNS_OUT_BEFORE_DELIVERY = sql.SQL("""
    (stock_on_hand IS NOT NULL AND daily_sales > 0 AND CASE
        WHEN on_order > 0 AND on_order_arrives < delivery_date THEN
            stock_on_hand::numeric / daily_sales < on_order_arrives - %(today)s::date
            OR (stock_on_hand + on_order)::numeric / daily_sales < delivery_date - %(today)s::date
        ELSE
            stock_on_hand::numeric / daily_sales < delivery_date - %(today)s::date
    END) IS TRUE
""")


def today_utc() -> date:
    return datetime.now(UTC).date()


async def fetch_proposals(
    connection: psycopg.AsyncConnection[Any], query: str | sql.Composed, params: dict[str, Any]
) -> list[Proposal]:
    cursor = connection.cursor(row_factory=class_row(Proposal))
    try:
        await cursor.execute(query, params)
    except psycopg.DataError:  # e.g. a NUL byte, which PostgreSQL text can't hold
        raise HTTPException(400, "Invalid input") from None
    return await cursor.fetchall()


async def find_proposal(connection: psycopg.AsyncConnection[Any], proposal_id: UUID) -> Proposal:
    query = sql.SQL(
        "SELECT *, {runs_out} AS runs_out_before_delivery FROM order_proposals WHERE id = %(id)s"
    ).format(runs_out=RUNS_OUT_BEFORE_DELIVERY)
    found = await fetch_proposals(connection, query, {"id": proposal_id, "today": today_utc()})
    if not found:
        raise HTTPException(404, "Proposal not found")
    return found[0]


async def load_calendar(
    connection: psycopg.AsyncConnection[Any], vendor_id: str, after: date
) -> dict[date, bool]:
    cursor = await connection.execute(
        "SELECT calendar_date, is_open FROM vendor_calendar"
        " WHERE vendor_id = %s AND calendar_date > %s",
        (vendor_id, after),
    )
    return {calendar_date: is_open for calendar_date, is_open in await cursor.fetchall()}


def contains_pattern(text: str) -> str:
    """A LIKE pattern matching any value that contains `text`.

    `%` and `_` are wildcards in LIKE, so they are escaped to be searched as plain text.
    """
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def not_pending(proposal: Proposal) -> HTTPException:
    return HTTPException(
        409,
        {"code": "not_pending", "status": proposal.status, "approved_by": proposal.approved_by},
    )


proposals = APIRouter(prefix="/proposals", dependencies=[Depends(current_user)])


@proposals.get("")
async def list_proposals(
    connection: Connection,
    vendor_id: str | None = None,
    status: Status | None = None,
    sort: SortBy = SortBy.DELIVERY_DATE,
    order: SortOrder = SortOrder.ASC,
    search: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: str | None = None,
    empty_before_delivery: bool = False,
) -> ProposalPage:
    # Keyset paging: each page starts right after the last row of the previous one,
    # so approving rows on page 1 can't make page 2 skip anything.
    conditions: list[sql.Composable] = [sql.SQL("TRUE")]
    params: dict[str, Any] = {"limit": limit + 1, "today": today_utc()}  # +1: is there more?
    if empty_before_delivery:
        conditions.append(RUNS_OUT_BEFORE_DELIVERY)

    if vendor_id is not None:
        conditions.append(sql.SQL("vendor_id = %(vendor_id)s"))
        params["vendor_id"] = vendor_id
    if status is not None:
        conditions.append(sql.SQL("status = %(status)s"))
        params["status"] = status
    if search and search.strip():
        # Known limit: a plain scan is fine for a few thousand rows; add a trigram index for more.
        conditions.append(
            sql.SQL(
                "(id::text ILIKE %(search)s OR item_id ILIKE %(search)s"
                " OR approved_by ILIKE %(search)s)"
            )
        )
        params["search"] = contains_pattern(search.strip())

    column: sql.Composable = sql.Identifier(sort)  # safe: `sort` is always a SortBy value
    if sort in DATES_THAT_CAN_BE_EMPTY:
        column = sql.SQL("COALESCE({column}, {empty}::timestamptz)").format(
            column=column, empty=sql.Literal(empty_date(order))
        )
    direction = sql.SQL("ASC" if order is SortOrder.ASC else "DESC")

    if cursor is not None:
        previous_page = PageCursor.decode(cursor, sort, order)
        comparison = sql.SQL(">" if order is SortOrder.ASC else "<")
        conditions.append(
            sql.SQL("({column}, id) {comparison} (%(last_value)s, %(last_id)s)").format(
                column=column, comparison=comparison
            )
        )
        params["last_value"] = previous_page.typed_last_value()
        params["last_id"] = previous_page.last_id

    query = sql.SQL(
        "SELECT *, {runs_out} AS runs_out_before_delivery FROM order_proposals"
        " WHERE {conditions}"
        " ORDER BY {column} {direction}, id {direction} LIMIT %(limit)s"
    ).format(
        runs_out=RUNS_OUT_BEFORE_DELIVERY,
        conditions=sql.SQL(" AND ").join(conditions),
        column=column,
        direction=direction,
    )

    rows = await fetch_proposals(connection, query, params)
    page, has_more = rows[:limit], len(rows) > limit

    next_cursor = None
    if has_more:
        last_row = page[-1]
        last_value = getattr(last_row, sort)
        if sort in DATES_THAT_CAN_BE_EMPTY and last_value is None:
            last_value = empty_date(order)
        next_cursor = PageCursor(
            sort=sort, order=order, last_value=str(last_value), last_id=last_row.id
        ).encode()
    return ProposalPage(items=page, next_cursor=next_cursor)


@proposals.get("/{proposal_id}")
async def get_proposal(proposal_id: UUID, connection: Connection) -> Proposal:
    return await find_proposal(connection, proposal_id)


APPROVE = sql.SQL("""
    UPDATE order_proposals
    SET status = 'approved',
        approved_by = %(user_id)s,
        approved_at = now(),
        delivery_date = %(delivery_date)s,
        next_attempt_at = now()
    WHERE id = %(id)s AND status = 'pending'
    RETURNING *, {runs_out} AS runs_out_before_delivery
""").format(runs_out=RUNS_OUT_BEFORE_DELIVERY)


@proposals.post("/{proposal_id}/approve", status_code=202)
async def approve_proposal(
    proposal_id: UUID,
    connection: Connection,
    user: CurrentUser,
    body: ApproveRequest | None = None,
) -> Proposal:
    if not user.is_planner:
        raise HTTPException(403, "Only planners can approve proposals")

    proposal = await find_proposal(connection, proposal_id)
    if proposal.status != Status.PENDING:
        raise not_pending(proposal)

    delivery_date = body.delivery_date if body and body.delivery_date else proposal.delivery_date
    today = today_utc()
    calendar = await load_calendar(connection, proposal.vendor_id, after=today)
    if not is_deliverable(calendar, delivery_date, today):
        suggestion = suggest_delivery_date(calendar, delivery_date, today)
        raise HTTPException(
            422,
            {
                "code": "delivery_date_not_open",
                "delivery_date": delivery_date.isoformat(),
                "next_open_day": suggestion.isoformat() if suggestion else None,
            },
        )

    # Only one approval can win: the update matches only while the row is still pending.
    # The connection is in autocommit mode, so the approval is saved before we respond.
    params = {
        "id": proposal_id,
        "user_id": user.id,
        "delivery_date": delivery_date,
        "today": today,
    }
    approved = await fetch_proposals(connection, APPROVE, params)
    if not approved:
        raise not_pending(await find_proposal(connection, proposal_id))

    log.info("proposal_id=%s approved_by=%s delivery_date=%s", proposal_id, user.id, delivery_date)
    return approved[0]


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    pool = AsyncConnectionPool(
        DATABASE_URL,
        kwargs={"autocommit": True},
        open=False,
        check=AsyncConnectionPool.check_connection,  # survives a database restart
    )
    await pool.open()
    application.state.pool = pool
    yield
    await pool.close()


app = FastAPI(title="Order proposals review queue", lifespan=lifespan)
app.include_router(proposals)
app.include_router(demo.router)
