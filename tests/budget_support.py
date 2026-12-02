"""Socket-free fixtures for the Run budget SQL and standalone model diagnostics."""

import asyncio
from contextlib import contextmanager
from threading import RLock
from time import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.pool import StaticPool

from open_deep_research.budget import (
    BudgetManager,
    empty_budget_usage,
    merge_budget_usage,
    model_usage,
)
from open_deep_research.workflow import dbos_config, execution


@contextmanager
def observe_model_usage():
    """Collect physical SDK Usage for standalone diagnostics without a Run."""
    from open_deep_research.llm import generation

    original = generation.observe_provider_completion
    totals = empty_budget_usage()

    @contextmanager
    def observe():
        with original() as completion:
            try:
                yield completion
            finally:
                usage = model_usage(
                    completion.usage, complete=completion.usage_complete
                )
                merged = merge_budget_usage(totals, dict(usage, model_calls=1))
                totals.update(merged)

    with patch.object(generation, "observe_provider_completion", observe):
        yield totals


class BudgetDatabase:
    """Exercise real statement effects in SQLite while checking the original SQL."""

    def __init__(self):
        self._lock = RLock()
        self.sql = []
        self.engine = create_engine(
            "sqlite+pysqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )

        @event.listens_for(self.engine, "connect")
        def attach(dbapi, _):
            dbapi.execute("ATTACH DATABASE ':memory:' AS por_domain")
            dbapi.create_function("clock_timestamp", 0, time)

        @event.listens_for(self.engine, "before_cursor_execute", retval=True)
        def record(_db, _cursor, statement, parameters, _context, _many):
            self.sql.append(statement)
            return statement.removesuffix(" FOR UPDATE"), parameters

        with self.begin() as db:
            db.exec_driver_sql("""CREATE TABLE por_domain.run_budget (
                run_id TEXT PRIMARY KEY, model_calls INTEGER DEFAULT 0,
                tool_calls INTEGER DEFAULT 0, search_calls INTEGER DEFAULT 0,
                input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0,
                total_tokens INTEGER DEFAULT 0, cache_read_tokens INTEGER DEFAULT 0,
                cache_creation_tokens INTEGER DEFAULT 0, reasoning_tokens INTEGER DEFAULT 0,
                models_with_usage INTEGER DEFAULT 0, updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )""")
            db.exec_driver_sql("""CREATE TABLE por_domain.model_attempts (
                run_id TEXT, id TEXT, stage_id TEXT, status TEXT, usage TEXT, PRIMARY KEY(run_id,id)
            )""")
            db.exec_driver_sql("""CREATE TABLE por_domain.tool_calls (
                run_id TEXT, id TEXT, name TEXT, search BOOLEAN, internal BOOLEAN,
                status TEXT DEFAULT 'admitted', PRIMARY KEY(run_id,id)
            )""")
        self.new_run("run")

    @contextmanager
    def begin(self):
        with self._lock, self.engine.begin() as db:
            yield db

    @contextmanager
    def connect(self):
        with self._lock, self.engine.connect() as db:
            yield db

    def new_run(self, run_id):
        with self.begin() as db:
            BudgetManager.initialize(db, run_id)

    def usage(self, run_id="run"):
        with self.connect() as db:
            return BudgetManager.get_usage(db, run_id)

    def receipts(self, table):
        assert table in {"model_attempts", "tool_calls"}
        with self.connect() as db:
            return (
                db.exec_driver_sql(f"SELECT * FROM por_domain.{table} ORDER BY rowid")
                .mappings()
                .all()
            )


@pytest.fixture
def budget_db(monkeypatch):
    from open_deep_research.runtime import sdk_runtime

    store = BudgetDatabase()
    native = SimpleNamespace(
        retrieve_workflow_async=_ignore_observation,
        wait_first_async=_wait_forever,
    )
    monkeypatch.setattr(sdk_runtime, "native_client", lambda: native)
    monkeypatch.setattr(dbos_config, "domain_engine", lambda: store)
    monkeypatch.setattr(execution, "require_live_execution", lambda *_args: None)
    monkeypatch.setattr(execution, "read_request", lambda *_args: {"cancel_requested": False})
    monkeypatch.setattr(execution.StageContext, "observe", _ignore_observation)
    try:
        yield store
    finally:
        store.engine.dispose()


async def _ignore_observation(*_args, **_kwargs):
    pass


async def _wait_forever(*_args):
    await asyncio.Event().wait()


@contextmanager
def budget_scope(config, *, owner_task=None):
    scope = execution.StageContext(
        "run", "fixture", "fixture", 0, config, owner_task=owner_task
    )
    token = execution.stage_context.set(scope)
    try:
        yield scope
    finally:
        execution.stage_context.reset(token)
