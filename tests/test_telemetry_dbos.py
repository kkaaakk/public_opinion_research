"""Native PostgreSQL tracing, with the original controlled SDK fixtures."""

import threading
import time
from uuid import uuid4

import pytest
from dbos import DBOS
from dbos_support import NativeCase
from manager_sdk_support import before_report_model
from opentelemetry.trace import StatusCode
from sqlalchemy import text

from open_deep_research.observability.telemetry import dbos_scope
from open_deep_research.workflow.dbos_config import domain_engine, native_client

pytestmark = pytest.mark.integration

_step_attempts = {}


@DBOS.step(
    name="por.test.trace_step",
    retries_allowed=True,
    max_attempts=2,
    interval_seconds=0.01,
)
async def native_retry_step(run_id):
    _step_attempts[run_id] = _step_attempts.get(run_id, 0) + 1
    if _step_attempts[run_id] == 1:
        raise RuntimeError("secret-native-retry-error")
    return _step_attempts[run_id]


@DBOS.workflow(name="por.test.trace_retry")
@dbos_scope
async def native_retry_workflow(run_id):
    return await native_retry_step(run_id)


@pytest.fixture
def traced_case(trace_capture, pg_database, monkeypatch, tmp_path, request):
    from open_deep_research.web.executor import launch

    case = NativeCase(monkeypatch, tmp_path, getattr(request, "param", "normal"))
    launch("otel-native-" + uuid4().hex)
    try:
        yield case
    finally:
        with domain_engine().connect() as db:
            run_ids = list(
                db.execute(text("SELECT id FROM por_domain.requests")).scalars()
            )
        for run_id in run_ids:
            for workflow in native_client().list_workflows(
                workflow_id_prefix=run_id,
                status=["PENDING", "ENQUEUED"],
                load_input=False,
                load_output=False,
            ):
                native_client().cancel_workflow(
                    workflow.workflow_id, cancel_children=True
                )
        time.sleep(0.3)
        DBOS.destroy(workflow_completion_timeout_sec=2)


def wait_delivered(case, run, status="completed", generation=0):
    return case.wait(
        run,
        lambda r: r["status"] == status
        and r["generation"] == generation
        and r["events_complete"],
        timeout=60,
    )


def test_dbos_native_step_retry_keeps_safe_native_events(traced_case, trace_capture):
    run_id = "retry-probe-" + uuid4().hex
    handle = DBOS.start_workflow(native_retry_workflow, run_id)
    assert handle.get_result() == 2
    spans = trace_capture.spans()
    steps = [s for s in spans if s.name == "por.test.trace_step"]
    assert len(steps) == 1 and steps[0].status.status_code == StatusCode.OK
    assert len(steps[0].events) == 1
    assert steps[0].events[0].name == "dbos.step.retry"
    assert steps[0].events[0].attributes == {"dbos.step.attempt": 0}
    assert steps[0].attributes["por.dbos_step_id"] == 1
    assert "secret-native-retry-error" not in steps[0].to_json()


def test_cancel_before_model_admission_with_tracing_has_no_unsettled_bill(
    traced_case, monkeypatch
):
    from open_deep_research import budget

    entered, release = threading.Event(), threading.Event()
    original = budget.BudgetManager.admit_model

    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(20)
        return original(*args, **kwargs)

    monkeypatch.setattr(budget.BudgetManager, "admit_model", delayed)
    case = traced_case
    run = case.create()
    try:
        assert entered.wait(20)
        case.client.cancel(run["run_id"], "alice")
        case.wait(run, lambda r: r["native_status"] == "CANCELLED")
    finally:
        release.set()
    result = wait_delivered(case, run, "cancelled")
    assert result["settlement"] == "settled"
    assert (
        result["usage"]["model_calls"] == 0
    )
    assert not case.models and not case.calls


