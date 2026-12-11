"""Database settings and the connection the API routes use."""

import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated, Any

import psycopg
from fastapi import Depends, Request

# Dev-only default, the same as compose.yaml.
DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://app:app@localhost:5432/app")

SCHEMA_FILE = Path(__file__).with_name("schema.sql")


def apply_schema(connection: psycopg.Connection[Any]) -> None:
    connection.execute(SCHEMA_FILE.read_bytes())


async def get_connection(request: Request) -> AsyncIterator[psycopg.AsyncConnection[Any]]:
    # The pool hands out autocommit connections: every statement is committed
    # as soon as it runs, so nothing is left to commit after the response.
    async with request.app.state.pool.connection() as connection:
        yield connection


Connection = Annotated[psycopg.AsyncConnection[Any], Depends(get_connection)]
