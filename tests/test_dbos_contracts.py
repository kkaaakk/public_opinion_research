"""Public native DBOS contracts replacing SQL RunStore/Worker white-box tests."""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from dbos_support import (
    has_pending_model_usage,
    record_scripted_model_attempt,
    retry_observed_failure,
    stage_observations,
)
from fastapi.testclient import TestClient
from manager_sdk_support import before_report_model
from sqlalchemy import text

from open_deep_research.public_opinion_agents import (
    PUBLIC_OPINION_AGENT_ORDER as RESEARCH_ROLES,
)
from open_deep_research.web.run_data import (
    RunConflict,
    RunNotFound,
    dumps,
    read_request,
)
from open_deep_research.workflow.dbos_config import domain_engine, native_client

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("native_case", ["admission"], indirect=True)
def test_parallel_producers_wait_for_the_shared_token_bill(native_case):
    """Two formal producers must not reject each other's in-flight bill."""
    case = native_case
    case.cfg["configurable"].update(
        max_input_tokens=1_000_000,
        max_output_tokens=100_000,
    )
    run = case.create()
    result = case.wait(run, timeout=60)

    assert result["status"] == "completed"
    windows = case.runtimes[0].model_windows
    roles = {role for role, _start, _end in windows}
    assert roles == {"public_signal", "internal_knowledge"}
    # Each producer completed both bounded model turns instead of being
    # stopped by the other producer's unconfirmed bill.
    assert len(windows) == 4
    intervals = sorted((start, end) for _role, start, end in windows)
    for (_start, end), (next_start, _next_end) in zip(intervals, intervals[1:]):
        assert next_start >= end


@pytest.mark.parametrize("native_case", ["tool_budget"], indirect=True)
@pytest.mark.parametrize("limit", ["max_tool_calls", "max_search_calls"])
def test_parallel_producers_share_one_run_tool_allowance(native_case, limit):
    """Two Producers cannot each spend the same final allowance."""
    case = native_case
    case.cfg["configurable"].update({limit: 1})
    run = case.create()
    result = case.wait(run, timeout=60)

    assert result["status"] == "failed" and result["error"]["kind"] == "budget_exhausted"
    assert result["error"]["budget_resource"] == limit.removeprefix("max_")
    assert not result["report"] and sum(case.calls.values()) <= 1
    assert result["usage"]["tool_calls"] == result["usage"]["search_calls"] == 1
    with domain_engine().connect() as db:
        assert (
            db.scalar(
                text("SELECT count(*) FROM por_domain.tool_calls WHERE run_id=:r"),
                {"r": run["run_id"]},
            )
            == 1
        )


@pytest.mark.parametrize("native_case", ["tool_budget_multi"], indirect=True)
def test_parallel_producers_cannot_exceed_multiple_tool_calls(native_case):
    """Concurrent batches across Producers share one Run-wide ceiling."""
    case = native_case
    case.cfg["configurable"].update(max_tool_calls=3)
    run = case.create()
    result = case.wait(run, timeout=60)

    assert result["status"] == "failed" and result["error"]["kind"] == "budget_exhausted"
    assert result["error"]["budget_resource"] == "tool_calls"
    assert not result["report"] and sum(case.calls.values()) <= 3
    assert result["usage"]["tool_calls"] == 3



@pytest.mark.parametrize("native_case", ["cancel"], indirect=True)
def test_studio_cancel_records_failed_model_and_agent_after_cancel_intent(native_case):
    case = native_case
    run = case.create()
    case.wait(run, lambda _r: case.blocked.is_set())
    case.client.cancel(run["run_id"], "alice")
    result = case.wait(run, lambda r: r["events_complete"])
    assert result["status"] == "cancelled" and result["settlement"] == "settled"
    events = case.client.read_events(run["run_id"], "alice", 0, 1000)
    cancelled = [
        e
        for e in events
        if e["type"] == "sdk_event" and e.get("role") == "public_signal"
    ]
    assert any(
        e["event"] == "model_failed" and e["status"] == "cancelled" for e in cancelled
    )
    assert any(
        e["event"] == "agent_failed" and e["status"] == "cancelled" for e in cancelled
    )
    assert [e["status"] for e in events if e["type"] == "settlement"] == ["settled"]
    assert case.calls == {"public_signal": 1, "internal_knowledge": 1}


def test_studio_native_sdk_metadata_is_identified_replayable_and_read_only(native_case):
    """Verify observer facts over actual Runner/DBOS, not synthetic UI events."""
    from open_deep_research.web.observations import execution_view

    case = native_case
    run = case.create()
    result = case.wait(run, lambda r: r["events_complete"])
    before = len(case.models)
    cursor = 0
    events = []
    while cursor < result["event_cursor"]:
        page = case.client.read_events(run["run_id"], "alice", cursor, 17)
        assert page
        events.extend(page)
        cursor = page[-1]["seq"]
    assert [e["seq"] for e in events] == list(range(1, cursor + 1))
    assert all(e["generation"] == 0 for e in events)
    sdk = [e for e in events if e["type"] == "sdk_event" and e.get("role") in RESEARCH_ROLES]
    invocations = {e["invocation_id"] for e in sdk}
    assert len(invocations) == 2
    assert {e["role"] for e in sdk if e["event"] == "agent_started"} == set(
        RESEARCH_ROLES
    )
    assert all(e["unit_id"].startswith(run["run_id"] + ":") for e in sdk)
    for invocation in invocations:
        local = [e for e in sdk if e["invocation_id"] == invocation]
        assert sum(e["event"] == "agent_started" for e in local) == 1
        assert sum(e["event"] == "agent_completed" for e in local) == 1
        assert all(e.get("execution_id") and e.get("observed_at") for e in local)
    starts = [e for e in sdk if e["event"] == "model_started"]
    ends = [e for e in sdk if e["event"] == "model_completed"]
    assert len(starts) == len(ends) == 4
    assert {(e["invocation_id"], e["model_turn"]) for e in starts} == {
        (e["invocation_id"], e["model_turn"]) for e in ends
    }
    assert all(
        e["usage"] == {"input_tokens": 10, "output_tokens": 4, "total_tokens": 14}
        for e in ends
    )
    assert all(e["duration_ms"] >= 0 for e in ends)
    tools = [e for e in sdk if e["event"] == "tool_result"]
    assert len(tools) == 2 and all(e["status"] == "succeeded" for e in tools)
    assert all(e["tool_call_id"] for e in tools)
    assert [e["status"] for e in events if e["type"] == "settlement"] == ["settled"]
    assert not any(
        {"prompt", "arguments", "output", "observation", "system_prompt"} & e.keys()
        for e in sdk
    )
    catalog = execution_view(case.client, run["run_id"], "alice", "", 0, 200)
    assert any(
        w["name"] == "por.run" and w["status"] == "SUCCESS"
        for w in catalog["workflows"]
    )
    assert catalog["steps"]
    steps = case.client.client.list_workflow_steps(run["run_id"], load_output=False)
    assert any(step["function_name"] == "por.agent_context" for step in steps)
    assert any(step["function_name"] == "por.manager_tool" for step in steps)
    assert len(case.models) == before == 2