def test_native_hierarchy_parallel_roles_usage_and_read_only_replay(
    traced_case, trace_capture
):
    case = traced_case
    run = case.create()
    result = wait_delivered(case, run)
    # Terminal delivery can be visible before the relay and Finalizer finish
    # exporting their spans. Wait for both native workflows before counting.
    delivery_ids = [run["run_id"] + suffix for suffix in (":events", ":lifecycle")]
    case.wait(
        run,
        lambda _: all(
            case.client.native(workflow_id).status == "SUCCESS"
            for workflow_id in delivery_ids
        ),
    )
    spans = trace_capture.spans()
    indexed = {s.context.span_id: s for s in spans}
    root = next(s for s in spans if s.name == "por.run")
    # Native parent contexts survive both DBOS queues and report Steps.
    native = [s for s in spans if s.name in {"por.run", "por.manager_tool", "por.generate_report"}]
    assert len(native) == 4
    assert all(s.context.trace_id == root.context.trace_id for s in native)
    producers = [
        span for span in spans
        if span.attributes.get("openinference.span.kind") == "AGENT"
        and span.attributes.get("por.role") in {"public_signal", "internal_knowledge"}
    ]
    assert len(producers) == 2
    assert (
        producers[0].start_time < producers[1].end_time
        and producers[1].start_time < producers[0].end_time
    )
    tool_spans = [s for s in spans if s.attributes.get("openinference.span.kind") == "TOOL"]
    tools = [s for s in tool_spans if s.attributes.get("por.role") in {"public_signal", "internal_knowledge"}]
    coordinated = [s for s in tool_spans if s.attributes.get("por.role") == "manager"]
    assert len(coordinated) == 2, [(s.name, s.attributes.get("por.role")) for s in tool_spans]
    llms = [s for s in spans if s.attributes.get("openinference.span.kind") == "LLM"]
    assert all(s.instrumentation_scope.name == "openinference.instrumentation.openai_agents" for s in llms)
    bounded_llms = [s for s in llms if s.attributes.get("llm.token_count.total") == 10]
    assert len(tools) == 2 and len(llms) == 8
    assert len(bounded_llms) == 2
    assert sum(s.attributes["llm.token_count.total"] for s in bounded_llms) == 20
    assert len(llms) == result["usage"]["model_calls"]
    assert all(s.parent.span_id in indexed for s in bounded_llms)
    for tool in tools:
        parent = indexed[tool.parent.span_id]
        assert (
            parent.attributes["por.invocation_id"]
            == tool.attributes["por.invocation_id"]
        )
        assert tool.attributes["por.run_id"] == run["run_id"]
        assert tool.attributes["por.unit_id"].startswith(run["run_id"] + ":")
        assert tool.attributes["por.execution_id"]
        assert tool.attributes["por.tool_call_id"]
        assert "por.operation_id" not in tool.attributes
        assert "por.effect_status" not in tool.attributes
        assert tool.attributes["por.generation"] == 0
        assert tool.attributes["por.status"] == "succeeded"
    assert any(span.name == "por.generate_report" for span in native)
    assert result["usage"]["model_calls"] == 8
    assert case.calls == {"public_signal": 1, "internal_knowledge": 1}
    # Read/SSE projections do not create spans or repeat work.
    count = len(spans)
    for _ in range(3):
        case.client.get(run["run_id"], "alice")
        case.client.read_events(run["run_id"], "alice", 0, 1000)
    assert len(trace_capture.spans()) == count
    assert len(case.models) == 2


def test_safe_retry_distinguishes_generation_without_repeating_producers(
    traced_case, trace_capture, monkeypatch
):
    case = traced_case
    attempts = []

    async def review():
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("secret-review-error")

    before_report_model(monkeypatch, review)
    run = case.create()
    first = wait_delivered(case, run, "failed")
    case.client.retry(run["run_id"], "alice", "safe-otel-retry", first["state_version"])
    final = wait_delivered(case, run, generation=1)
    spans = trace_capture.spans()
    reviews = [s for s in spans if s.name == "por.generate_report"]
    assert {s.attributes["por.generation"] for s in reviews} == {0, 1}
    assert len({s.attributes["por.execution_id"] for s in reviews}) == 2
    assert len({s.context.trace_id for s in reviews}) == 1
    assert reviews[0].status.status_code == StatusCode.ERROR
    assert all("secret-review-error" not in s.to_json() for s in spans)
    assert final["usage"]["model_calls"] == 8
    assert len(case.models) == 2 and case.calls == {
        "public_signal": 1,
        "internal_knowledge": 1,
    }


@pytest.mark.parametrize("traced_case", ["cancel"], indirect=True)
def test_native_cancellation_keeps_settlement_and_tool_counts(
    traced_case, trace_capture
):
    case = traced_case
    run = case.create()
    case.wait(run, lambda _: case.blocked.is_set())
    case.client.cancel(run["run_id"], "alice")
    wait_delivered(case, run, "cancelled")
    spans = trace_capture.spans()
    assert any(
        s.attributes.get("por.status") == "cancelled"
        and s.status.status_code == StatusCode.ERROR
        for s in spans
    )
    assert case.calls == {"public_signal": 1, "internal_knowledge": 1}
    assert any(
        s.name == "por.manager_tool" and s.status.status_code == StatusCode.ERROR for s in spans
    )


def test_followup_rounds_keep_native_call_and_invocation_identity(
    traced_case, trace_capture, monkeypatch
):
    import manager_sdk_support as support

    case = traced_case
    initial_turn = support.manager_turn

    def turn(prompt, items, tools):
        if support.manager_outputs(items).keys() == {"public_signal-initial", "internal_knowledge-initial"}:
            return support.research_calls(support.RESEARCH_ROLES, suffix="followup")
        return initial_turn(prompt, items, tools)

    monkeypatch.setattr(support, "manager_turn", turn)
    run = case.create()
    wait_delivered(case, run)
    spans = trace_capture.spans()
    tools = [
        s for s in spans
        if s.attributes.get("openinference.span.kind") == "TOOL"
        and s.attributes.get("por.role") in {"public_signal", "internal_knowledge"}
    ]
    assert len(tools) == 4
    assert len({s.attributes["por.invocation_id"] for s in tools}) == 4
    assert (
        len(
            {
                (s.attributes["por.invocation_id"], s.attributes["por.tool_call_id"])
                for s in tools
            }
        )
        == 4
    )
    assert len({s.attributes["por.tool_call_id"] for s in tools}) == 4
    assert case.calls == {"public_signal": 2, "internal_knowledge": 2}
