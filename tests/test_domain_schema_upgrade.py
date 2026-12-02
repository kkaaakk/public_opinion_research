"""Offline and PostgreSQL contracts for the domain upgrade."""

from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

from open_deep_research.web.run_data import RunConflict
from open_deep_research.workflow import domain_schema
from open_deep_research.workflow.dbos_config import domain_engine
from open_deep_research.workflow.domain_schema import initialize_domain

# The previous release's shape: no tool name, no status, a smallint search
# marker, plus the retired Operations table.
DOWNGRADE = (
    "DROP TABLE por_domain.run_budget",
    "ALTER TABLE por_domain.model_attempts DROP COLUMN status",
    "ALTER TABLE por_domain.model_attempts ADD COLUMN reservation jsonb",
    "ALTER TABLE por_domain.requests ADD COLUMN reconciliation text",
    "CREATE TABLE por_domain.operations (run_id text, id text, name text, fingerprint text, executor_id text, outcome text)",
    "CREATE INDEX legacy_operation_name ON por_domain.operations(name)",
    "ALTER TABLE por_domain.tool_calls DROP CONSTRAINT tool_calls_status_check",
    "ALTER TABLE por_domain.tool_calls DROP COLUMN name",
    "ALTER TABLE por_domain.tool_calls DROP COLUMN status",
    "ALTER TABLE por_domain.tool_calls DROP COLUMN search",
    "ALTER TABLE por_domain.tool_calls "
    "ADD COLUMN search_calls smallint NOT NULL DEFAULT 0",
)


def _columns(table):
    with domain_engine().connect() as db:
        return {
            row[0]
            for row in db.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema='por_domain' AND table_name=:t"
                ),
                {"t": table},
            )
        }


@pytest.mark.integration
def test_installer_upgrades_the_previous_call_ledger(pg_database):
    with domain_engine().begin() as db:
        for statement in DOWNGRADE:
            db.exec_driver_sql(statement)
        db.execute(
            text(
                "INSERT INTO por_domain.requests"
                "(id, owner, request_key, session, value) "
                "VALUES ('legacy-run', 'alice', 'key', 'session', '{}')"
            )
        )
        db.execute(
            text(
                "INSERT INTO por_domain.tool_calls(run_id, id, search_calls) "
                "VALUES ('legacy-run', 'legacy-call', 1)"
            )
        )
        # An Operation admitted before the link existed has no Tool Call to name.
        db.execute(
            text(
                "INSERT INTO por_domain.operations"
                "(run_id, id, name, fingerprint, executor_id, outcome) "
                "VALUES ('legacy-run', 'legacy-op', 'publish', 'fp', 'executor', 'returned')"
            )
        )

    initialize_domain()
    initialize_domain()  # the upgrade must be replayable

    assert {"status", "usage"} <= _columns("model_attempts")
    assert "reservation" not in _columns("model_attempts")
    assert {"run_id", "model_calls", "models_with_usage"} <= _columns("run_budget")
    assert {"name", "search", "status"} <= _columns("tool_calls")
    assert "search_calls" not in _columns("tool_calls")
    assert "reconciliation" not in _columns("requests")
    with domain_engine().connect() as db:
        assert db.execute(
            text(
                "SELECT search, status FROM por_domain.tool_calls "
                "WHERE run_id='legacy-run' AND id='legacy-call'"
            )
        ).one() == (True, "admitted")
        assert db.scalar(text("SELECT to_regclass('por_domain.operations')")) is None
        assert db.scalar(text("SELECT to_regclass('por_domain.legacy_operation_name')")) is None


def test_mock_cutover_checks_old_journals_before_dropping_and_can_run_twice(monkeypatch):
    engine = MagicMock()
    db = engine.begin.return_value.__enter__.return_value
    current = {"active": True, "operations": True, "reconciliation": True, "reservation": True, "budget": False}
    commands = []

    def exists(_db, name):
        return {"por_domain.operations": current["operations"], "por_domain.run_budget": current["budget"]}.get(name, False)

    def columns(_db, table):
        if table == "requests":
            return {"reconciliation"} if current["reconciliation"] else set()
        if table == "model_attempts":
            return {"usage", "reservation"} if current["reservation"] else {"usage", "status"}
        return {"name", "search", "status"}

    def verify_journals():
        commands.append("check journals")
        if current["active"]:
            raise RunConflict("old journal active")

    def execute(sql):
        commands.append(sql)
        if sql.startswith("DROP TABLE"):
            current["operations"] = False
        if "DROP COLUMN IF EXISTS reconciliation" in sql:
            current["reconciliation"] = False
        if "DROP COLUMN reservation" in sql:
            current["reservation"] = False
        if sql.startswith("CREATE TABLE IF NOT EXISTS por_domain.run_budget"):
            current["budget"] = True

    monkeypatch.setattr(domain_schema, "domain_engine", lambda: engine)
    monkeypatch.setattr(domain_schema, "_exists", exists)
    monkeypatch.setattr(domain_schema, "_columns", columns)
    monkeypatch.setattr(domain_schema, "_constraints", lambda *_: {"tool_calls_status_check"})
    monkeypatch.setattr(domain_schema, "_policy", lambda: "current")
    monkeypatch.setattr(domain_schema, "require_matching_journals", verify_journals)
    db.scalar.return_value = "current"
    db.exec_driver_sql.side_effect = execute

    with pytest.raises(RunConflict, match="old journal active"):
        initialize_domain()
    assert current == {"active": True, "operations": True, "reconciliation": True, "reservation": True, "budget": False}

    current["active"] = False
    initialize_domain()
    initialize_domain()
    retired = [sql for sql in commands if sql.startswith("DROP ") or "DROP COLUMN" in sql]
    assert retired == [
        "DROP TABLE IF EXISTS por_domain.operations",
        "ALTER TABLE por_domain.requests DROP COLUMN IF EXISTS reconciliation",
        "ALTER TABLE por_domain.model_attempts DROP COLUMN reservation",
    ]
    assert commands.index(retired[0]) > max(
        index for index, command in enumerate(commands) if command == "check journals"
    )
    assert commands.count("check journals") == 2
    assert not any("CREATE TABLE IF NOT EXISTS por_domain.operations" in sql for sql in commands)


def test_v4_without_operations_still_checks_journals_before_install(monkeypatch):
    engine = MagicMock()
    db = engine.begin.return_value.__enter__.return_value
    monkeypatch.setattr(domain_schema, "domain_engine", lambda: engine)
    monkeypatch.setattr(domain_schema, "_exists", lambda *_: False)
    monkeypatch.setattr(domain_schema, "_columns", lambda _db, table: {"reservation"} if table == "model_attempts" else set())

    def active():
        raise RunConflict("v4 journal active")

    monkeypatch.setattr(domain_schema, "require_matching_journals", active)
    with pytest.raises(RunConflict, match="v4 journal active"):
        initialize_domain()
    db.exec_driver_sql.assert_called_once_with("CREATE SCHEMA IF NOT EXISTS por_domain")