@pytest.mark.parametrize("disabled_role", ["internal_knowledge", "public_signal"])
def test_studio_disabled_role_is_not_dispatched(
    native_case, monkeypatch, disabled_role
):
    case = native_case
    case.cfg["configurable"]["enabled_business_agents"].remove(disabled_role)
    run = case.create()
    result = case.wait(run, lambda r: r["events_complete"])
    assert result["status"] == "completed", result["error"]
    events = case.client.read_events(run["run_id"], "alice", 0, 1000)
    step = disabled_role + "_agent"
    assert not any(
        e["type"] == "sdk_event" and e.get("role") == disabled_role for e in events
    )
    assert not any(
        e["type"] == "step_completed" and e.get("step") == step for e in events
    )
    assert {runtime.role for runtime in case.runtimes} == set(RESEARCH_ROLES) - {
        disabled_role
    }
    assert {report["role"] for report in result["role_reports"]} == set(RESEARCH_ROLES) - {disabled_role}
    assert step not in result["completed_steps"]


def test_sse_terminal_receipt_cannot_close_over_an_older_cursor(
    native_case, monkeypatch
):
    """Force the relay/read interleaving that previously dropped the final done."""
    from open_deep_research.web.runs import event_stream

    case = native_case
    run = case.create()
    result = case.wait(run, lambda r: r["events_complete"])
    end = result["seq"]
    before = len(case.models)
    original = case.client.client.read_stream
    reads = []

    def raced(workflow_id, key, *, offset, **kwargs):
        if workflow_id == run["run_id"] + ":events" and offset == end - 1:
            reads.append(offset)
            if len(reads) == 1:
                # The empty page was read just before the last Stream commit.
                # The delivery Event already exposes the newer watermark.
                return (item for item in ())
        return original(workflow_id, key, offset=offset, **kwargs)

    class Subscription:
        async def is_disconnected(self):
            return False

    monkeypatch.setattr(case.client.client, "read_stream", raced)

    async def receive():
        return [
            frame
            async for frame in event_stream(
                case.client, run["run_id"], "alice", end - 1, Subscription()
            )
        ]

    frames = asyncio.run(receive())
    assert reads == [end - 1, end - 1]
    data = [frame for frame in frames if frame.startswith("id:")]
    assert len(data) == 1
    assert f"id: {end}\n" in data[0] and '"type": "done"' in data[0]
    assert len(case.models) == before == 2


def test_approved_brief_reaches_two_specialists_report_and_history(native_case):
    case = native_case
    run = case.create(approval=True)
    pending = case.wait(run, lambda value: value["status"] == "awaiting_approval")
    assert not case.runtimes and not case.calls
    run_id = run["run_id"]
    case.client.approve(run_id, "alice", pending["plan"]["version"], "approve", key="approve")
    result = case.wait(run, lambda value: value["events_complete"])
    assert result["status"] == "completed", result["error"]
    assert result["plan"]["locked"]
    assert "FINAL brand recall report" in result["report"]
    assert set(case.calls) == set(RESEARCH_ROLES)
    client = case.client.client
    assert {wf.name for wf in client.list_workflows(workflow_id_prefix=run_id)} == {
        "por.run", "por.events", "por.lifecycle",
    }
    state = client.retrieve_workflow(run_id).get_result()
    assert state["research"]["conclusion"]
    steps = client.list_workflow_steps(run_id)
    tool_steps = [step for step in steps if step["function_name"] == "por.manager_tool"]
    assert len(tool_steps) == 2 and all(step["output"] for step in tool_steps)
    assert result["settlement"] == "settled"
    records = [step["output"] for step in tool_steps]
    assert {record["ref"] for record in records} == set(state["research"]["research_refs"])
    assert all(record["output"] is None for record in records)
    history = case.client.list_history("alice", 10, 0)["items"]
    assert [(item["run_id"], item["status"]) for item in history] == [(run_id, "completed")]
    with domain_engine().connect() as db:
        calls = db.scalar(text("SELECT count(*) FROM por_domain.model_attempts WHERE run_id=:r"), {"r": run_id})
        persisted = {
            record["name"]: db.scalar(text(
                "SELECT value FROM por_domain.agent_memory WHERE run_id=:r AND role=:role AND ref=:ref"
            ), {"r": run_id, "role": record["name"], "ref": record["ref"]})["result"]["report"]
            for record in records
        }
    assert {entry["role"]: entry["content"] for entry in result["role_reports"]} == persisted
    assert result["usage"]["model_calls"] == calls
    assert result["usage"]["tool_calls"] == len(RESEARCH_ROLES)


def test_concurrent_acceptance_is_idempotent_and_conflicts_are_atomic(native_case):
    case = native_case
    key = uuid4().hex

    def submit(_):
        return case.client.create(
            "alice", key, {"topic": "brand recall"}, case.cfg, case.state
        )

    with ThreadPoolExecutor(max_workers=5) as pool:
        values = list(pool.map(submit, range(8)))
    assert sum(created for _, created in values) == 1
    run_id = values[0][0]["run_id"]
    assert {run["run_id"] for run, _ in values} == {run_id}
    native = case.client.client.list_workflows(
        name=["por.run", "por.events", "por.lifecycle"],
        load_input=False,
        load_output=False,
    )
    assert len(native) == 3
    assert {w.name: w.workflow_id for w in native} == {
        "por.run": run_id,
        "por.events": run_id + ":events",
        "por.lifecycle": run_id + ":lifecycle",
    }
    with pytest.raises(RunConflict, match="another request"):
        case.client.create("alice", key, {"topic": "different"}, case.cfg, case.state)
    case.auto_approve.add(run_id)
    assert case.wait(values[0][0])["status"] == "completed"


