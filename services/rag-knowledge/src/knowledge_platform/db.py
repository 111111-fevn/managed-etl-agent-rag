from collections.abc import Iterator
from contextlib import contextmanager
from importlib.resources import files
import logging
from threading import Lock
from typing import Annotated

import psycopg
from fastapi import Depends, Request
from psycopg import Connection
from psycopg.rows import dict_row

from .config import Settings

logger = logging.getLogger(__name__)

try:
    from psycopg_pool import ConnectionPool  # type: ignore
except ImportError:  # pragma: no cover - optional in lightweight local envs
    ConnectionPool = None  # type: ignore

_POOL_LOCK = Lock()
_POOLS: dict[tuple[str, int], object] = {}


def _get_pool(settings: Settings):
    if ConnectionPool is None:
        return None
    key = (settings.database_url, settings.database_connect_timeout)
    with _POOL_LOCK:
        pool = _POOLS.get(key)
        if pool is None:
            pool = ConnectionPool(
                conninfo=settings.database_url,
                min_size=1,
                max_size=16,
                kwargs={
                    "row_factory": dict_row,
                    "connect_timeout": settings.database_connect_timeout,
                },
                open=True,
            )
            _POOLS[key] = pool
        return pool


def close_pools() -> None:
    with _POOL_LOCK:
        for pool in list(_POOLS.values()):
            try:
                pool.close()  # type: ignore[attr-defined]
            except Exception:
                pass
        _POOLS.clear()


@contextmanager
def connect(settings: Settings) -> Iterator[Connection]:
    pool = _get_pool(settings)
    if pool is not None:
        with pool.connection() as conn:  # type: ignore[attr-defined]
            with conn:
                yield conn
        return
    with psycopg.connect(
        settings.database_url,
        row_factory=dict_row,
        connect_timeout=settings.database_connect_timeout,
    ) as conn:
        yield conn


def get_db(request: Request) -> Iterator[Connection]:
    # One transaction/connection per request. Explicit commit is used before success
    # responses for login/logout; other mutations commit on successful teardown.
    with connect(request.app.state.settings) as connection:
        yield connection


Db = Annotated[Connection, Depends(get_db)]


def migrate(settings: Settings) -> list[str]:
    applied = []
    with connect(settings) as connection:
        # Serialize concurrent startup/CLI migrations using a transaction-scoped lock.
        connection.execute("SELECT pg_advisory_xact_lock(721391046)")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        existing = {row["name"] for row in connection.execute("SELECT name FROM schema_migrations")}
        for migration in sorted(files("knowledge_platform").joinpath("migrations").iterdir(), key=lambda p: p.name):
            if migration.name.endswith(".sql") and migration.name not in existing:
                connection.execute(migration.read_text(encoding="utf-8"))
                connection.execute("INSERT INTO schema_migrations(name) VALUES (%s)", (migration.name,))
                applied.append(migration.name)
    from .knowledge.index import SourceIndex
    SourceIndex(settings).migrate()
    return applied


def database_status(connection: Connection) -> dict:
    version = connection.execute("SELECT current_setting('server_version') AS version").fetchone()["version"]
    extensions = connection.execute(
        "SELECT name, default_version, installed_version FROM pg_available_extensions "
        "WHERE name IN ('vector', 'pg_search') ORDER BY name"
    ).fetchall()
    installed = {row["name"]: row for row in extensions}
    return {
        "postgresql_version": version,
        "extensions": {
            name: installed.get(name, {"name": name, "default_version": None, "installed_version": None})
            for name in ("vector", "pg_search")
        },
        "migrations": [row["name"] for row in connection.execute("SELECT name FROM schema_migrations ORDER BY name")],
    }
