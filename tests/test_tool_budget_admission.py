"""Real PostgreSQL contracts for atomic Run-level tool admission."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from open_deep_research.budget import BudgetExceeded, BudgetManager
from open_deep_research.configuration import Configuration
from open_deep_research.workflow import execution
from open_deep_research.workflow.dbos_config import domain_engine

pytestmark = pytest.mark.integration


def _configuration(**limits):
    return Configuration(
        research_model="openai:fixture", budget_enabled=True, **limits
    )


def _create_request(run_id):
    with domain_engine().begin() as db:
        db.execute(
            text(
                "INSERT INTO por_domain.requests"
                "(id, owner, request_key, session, value) "
                "VALUES (:id, 'alice', 'key', 'session', '{}')"
            ),
            {"id": run_id},
        )

        BudgetManager.initialize(db, run_id)

def _admit(config, run_id, label, *, search=False, name="web_search"):
    scope = execution.StageContext(run_id, label, "fixture", 0, config)
    try:
        return BudgetManager.admit_tool(scope, run_id, "executor", name, search=search, internal=False)
    except BudgetExceeded:
        return None


def _compete(config, run_id, call_ids, *, search=False):
    barrier = Barrier(len(call_ids), timeout=10)

    def attempt(call_id):
        barrier.wait()
        return _admit(config, run_id, call_id, search=search)

    with ThreadPoolExecutor(max_workers=len(call_ids)) as pool:
        return list(pool.map(attempt, call_ids))


def _counts(run_id):
    with domain_engine().connect() as db:
        return db.execute(
            text(
                "SELECT count(*), count(*) FILTER (WHERE search) "
                "FROM por_domain.tool_calls WHERE run_id=:r"
            ),
            {"r": run_id},
        ).one()


@pytest.fixture
def admit(monkeypatch):
    def require_live(db, run_id, *_args):
        execution.read_request(run_id, db=db, lock=True)

    monkeypatch.setattr(execution, "require_live_execution", require_live)
    return _admit


def test_two_producers_share_the_last_tool_allowance(pg_database, admit):
    run_id = "run-tool-limit"
    _create_request(run_id)
    config = _configuration(max_tool_calls=1)

    admitted = _compete(config, run_id, ["producer-a", "producer-b"])

    assert sum(call_id is not None for call_id in admitted) == 1
    assert tuple(_counts(run_id)) == (1, 0)


def test_two_producers_share_the_last_search_allowance(pg_database, admit):
    run_id = "run-search-limit"
    _create_request(run_id)
    config = _configuration(max_search_calls=1)

    admitted = _compete(
        config, run_id, ["producer-a", "producer-b"], search=True
    )

    assert sum(call_id is not None for call_id in admitted) == 1
    assert tuple(_counts(run_id)) == (1, 1)


def test_same_sdk_label_on_a_later_attempt_creates_a_new_physical_call(pg_database, admit):
    run_id = "run-replay"
    _create_request(run_id)
    config = _configuration(max_tool_calls=2)

    first = _admit(config, run_id, "same-call")
    second = _admit(config, run_id, "same-call")
    assert first and second and first != second
    assert _admit(config, run_id, "next-call") is None
    assert tuple(_counts(run_id)) == (2, 0)


def test_distinct_call_ids_follow_the_real_allowance(pg_database, admit):
    run_id = "run-multiple"
    _create_request(run_id)
    config = _configuration(max_tool_calls=2)

    assert _admit(config, run_id, "call-a") is not None
    assert _admit(config, run_id, "call-b") is not None
    assert _admit(config, run_id, "call-c") is None
    assert tuple(_counts(run_id)) == (2, 0)


def test_non_search_calls_do_not_consume_the_search_allowance(pg_database, admit):
    run_id = "run-search-mix"
    _create_request(run_id)
    config = _configuration(max_search_calls=1)

    assert _admit(config, run_id, "lookup") is not None
    assert _admit(config, run_id, "search-a", search=True) is not None
    assert _admit(config, run_id, "search-b", search=True) is None
    assert tuple(_counts(run_id)) == (2, 1)


def test_admission_failure_leaves_no_phantom_row(pg_database, monkeypatch):
    run_id = "run-storage-down"
    _create_request(run_id)
    config = _configuration(max_tool_calls=1)

    def unavailable(*args):
        raise SQLAlchemyError("storage unavailable")

    monkeypatch.setattr(execution, "require_live_execution", unavailable)
    with pytest.raises(execution.ExecutionControlError, match="storage unavailable"):
        _admit(config, run_id, "call-a")

    assert tuple(_counts(run_id)) == (0, 0)


def test_disabled_budget_still_records_every_call(pg_database, admit):
    run_id = "run-ledger-only"
    _create_request(run_id)
    config = Configuration(research_model="openai:fixture", budget_enabled=False)

    assert _admit(config, run_id, "lookup", name="load_skill") is not None
    assert _admit(config, run_id, "search-a", search=True) is not None

    assert tuple(_counts(run_id)) == (2, 1)
    with domain_engine().connect() as db:
        assert db.execute(
            text(
                "SELECT name, search, status FROM por_domain.tool_calls "
                "WHERE run_id=:r ORDER BY name"
            ),
            {"r": run_id},
        ).all() == [("load_skill", False, "admitted"), ("web_search", True, "admitted")]


def test_tool_call_requires_a_valid_run_and_settlement_keeps_the_charge(
    pg_database, admit
):
    with pytest.raises(IntegrityError):
        with domain_engine().begin() as db:
            db.execute(
                text(
                    "INSERT INTO por_domain.tool_calls(run_id,id,name) "
                    "VALUES ('missing-run', 'call', 'lookup')"
                )
            )

    run_id = "run-settlement"
    _create_request(run_id)
    config = _configuration(max_tool_calls=1)
    physical_id = _admit(config, run_id, "lookup", name="qcc_lookup")
    assert physical_id and BudgetManager.settle_tool(run_id, physical_id, "failed")
    assert _admit(config, run_id, "second", name="qcc_lookup") is None
    with domain_engine().connect() as db:
        assert db.execute(
            text("SELECT name,status FROM por_domain.tool_calls WHERE run_id=:r"),
            {"r": run_id},
        ).one() == ("qcc_lookup", "failed")