@pytest.mark.parametrize(
    "operation", ["get", "read_events", "cancel", "approve", "retry"]
)
def test_all_controls_remain_owner_scoped(native_case, operation):
    case = native_case
    run = case.create(approval=True)
    args = {
        "get": (),
        "read_events": (0,),
        "cancel": (),
        "approve": ("0" * 64, "approve"),
        "retry": ("r", 1),
    }[operation]
    with pytest.raises(RunNotFound):
        getattr(case.client, operation)(run["run_id"], "bob", *args)
    with pytest.raises(RunNotFound):
        case.create(owner="bob", session=run["research_session_id"])
    case.client.cancel(run["run_id"], "alice")


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_approval_immutable_once_and_no_replanning(native_case, decision):
    case = native_case
    run = case.create(approval=True)
    planned = case.wait(run, lambda r: r["status"] == "awaiting_approval")
    assert not case.runtimes
    before = [u["id"] for u in stage_observations(run["run_id"])]
    with pytest.raises(RunConflict):
        case.client.approve(run["run_id"], "alice", "0" * 64, decision, key="stale-version")
    case.client.approve(run["run_id"], "alice", planned["plan"]["version"], decision, key="decide")
    result = case.wait(run)
    assert result["status"] == ("completed" if decision == "approve" else "cancelled")
    with pytest.raises(RunConflict):
        case.client.approve(
            run["run_id"], "alice", planned["plan"]["version"], decision, key="decide",
        )
    after = [u["id"] for u in stage_observations(run["run_id"])]
    assert set(before) <= set(after)
    assert len([k for k in after if ":plan:" in k]) == 1
    if decision == "reject":
        assert not case.runtimes


def test_sse_cursor_replay_is_read_only_and_redacted(native_case):
    case = native_case
    run = case.create()
    case.wait(run, lambda r: r["events_complete"])
    events = case.client.read_events(run["run_id"], "alice", 0, 1000)
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    types = {e["type"] for e in events}
    assert {
        "run_status",
        "step_started",
        "step_completed",
        "stream",
        "report",
        "usage",
        "settlement",
        "done",
    } <= types
    assert all(e["protocol_version"] == 1 for e in events)
    tools = [e for e in events if e["type"] == "sdk_event" and e.get("event") == "tool"]
    assert len(tools) == 4
    assert [e["status"] for e in tools].count("started") == 2
    assert [e["status"] for e in tools].count("returned") == 2
    assert (
        sum(
            e["type"] == "sdk_event" and e.get("event") == "agent_started"
            for e in events
        )
        == 2
    )
    assert any(
        e["type"] == "status" and e.get("granularity") == "stage" for e in events
    )
    assert events[-1]["type"] == "done"
    assert sum(e["type"] == "done" for e in events) == 1
    before = len(case.models)
    assert case.client.read_events(run["run_id"], "alice", 3, 1000) == events[3:]
    assert len(case.models) == before
    for cursor in (-1, 1000000):
        with pytest.raises(RunConflict):
            case.client.read_events(run["run_id"], "alice", cursor)
    assert "arguments" not in dumps(events)
    assert "Private Agent Memory" not in dumps(events)


@pytest.mark.parametrize(
    "native_case", ["model_error", "double_error", "timeout", "cancel"], indirect=True
)
def test_sdk_failure_and_cancel_preserve_budget_and_settlement(native_case):
    case = native_case
    run = case.create()
    if case.mode == "cancel":
        end = time.monotonic() + 15
        while not case.blocked.is_set() and time.monotonic() < end:
            time.sleep(0.05)
        assert case.blocked.is_set()
        case.client.cancel(run["run_id"], "alice")
    result = case.wait(run)
    assert result["status"] in {"failed", "cancelled", "interrupted"}
    assert not result["report"]
    assert result["usage"]["model_calls"] >= 1 + sum(
        len(model.calls) for model in case.models
    )
    assert result["settlement"] == "settled"
    assert all(
        len(rt.harness.results) == 1
        and next(iter(rt.harness.results.values())).status == "succeeded"
        for rt in case.runtimes
    )
    assert len(case.models) == 2


def test_session_mutex_uses_native_status_and_authorization(pg_database):
    from test_python_workflow import config, initial

    from open_deep_research.web.durable import RunClient
    from open_deep_research.web.run_data import RunNotFound

    client = RunClient()
    first = client.create("alice", "a", {"topic": "a"}, config(), initial())[0]
    session = first["research_session_id"]
    with pytest.raises(RunConflict, match="active research"):
        client.create(
            "alice", "b", {"topic": "b"}, config(), initial(), session_id=session
        )
    with pytest.raises(RunNotFound):
        client.create(
            "bob", "b", {"topic": "b"}, config(), initial(), session_id=session
        )

    native_client().cancel_workflow(first["run_id"])
    second, created = client.create(
        "alice", "b", {"topic": "b"}, config(), initial(), session_id=session
    )
    assert created and second["research_session_id"] == session
    assert second["native_status"] == "ENQUEUED"


def test_tool_admission_records_a_physical_receipt_and_fences_a_stale_executor(native_case, monkeypatch):
    import threading

    from open_deep_research.budget import BudgetManager
    from open_deep_research.workflow import execution

    original = BudgetManager.admit_tool
    entered, release = threading.Event(), threading.Event()
    admitted = []

    def record(*args, **kwargs):
        result = original(*args, **kwargs)
        if args[3] == "web_search":
            admitted.append((args, kwargs, result))
            entered.set()
            assert release.wait(20)
        return result

    monkeypatch.setattr(BudgetManager, "admit_tool", record)
    run = native_case.create()
    try:
        assert entered.wait(20)
        args, kwargs, call_id = admitted[0]
        scope, workflow_id, _, name = args
        run_id = scope.run_id
        with pytest.raises(execution.ExecutionControlError, match="no longer owns"):
            original(scope, workflow_id, "other-executor", name, **kwargs)
        with domain_engine().connect() as db:
            row = db.execute(
                text("SELECT * FROM por_domain.tool_calls WHERE id=:id"), {"id": call_id},
            ).mappings().one()
            assert len(row["id"]) == 32 and row["status"] == "admitted"
            assert "arguments" not in row and "usage" not in row
    finally:
        release.set()
    result = native_case.wait(run, lambda r: r["events_complete"])
    assert result["status"] == "completed" and native_case.calls["public_signal"] == 1
    assert BudgetManager.settle_tool(run_id, call_id, "failed")
    with domain_engine().connect() as db:
        assert db.scalar(
            text("SELECT status FROM por_domain.tool_calls WHERE id=:id"), {"id": call_id},
        ) == "returned"


