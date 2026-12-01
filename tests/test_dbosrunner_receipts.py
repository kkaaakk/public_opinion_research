"""Real ledger commit/ACK failures must not replay paid calls or lose usage."""

import threading

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from open_deep_research import budget
from open_deep_research.runtime import tool_executor
from open_deep_research.workflow import execution
from open_deep_research.workflow.dbos_config import domain_engine, native_client

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("boundary", ["model", "tool"])
@pytest.mark.parametrize("window", ["before_commit", "after_commit"])
def test_finished_receipt_retries_control_only(
    native_case, monkeypatch, boundary, window
):
    case = native_case
    injected = []
    lock = threading.Lock()
    module = budget if boundary == "model" else tool_executor
    name = "finish_model_attempt" if boundary == "model" else "finish_tool_call"
    original = getattr(module, name)

    def fail_once(*args):
        with lock:
            inject = not injected
            if inject:
                injected.append(args)
        if inject and window == "before_commit":
            raise OperationalError(
                "Synthetic receipt write unavailable", None, Exception("before commit")
            )
        result = original(*args)
        if inject:
            raise OperationalError(
                "Synthetic receipt ACK lost", None, Exception("after commit")
            )

        return result

    monkeypatch.setattr(module, name, fail_once)
    run = case.create()
    done = case.wait(run, lambda r: r["events_complete"])
    assert injected and done["status"] == "completed", done["error"]
    # Mandatory report paging adds one 14-token Manager SDK response.
    assert done["usage"]["model_calls"] == 17 and done["usage"]["total_tokens"] == 213
    with domain_engine().connect() as db:
        physical = db.execute(
            text("SELECT stage_id, usage FROM por_domain.model_attempts WHERE run_id=:r"),
            {"r": run["run_id"]},
        ).all()
    initial = case.state["runtime"]["budget"]["model_calls"]
    assert initial == 7
    assert len(physical) == done["usage"]["model_calls"] - initial
    assert all(row.usage is not None for row in physical)
    assert sum("_agent:" in row.stage_id and "report_agent:" not in row.stage_id for row in physical) == 4
    pages = [
        step["output"]["record"]
        for step in native_client().list_workflow_steps(run["run_id"])
        if step["function_name"] == "por.manager_tool"
        and step["output"]["record"]["tool_name"] == "get_research_result"
    ]
    assert len(pages) == 1 and pages[0]["args"]["section"] == "markdown"
    assert case.calls == {"public_signal": 1, "internal_knowledge": 1}
    events = case.client.read_events(run["run_id"], "alice", 0, 1000)
    returned = [
        e
        for e in events
        if e["type"] == "sdk_event"
        and e.get("event") == "tool"
        and e.get("status") == "returned"
    ]
    assert sorted(event["name"] for event in returned) == [
        "get_research_result", "rag_search", "web_search",
    ]
    if boundary == "model":
        original(*injected[0])
        with pytest.raises(execution.ExecutionControlError, match="Conflicting"):
            original(*injected[0][:-1], {"model_calls": 999})
    else:
        call_id = injected[0][1]
        with domain_engine().connect() as db:
            assert db.scalar(
                text("SELECT status FROM por_domain.tool_calls WHERE id=:id"), {"id": call_id},
            ) == ("admitted" if window == "before_commit" else "returned")
        assert original(*injected[0])
    assert case.client.read_events(run["run_id"], "alice", 0, 1000) == events


def test_failed_generations_keep_the_final_report_reservation(native_case, monkeypatch):
    from dbos_support import retry_observed_failure
    from sdk_model_support import Reply, install_inference

    from open_deep_research.llm.generation import generate_text
    from open_deep_research.web.run_data import RunConflict
    from open_deep_research.workflow import dbos_workflow as engine

    case = native_case
    calls = []

    def infer(request):
        if request.model_ref == "openai:invalid-plan":
            calls.append(1)
            return Reply("invalid brief", status="length")

    install_inference(monkeypatch, infer)

    async def invalid_plan(messages, config, usage):
        await generate_text("openai:invalid-plan", "brief")

    monkeypatch.setattr(engine.intake, "plan_research", invalid_plan)
    case.cfg["configurable"].update(max_model_calls=13)
    run = case.create()

    def observed(generation):
        return case.wait(
            run,
            lambda r: r["status"] == "failed"
            and r["generation"] == generation
            and r["events_complete"]
            and not r["retry_requested"],
        )

    first = observed(0)
    assert first["usage"]["model_calls"] == 8 and len(calls) == 1
    retry_observed_failure(case, run, "first-bad-response", first)
    second = observed(1)
    assert second["usage"]["model_calls"] == 9 and len(calls) == 2
    assert not second["retry_safe"] and "model budget" in second["retry_reason"]
    with pytest.raises(RunConflict, match="model budget"):
        case.client.retry(
            run["run_id"], "alice", "preserve-report-reserve", second["state_version"]
        )
    assert case.client.get(run["run_id"], "alice")["generation"] == 1
    assert len(calls) == 2


def test_parallel_models_share_run_limit_and_final_report_reservation(native_case, monkeypatch):
    import asyncio
    from uuid import uuid4

    from dbos import DBOS
    from sdk_model_support import install_inference

    from open_deep_research.configuration import Configuration
    from open_deep_research.llm.generation import generate_text

    case = native_case
    case.cfg["configurable"].update(max_model_calls=12)
    run = case.create(approval=True)
    paused = case.wait(run, lambda r: r["status"] == "awaiting_approval")
    assert paused["usage"]["model_calls"] == 8
    barrier = threading.Barrier(2)
    invoked = []

    def infer(request):
        if request.model_ref == "openai:shared-budget":
            invoked.append(execution.stage_context.get().reserve_report)
            return "provider response"

    install_inference(monkeypatch, infer)

    @DBOS.workflow(name=f"por.test.shared_budget.{uuid4().hex}")
    async def inference(reserve):
        scope = execution.StageContext(
            run["run_id"],
            DBOS.workflow_id,
            "test_model",
            0,
            Configuration.from_runnable_config(case.cfg),
            case.state["runtime"]["budget"],
            reserve_report=reserve,
        )
        token = execution.stage_context.set(scope)
        try:
            if reserve == budget.MANAGER_REPORT_RESERVE:
                await asyncio.to_thread(barrier.wait, 10)

            await generate_text("openai:shared-budget", "request")
            return True
        except budget.ModelBudgetExceeded:
            return False
        finally:
            execution.stage_context.reset(token)

    handles = [DBOS.start_workflow(inference, budget.MANAGER_REPORT_RESERVE) for _ in range(2)]
    assert sorted(h.get_result() for h in handles) == [False, True]
    assert invoked == [budget.MANAGER_REPORT_RESERVE]
    assert DBOS.start_workflow(inference, budget.REPORT_AUDIT_RESERVE).get_result()
    assert DBOS.start_workflow(inference, budget.REPORT_AUDIT_RESERVE - 1).get_result()
    assert DBOS.start_workflow(inference, 0).get_result()
    assert not DBOS.start_workflow(inference, 0).get_result()
    assert invoked == [
        budget.MANAGER_REPORT_RESERVE, budget.REPORT_AUDIT_RESERVE,
        budget.REPORT_AUDIT_RESERVE - 1, 0,
    ]
    assert case.client.get(run["run_id"], "alice")["usage"]["model_calls"] == 12
