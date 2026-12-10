"""PostgreSQL helpers for Spike 02 checkpoint experiments.

The experiments use a dedicated database and an async checkpointer, matching the
async agent execution path. Inspection helpers use plain psycopg queries so the
evidence reflects the actual tables rather than a framework abstraction.
"""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

# psycopg's async connections do not work on the Windows Proactor event loop.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

DEFAULT_DSN = "postgresql://postgres:spike@localhost:55432/por_spike02"


def dsn() -> str:
    return os.getenv("SPIKE_PG_DSN", DEFAULT_DSN)


def safe_dsn() -> str:
    value = dsn()
    if "@" in value and "//" in value:
        scheme, rest = value.split("//", 1)
        credentials, host = rest.split("@", 1)
        user = credentials.split(":", 1)[0]
        return f"{scheme}//{user}:***@{host}"
    return value


def _delayed_saver_class():
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    class DelayedAsyncPostgresSaver(AsyncPostgresSaver):
        """Test-only wrapper that delays checkpoint persistence.

        It is used to expose the ordering difference between `sync` and `async`
        durability without patching framework source.
        """

        delay: float = 0.0

        def __init__(self, conn, pipe=None, serde=None, delay: float = 0.0) -> None:
            super().__init__(conn, pipe=pipe, serde=serde)
            self.delay = delay

        async def aput(self, *args, **kwargs):
            await asyncio.sleep(self.delay)
            return await super().aput(*args, **kwargs)

        async def aput_writes(self, *args, **kwargs):
            await asyncio.sleep(self.delay)
            return await super().aput_writes(*args, **kwargs)

    return DelayedAsyncPostgresSaver


@asynccontextmanager
async def open_saver(delay: float = 0.0) -> AsyncIterator[Any]:
    """Open an AsyncPostgresSaver backed by an async connection pool."""

    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    pool = AsyncConnectionPool(
        conninfo=dsn(),
        min_size=1,
        max_size=8,
        open=False,
        kwargs={
            "autocommit": True,
            "prepare_threshold": 0,
            "row_factory": dict_row,
        },
    )
    await pool.open()
    saver = _delayed_saver_class()(pool, delay=delay) if delay else AsyncPostgresSaver(pool)
    await saver.setup()
    try:
        yield saver
    finally:
        await pool.close()


def _connect() -> psycopg.Connection:
    return psycopg.connect(dsn(), autocommit=True, row_factory=dict_row)


def reset_threads(prefix: str) -> int:
    """Delete every checkpoint row for threads with this prefix."""

    try:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) AS n FROM checkpoints WHERE thread_id LIKE %s", (f"{prefix}%",)
            )
            count = int(cur.fetchone()["n"])
            cur.execute("DELETE FROM checkpoints WHERE thread_id LIKE %s", (f"{prefix}%",))
            cur.execute("DELETE FROM checkpoint_blobs WHERE thread_id LIKE %s", (f"{prefix}%",))
            cur.execute("DELETE FROM checkpoint_writes WHERE thread_id LIKE %s", (f"{prefix}%",))
        return count
    except psycopg.errors.UndefinedTable:
        return 0


def table_stats() -> dict[str, Any]:
    tables = ("checkpoints", "checkpoint_blobs", "checkpoint_writes", "checkpoint_migrations")
    stats: dict[str, Any] = {}
    with _connect() as conn, conn.cursor() as cur:
        for table in tables:
            cur.execute(f"SELECT count(*) AS n FROM {table}")
            row = cur.fetchone()
            cur.execute("SELECT pg_total_relation_size(%s) AS bytes", (table,))
            size = cur.fetchone()["bytes"]
            stats[table] = {"rows": int(row["n"]), "total_bytes": int(size)}
    return stats


def thread_stats(thread_id: str) -> dict[str, Any]:
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) AS n, coalesce(sum(pg_column_size(checkpoint)), 0) AS bytes "
            "FROM checkpoints WHERE thread_id=%s",
            (thread_id,),
        )
        checkpoints = cur.fetchone()
        cur.execute(
            "SELECT count(*) AS n, coalesce(sum(length(blob)), 0) AS bytes "
            "FROM checkpoint_blobs WHERE thread_id=%s",
            (thread_id,),
        )
        blobs = cur.fetchone()
        cur.execute(
            "SELECT count(*) AS n, coalesce(sum(length(blob)), 0) AS bytes "
            "FROM checkpoint_writes WHERE thread_id=%s",
            (thread_id,),
        )
        writes = cur.fetchone()
        cur.execute(
            "SELECT checkpoint_ns, count(*) AS n FROM checkpoints "
            "WHERE thread_id=%s GROUP BY checkpoint_ns ORDER BY checkpoint_ns",
            (thread_id,),
        )
        namespaces = [dict(row) for row in cur.fetchall()]
        cur.execute(
            "SELECT channel, count(*) AS n, coalesce(sum(length(blob)), 0) AS bytes "
            "FROM checkpoint_blobs WHERE thread_id=%s GROUP BY channel ORDER BY channel",
            (thread_id,),
        )
        channels = [dict(row) for row in cur.fetchall()]
    return {
        "checkpoints": {"rows": int(checkpoints["n"]), "checkpoint_json_bytes": int(checkpoints["bytes"])},
        "blobs": {"rows": int(blobs["n"]), "payload_bytes": int(blobs["bytes"])},
        "writes": {"rows": int(writes["n"]), "payload_bytes": int(writes["bytes"])},
        "namespaces": namespaces,
        "channels": channels,
    }


def thread_checkpoints(thread_id: str, limit: int = 50) -> list[dict[str, Any]]:
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT c.checkpoint_id, c.parent_checkpoint_id, c.checkpoint_ns, "
            "c.metadata->>'source' AS source, c.metadata->>'step' AS step, "
            "c.checkpoint->>'ts' AS ts, "
            "(SELECT count(*) FROM checkpoint_writes w "
            " WHERE w.thread_id=c.thread_id AND w.checkpoint_ns=c.checkpoint_ns "
            " AND w.checkpoint_id=c.checkpoint_id) AS pending_writes "
            "FROM checkpoints c WHERE c.thread_id=%s "
            "ORDER BY c.checkpoint_id DESC LIMIT %s",
            (thread_id, limit),
        )
        return [dict(row) for row in cur.fetchall()]


def pending_writes(thread_id: str, checkpoint_id: str) -> list[dict[str, Any]]:
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT checkpoint_ns, task_id, task_path, idx, channel, type, length(blob) AS bytes "
            "FROM checkpoint_writes WHERE thread_id=%s AND checkpoint_id=%s "
            "ORDER BY checkpoint_ns, task_id, idx",
            (thread_id, checkpoint_id),
        )
        return [dict(row) for row in cur.fetchall()]