def test_api_contract_create_auth_cancel_and_sse(native_case, monkeypatch):
    from open_deep_research.web import runs, server

    case = native_case
    monkeypatch.setattr(runs, "get_run_client", lambda: case.client)
    monkeypatch.setattr(server, "WEB_API_TOKEN", "test-db-os-token")
    # Inference is already installed; the Web entry freezes the isolated test config.
    from open_deep_research import config_file
    from open_deep_research.configuration import Configuration

    configuration = Configuration.from_runnable_config(case.cfg)
    monkeypatch.setattr(
        config_file, "load_configuration", lambda _path=None: configuration
    )
    with TestClient(server.app) as http:
        # Create body carries business input only; the frozen test config keeps
        # every model and research setting out of the request.
        body = {"topic": "brand recall"}
        assert http.post("/api/runs", json=body).status_code == 401
        headers = {"Authorization": "Bearer test-db-os-token", "Idempotency-Key": "api"}
        response = http.post("/api/runs", json=body, headers=headers)
        assert response.status_code == 202, response.text
        run = response.json()
        repeated = http.post("/api/runs", json=body, headers=headers)
        assert repeated.status_code == 200
        assert repeated.json()["run_id"] == run["run_id"]
        conflict = http.post(
            "/api/runs", json=dict(body, topic="another topic"), headers=headers
        )
        assert conflict.status_code == 409
        case.wait(dict(run, owner="operator"), lambda r: r["events_complete"])
        replay = http.get("/api/runs/" + run["run_id"] + "/events", headers=headers)
        assert "id: 1" in replay.text
        assert replay.text.count('"type": "done"') == 1
        end = int(replay.text.rsplit("id: ", 1)[-1].splitlines()[0])
        resumed = http.get(
            "/api/runs/" + run["run_id"] + "/events?after=0",
            headers=dict(headers, **{"Last-Event-ID": str(end - 1)}),
        )
        assert resumed.status_code == 200
        assert resumed.text.count("\ndata: ") == 1 and resumed.text.startswith(
            f"id: {end}\n"
        )
        assert '"type": "done"' in resumed.text
        assert (
            http.get("/api/runs/" + run["run_id"], headers=headers).json()[
                "execution_engine"
            ]
            == "dbos"
        )
        bad = dict(body, owner="attacker")
        assert http.post("/api/runs", json=bad, headers=headers).status_code == 400


@pytest.mark.parametrize("pg_database", [{"RUN_APPROVAL_SECONDS": 1}], indirect=True)
def test_approval_timeout_never_runs_roles(native_case):
    run = native_case.create(approval=True)
    result = native_case.wait(run)
    assert result["status"] == "cancelled"
    assert not native_case.runtimes
    assert result["settlement"] == "settled"


@pytest.mark.parametrize("changed", ["MAX_MODEL_CALLS", "sdk_version"])
def test_configuration_and_sdk_drift_fail_before_external_work(
    native_case, monkeypatch, changed
):
    case = native_case
    run = case.create(approval=True)
    plan = case.wait(run, lambda r: r["status"] == "awaiting_approval")["plan"]
    # Business settings come only from the frozen snapshot, never the process
    # environment, so drift is simulated by editing that snapshot.
    with domain_engine().begin() as db:
        req = read_request(run["run_id"], db=db)
        if changed == "MAX_MODEL_CALLS":
            req["data"]["config"]["configurable"]["max_model_calls"] = 101
        else:
            req["data"]["sdk"] = "unsupported-sdk"
        db.execute(
            text("UPDATE por_domain.requests SET value=:v WHERE id=:id"),
            {"id": run["run_id"], "v": dumps(req["data"])},
        )
    # New human-control admission rejects drift before a continuation is even sent.
    with pytest.raises(RunConflict, match="Accepted configuration/version changed"):
        case.client.approve(run["run_id"], "alice", plan["version"], "approve", key="approve")
    pending = case.client.get(run["run_id"], "alice")
    assert pending["status"] == "awaiting_approval"
    assert pending["usage"]["model_calls"] == 1  # exactly one unified Plan
    assert not case.runtimes and not case.calls and not pending["retry_safe"]
    case.client.cancel(run["run_id"], "alice")
    result = case.wait(run)
    assert result["status"] == "cancelled"
    assert not case.runtimes and not case.calls
    assert result["usage"]["model_calls"] == 1


def test_safe_read_retry_is_idempotent_and_reuses_successful_roles(
    native_case, monkeypatch
):

    case = native_case
    attempts = []

    async def flaky():
        if not attempts:
            attempts.append("failure")
            await record_scripted_model_attempt()
            raise RuntimeError("Synthetic safe read failure")

    before_report_model(monkeypatch, flaky)
    run = case.create()
    failed = case.wait(run, lambda r: r["events_complete"])
    assert failed["status"] == "failed"
    assert failed["retry_safe"]
    assert len(case.models) == 2
    prior = case.client.list_history("alice", limit=10, offset=0)["items"]
    assert [(item["run_id"], item["status"]) for item in prior] == [(run["run_id"], "failed")]
    key = uuid4().hex
    failed = retry_observed_failure(case, run, key, failed)
    case.client.retry(run["run_id"], "alice", key, failed["state_version"])
    result = case.wait(run, lambda r: r["status"] == "completed" and r["events_complete"])
    assert len(case.models) == 2
    # Normal execution uses eight physical requests. The first failure also
    # sent the explicitly injected, billed safe-read probe before the rewind.
    assert result["usage"]["model_calls"] == 9
    assert result["generation"] == 1
    latest = case.client.list_history("alice", limit=10, offset=0)["items"]
    assert [(item["run_id"], item["status"]) for item in latest] == [(run["run_id"], "completed")]
    assert result["report"] and result["current_step"] == ""


@pytest.mark.parametrize("pg_database", [{"RUN_QUEUE_CAPACITY": 1}], indirect=True)
def test_queue_capacity_and_policy_mismatch_are_explicit(pg_database, monkeypatch):
    from test_python_workflow import config, initial

    from open_deep_research.web.durable import RunClient
    from open_deep_research.workflow import domain_schema
    from open_deep_research.workflow.dbos_config import ExecutionSettings

    client = RunClient()
    client.create("alice", "first", {"topic": "a"}, config(), initial())
    with pytest.raises(RunConflict, match="full"):
        client.create("bob", "second", {"topic": "b"}, config(), initial())
    monkeypatch.setattr(
        domain_schema,
        "settings",
        lambda: ExecutionSettings(pg_database, queue_capacity=2),
    )
    with pytest.raises(RunConflict, match="policy"):
        domain_schema.verify_policy()


