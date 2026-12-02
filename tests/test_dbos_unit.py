"""Offline protocol, config and source-boundary contracts for native execution."""

import ast
import asyncio
from contextlib import nullcontext
from inspect import unwrap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import HumanMessage

from open_deep_research.state import ClarifyWithUser, Summary
from open_deep_research.web import durable
from open_deep_research.web.run_data import (
    RunConflict,
    RunJSON,
    digest,
    dumps,
    legacy_projection,
    public_payload,
)
from open_deep_research.workflow import dbos_workflow, domain_schema
from open_deep_research.workflow.dbos_config import VERSION, ExecutionSettings
from open_deep_research.workflow.execution import owned_io


@pytest.fixture
def waiting_human_run(monkeypatch):
    events = {
        "phase": "awaiting_approval",
        "plan": {"version": "plan-v1", "expires_at": 10, "ai_revision": {"used": 0}},
        "clarification": {
            "version": "challenge-v1",
            "expires_at": 10,
            "questions": [{"id": "brand", "text": "Which brand?", "kind": "single", "options": ["A", "B"]}],
        },
    }
    store = object.__new__(durable.RunClient)
    store.client = Mock()
    store.client.get_event.side_effect = lambda _run, event, **_kwargs: events[event]
    store.engine = SimpleNamespace(connect=nullcontext)
    store.native = Mock(return_value=SimpleNamespace(status="PENDING", app_version=VERSION))
    store.get = Mock(return_value={"status": "awaiting_approval"})
    monkeypatch.setattr(durable, "db_time", lambda _db: 1)
    monkeypatch.setattr(durable, "read_request", Mock(return_value={"cancel_requested": False}))
    monkeypatch.setattr(durable, "validate_request", Mock())
    return store, events


def test_all_human_commands_use_the_same_run_owner_key_scope(waiting_human_run):
    store, events = waiting_human_run
    brief = "# Brief\n\n## Scope\nVerify the public record."
    approvals = [
        ("approve", {}, {}),
        ("reject", {}, {}),
        ("edit", {"brief_md": brief}, {"brief_md": brief}),
        ("revise", {"feedback": " Add context. "}, {"feedback": "Add context."}),
    ]
    for decision, fields, payload in approvals:
        for _ in range(2):
            store.approve("run", "alice", "plan-v1", decision, key=decision, **fields)
        key_hash = digest(dict(run_id="run", owner="alice", key=decision))
        if decision == "revise":
            payload["revision_key_hash"] = key_hash
        calls = store.client.send.call_args_list[-2:]
        assert calls[0] == calls[1]
        assert calls[0].args == (
            "run", dict(owner="alice", version="plan-v1", decision=decision, **payload),
        )
        assert calls[0].kwargs == {"topic": "approval", "idempotency_key": f"human:{key_hash}"}

    events["phase"] = "awaiting_clarification"
    previous_key = store.client.send.call_args.kwargs["idempotency_key"]
    for run, owner, key, answers, skip in (
        ("run", "alice", "revise", {"brand": "A"}, False),
        ("other-run", "alice", "revise", {"brand": "A"}, False),
        ("run", "bob", "revise", {"brand": "A"}, False),
        ("run", "alice", "skip", {}, True),
    ):
        store.clarify(run, owner, "challenge-v1", answers, skip, key=key)
        message_key = f"human:{digest(dict(run_id=run, owner=owner, key=key))}"
        store.client.send.assert_called_with(
            run, dict(owner=owner, version="challenge-v1", answers=answers, skip=skip),
            topic="clarification", idempotency_key=message_key,
        )
    sends = store.client.send.call_args_list
    assert sends[-4].kwargs["idempotency_key"] == previous_key
    assert len({call.kwargs["idempotency_key"] for call in sends}) == 7


