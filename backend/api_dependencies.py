"""Shared PostgreSQL connection and authentication dependencies."""
import os
from contextlib import contextmanager
from queue import Empty, Full, LifoQueue

import psycopg
from fastapi import HTTPException
from psycopg.rows import dict_row

from runtime_config import load_environment

load_environment()


def connect(database_url=None):
    # DATABASE_URL takes precedence; otherwise use standard PG* environment variables.
    url = database_url or os.getenv("DATABASE_URL", "")
    if not url and not os.getenv("PGDATABASE"):
        raise HTTPException(503, "Set DATABASE_URL or PGDATABASE in backend/.env.")
    return psycopg.connect(
        url.replace("postgresql+psycopg://", "postgresql://", 1),
        connect_timeout=5,
        row_factory=dict_row,
    )


# Import after loading .env so cookie settings use the saved configuration.
from auth import build_auth


def pooled_session_connections(open_connection):
    """Reuse connections while checking session and approval on every request."""
    idle = LifoQueue(maxsize=8)

    @contextmanager
    def checkout():
        try:
            connection = idle.get_nowait()
        except Empty:
            connection = open_connection()
        try:
            with connection.transaction():
                yield connection
        finally:
            if connection.closed or connection.broken:
                connection.close()
            else:
                try:
                    idle.put_nowait(connection)
                except Full:
                    connection.close()

    return checkout


auth_router, require_user = build_auth(connect, session_connect=pooled_session_connections(connect))