def test_domain_artifact_and_native_enqueue_rollback_are_atomic(
    pg_database, monkeypatch
):
    from test_python_workflow import config, initial

    from open_deep_research.web.durable import RunClient

    client = RunClient()

    def fail(*args, **kw):
        raise RuntimeError("Synthetic native-message transaction failure")

    with monkeypatch.context() as patch:
        from open_deep_research.web import durable

        patch.setattr(durable, "publish_event", fail)
        with pytest.raises(RuntimeError):
            client.create("alice", "a", {"topic": "a"}, config(), initial())
    with domain_engine().connect() as db:
        assert (
            db.execute(text("SELECT count(*) FROM por_domain.requests")).scalar_one()
            == 0
        )
    assert not native_client().list_workflows(
        name=["por.run", "por.events", "por.lifecycle"],
        load_input=False,
        load_output=False,
    )
    run, created = client.create("alice", "a", {"topic": "a"}, config(), initial())
    assert created and run["native_status"] == "ENQUEUED"


@pytest.mark.parametrize(
    "path,method",
    [
        ("", "post"),
        ("/unknown", "get"),
        ("/unknown/events", "get"),
        ("/unknown/cancel", "post"),
        ("/unknown/approval", "post"),
        ("/unknown/retry", "post"),
        ("/unknown/resume", "post"),
    ],
)
def test_every_run_api_control_requires_auth(native_case, monkeypatch, path, method):
    from open_deep_research.web import runs, server

    monkeypatch.setattr(server, "WEB_API_TOKEN", "test-auth-token")
    monkeypatch.setattr(runs, "get_run_client", lambda: native_case.client)
    with TestClient(server.app) as http:
        body = (
            {"plan_version": "0" * 64, "decision": "approve"}
            if path.endswith("approval")
            else {"state_version": 1}
        )
        result = (
            http.post("/api/runs" + path, json=body)
            if method == "post"
            else http.get("/api/runs" + path)
        )
        assert result.status_code == 401


@pytest.mark.parametrize("targets", [(), ("public_signal",), ("internal_knowledge",), RESEARCH_ROLES])
def test_manager_dispatches_only_its_selected_followup_assignments(
    native_case, monkeypatch, targets
):
    import manager_sdk_support as support

    initial_turn = support.manager_turn

    def turn(prompt, items, tools):
        outputs = support.manager_outputs(items)
        if targets and {"public_signal-initial", "internal_knowledge-initial"} == outputs.keys():
            return support.research_calls(targets, suffix="followup")
        return initial_turn(prompt, items, tools)

    monkeypatch.setattr(support, "manager_turn", turn)
    case = native_case
    run = case.create()
    result = case.wait(run, lambda r: r["events_complete"])
    assert result["status"] == "completed", result["error"]
    assert len(case.runtimes) == 2 + len(targets)
    assert case.calls == {role: 1 + (role in targets) for role in RESEARCH_ROLES}
    artifacts = result["role_reports"]
    assert len(artifacts) == 2 + len(targets)
    assert len({entry["stage_id"] for entry in artifacts}) == len(artifacts)
    assert result["settlement"] == "settled"
    steps = case.client.client.list_workflow_steps(run["run_id"])
    evidence = [
        step["output"]["observation"]
        for step in steps
        if step["function_name"] == "por.manager_tool"
        and step["output"]["tool_name"] in RESEARCH_ROLES
    ]
    assert {item["role"] for item in evidence if "(followup)" in item["task"]} == set(targets)


@pytest.mark.parametrize(
    "payload",
    [
        {"owner": "attacker"},
        {"dbos_database_url": "bad"},
        {"max_model_calls": 99999},
        {"organization_context": "override"},
        {"topic": ""},
        {"workflow_backend": "langgraph"},
        {"business_agent_runtime": "legacy"},
        {"research_session_id": "../foreign"},
        {"model": "unsupported:model"},
    ],
)
def test_api_rejects_unadmitted_parameters_before_sdk_work(
    native_case, monkeypatch, payload
):
    from open_deep_research.web import runs, server

    monkeypatch.setattr(server, "WEB_API_TOKEN", "test-rejection-token")
    monkeypatch.setattr(runs, "get_run_client", lambda: native_case.client)
    body = (
        dict(
            topic="brand recall",
            workflow_backend="python",
            business_agent_runtime="openai_agents",
            model="openai:gpt-4.1",
        )
        | payload
    )
    with TestClient(server.app) as http:
        response = http.post(
            "/api/runs",
            json=body,
            headers={
                "Authorization": "Bearer test-rejection-token",
                "Idempotency-Key": "reject",
            },
        )
        assert response.status_code == 400, response.text
    assert not native_case.models


@pytest.mark.parametrize("native_stop", [False, True], ids=["cooperative", "native-stop"])
def test_cancellation_during_tool_ledger_write_waits_for_exit_proof(
    native_case, monkeypatch, native_stop,
):
    import threading

    from open_deep_research.budget import BudgetManager
    from open_deep_research.workflow import dbos_workflow
    from open_deep_research.workflow.execution import stage_context

    case = native_case
    if native_stop:
        monkeypatch.setattr(dbos_workflow, "LIFECYCLE_IDLE_SECONDS", 1)
        monkeypatch.setattr(dbos_workflow, "SETTLEMENT_GRACE_SECONDS", 2)
    original = BudgetManager.settle_tool
    entered, release = threading.Event(), threading.Event()
    committed = threading.Event()
    held = []

    def finish(run_id, call_id, status):
        scope = stage_context.get()
        hold = scope.name == "public_signal_agent" and status == "returned"
        if hold:
            held.append(call_id)
            entered.set()
            assert release.wait(20)
        written = original(run_id, call_id, status)
        if hold:
            committed.set()
        return written

    monkeypatch.setattr(BudgetManager, "settle_tool", finish)
    run = case.create()
    run_id = run["run_id"]
    try:
        case.wait(run, lambda _: entered.is_set(), timeout=20)
        if native_stop:
            case.client.client.cancel_workflow(run_id)
        else:
            case.client.cancel(run_id, "alice")
        cancelling = case.wait(run, lambda r: r["status"] == "cancelling")
        assert (
            cancelling["settlement"] == "pending"
            and cancelling["native_status"] == ("CANCELLED" if native_stop else "PENDING")
            and not cancelling["events_complete"]
        )
        if native_stop:
            result = case.wait(run, lambda r: r["events_complete"], timeout=10)
            assert result["status"] == "interrupted" and result["settlement"] == "unresolved"
            assert result["error"]["kind"] == "unconfirmed_exit"
    finally:
        release.set()
    result = case.wait(run, lambda r: r["events_complete"])
    if native_stop:
        assert result["status"] == "interrupted" and result["native_status"] == "CANCELLED"
        assert committed.wait(10)
    else:
        assert result["status"] == "cancelled" and result["settlement"] == "settled"
        assert result["native_status"] == "SUCCESS"
    assert not result["report"]
    assert case.calls["public_signal"] == 1
    with domain_engine().connect() as db:
        assert db.scalar(
            text("SELECT status FROM por_domain.tool_calls WHERE id=:id"), {"id": held[0]},
        ) == "returned"
    assert result["usage"]["model_calls"] >= 3


