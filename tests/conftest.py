"""Shared fixtures. Every test that needs a database uses a real PostgreSQL."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import psycopg
import pytest
from httpx import ASGITransport, AsyncClient
from psycopg import sql
from psycopg_pool import AsyncConnectionPool

from app.database import apply_schema
from app.main import app
from tests.data import TEST_DATABASE_URL


@pytest.fixture(scope="session")
def anyio_backend() -> tuple[str, dict[str, Any]]:
    # psycopg's async mode needs the selector loop; Windows defaults to another one.
    return "asyncio", {"loop_factory": asyncio.SelectorEventLoop}


@pytest.fixture(scope="session")
def test_database() -> None:
    """Create the test database if it's missing and give it a fresh schema, once per run."""
    server_url, database_name = TEST_DATABASE_URL.rsplit("/", 1)
    with psycopg.connect(f"{server_url}/postgres", autocommit=True) as connection:
        exists = connection.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (database_name,)
        ).fetchone()
        if not exists:
            connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name)))

    with psycopg.connect(TEST_DATABASE_URL) as connection:
        connection.execute(
            "DROP TABLE IF EXISTS order_proposals, vendor_calendar, fake_erp_mode, fake_erp_orders"
        )
        apply_schema(connection)


@pytest.fixture
def database(test_database: None) -> None:
    """Empty tables for each test that touches the database."""
    with psycopg.connect(TEST_DATABASE_URL) as connection:
        connection.execute(
            "TRUNCATE order_proposals, vendor_calendar, fake_erp_orders RESTART IDENTITY"
        )
        connection.execute("UPDATE fake_erp_mode SET mode = 'normal'")


@pytest.fixture
async def client(database: None) -> AsyncIterator[AsyncClient]:
    """An HTTP client that calls the app in-process.

    ASGITransport doesn't run the app's lifespan, so the pool is opened here.
    It allows enough connections for 20 simultaneous requests.
    """
    pool = AsyncConnectionPool(
        TEST_DATABASE_URL, kwargs={"autocommit": True}, min_size=1, max_size=25, open=False
    )
    await pool.open()
    app.state.pool = pool
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http
    await pool.close()


@pytest.fixture
async def connection(database: None) -> AsyncIterator[psycopg.AsyncConnection[Any]]:
    """An autocommit connection, the same way the worker connects."""
    async with await psycopg.AsyncConnection.connect(
        TEST_DATABASE_URL, autocommit=True
    ) as worker_connection:
        yield worker_connection
