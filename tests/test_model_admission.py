"""The Run budget accepts physical attempts and settles actual Usage atomically."""

import asyncio
from threading import Event

import pytest
from agents import Usage
from sdk_model_support import Reply, install_sequence
from sqlalchemy.exc import OperationalError

from open_deep_research.budget import BudgetExceeded, BudgetManager, model_usage
from open_deep_research.configuration import Configuration
from open_deep_research.llm.generation import generate_text
from open_deep_research.workflow import execution


def _scope(**limits):
    return execution.StageContext(
        "run", "plan", "plan", 0, Configuration(budget_enabled=True, **limits)
    )


def _admit(scope):
    return BudgetManager.admit_model(scope, "run", "executor")


def test_parallel_attempts_check_only_settled_tokens_and_keep_overshoot(budget_db):
    scope = _scope(max_input_tokens=25, max_output_tokens=10)
    first, second = _admit(scope), _admit(scope)
    assert first != second
    assert budget_db.usage()["model_calls"] == 2
    assert budget_db.usage()["input_tokens"] == 0
    assert budget_db.usage()["usage_complete"] is False

    usage = model_usage(Usage(input_tokens=20, output_tokens=7, total_tokens=27))
    BudgetManager._settle_model("run", first, "returned", usage)
    third = _admit(scope)
    BudgetManager._settle_model("run", second, "returned", usage)
    with pytest.raises(BudgetExceeded, match="input_tokens"):
        _admit(scope)
    BudgetManager._settle_model("run", third, "returned", usage)
    total = budget_db.usage()
    assert (total["model_calls"], total["input_tokens"], total["output_tokens"]) == (
        3,
        60,
        21,
    )
    assert total["usage_complete"] is True
    assert (
        sum("FOR UPDATE" in sql and "run_budget" in sql for sql in budget_db.sql) == 7
    )


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_unreported_usage_never_refunds_an_admitted_call(budget_db, status):
    scope = _scope(max_model_calls=1)
    call_id = _admit(scope)
    BudgetManager._settle_model("run", call_id, status, model_usage(None))
    with pytest.raises(BudgetExceeded, match="model_calls"):
        _admit(scope)
    usage = budget_db.usage()
    assert usage["model_calls"] == 1 and usage["total_tokens"] == 0
    assert usage["usage_complete"] is False
    assert budget_db.receipts("model_attempts")[0]["status"] == status


def test_abandoned_receipt_does_not_hold_a_token_allowance(budget_db):
    scope = _scope(max_output_tokens=2)
    _admit(scope)
    loaded = _admit(scope)
    BudgetManager._settle_model(
        "run",
        loaded,
        "returned",
        model_usage(Usage(input_tokens=1, output_tokens=2, total_tokens=3)),
    )
    with pytest.raises(BudgetExceeded, match="output_tokens"):
        _admit(scope)
    usage = budget_db.usage()
    assert usage["model_calls"] == 2 and usage["output_tokens"] == 2
    assert usage["usage_complete"] is False


def test_lost_settlement_ack_does_not_repeat_actual_usage(budget_db, monkeypatch):
    attempt = _admit(_scope())
    usage = model_usage(
        Usage(
            input_tokens=7,
            output_tokens=3,
            total_tokens=10,
            input_tokens_details={"cached_tokens": 2, "cache_write_tokens": 1},
            output_tokens_details={"reasoning_tokens": 2},
        )
    )
    settle = BudgetManager._settle_model
    commits = []

    def lose_ack(*args):
        settle(*args)
        commits.append(args)
        if len(commits) == 1:
            raise OperationalError("lost ACK", None, RuntimeError("after commit"))

    monkeypatch.setattr(BudgetManager, "_settle_model", lose_ack)
    asyncio.run(BudgetManager.settle_model("run", attempt, "returned", usage))
    total = budget_db.usage()
    assert len(commits) == 2 and commits[0] == commits[1]
    assert (
        total["model_calls"] == 1
        and total["total_tokens"] == 10
        and total["usage_complete"]
    )
    assert total["input_token_details"] == {"cache_read": 2, "cache_creation": 1}
    assert total["output_token_details"] == {"reasoning": 2}
    with pytest.raises(execution.ExecutionControlError, match="Conflicting"):
        settle("run", attempt, "failed", model_usage(None))


