"""Experiment D2: cancellation, timeouts and retries.

Cancellation uses a real asyncio task cancellation against a PostgreSQL-backed
thread. Retry middleware is tested with deterministic failures. Process-level
recovery is covered by experiments A/B; this script separates library retry from
process restart.

Run from the spike project root:

    uv run python 02_durable_execution/d2_cancel_retry.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import create_model
from common.evidence import save_evidence, utc_now
from common.ledger import Ledger
from common.pg import open_saver, reset_threads, thread_stats
from common.scripted_model import ScriptedChatModel, ai_message, tool_message_names
from deepagents import create_deep_agent
from langchain.agents.middleware import ModelRetryMiddleware, ToolCallLimitMiddleware, ToolRetryMiddleware
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

CANCEL_TOKEN = "CANCEL-TOOL-DONE-2F7"
FLAKY_TOKEN = "FLAKY-TOOL-DONE-9K1"


def _final_text(values: dict[str, Any]) -> str:
    for message in reversed(values.get("messages") or []):
        if isinstance(message, AIMessage) and message.content:
            return str(message.content)
    return ""


async def run_cancel(ledger: Ledger) -> dict[str, Any]:
    @tool
    async def slow_cancel_tool(topic: str) -> str:
        """Sleep until cancelled or completed."""

        ledger.record("tool_start", "slow_cancel_tool", {"topic": topic})
        try:
            await asyncio.sleep(float(__import__("os").getenv("SPIKE_CANCEL_SLEEP", "3")))
            ledger.record("tool_done", "slow_cancel_tool", {"topic": topic})
            return f"CANCEL TOOL RESULT: {CANCEL_TOKEN}"
        except asyncio.CancelledError:
            ledger.record("tool_cancelled", "slow_cancel_tool", {"topic": topic})
            raise
        finally:
            ledger.record("tool_finally", "slow_cancel_tool", {"topic": topic})

    def responder(messages):
        names = tool_message_names(messages)
        if "slow_cancel_tool" not in names:
            return ai_message(
                tool_calls=[{"name": "slow_cancel_tool", "args": {"topic": "cancel"}}]
            )
        return ai_message(f"cancel run final: {CANCEL_TOKEN}")

    model = ScriptedChatModel(responder=responder, ledger=ledger, ledger_name="cancel-model")
    thread = f"spike02-d2-cancel-{uuid.uuid4().hex[:8]}"
    state_snapshot = None
    cancelled = False
    error = None
    async with open_saver() as saver:
        agent = create_deep_agent(
            model=model,
            tools=[slow_cancel_tool],
            system_prompt="You are a cancellation probe.",
            checkpointer=saver,
            name="spike02-cancel",
        )
        config = {"configurable": {"thread_id": thread}}
        task = asyncio.create_task(
            agent.ainvoke(
                {"messages": [{"role": "user", "content": "call slow_cancel_tool once"}]},
                config,
                durability="sync",
            )
        )
        deadline = time.time() + 20
        while time.time() < deadline and ledger.count("tool_start", "slow_cancel_tool") == 0:
            await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            cancelled = True
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
        snapshot = await agent.aget_state(config)
        checkpoint_after_cancel = thread_stats(thread)
        state_snapshot = snapshot.values
        resume_error = None
        try:
            await asyncio.wait_for(agent.ainvoke(None, config, durability="sync"), timeout=30)
        except Exception as exc:  # noqa: BLE001
            resume_error = f"{type(exc).__name__}: {exc}"
        resumed = await agent.aget_state(config)
        checkpoint_after_resume = thread_stats(thread)
    return {
        "thread": thread,
        "cancelled": cancelled,
        "error": error,
        "checkpoint_after_cancel": checkpoint_after_cancel,
        "messages_after_cancel": len(state_snapshot.get("messages") or []),
        "resume_error": resume_error,
        "messages_after_resume": len(resumed.values.get("messages") or []),
        "state_after_resume": {
            "next": list(resumed.next or ()),
            "final_text": _final_text(resumed.values),
        },
        "checkpoint_after_resume": checkpoint_after_resume,
        "ledger": ledger.summary(),
    }


async def run_tool_timeout_retry(ledger: Ledger) -> dict[str, Any]:
    @tool
    async def timeout_tool(topic: str) -> str:
        """An application-level timeout wrapper around a slow operation."""

        ledger.record("timeout_tool_attempt", "timeout_tool", {"topic": topic})
        try:
            await asyncio.wait_for(asyncio.sleep(2.0), timeout=0.2)
        except asyncio.TimeoutError as exc:
            ledger.record("timeout_tool_timeout", "timeout_tool", {"topic": topic})
            raise TimeoutError("application-level tool timeout") from exc
        return "unreachable"

    def responder(messages):
        if not any(isinstance(message, ToolMessage) for message in messages):
            return ai_message(tool_calls=[{"name": "timeout_tool", "args": {"topic": "timeout"}}])
        return ai_message("timeout retry final")

    model = ScriptedChatModel(responder=responder, ledger=ledger, ledger_name="timeout-model")
    agent = create_deep_agent(
        model=model,
        tools=[timeout_tool],
        system_prompt="You are a timeout probe.",
        middleware=[
            ToolRetryMiddleware(
                max_retries=1,
                retry_on=(TimeoutError,),
                on_failure="continue",
                initial_delay=0.0,
                backoff_factor=0.0,
            )
        ],
        checkpointer=InMemorySaver(),
        name="spike02-timeout",
    )
    config = {"configurable": {"thread_id": f"timeout-{uuid.uuid4().hex[:6]}"}}
    await agent.ainvoke({"messages": [{"role": "user", "content": "call timeout_tool"}]}, config)
    snapshot = await agent.aget_state(config)
    return {
        "attempts": ledger.count("timeout_tool_attempt", "timeout_tool"),
        "timeouts": ledger.count("timeout_tool_timeout", "timeout_tool"),
        "final_text": _final_text(snapshot.values),
        "messages": [
            {"type": type(message).__name__, "name": getattr(message, "name", None), "preview": str(message.content)[:200]}
            for message in (snapshot.values.get("messages") or [])
        ],
    }


async def run_tool_retry_with_limit(ledger: Ledger) -> dict[str, Any]:
    attempts = {"count": 0}

    @tool
    def flaky_tool(topic: str) -> str:
        """Fail twice, then succeed."""

        attempts["count"] += 1
        ledger.record("flaky_attempt", "flaky_tool", {"attempt": attempts["count"]})
        if attempts["count"] < 3:
            raise ValueError(f"transient failure {attempts['count']}")
        ledger.record("flaky_done", "flaky_tool", {"attempt": attempts["count"]})
        return f"FLAKY TOOL RESULT: {FLAKY_TOKEN}"

    def responder(messages):
        if not any(isinstance(message, ToolMessage) for message in messages):
            return ai_message(tool_calls=[{"name": "flaky_tool", "args": {"topic": "flaky"}}])
        return ai_message(f"flaky final: {FLAKY_TOKEN}")

    model = ScriptedChatModel(responder=responder, ledger=ledger, ledger_name="flaky-model")
    agent = create_deep_agent(
        model=model,
        tools=[flaky_tool],
        system_prompt="You are a tool retry probe.",
        middleware=[
            ToolCallLimitMiddleware(thread_limit=1, exit_behavior="continue"),
            ToolRetryMiddleware(
                max_retries=2,
                retry_on=(ValueError,),
                on_failure="error",
                initial_delay=0.0,
                backoff_factor=0.0,
            ),
        ],
        checkpointer=InMemorySaver(),
        name="spike02-tool-retry",
    )
    config = {"configurable": {"thread_id": f"flaky-{uuid.uuid4().hex[:6]}"}}
    await agent.ainvoke({"messages": [{"role": "user", "content": "call flaky_tool"}]}, config)
    snapshot = await agent.aget_state(config)
    return {
        "attempts": ledger.count("flaky_attempt", "flaky_tool"),
        "done": ledger.count("flaky_done", "flaky_tool"),
        "thread_tool_call_count": (snapshot.values.get("thread_tool_call_count") or {}),
        "final_text": _final_text(snapshot.values),
        "messages": [
            {"type": type(message).__name__, "name": getattr(message, "name", None), "preview": str(message.content)[:200]}
            for message in (snapshot.values.get("messages") or [])
        ],
    }


async def run_model_retry(ledger: Ledger) -> dict[str, Any]:
    attempts = {"count": 0}

    def responder(messages):
        attempts["count"] += 1
        ledger.record("model_attempt", "retry-model", {"attempt": attempts["count"]})
        if attempts["count"] < 3:
            raise RuntimeError(f"transient model failure {attempts['count']}")
        return ai_message("model retry final")

    model = ScriptedChatModel(responder=responder, ledger=ledger, ledger_name="retry-model")
    agent = create_deep_agent(
        model=model,
        tools=[],
        system_prompt="You are a model retry probe.",
        middleware=[
            ModelRetryMiddleware(
                max_retries=2,
                retry_on=(RuntimeError,),
                on_failure="error",
                initial_delay=0.0,
                backoff_factor=0.0,
            )
        ],
        checkpointer=InMemorySaver(),
        name="spike02-model-retry",
    )
    config = {"configurable": {"thread_id": f"model-retry-{uuid.uuid4().hex[:6]}"}}
    await agent.ainvoke({"messages": [{"role": "user", "content": "answer"}]}, config)
    snapshot = await agent.aget_state(config)
    return {
        "attempts": attempts["count"],
        "ledger_attempts": ledger.count("model_attempt", "retry-model"),
        "final_text": _final_text(snapshot.values),
    }


async def main() -> None:
    stamp = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    reset_threads("spike02-d2-cancel-")
    cancel = await run_cancel(Ledger(f"{stamp}-cancel"))
    timeout = await run_tool_timeout_retry(Ledger(f"{stamp}-timeout"))
    tool_retry = await run_tool_retry_with_limit(Ledger(f"{stamp}-tool-retry"))
    model_retry = await run_model_retry(Ledger(f"{stamp}-model-retry"))
    model = create_model(max_tokens=32)
    model_config = {
        "class": type(model).__name__,
        "request_timeout": getattr(model, "request_timeout", None) or getattr(model, "timeout", None),
        "max_retries": getattr(model, "max_retries", None),
    }
    checks = {
        "cancel_raised_cancelled_error": cancel["cancelled"],
        "cancel_propagated_to_async_tool": cancel["ledger"]["by_kind"].get("tool_cancelled", {}).get(
            "slow_cancel_tool"
        )
        == 1,
        "checkpoint_survived_cancel": cancel["checkpoint_after_cancel"]["checkpoints"]["rows"] > 0,
        "resume_after_cancel_completed": cancel["resume_error"] is None
        and CANCEL_TOKEN in cancel["state_after_resume"]["final_text"],
        "cancel_tool_reexecuted": cancel["ledger"]["by_kind"].get("tool_start", {}).get(
            "slow_cancel_tool"
        )
        == 2,
        "app_timeout_retried": timeout["attempts"] == 2 and timeout["timeouts"] == 2,
        "tool_retry_three_attempts": tool_retry["attempts"] == 3 and tool_retry["done"] == 1,
        "retry_not_counted_by_tool_limit": tool_retry["thread_tool_call_count"].get("__all__") == 1,
        "model_retry_three_attempts": model_retry["attempts"] == 3,
        "model_timeout_config_present": model_config["request_timeout"] is not None
        and model_config["max_retries"] is not None,
    }
    payload = {
        "experiment": "D2: cancellation, timeout and retry",
        "generated_at": utc_now(),
        "cancel": cancel,
        "timeout": timeout,
        "tool_retry": tool_retry,
        "model_retry": model_retry,
        "model_config": model_config,
        "checks": checks,
        "notes": [
            "asyncio cancellation propagates to an async tool; a sync blocking tool would keep running in its thread.",
            "LangChain tools have no native timeout field; the timeout probe wraps the coroutine with asyncio.wait_for.",
            "Tool/model retries are in-process middleware; they are not process-level recovery.",
            "Resume after cancellation is an explicit application action, not automatic.",
        ],
    }
    path = save_evidence("d2_cancel_retry", payload)
    print(f"evidence: {path}")
    print(f"cancel ledger: {json.dumps(cancel['ledger']['counts'], ensure_ascii=False)}")
    print(f"tool retry: {tool_retry['attempts']} attempts, limit count={tool_retry['thread_tool_call_count']}")
    print(f"model retry: {model_retry['attempts']} attempts")
    for name, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")


if __name__ == "__main__":
    asyncio.run(main())