@pytest.mark.parametrize("boundary", ["last-model", "report-committed"])
def test_cancel_racing_report_delivery_follows_the_commit_order(native_case, monkeypatch, boundary):
    from contextlib import asynccontextmanager
    from threading import Event

    from open_deep_research.budget import BudgetManager
    from open_deep_research.web.run_data import lifecycle_id
    from open_deep_research.workflow import dbos_workflow, manager

    reached, release = Event(), Event()
    case = native_case
    provider = manager.sdk_model
    publish = dbos_workflow.publish_stage

    async def hold():
        reached.set()
        assert await asyncio.to_thread(release.wait, 15)

    @asynccontextmanager
    async def gated_provider(*args, **kwargs):
        async with provider(*args, **kwargs) as model:
            original = model.get_response

            async def respond(**call):
                result = await original(**call)
                if (call["system_instructions"] or "").startswith(manager.MANAGER_PROMPT) and all(
                    item.type != "function_call" for item in result.output
                ):
                    await hold()
                return result

            model.get_response = respond
            yield model

    async def gated_publish(scope, *, report=None):
        await publish(scope, report=report)
        if report is not None:
            await hold()

    if boundary == "last-model":
        monkeypatch.setattr(manager, "sdk_model", gated_provider)
    else:
        monkeypatch.setattr(dbos_workflow, "publish_stage", gated_publish)
        monkeypatch.setattr(dbos_workflow, "LIFECYCLE_IDLE_SECONDS", 1)
        monkeypatch.setattr(dbos_workflow, "SETTLEMENT_GRACE_SECONDS", 1)

    def lifecycle_inspections(run_id):
        return sum(
            step["function_name"] == "por.completion_facts"
            for step in case.client.client.list_workflow_steps(lifecycle_id(run_id), load_output=False)
        )

    run = case.create()
    try:
        case.wait(run, lambda _: reached.is_set())
        run_id = run["run_id"]
        before = case.client.get(run_id, "alice")["usage"]
        inspections = lifecycle_inspections(run_id) if boundary == "report-committed" else 0
        pending = case.client.cancel(run_id, "alice")
        assert pending["status"] == "cancelling" and pending["native_status"] == "PENDING"
        assert pending["settlement"] == "pending" and not pending["events_complete"]
        case.client.cancel(run_id, "alice")
        if boundary == "report-committed":
            # Keep the report publisher blocked across the forced-cancel grace period.
            case.wait(run, lambda _: lifecycle_inspections(run_id) >= inspections + 3, timeout=12)
            assert case.client.native(run_id).status == "PENDING"
    finally:
        release.set()
    result = case.wait(run, lambda r: r["events_complete"])
    events = case.client.read_events(run_id, "alice", 0, 1000)
    cancelled = boundary == "last-model"
    expected = "cancelled" if cancelled else "completed"
    assert result["status"] == expected and result["native_status"] == "SUCCESS"
    assert result["settlement"] == "settled" and result["usage"]["usage_complete"]
    assert result["usage"]["model_calls"] == before["model_calls"]
    assert result["usage"]["total_tokens"] - before["total_tokens"] == (14 if cancelled else 0)
    assert [e["status"] for e in events if e["type"] == "done"] == [expected]
    assert bool(result["report"]) is not cancelled
    assert sum(e["type"] == "report" for e in events) == int(not cancelled)
    with domain_engine().connect() as db:
        assert not BudgetManager.has_unsettled_calls(db, run_id)


