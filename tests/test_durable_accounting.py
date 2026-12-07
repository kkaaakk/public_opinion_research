"""Regression contracts for replay-safe errors and physical usage authority."""

import pytest
from agents.items import ModelResponse
from agents.testing import assistant_message
from agents.usage import Usage

from open_deep_research.budget import BudgetExceeded, BudgetManager, model_usage
from open_deep_research.llm.errors import ModelInvocationError, is_token_limit_exceeded
from open_deep_research.web.run_data import (
    RunConflict,
    RunJSON,
    dumps,
    historical_call_usage,
)
from open_deep_research.workflow.execution import failure_kind


def test_native_response_round_trip_preserves_replay_items_and_usage_details():
    value = ModelResponse(
        output=[assistant_message("evidence")],
        usage=Usage(
            requests=1,
            input_tokens=7,
            output_tokens=3,
            total_tokens=10,
            input_tokens_details={"cached_tokens": 2, "cache_write_tokens": 1},
            output_tokens_details={"reasoning_tokens": 2},
        ),
        response_id="resp-1",
        raw_usage={"input_tokens": 7},
    )
    restored = RunJSON().deserialize(RunJSON().serialize(value))
    assert restored == value
    assert restored.to_input_items() == value.to_input_items()
    assert restored.usage.input_tokens_details.cache_write_tokens == 1


def test_failed_call_replay_retains_context_and_budget_classification():
    value = ModelInvocationError(
        "BadRequestError",
        context_limit=True,
    )
    restored = RunJSON().deserialize(RunJSON().serialize(value))
    assert isinstance(restored, ModelInvocationError)
    assert is_token_limit_exceeded(restored, "openai:fixture")
    assert failure_kind(restored) == "context_limit"
    try:
        raise ModelInvocationError("SDK wrapper") from BudgetExceeded("tool_calls")
    except ModelInvocationError as wrapped:
        budget = RunJSON().deserialize(RunJSON().serialize(wrapped))
    assert isinstance(budget, BudgetExceeded) and budget.resource == "tool_calls"
    assert failure_kind(budget) == "budget_exhausted"
    assert isinstance(
        RunJSON().deserialize('{"__por_reasoning_stop__": "budget guard"}'),
        BudgetExceeded,
    )


class Bills:
    def __init__(self, usage):
        self.usage = usage

    def execute(self, query, params):
        assert params == {"r": "run"}
        return self

    def one(self):
        return (2, 1)

    def scalars(self):
        return self.usage

    def __iter__(self):
        return iter(self.usage)


def test_known_costs_are_counted_once_with_provider_details():
    actual = {
        "model_calls": 1,
        "input_tokens": 7,
        "output_tokens": 3,
        "total_tokens": 10,
        "input_token_details": {"cache_read": 2},
        "output_token_details": {"reasoning": 1},
    }
    result, pending, complete = historical_call_usage(Bills([dumps(actual)]), "run")
    assert result["model_calls"] == 1 and result["input_tokens"] == 7
    assert result["input_token_details"] == {"cache_read": 2}
    assert result["output_token_details"] == {"reasoning": 1}
    assert pending == 0 and complete


def test_lost_and_partial_provider_bills_remain_counted_and_incomplete():
    result, pending, complete = historical_call_usage(
        Bills(
            [
                dumps({"model_calls": 2, "input_tokens": 7}),
                None,
                dumps({"model_calls": 1, "usage_complete": False}),
            ]
        ),
        "run",
    )
    assert pending == 1 and not complete
    assert result["model_calls"] == 4 and result["input_tokens"] == 7


def test_retry_uses_remaining_run_allowance(budget_db):
    from open_deep_research.configuration import Configuration
    from open_deep_research.web.durable import check_retry_budget
    from open_deep_research.workflow.execution import StageContext

    cfg = Configuration(budget_enabled=True, max_model_calls=1, max_search_calls=1)
    request = {"id": "run", "data": {"config": {"configurable": cfg.model_dump()}}}
    scope = StageContext("run", "stage", "fixture", 0, cfg)
    BudgetManager.admit_tool(
        scope, "run", "executor", "web_search", search=True, internal=False
    )
    with budget_db.connect() as db:
        check_retry_budget(db, request, {"requires_model": True})
        with pytest.raises(RunConflict, match="search_calls"):
            check_retry_budget(
                db,
                request,
                {"requires_model": False, "budget_resource": "search_calls"},
            )
    BudgetManager.admit_model(scope, "run", "executor")
    with budget_db.connect() as db, pytest.raises(RunConflict, match="model_calls"):
        check_retry_budget(db, request, {"requires_model": True})


