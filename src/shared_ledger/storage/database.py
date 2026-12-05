"""Database configuration shared by the server, migrations and tests."""

import os

from sqlalchemy import URL, Engine, create_engine, make_url


def make_engine(url: str | URL | None = None) -> Engine:
    target = url if url is not None else os.environ.get("DATABASE_URL")
    if not target:
        raise RuntimeError("Set DATABASE_URL to a PostgreSQL psycopg connection URL.")
    parsed = make_url(target)
    if parsed.drivername != "postgresql+psycopg":
        raise RuntimeError("DATABASE_URL must use postgresql+psycopg.")
    return create_engine(
        parsed,
        hide_parameters=True,
        pool_pre_ping=True,
        connect_args={"connect_timeout": 5},
    )
