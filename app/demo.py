"""Demo extra, not part of the brief: a page to click through the scenarios.

GET /demo serves the page. The page calls the real API with planner or viewer
headers, and can switch the fake ERP between normal, down and reject_all.

Every route here answers 404 unless DEMO_ENABLED=true (compose.yaml sets it for
local use). The ERP switch needs the same identity headers as the API, and only
a planner may change it.
"""

import os
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from app.database import Connection
from app.identity import CurrentUser


def demo_switched_on() -> None:
    if os.environ.get("DEMO_ENABLED") != "true":
        raise HTTPException(404, "The demo is switched off")


router = APIRouter(prefix="/demo", tags=["demo"], dependencies=[Depends(demo_switched_on)])

PAGE = Path(__file__).with_name("demo.html")


class ErpMode(BaseModel):
    mode: Literal["normal", "down", "reject_all"]


@router.get("", response_class=HTMLResponse)
async def demo_page() -> str:
    return PAGE.read_text()


@router.get("/erp-mode")
async def get_erp_mode(connection: Connection, user: CurrentUser) -> ErpMode:
    cursor = await connection.execute("SELECT mode FROM fake_erp_mode")
    row = await cursor.fetchone()
    return ErpMode(mode=row[0] if row else "normal")


@router.put("/erp-mode")
async def set_erp_mode(erp_mode: ErpMode, connection: Connection, user: CurrentUser) -> ErpMode:
    if not user.is_planner:
        raise HTTPException(403, "Only planners can switch the fake ERP")
    await connection.execute("UPDATE fake_erp_mode SET mode = %s", (erp_mode.mode,))
    return erp_mode