def test_human_key_and_operation_fields_are_validated_before_send(waiting_human_run):
    store, events = waiting_human_run
    with pytest.raises(TypeError, match="key"):
        store.approve("run", "alice", "plan-v1", "approve")
    with pytest.raises(TypeError, match="key"):
        store.clarify("run", "alice", "challenge-v1", {}, True)
    for key in (None, 123, "", "has space", "k" * 129):
        with pytest.raises(RunConflict, match="Idempotency-Key"):
            store.approve("run", "alice", "plan-v1", "approve", key=key)
        with pytest.raises(RunConflict, match="Idempotency-Key"):
            store.clarify("run", "alice", "challenge-v1", {}, True, key=key)
    with pytest.raises(RunConflict, match="Feedback requires"):
        store.approve("run", "alice", "plan-v1", "reject", feedback="Feedback", key="reject")
    with pytest.raises(RunConflict, match="Brief edits"):
        store.approve("run", "alice", "plan-v1", "approve", "Brief text", key="approve")
    events["plan"]["ai_revision"]["used"] = 3
    with pytest.raises(RunConflict, match="limit"):
        store.approve("run", "alice", "plan-v1", "revise", feedback="Feedback", key="fourth")
    with pytest.raises(RunConflict, match="version changed"):
        store.approve("run", "alice", "old-version", "approve", key="stale")
    events["phase"] = "awaiting_clarification"
    with pytest.raises(RunConflict, match="Invalid single-choice answer"):
        store.clarify("run", "alice", "challenge-v1", {"brand": "C"}, key="bad-answer")
    store.client.send.assert_not_called()
    events["phase"] = "awaiting_approval"
    store.approve("run", "alice", "plan-v1", "approve", key="k" * 128)
    store.client.send.assert_called_once()


def test_unfinished_v7_journal_requires_matching_release(monkeypatch):
    old_run = SimpleNamespace(workflow_id="run", name="por.run", app_version="por-manager-v7", status="PENDING")
    client = Mock()
    client.list_workflows.return_value = [old_run]
    monkeypatch.setattr(domain_schema, "native_client", lambda: client)
    with pytest.raises(RunConflict, match="Incompatible unfinished DBOS journals"):
        domain_schema.require_matching_journals()
    with pytest.raises(RunConflict, match="use the original release"):
        durable.validate_request({"data": {"version": old_run.app_version}})
    old_run.app_version = VERSION
    domain_schema.require_matching_journals()


def test_terminal_relay_drains_prefix_and_delivers_one_done_per_generation(monkeypatch):
    async def run():
        def terminal(status, generation, *, close):
            return {
                "type": "_terminal",
                "generation": generation,
                "close": close,
                "frames": list(
                    dbos_workflow.terminal_frames(
                        {
                            "status": status,
                            "settlement": "settled",
                            "usage": {},
                            "error": {},
                        }
                    )
                ),
            }

        failed = terminal("failed", 0, close=True)
        success = terminal("completed", 1, close=True)
        recv = AsyncMock(
            side_effect=[
                {
                    "type": "run_status",
                    "generation": 0,
                    "status": "awaiting_approval",
                    "plan_version": "v1",
                },
                failed,
                {"type": "status", "generation": 0, "message": "first committed tail"},
                None,
                failed,
                {"type": "retry_started", "generation": 1},
                {"type": "status", "generation": 0, "message": "obsolete"},
                success,
                {"type": "status", "generation": 1, "message": "second committed tail"},
                None,
            ]
        )
        receipts, stream = [], []
        monkeypatch.setattr(dbos_workflow, "_interaction_now", lambda: 1)
        monkeypatch.setattr(dbos_workflow, "run_generation", lambda _run_id: 1)
        monkeypatch.setattr(dbos_workflow.DBOS, "recv_async", recv)
        monkeypatch.setattr(
            dbos_workflow.DBOS,
            "write_stream_async",
            AsyncMock(side_effect=lambda _key, frame: stream.append(frame)),
        )
        monkeypatch.setattr(
            dbos_workflow.DBOS,
            "set_event_async",
            AsyncMock(side_effect=lambda _key, receipt: receipts.append(dict(receipt))),
        )
        close = AsyncMock()
        monkeypatch.setattr(dbos_workflow.DBOS, "close_stream_async", close)

        await unwrap(dbos_workflow.events_workflow)("run")

        assert receipts[0]["pause"] == {"phase": "awaiting_approval", "version": "v1"}
        done = [(seq, f) for seq, f in enumerate(stream, 1) if f["type"] == "done"]
        assert [(f["generation"], f["status"]) for _, f in done] == [
            (0, "failed"),
            (1, "completed"),
        ]
        for seq, frame in done:
            generation = frame["generation"]
            assert (
                next(
                    i
                    for i, f in enumerate(stream, 1)
                    if f.get("message", "").endswith("committed tail")
                    and f["generation"] == generation
                )
                < seq
            )
            assert {
                "generation": generation,
                "offset": seq,
                "terminal": seq,
                "pause": None,
            } in receipts
        assert not any(f.get("message") == "obsolete" for f in stream)
        assert [c.kwargs["timeout_seconds"] for c in recv.await_args_list] == [
            86400,
            86400,
            0,
            0,
            86400,
            86400,
            86400,
            86400,
            0,
            0,
        ]
        close.assert_awaited_once_with("events")

    asyncio.run(run())


