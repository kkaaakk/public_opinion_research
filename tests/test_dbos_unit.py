"""Offline protocol, config and source-boundary contracts for native execution."""

import ast
import asyncio
from inspect import unwrap
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import HumanMessage

from open_deep_research.state import ClarifyWithUser, Summary
from open_deep_research.web.run_data import (
    RunJSON,
    dumps,
    legacy_projection,
    public_payload,
)
from open_deep_research.workflow import dbos_workflow
from open_deep_research.workflow.dbos_config import ExecutionSettings
from open_deep_research.workflow.execution import owned_io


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


def test_finalizer_applies_authorization_and_waits_for_executor_cleanup(monkeypatch):
    active = {"status": "PENDING", "cancel_requested": True}
    cancelled = {
        "status": "CANCELLED",
        "cancel_requested": True,
        "executor": "worker",
        "completed_at": 1000,
        "started": True,
        "outcome": {
            "status": "cancelled",
            "native_status": "CANCELLED",
            "settlement": "settled",
            "usage": {"tool_calls": 2},
            "error": {},
        },
    }
    completion = AsyncMock(side_effect=[active, cancelled, cancelled])
    apply_retry = AsyncMock()
    cancel = AsyncMock()
    recv = AsyncMock(return_value={"settled_by": "worker"})
    publish = AsyncMock()
    monkeypatch.setattr(dbos_workflow, "apply_retry", apply_retry)
    monkeypatch.setattr(dbos_workflow, "completion_facts", completion)
    monkeypatch.setattr(dbos_workflow, "clock", AsyncMock(return_value=2))
    monkeypatch.setattr(dbos_workflow, "run_generation", lambda _: 1)
    monkeypatch.setattr(dbos_workflow, "send_event", publish)
    monkeypatch.setattr(dbos_workflow.DBOS, "cancel_workflow_async", cancel)
    monkeypatch.setattr(dbos_workflow.DBOS, "recv_async", recv)

    target = {"workflow_id": "run", "start_step": 6}
    asyncio.run(unwrap(dbos_workflow.finalize_workflow)("run", 1, target))

    apply_retry.assert_awaited_once_with("run", 1, target)
    cancel.assert_awaited_once_with("run")
    recv.assert_awaited_once_with("finalize", timeout_seconds=1)
    assert completion.await_count == 3
    assert publish.await_count == 1
    args, kwargs = publish.await_args
    assert args == ("run", "_terminal")
    assert kwargs["generation"] == 1 and kwargs["close"]
    assert kwargs["frames"][0]["usage"]["tool_calls"] == 2
    assert kwargs["frames"][-1] == {"type": "done", "status": "cancelled"}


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