def test_cancel_after_admission_commits_without_a_provider_request(
    budget_db, monkeypatch
):
    async def scenario():
        entered, release = Event(), Event()
        original = BudgetManager.admit_model

        def delayed_admission(*args):
            entered.set()
            if not release.wait(4):
                raise AssertionError("admission was not released")
            return original(*args)

        monkeypatch.setattr(BudgetManager, "admit_model", delayed_admission)
        provider = install_sequence(monkeypatch)
        scope = _scope(max_model_calls=1)
        token = execution.stage_context.set(scope)
        try:
            task = asyncio.create_task(generate_text("openai:fixture", "model input"))
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                task.cancel()
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            with pytest.raises(BudgetExceeded, match="model_calls"):
                await generate_text("openai:fixture", "replacement")
        finally:
            execution.stage_context.reset(token)
        assert not provider

    asyncio.run(scenario())
    assert budget_db.usage()["model_calls"] == 1
    assert budget_db.usage()["usage_complete"] is False
    assert budget_db.receipts("model_attempts")[0]["status"] == "cancelled"


def test_committed_direct_model_step_replays_without_admission(budget_db, monkeypatch):
    from open_deep_research.llm import generation

    requests = install_sequence(monkeypatch, Reply("stored result", 8, 3))
    journal = []

    async def checkpoint(options, invoke):
        assert options == {"name": "por.llm", "preemptible": True}
        if not journal:
            journal.append(await invoke())
        return journal[0]

    monkeypatch.setattr(execution, "native_step_available", lambda: True)
    monkeypatch.setattr(generation.DBOS, "run_step_async", checkpoint)
    token = execution.stage_context.set(_scope(max_model_calls=1))
    try:
        assert asyncio.run(generate_text("openai:fixture", "input")) == "stored result"
        assert asyncio.run(generate_text("openai:fixture", "input")) == "stored result"
    finally:
        execution.stage_context.reset(token)
    assert journal == [("stored result", None)]
    assert len(requests) == budget_db.usage()["model_calls"] == 1
    assert budget_db.usage()["input_tokens"] == 8


def test_official_manager_model_wrapper_reuses_the_committed_response(
    budget_db, monkeypatch
):
    from types import SimpleNamespace

    from agents import ModelSettings, ModelTracing
    from agents.testing import ScriptedModel, assistant_message
    from dbos_openai_agents import runner

    from open_deep_research.runtime.sdk_runtime import MeteredModel

    provider = ScriptedModel(
        [[assistant_message("journaled evidence")]],
        default_usage=Usage(
            requests=1, input_tokens=6, output_tokens=2, total_tokens=8
        ),
    )
    wrapper = runner.DBOSModelWrapper(
        MeteredModel(provider, "openai:fixture"), SimpleNamespace()
    )
    journal = []

    async def persist(call):
        if not journal:
            journal.append(await call())
        return journal[0]

    monkeypatch.setattr(runner, "_model_call_step", persist)
    token = execution.stage_context.set(_scope(max_model_calls=1))
    try:
        args = dict(
            system_instructions=None,
            input="question",
            model_settings=ModelSettings(),
            tools=[],
            output_schema=None,
            handoffs=[],
            tracing=ModelTracing.DISABLED,
            previous_response_id=None,
            conversation_id=None,
            prompt=None,
        )
        assert asyncio.run(wrapper.get_response(**args)) == asyncio.run(
            wrapper.get_response(**args)
        )
    finally:
        execution.stage_context.reset(token)
    assert len(provider.calls) == budget_db.usage()["model_calls"] == 1
    assert budget_db.usage()["total_tokens"] == 8