@pytest.mark.parametrize(
    "value",
    [
        HumanMessage(content="hello"),
        ClarifyWithUser(need_clarification=True, question="What scope?", verification="Agreed"),
        Summary(summary="Two observations", key_excerpts="A direct citation"),
    ],
)
def test_json_serializer_only_restores_known_domain_types(value):
    result = RunJSON().deserialize(RunJSON().serialize(value))
    assert type(result) is type(value)
    assert result == value


@pytest.mark.parametrize("value", [object(), lambda: None, Path("private")])
def test_serializer_refuses_arbitrary_objects(value):
    with pytest.raises(TypeError):
        dumps(value)


def test_archived_stage_keeps_report_and_usage_lower_bound():
    db = Mock()
    db.scalar.return_value = "por_archive_native_recovery.units"
    db.execute.return_value.mappings.return_value = [
        {
            "id": "run:role",
            "name": "public_signal_agent",
            "artifact": dumps(
                {
                    "patch": {
                        "agents": {
                            "public_signal": {"report": {"value": "wrapped report"}},
                            "internal_knowledge": {"report": "plain report"},
                            "risk_assessment": {"report": None},
                        },
                        "report": {"final": "original final report"},
                    }
                }
            ),
            "usage": dumps({"total_tokens": 19}),
            "error": dumps(None),
            "settled": False,
            "costs": [dumps({"total_tokens": 23})],
        },
    ]

    view, usage, unresolved = legacy_projection(db, "run")

    assert view == {
        "completed_steps": ["public_signal_agent"],
        "legacy_report": "original final report",
        "legacy_roles": [
            {
                "role": "internal_knowledge",
                "content": "plain report",
                "stage_id": "run:role",
                "completed_at": "",
            },
            {
                "role": "public_signal",
                "content": "wrapped report",
                "stage_id": "run:role",
                "completed_at": "",
            },
        ],
    }
    assert usage["total_tokens"] == 23
    assert unresolved is True


@pytest.mark.parametrize(
    "url",
    [
        "sqlite:///runs.db",
        "sqlite:///:memory:",
        "mysql+pymysql://local/runs",
        "postgresql://local/runs",
        "",
    ],
)
def test_durable_execution_requires_postgresql_psycopg(url):
    with pytest.raises(ValueError):
        ExecutionSettings(url)


@pytest.mark.parametrize(
    "field", ["max_active", "owner_active", "queue_capacity", "approval_seconds"]
)
def test_resource_policy_is_positive(field):
    with pytest.raises(ValueError):
        ExecutionSettings("postgresql+psycopg://local/test", **{field: 0})


