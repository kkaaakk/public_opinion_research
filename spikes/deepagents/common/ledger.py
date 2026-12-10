"""Cross-process execution ledger for Spike 02.

The ledger is a SQLite file outside LangGraph checkpoints. Tools and scripted
models record every actual attempt here, so a parent driver can tell whether a
recovered run re-called the model or re-executed a tool after the Python
process was killed.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    experiment TEXT NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    pid INTEGER NOT NULL,
    ts REAL NOT NULL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS events_lookup ON events(experiment, kind, name);
"""


def ledger_path() -> Path:
    override = os.getenv("SPIKE_LEDGER")
    if override:
        return Path(override)
    from common.config import SPIKE_ROOT

    return SPIKE_ROOT / "results" / "02_durable_execution" / "ledger.db"


class Ledger:
    """Append-only execution log shared by every process of one experiment."""

    def __init__(self, experiment: str, path: str | Path | None = None) -> None:
        self.experiment = experiment
        self.path = str(path or ledger_path())
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def record(self, kind: str, name: str, detail: Any = "") -> None:
        if not isinstance(detail, str):
            detail = json.dumps(detail, ensure_ascii=False, default=str)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO events(experiment, kind, name, pid, ts, detail) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (self.experiment, kind, name, os.getpid(), time.time(), detail),
                )
                conn.commit()
            finally:
                conn.close()

    def count(self, kind: str, name: str | None = None) -> int:
        conn = self._connect()
        try:
            if name is None:
                row = conn.execute(
                    "SELECT count(*) FROM events WHERE experiment=? AND kind=?",
                    (self.experiment, kind),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT count(*) FROM events WHERE experiment=? AND kind=? AND name=?",
                    (self.experiment, kind, name),
                ).fetchone()
            return int(row[0])
        finally:
            conn.close()

    def events(self, kind: str | None = None) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            if kind is None:
                rows = conn.execute(
                    "SELECT kind, name, pid, ts, detail FROM events "
                    "WHERE experiment=? ORDER BY id",
                    (self.experiment,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT kind, name, pid, ts, detail FROM events "
                    "WHERE experiment=? AND kind=? ORDER BY id",
                    (self.experiment, kind),
                ).fetchall()
            return [
                {"kind": row[0], "name": row[1], "pid": row[2], "ts": row[3], "detail": row[4]}
                for row in rows
            ]
        finally:
            conn.close()

    def summary(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        names: dict[str, dict[str, int]] = {}
        for event in self.events():
            key = f"{event['kind']}:{event['name']}"
            counts[key] = counts.get(key, 0) + 1
            names.setdefault(event["kind"], {})
            names[event["kind"]][event["name"]] = names[event["kind"]].get(event["name"], 0) + 1
        return {"counts": counts, "by_kind": names, "total": sum(counts.values())}
