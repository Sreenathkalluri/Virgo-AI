"""PostgreSQL connection and dependencies for authentication."""
import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from fastapi import HTTPException
from psycopg.rows import dict_row

load_dotenv(Path(__file__).with_name(".env"))


def connect():
    # DATABASE_URL takes precedence; otherwise use standard PG* environment variables.
    if not os.getenv("DATABASE_URL") and not os.getenv("PGDATABASE"):
        raise HTTPException(503, "Set DATABASE_URL or PGDATABASE in backend/.env.")
    return psycopg.connect(
        os.getenv("DATABASE_URL", "").replace("postgresql+psycopg://", "postgresql://", 1),
        connect_timeout=5,
        row_factory=dict_row,
    )


# Import after loading .env so cookie settings use the saved configuration.
from auth import build_auth

auth_router, require_user = build_auth(connect)