def test_public_reports_are_redacted_at_egress(monkeypatch):
    monkeypatch.setenv("EXAMPLE_API_KEY", "fixture-secret-123456")
    data = public_payload(
        {
            "report": "fixture-secret-123456 bearer token123 password=hidden",
            "stages": ["api_key=abc"],
        }
    )
    assert "fixture-secret-123456" not in str(data)
    assert "token123" not in str(data)
    assert "hidden" not in str(data)
    assert "abc" not in str(data)


def test_owned_commit_drains_cancellation_before_return():
    import threading

    entered = threading.Event()
    finish = threading.Event()

    def commit():
        entered.set()
        finish.wait(3)
        return "receipt"

    async def run():
        pending = asyncio.create_task(owned_io(commit))
        while not entered.is_set():
            await asyncio.sleep(0.01)
        pending.cancel()
        await asyncio.sleep(0.01)
        assert not pending.done()
        finish.set()
        value, cancel = await pending
        assert value == "receipt"
        assert isinstance(cancel, asyncio.CancelledError)

    asyncio.run(run())


@pytest.mark.parametrize(
    "mode,expected,interruption,force",
    [
        ("finished", "completed", None, False),
        ("poll", "completed", None, False),
        ("failed", "failed", None, False),
        ("queued", "cancelled", None, True),
        ("approval", "cancelled", None, True),
        ("clarification", "cancelled", None, True),
        ("cooperative", "cancelled", None, False),
        ("late-cancel", "completed", None, False),
        ("force", "cancelled", None, True),
        ("unconfirmed", "interrupted", "unconfirmed_exit", False),
        ("unsettled", "interrupted", "unsettled_calls", False),
    ],
)
def test_lifecycle_waits_for_native_status_and_receipts(
    monkeypatch, mode, expected, interruption, force,
):
    base = {
        "status": "PENDING", "cancel_requested": False, "executor": "worker",
        "started": True, "phase": "research", "pending": False,
    }
    cancelled = dict(base, status="CANCELLED", cancel_requested=True)
    success = dict(base, status="SUCCESS")
    finished = {"command": "finished", "generation": 1, "executor": "worker"}
    stale = dict(finished, generation=0)
    wrong_executor = dict(finished, executor="previous-worker")
    cancelling = dict(base, cancel_requested=True)
    scenarios = {
        "finished": [(finished, base), (None, success)],
        "poll": [(None, base), (None, success)],
        "failed": [(finished, dict(base, status="ERROR"))],
        "queued": [
            ("cancel", dict(cancelling, status="ENQUEUED", started=False)),
            (None, dict(cancelled, started=False)),
        ],
        "approval": [
            ("cancel", dict(cancelling, phase="awaiting_approval")),
            (stale, cancelled), (wrong_executor, cancelled), (finished, cancelled),
        ],
        "clarification": [
            (None, dict(cancelling, phase="awaiting_clarification")),
            (finished, cancelled),
        ],
        "cooperative": [("cancel", cancelling), (finished, dict(success, cancel_requested=True))],
        "late-cancel": [("cancel", dict(success, cancel_requested=True))],
        "force": [("cancel", cancelling), (None, cancelling), (finished, cancelled)],
        "unconfirmed": [(wrong_executor, cancelled), (stale, cancelled)],
        "unsettled": [
            (finished, dict(success, pending=True)), (None, dict(success, pending=True)),
        ],
    }
    signals, observations = zip(*scenarios[mode])
    completion = AsyncMock(side_effect=observations)
    apply_retry = AsyncMock(return_value="applied")
    cancel = AsyncMock()
    wake = AsyncMock()
    recv = AsyncMock(side_effect=signals)
    publish = AsyncMock()
    result = {
        "status": expected,
        "settlement": "unresolved" if interruption else "settled",
        "usage": {"tool_calls": 2, "usage_complete": False},
        "error": {"kind": interruption} if interruption else {},
        "current_step": "manager_research",
    }
    snapshot = AsyncMock(return_value=result)
    set_event = AsyncMock()
    monkeypatch.setattr(dbos_workflow, "apply_retry", apply_retry)
    monkeypatch.setattr(dbos_workflow, "completion_facts", completion)
    times = [0, 1, 2, 3] if mode == "approval" else [0, 70, 71, 72]
    monkeypatch.setattr(dbos_workflow, "clock", AsyncMock(side_effect=times))
    monkeypatch.setattr(dbos_workflow, "run_generation", lambda _: 1)
    monkeypatch.setattr(dbos_workflow, "lifecycle_outcome", snapshot)
    monkeypatch.setattr(dbos_workflow, "send_event", publish)
    monkeypatch.setattr(dbos_workflow.DBOS, "cancel_workflow_async", cancel)
    monkeypatch.setattr(dbos_workflow.DBOS, "send_async", wake)
    monkeypatch.setattr(dbos_workflow.DBOS, "recv_async", recv)
    monkeypatch.setattr(dbos_workflow.DBOS, "set_event_async", set_event)

    target = {"workflow_id": "run", "start_step": 6}
    asyncio.run(unwrap(dbos_workflow.lifecycle_workflow)("run", 1, target))

    apply_retry.assert_awaited_once_with("run", 1, target)
    assert cancel.await_count == int(force)
    if mode in {"approval", "clarification"}:
        wake.assert_awaited_once_with("run", "cancel", topic=mode)
    else:
        wake.assert_not_awaited()
    assert completion.await_count == len(signals)
    assert [call.args for call in recv.await_args_list] == [("lifecycle",)] * len(signals)
    assert recv.await_args_list[0].kwargs == {"timeout_seconds": 30}
    if len(signals) > 1:
        assert recv.await_args_list[1].kwargs == {"timeout_seconds": 30 if mode == "poll" else 1}
    snapshot.assert_awaited_once_with("run", observations[-1]["status"], interruption, "applied")
    set_event.assert_awaited_once_with("outcome", result)
    args, kwargs = publish.await_args
    assert args == ("run", "_terminal")
    assert publish.await_count == 1 and kwargs["generation"] == 1
    assert kwargs["close"] is (expected != "failed")
    assert kwargs["frames"][0]["usage"] == result["usage"]
    assert kwargs["frames"][-1] == {"type": "done", "status": expected}