def test_lifecycle_publishes_interrupted_when_tool_receipt_write_fails(native_case, monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError

    from open_deep_research.budget import BudgetManager
    from open_deep_research.workflow import dbos_workflow

    case = native_case
    monkeypatch.setattr(dbos_workflow, "SETTLEMENT_GRACE_SECONDS", 1)

    def lose_receipt(*_args):
        raise SQLAlchemyError("Synthetic failed tool receipt")

    monkeypatch.setattr(BudgetManager, "settle_tool", lose_receipt)
    run = case.create()
    result = case.wait(run, lambda r: r["events_complete"])
    assert result["status"] == "interrupted" and result["native_status"] == "SUCCESS"
    assert result["settlement"] == "unresolved" and result["error"]["kind"] == "unsettled_calls"
    assert result["usage"]["usage_complete"] and result["usage"]["tool_calls"] == 2
    with domain_engine().connect() as db:
        assert BudgetManager.has_unsettled_calls(db, run["run_id"])
    events = case.client.read_events(run["run_id"], "alice", 0, 1000)
    assert [e["status"] for e in events if e["type"] == "done"] == ["interrupted"]


@pytest.mark.parametrize("native_case", ["cancel"], indirect=True)
def test_persisted_cancel_intent_survives_request_ack_loss(native_case, monkeypatch):
    case = native_case
    run = case.create()
    case.wait(run, lambda _: case.blocked.is_set())
    with monkeypatch.context() as patch:
        original = case.client.get

        def lost(*args):
            raise RuntimeError("Response lost after cancellation transaction")

        patch.setattr(case.client, "get", lost)
        with pytest.raises(RuntimeError, match="Response lost"):
            case.client.cancel(run["run_id"], "alice")
    result = case.wait(run, lambda r: r["events_complete"])
    assert result["native_status"] == "CANCELLED" and result["status"] == "cancelled"
    assert result["settlement"] == "settled" and len(case.models) == 2
    assert original(run["run_id"], "alice")["cancel_requested"]

def test_approval_expiry_gap_before_recv_is_still_enforced(native_case, monkeypatch):
    from open_deep_research.workflow import dbos_workflow as engine

    original = engine.send_event

    async def delayed(run_id, event_type, **data):
        if event_type == "run_status" and data.get("status") == "awaiting_approval":
            # Real native wait has not yet been armed; no framework API is mocked.
            await asyncio.sleep(3)
        return await original(run_id, event_type, **data)

    monkeypatch.setattr(engine, "send_event", delayed)
    run = native_case.create(approval=True)
    c = native_case
    paused = c.wait(run, lambda r: r["status"] == "awaiting_approval")
    run_id = run["run_id"]
    c.client.approve(run_id, "alice", paused["plan"]["version"], "approve", key="approve")
    result = c.wait(run, lambda r: r["events_complete"])
    assert result["status"] == "cancelled" and result["settlement"] == "settled"
    assert not c.runtimes and not result["plan"]["locked"]
    assert c.client.client.get_event(run_id, "approval_end", 0) == "expired"
    with pytest.raises(RunConflict):
        c.client.approve(run_id, "alice", paused["plan"]["version"], "approve", key="approve")


def test_retry_after_failed_result_publication_keeps_committed_model(
    native_case, monkeypatch
):
    from sqlalchemy.exc import OperationalError

    from open_deep_research.workflow import transactions

    original = transactions._commit_stage
    failures = []

    def publish(scope, status, result, error):
        # Fail the commit itself: the transaction is attempted and rolled back.
        if status == "completed" and scope.name == "plan_research" and not failures:
            failures.append(scope.stage_id)
            raise OperationalError(
                "Stage publication unavailable", None, RuntimeError()
            )
        return original(scope, status, result, error)

    monkeypatch.setattr(transactions, "_commit_stage", publish)
    case = native_case
    run = case.create()
    failed = case.wait(
        run, lambda r: r["status"] == "failed" and r["events_complete"]
    )
    assert failures == [run["run_id"] + ":plan:1"]
    workflow_id = run["run_id"]

    def steps():
        return case.client.client.list_workflow_steps(workflow_id)

    model = [s for s in steps() if s["function_name"] == "por.llm"]
    assert len(model) == 1 and model[0]["output"]
    assert any(
        s["function_name"] == "por.commit_stage" and s["error"] for s in steps()
    )
    retry_observed_failure(case, run, "result-accounting", failed)
    done = case.wait(
        run, lambda r: r["status"] == "completed" and r["events_complete"]
    )
    assert done["generation"] == 1
    assert done["usage"]["model_calls"] == 9
    assert done["usage"]["total_tokens"] == 122
    assert len(case.plan_prompts) == 1
    assert [s for s in steps() if s["function_name"] == "por.llm"] == model


def test_tool_control_storage_errors_are_fatal_not_model_observations(
    native_case, monkeypatch
):
    from sqlalchemy.exc import OperationalError

    from open_deep_research.budget import BudgetManager
    from open_deep_research.workflow.execution import ExecutionControlError

    def fail(*args, **kwargs):
        raise ExecutionControlError("Budget admission storage unavailable") from OperationalError(
            "Synthetic admission outage", None, Exception("unavailable")
        )

    monkeypatch.setattr(BudgetManager, "admit_tool", fail)
    run = native_case.create()
    result = native_case.wait(run)
    assert result["status"] == "failed"
    assert result["error"]["kind"] == "execution_control_error"
    assert not result["report"]
    assert not native_case.calls
    assert len(native_case.models) == 2
    assert all(rt.harness.model_turn == 1 for rt in native_case.runtimes)


def test_cancel_during_safe_retry_preserves_inflight_model_bill(
    native_case, monkeypatch
):
    import threading

    from sdk_model_support import Reply, install_inference

    from open_deep_research.llm.generation import generate_text

    entered, release = threading.Event(), threading.Event()
    attempts = []

    async def infer(request):
        if request.model_ref != "openai:blocked-review":
            return None
        entered.set()
        await asyncio.to_thread(release.wait, 20)
        return Reply("review", 0, 0)

    install_inference(monkeypatch, infer)

    async def review():
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("Safe review failure")
        await generate_text("openai:blocked-review", "review")

    before_report_model(monkeypatch, review)
    case = native_case
    run = case.create()
    failed = case.wait(
        run, lambda r: r["status"] == "failed" and r["events_complete"]
    )
    assert failed["retry_safe"]
    retry_observed_failure(case, run, "retry", failed)
    try:
        assert entered.wait(20)
        assert has_pending_model_usage(run["run_id"])
        case.client.cancel(run["run_id"], "alice")
        case.client.cancel(run["run_id"], "alice")
    finally:
        release.set()
    result = case.wait(
        run, lambda r: r["generation"] == 1 and r["events_complete"]
    )
    assert result["status"] == "cancelled" and not result["retry_safe"]
    assert result["settlement"] == "settled"
    assert result["usage"]["model_calls"] == failed["usage"]["model_calls"] + 1
    assert len(case.models) == 2


def test_frozen_messages_are_planning_input_and_excluded_from_research_result(native_case):
    case = native_case
    case.state["messages"][0].id = None
    run = case.create()
    result = case.wait(run)
    assert result["status"] == "completed", result["error"]
    admitted = read_request(run["run_id"])["data"]
    assert admitted["messages"][0].content == case.state["messages"][0].content
    assert "initial_budget" not in admitted
    assert result["usage"]["tool_calls"] == len(RESEARCH_ROLES)
    final = case.client.client.retrieve_workflow(run["run_id"]).get_result()
    assert set(final) == {"report", "review"}


def test_operator_approval_cannot_be_bypassed_or_replanned(native_case, monkeypatch):
    case = native_case
    monkeypatch.setenv("ALLOW_PLAN_FEEDBACK", "true")
    run = case.create(approval=False)
    paused = case.wait(run, lambda r: r["status"] == "awaiting_approval")
    assert not case.models
    monkeypatch.setenv("ALLOW_PLAN_FEEDBACK", "false")
    case.client.approve(run["run_id"], "alice", paused["plan"]["version"], "approve", key="approve")
    result = case.wait(run)
    assert result["status"] == "completed"
    assert result["usage"]["model_calls"] > 0
    assert result["plan"] == dict(paused["plan"], locked=True)


def test_paused_run_keeps_owner_slot_without_blocking_lifecycle(native_case):
    from open_deep_research.workflow.dbos_config import settings

    case = native_case
    runs = [case.create(approval=True) for _ in range(settings().owner_active)]
    for run in runs:
        case.wait(run, lambda value: value["status"] == "awaiting_approval")
    queued = case.create(approval=True)
    assert case.client.native(queued["run_id"]).status == "ENQUEUED"
    case.client.cancel(queued["run_id"], "alice")
    cancelled = case.wait(queued, lambda value: value["events_complete"])
    assert cancelled["status"] == "cancelled" and cancelled["native_status"] == "CANCELLED"
    assert cancelled["usage"]["model_calls"] == 0
    assert case.client.native(queued["run_id"]).recovery_attempts == 0
    assert not case.client.client.get_event(queued["run_id"], "phase", 0)
    queued = case.create(approval=True)
    run = runs[0]
    plan = case.client.get(run["run_id"], "alice")["plan"]
    case.client.approve(run["run_id"], "alice", plan["version"], "approve", key="approve")
    assert case.wait(run, lambda value: value["events_complete"])["status"] == "completed"
    case.wait(queued, lambda value: value["status"] == "awaiting_approval")
    case.client.cancel(queued["run_id"], "alice")
    cancelled = case.wait(queued, lambda value: value["events_complete"])
    assert cancelled["status"] == "cancelled" and cancelled["native_status"] == "CANCELLED"
    assert cancelled["settlement"] == "settled" and cancelled["usage"]["model_calls"] == 1


def test_distinct_retry_keys_cannot_reaccept_one_pending_outcome(
    native_case, monkeypatch
):
    import threading


    case = native_case
    entered, release = threading.Event(), threading.Event()
    attempts = []

    async def review():
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("Safe read failed")
        entered.set()
        while not release.is_set():
            await asyncio.sleep(0.02)

    before_report_model(monkeypatch, review)
    run = case.create()
    failed = case.wait(
        run, lambda r: r["status"] == "failed" and r["events_complete"]
    )
    retry_observed_failure(case, run, "first", failed)
    try:
        assert entered.wait(15)
        observed = case.client.get(run["run_id"], "alice")
        with pytest.raises(RunConflict):
            case.client.retry(
                run["run_id"], "alice", "second", observed["state_version"]
            )
    finally:
        release.set()
    result = case.wait(run, lambda r: r["status"] == "completed")
    assert result["generation"] == 1
    assert len(attempts) == 2
    assert len(case.models) == 2


def test_native_vision_attempt_and_usage_are_settled_once(native_case, monkeypatch):
    from langchain_core.messages import HumanMessage
    from sdk_model_support import install_inference
    from test_query_images import _data_url
    from test_vision_budget import VisionModel


    case = native_case
    model = VisionModel()
    install_inference(monkeypatch, model)
    case.state["messages"] = [
        HumanMessage(
            content=[
                {"type": "text", "text": "brand recall"},
                {"type": "image_url", "image_url": {"url": _data_url()}},
            ]
        )
    ]
    case.cfg["configurable"].update(
        rag_query_image_enabled=True, rag_vision_model="openai:vision-fixture"
    )
    run = case.create()
    result = case.wait(run, lambda r: r["events_complete"])
    assert result["status"] == "completed", result["error"]
    assert result["usage"]["model_calls"] == 8
    assert result["usage"]["total_tokens"] == 141
    unit = next(
        u
        for u in stage_observations(run["run_id"])
        if u["id"] == run["run_id"] + ":enrich_query_images"
    )
    assert unit["settled"] and unit["artifact"]
    assert unit["usage"]["model_calls"] == 1
    assert unit["usage"]["total_tokens"] == 15
    finished = next(
        e
        for e in case.client.read_events(run["run_id"], "alice", 0, 1000)
        if e["type"] == "step_completed" and e["unit_id"] == unit["id"]
    )
    assert "runtime" not in finished and "patch" not in finished
    # The vision attempt is settled exactly once: the stage transaction
    # committed, and the model ledger holds the one receipt read above.
    assert case.client.get(run["run_id"], "alice")["usage"] == result["usage"]
    assert len(model.requests) == 1


@pytest.mark.parametrize("provider_error", [False, True])
def test_cooperative_vision_cancel_settles_the_admitted_call(
    native_case, monkeypatch, provider_error
):
    import threading
    from hashlib import sha256

    from sdk_model_support import install_inference
    from test_query_images import PNG_BYTES
    from test_vision_budget import VisionModel

    case = native_case
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    model = VisionModel(error=provider_error)

    async def infer(request):
        if request.model_ref != "openai:vision-fixture":
            return None
        started.set()
        try:
            assert await asyncio.to_thread(release.wait, 15)
            return model(request)
        finally:
            finished.set()

    install_inference(monkeypatch, infer)
    case.cfg["configurable"].update(
        rag_query_image_enabled=True,
        rag_vision_model="openai:vision-fixture",
        workflow_step_timeout_seconds=10,
    )
    images = [
        {"position": index, "media_type": "image/png", "sha256": sha256(PNG_BYTES).hexdigest()}
        for index in range(2)
    ]
    run, _ = case.client.create(
        "alice", uuid4().hex, {"topic": "brand recall", "images": images}, case.cfg,
        case.state, images=[(item["position"], item["media_type"], PNG_BYTES) for item in images],
    )
    try:
        assert started.wait(8)
        pending = case.client.cancel(run["run_id"], "alice")
        assert pending["status"] == "cancelling" and pending["native_status"] == "PENDING"
        assert pending["settlement"] == "pending" and not pending["events_complete"]
        assert has_pending_model_usage(run["run_id"]) and not finished.is_set()
    finally:
        release.set()
    result = case.wait(run, lambda r: r["events_complete"])
    assert result["status"] == "cancelled" and result["native_status"] == "SUCCESS"
    assert result["settlement"] == "settled"
    assert result["usage"]["usage_complete"] is not provider_error
    assert result["usage"]["model_calls"] == pending["usage"]["model_calls"] == 1
    for field, delta in (
        ("input_tokens", 12),
        ("output_tokens", 3),
        ("total_tokens", 15),
    ):
        assert result["usage"][field] == (0 if provider_error else delta)
    unit = next(
        u
        for u in stage_observations(run["run_id"])
        if u["name"] == "enrich_query_images"
    )
    assert unit["usage"]["model_calls"] == 1 and not has_pending_model_usage(
        run["run_id"]
    )
    assert unit["usage"]["total_tokens"] == (0 if provider_error else 15)
    assert finished.is_set() and len(model.requests) == 1
    assert len(case.models) == 0 and not any(case.calls.values())
    assert case.client.get(run["run_id"], "alice")["usage"] == result["usage"]