def test_new_run_creates_one_empty_budget_in_the_enqueue_transaction(monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from open_deep_research.web import durable
    from open_deep_research.web.run_data import loads

    writes = []
    stored = []

    def execute(query, params):
        sql = str(query)
        if sql.startswith("SELECT id,value"):
            return SimpleNamespace(first=lambda: stored[0] if stored else None)
        if "INSERT INTO por_domain.requests" in sql:
            assert "initial_budget" not in loads(params["v"])
            stored.append((params["id"], params["v"]))
            writes.append(("request", params["id"]))
        elif "INSERT INTO por_domain.run_budget" in sql:
            assert set(params) == {"r"}
            writes.append(("budget", params["r"]))
        else:
            raise AssertionError(sql)

    transaction = SimpleNamespace(execute=execute)

    @contextmanager
    def begin():
        yield transaction

    def enqueue(db, options, run_id):
        assert db is transaction
        writes.append((options["workflow_name"], run_id))

    store = object.__new__(durable.RunClient)
    store.engine = SimpleNamespace(begin=begin)
    store.client = SimpleNamespace(enqueue_in_transaction=enqueue)
    store.get = lambda run_id, owner: {"id": run_id}
    store._admit = lambda *args: None
    monkeypatch.setattr(durable, "admission_lock", lambda db: None)
    monkeypatch.setattr(durable, "require_matching_journals", lambda: None)
    monkeypatch.setattr(durable, "db_time", lambda db: 1)
    monkeypatch.setattr(
        durable, "settings", lambda: SimpleNamespace(approval_seconds=5, run_seconds=10)
    )
    monkeypatch.setattr(durable, "publish_event", lambda db, *_args, **_kwargs: None)
    state = {"messages": [], "runtime": {"budget": {"model_calls": 99}}}
    result, created = store.create(
        "owner", "key", {"topic": "t"}, {}, state, session_id="session"
    )
    retry, repeated = store.create(
        "owner", "key", {"topic": "t"}, {}, state, session_id="session"
    )
    assert created and not repeated and retry == result
    assert writes == [
        (operation, result["id"])
        for operation in ("request", "budget", "por.events", "por.run", "por.lifecycle")
    ]


@pytest.mark.parametrize("version", [
    "por-manager-v5", "por-manager-v6", "por-manager-v7", "por-manager-v8", "por-manager-v9",
    "por-manager-v10",
])
def test_terminal_projection_uses_the_versioned_budget_row(
    budget_db, monkeypatch, version
):
    from types import SimpleNamespace

    from open_deep_research.configuration import Configuration
    from open_deep_research.web import durable
    from open_deep_research.workflow.dbos_workflow import terminal_frames
    from open_deep_research.workflow.execution import StageContext

    scope = StageContext("run", "stage", "manager", 0, Configuration())
    settled = BudgetManager.admit_model(scope, "run", "executor")
    BudgetManager._settle_model(
        "run", settled, "returned", model_usage(Usage(input_tokens=7, total_tokens=7))
    )
    BudgetManager.admit_model(scope, "run", "executor")
    failure = dict(kind="budget_exhausted", budget_resource="model_calls")
    events = {
        "failure": failure,
        "completed_stages": ["plan_research"],
        "current_stage": "manager_research",
        "delivery": {"review": True},
    }
    store = object.__new__(durable.RunClient)
    store.engine = budget_db
    store.client = SimpleNamespace(get_event=lambda _id, key, timeout: events.get(key))
    monkeypatch.setattr(durable, "retry_generation", lambda *_args: 0)
    request = {
        "id": "run",
        "data": {
            "version": version,
            "created": 1,
            "initial_budget": {"model_calls": 99},
        },
        "owner": "owner",
        "session": "session",
        "cancel_requested": False,
    }
    native = SimpleNamespace(
        app_version=version, status="ERROR", completed_at=1000, updated_at=1000
    )
    snapshot = store._outcome(request, native)
    assert snapshot["status"] == "failed" and snapshot["settlement"] == "settled"
    stages = ["plan_research", "research_review"]
    if version != "por-manager-v10":
        stages.append("report_agent")
    assert snapshot["completed_steps"] == stages
    assert (
        snapshot["usage"]["model_calls"] == 2
        and snapshot["usage"]["input_tokens"] == 7
        and not snapshot["usage"]["usage_complete"]
    )
    frames = list(terminal_frames(snapshot))
    assert frames[0]["usage"] == snapshot["usage"]
    assert frames[2]["kind"] == "budget_exhausted"
    assert not any(
        "SELECT usage FROM por_domain.model_attempts" in sql for sql in budget_db.sql
    )


def test_v10_history_keeps_the_lifecycle_outcome_for_a_cooperatively_cancelled_run(budget_db, monkeypatch):
    from types import SimpleNamespace

    from open_deep_research.budget import empty_budget_usage
    from open_deep_research.web import durable

    cancelled = {
        "status": "cancelled", "settlement": "settled", "error": {},
        "usage": dict(empty_budget_usage(), usage_complete=True),
    }
    store = object.__new__(durable.RunClient)
    store.engine = budget_db
    store.client = SimpleNamespace(
        get_event=lambda run, key, timeout: cancelled if (run, key) == ("run:lifecycle", "outcome") else None,
        retrieve_workflow=lambda _run: SimpleNamespace(get_result=lambda: {"cancelled": True}),
    )
    monkeypatch.setattr(durable, "retry_generation", lambda *_args: 0)
    version = "por-manager-v10"
    snapshot = store._outcome(
        {
            "id": "run", "data": {"version": version, "created": 1}, "cancel_requested": True,
            "owner": "owner", "session": "session",
        },
        SimpleNamespace(app_version=version, status="SUCCESS", completed_at=1000, updated_at=1000),
    )
    assert snapshot["status"] == "cancelled" and snapshot["settlement"] == "settled"
    assert snapshot["usage"] == cancelled["usage"]


RUNNING = ("por.commit_stage", False, {"stage": "plan_research", "status": "running"})
COMPLETED = (
    "por.commit_stage",
    False,
    {"stage": "plan_research", "status": "completed"},
)
MARKED = ("por.commit_stage", False, {"stage": "plan_research", "status": "failed"})


@pytest.mark.parametrize(
    "steps,expected",
    [
        # An interrupted model call is re-requested, not replayed as an error.
        ([RUNNING, ("por.llm", True), ("por.llm", False), ("por.llm", True)], 4),
        # Both recorded, usable answers survive a local error after generation.
        (
            [
                RUNNING,
                ("por.llm", False, ["First", None]),
                ("por.llm", False, ["Last", None]),
            ],
            4,
        ),
        # A failed stage transaction re-runs only itself.
        ([RUNNING, ("por.llm", False), ("por.commit_stage", True)], 3),
        # A published stage leaves only the code after it to re-run.
        ([RUNNING, ("por.llm", False), COMPLETED], 4),
        # A failed publication never repeats the model calls before it.
        ([RUNNING, ("por.llm", False), COMPLETED, ("por.commit_stage", True)], 4),
        # A recovered attempt stays journaled: work resumes after the next stage.
        ([RUNNING, ("por.llm", True), ("por.llm", False), COMPLETED, RUNNING], 6),
        ([("child-role", False), ("child-role", True)], 2),
        # A valid answer keeps its model call; only local publication re-runs.
        (
            [
                RUNNING,
                ("por.llm", False, ["# Usable report", None]),
                MARKED,
            ],
            3,
        ),
        # A rejected answer is re-requested, even after its failure transaction.
        (
            [
                RUNNING,
                ("por.llm", False, ["", ["Truncated", True]]),
                MARKED,
            ],
            2,
        ),
    ],
)
def test_retry_preserves_completed_phases_and_prior_calls(steps, expected, monkeypatch):
    from types import SimpleNamespace

    from open_deep_research.workflow import dbos_workflow

    client = SimpleNamespace(
        list_workflow_steps=lambda _id: [
            dict(
                function_id=i + 1,
                function_name=name,
                error=RuntimeError("failed") if failed else None,
                output=output[0] if output else None,
            )
            for i, (name, failed, *output) in enumerate(steps)
        ],
        get_event=lambda *_args: None,
    )
    status = SimpleNamespace(
        workflow_id="run:research",
        name="por.research",
        app_version="current",
        updated_at=2,
        completed_at=3,
    )
    monkeypatch.setattr(dbos_workflow, "native_client", lambda: client)
    assert dbos_workflow.failure_target(status)["start_step"] == expected