def test_native_production_chain_does_not_import_old_execution_or_experimental_runner():
    root = Path(__file__).parents[1] / "src/open_deep_research"
    files = [
        "web/durable.py",
        "web/executor.py",
        "web/runs.py",
        "workflow/dbos_workflow.py",
        "workflow/domain_schema.py",
    ]
    for name in files:
        tree = ast.parse((root / name).read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert not any(
                    x in module
                    for x in (
                        "python_workflow",
                        "run_store",
                        "web.worker",
                        "dbos_openai_agents",
                        "experiments",
                    )
                )
    assert not (root / "workflow/run_facts.py").exists()
    assert not (root / "web/worker.py").exists()
    assert not (root / "web/run_store.py").exists()
    assert not (root / "workflow/python_workflow.py").exists()


@pytest.mark.parametrize("advertised", [None, "1"])
def test_run_body_limit_counts_actual_bytes_before_admission(monkeypatch, advertised):
    from fastapi.testclient import TestClient

    from open_deep_research.web import server

    monkeypatch.setattr(server, "WEB_API_TOKEN", "body-test-token")
    headers = {
        "Authorization": "Bearer body-test-token",
        "Content-Type": "application/json",
    }
    if advertised is not None:
        headers["Content-Length"] = advertised
    with TestClient(server.app) as http:
        packet = b'{"topic":"' + b"x" * 70000 + b'"}'
        response = http.post(
            "/api/runs",
            content=iter([packet]) if advertised is None else packet,
            headers=headers,
        )
        assert response.status_code == 413
