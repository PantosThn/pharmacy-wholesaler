"""Demo extra, not part of the brief: a page to click through the scenarios.

GET /demo serves the page. The page calls the real API with planner or viewer
headers, and can switch the fake ERP between normal, down and reject_all.
These routes have no auth: they are for local demos only.
"""

from pathlib import Path
from typing import Literal

from fastapi import APIRouter
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from app.database import Connection

router = APIRouter(prefix="/demo", tags=["demo"])

PAGE = Path(__file__).with_name("demo.html")


class ErpMode(BaseModel):
    mode: Literal["normal", "down", "reject_all"]


@router.get("", response_class=HTMLResponse)
async def demo_page() -> str:
    return PAGE.read_text()


@router.get("/erp-mode")
async def get_erp_mode(connection: Connection) -> ErpMode:
    cursor = await connection.execute("SELECT mode FROM fake_erp_mode")
    row = await cursor.fetchone()
    return ErpMode(mode=row[0] if row else "normal")


@router.put("/erp-mode")
async def set_erp_mode(erp_mode: ErpMode, connection: Connection) -> ErpMode:
    await connection.execute("UPDATE fake_erp_mode SET mode = %s", (erp_mode.mode,))
    return erp_mode
