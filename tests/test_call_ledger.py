"""Execution fencing and idempotent status of tool receipts."""

import asyncio
import threading
from types import SimpleNamespace

import pytest
from agents.tool_context import ToolContext
from dbos import error as dbos_error
from sqlalchemy.exc import SQLAlchemyError
from test_tool_budget import _executor

from open_deep_research.budget import BudgetManager
from open_deep_research.configuration import Configuration
from open_deep_research.tools import business_tool
from open_deep_research.workflow import execution


def test_settling_a_call_keeps_its_first_outcome_and_charge(budget_db):
    scope = execution.StageContext("run", "stage", "fixture", 0, Configuration())
    call_id = BudgetManager.admit_tool(scope, "run", "executor", "web_search", search=True, internal=False)
    assert BudgetManager.settle_tool("run", call_id, "failed")
    assert BudgetManager.settle_tool("run", call_id, "failed")
    assert BudgetManager.settle_tool("run", call_id, "returned")
    assert budget_db.usage()["tool_calls"] == budget_db.usage()["search_calls"] == 1
    assert budget_db.receipts("tool_calls")[0]["status"] == "failed"
    assert not BudgetManager.settle_tool("run", "missing", "returned")


def test_live_execution_requires_current_run_generation_and_executor(monkeypatch):
    db = object()
    request = {"cancel_requested": False}
    locks = []
    native = SimpleNamespace(status="PENDING", executor_id="executor")

    def read(run_id, *, db, lock):
        locks.append((run_id, lock))
        return request

    monkeypatch.setattr(execution, "read_request", read)
    monkeypatch.setattr(execution, "retry_generation", lambda *_: 2)
    monkeypatch.setattr(execution, "native_client", lambda: SimpleNamespace(
        list_workflows=lambda **_: [native],
    ))

    check = execution.require_live_execution
    assert check(db, "run", "run", "executor", 2) is native
    assert locks == [("run", True)]
    with pytest.raises(execution.ExecutionControlError, match="does not own"):
        check(db, "run", "other-run", "executor", 2)
    with pytest.raises(execution.ExecutionControlError, match="generation"):
        check(db, "run", "run", "executor", 1)
    with pytest.raises(execution.ExecutionControlError, match="executor"):
        check(db, "run", "run", "other-executor", 2)
    native.status = "CANCELLED"
    with pytest.raises(dbos_error.DBOSWorkflowCancelledError, match="Workflow is cancelled"):
        check(db, "run", "run", "executor", 2)
    request["cancel_requested"] = True
    with pytest.raises(execution.RunCancellationRequested, match="Cancellation requested"):
        check(db, "run", "run", "executor", 2)


@business_tool(domain="core")
async def lookup(context: ToolContext) -> str:
    return "evidence"


@pytest.mark.parametrize(
    "observed,expected",
    [("succeeded", "returned"), ("failed", "failed"), ("cancelled", "cancelled"),
     ("unobserved", None), ("running", None)],
)
def test_settlement_uses_only_a_terminal_observation(monkeypatch, observed, expected):
    calls = []
    monkeypatch.setattr(BudgetManager, "settle_tool", lambda *args: calls.append(args) or True)
    executor, _ = _executor(lookup)
    asyncio.run(executor._settle_call("run", "physical-id", observed))
    assert calls == ([("run", "physical-id", expected)] if expected else [])


def test_a_settlement_write_failure_never_masks_the_tool(monkeypatch, caplog):
    def fail(*_args):
        raise SQLAlchemyError("storage unavailable")

    monkeypatch.setattr(BudgetManager, "settle_tool", fail)
    executor, _ = _executor(lookup)
    asyncio.run(executor._settle_call("run", "physical-id", "failed"))
    assert "Could not record tool call outcome" in caplog.text


def test_cancellation_after_tool_completion_propagates_after_ledger_write(monkeypatch):
    executor, _ = _executor(lookup)

    async def scenario():
        loop = asyncio.get_running_loop()
        writing = asyncio.Event()
        release_write = threading.Event()
        finished = []

        def settle(*args):
            loop.call_soon_threadsafe(writing.set)
            assert release_write.wait(timeout=5)
            finished.append(args)
            return True

        monkeypatch.setattr(BudgetManager, "settle_tool", settle)
        settling = asyncio.create_task(executor._settle_call("run", "physical-id", "succeeded"))
        try:
            await asyncio.wait_for(writing.wait(), timeout=5)
            settling.cancel()
            await asyncio.sleep(0)
            assert not settling.done() and not finished
        finally:
            release_write.set()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(settling, timeout=5)
        assert finished == [("run", "physical-id", "returned")]

    asyncio.run(scenario())
