"""Explicit local-only acceptance: real DBOS/Agents + official SDK mock HTTP.

Inference and search payloads are controlled test data. Traces use the normal
application initializer/exporter, not a fabricated OTLP receiver or trace tree.
Operator credentials stay in the process environment and are never printed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import time
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

from open_deep_research.workflow.domain_schema import initialize_domain


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--enable-local-services", action="store_true")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--summary", required=True, type=Path)
    parser.add_argument("--gap", action="store_true")
    args = parser.parse_args()
    if not args.enable_local_services:
        parser.error("Explicit --enable-local-services is required")
    if urlsplit(args.base_url).hostname not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("Acceptance requires an isolated loopback Langfuse")
    for name in (
        "TEST_DBOS_DATABASE_URL",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
    ):
        if not os.environ.get(name):
            parser.error("Missing local acceptance configuration: " + name)
    os.environ.update(
        PYTHON_DOTENV_DISABLED="1",
        LANGSMITH_TRACING="false",
        LANGCHAIN_TRACING_V2="false",
        OPENAI_AGENTS_DISABLE_TRACING="1",
        POR_TRACE_SAMPLE_RATE="1",
        LANGFUSE_BASE_URL=args.base_url,
        LANGFUSE_FLUSH_INTERVAL="0.1",
        POR_TRACE_TIMEOUT_SECONDS="2",
        POR_TRACE_SHUTDOWN_SECONDS="2",
    )
    import dotenv

    dotenv.load_dotenv = lambda *a, **k: False
    original_connect = socket.socket.connect

    def local_connect(self, address):
        if isinstance(address, tuple) and address[0] not in {
            "127.0.0.1",
            "localhost",
            "::1",
        }:
            raise AssertionError("Acceptance attempted non-loopback network")
        return original_connect(self, address)

    socket.socket.connect = local_connect

    import httpx2
    import manager_sdk_support as support
    import pytest
    from agents import OpenAIResponsesModel
    from agents.testing import assistant_message, function_call
    from dbos import DBOS
    from dbos_support import NativeCase
    from openai import AsyncOpenAI
    from opentelemetry import trace
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from test_sdk_models import _reply

    from open_deep_research.llm import generation
    from open_deep_research.observability.telemetry import (
        shutdown_telemetry,
        telemetry_enabled,
    )
    from open_deep_research.state import ResearchResult
    from open_deep_research.web.durable import close_run_client
    from open_deep_research.web.executor import launch
    from open_deep_research.workflow import manager
    from open_deep_research.workflow.dbos_config import settings
    from open_deep_research.workflow.execution import stage_context

    url = make_url(os.environ["TEST_DBOS_DATABASE_URL"])
    if url.host not in {"127.0.0.1", "localhost"}:
        parser.error("Acceptance requires isolated loopback PostgreSQL")
    name = "por_test_" + uuid4().hex
    admin = create_engine(
        url, isolation_level="AUTOCOMMIT", connect_args={"connect_timeout": 3}
    )
    with admin.connect() as db:
        db.execute(text("CREATE DATABASE " + name))
    os.environ["DBOS_DATABASE_URL"] = url.set(database=name).render_as_string(
        hide_password=False
    )
    settings.cache_clear()
    patch = pytest.MonkeyPatch()
    requests = Counter()
    invocations = Counter()
    trace_ids = set()
    barriers = {}
    started = time.monotonic()
    try:
        DBOS.migrate(os.environ["DBOS_DATABASE_URL"], schema="por_dbos")
        initialize_domain()
        args.summary.parent.mkdir(parents=True, exist_ok=True)
        case = NativeCase(patch, args.summary.parent / (name + "-data"), "normal")
        case.cfg["configurable"].update(
            research_model="openai:pr32-offline-model",
            final_report_model="openai:pr32-offline-report",
            tracing_enabled=True,
        )
        case.state["messages"][0].content += " PRIVATE_PROMPT_SENTINEL"

        @asynccontextmanager
        async def model_context(*_args, **_kwargs):
            async def respond(request):
                body = json.loads(request.content)
                instructions = body.get("instructions") or ""
                items = body["input"]
                outputs = support.manager_outputs(items)
                if instructions.startswith(manager.MANAGER_PROMPT):
                    role = "manager"
                    if not outputs:
                        invocations[role] += 1
                    if args.gap and outputs.keys() == {
                        "public_signal-initial",
                        "internal_knowledge-initial",
                    }:
                        result = support.research_calls(
                            support.RESEARCH_ROLES, suffix="followup"
                        )
                    else:
                        result = support.manager_turn(
                            instructions,
                            items,
                            [
                                SimpleNamespace(name=tool["name"])
                                for tool in body.get("tools", [])
                            ],
                        )
                elif stage_context.get().name == "generate_final_report":
                    role = "generate_final_report"
                    invocations[role] += 1
                    result = [
                        assistant_message(
                            support.FINAL_REPORT + "\nPRIVATE_RESPONSE_SENTINEL"
                        )
                    ]
                else:
                    role = instructions.split("<Role>\n", 1)[1].split("\n</Role>", 1)[0]
                    if not outputs:
                        invocations[role] += 1
                        gate, entered = barriers.setdefault(
                            invocations[role], (asyncio.Event(), set())
                        )
                        entered.add(role)
                        if len(entered) == 2:
                            gate.set()
                        await asyncio.wait_for(gate.wait(), 10)
                        lookup = (
                            "web_search" if role == "public_signal" else "rag_search"
                        )
                        result = [
                            function_call(
                                lookup,
                                {"query": "PRIVATE_TOOL_ARGS_SENTINEL-" + role},
                                call_id="lookup-" + stage_context.get().stage_id[-16:],
                            )
                        ]
                    else:
                        result = [
                            assistant_message(
                                ResearchResult(
                                    report="PRIVATE_RESPONSE_SENTINEL " + role,
                                    evidence_refs=[
                                        result["result_ref"] for output in outputs.values()
                                        if "result_ref" in (result := json.loads(output))
                                    ],
                                    evidence_gaps=[],
                                ).model_dump_json()
                            )
                        ]
                requests[role] += 1
                context = trace.get_current_span().get_span_context()
                assert context.is_valid
                trace_ids.add(f"{context.trace_id:032x}")
                payload = _reply("responses", 2, "pr32-offline-model")
                payload["output"] = [
                    item.model_dump(mode="json", exclude_none=True) for item in result
                ]
                payload["usage"].update(
                    input_tokens=10, output_tokens=4, total_tokens=14
                )
                payload["usage"]["input_tokens_details"]["cached_tokens"] = 2
                payload["usage"]["output_tokens_details"]["reasoning_tokens"] = 1
                return httpx2.Response(200, json=payload)

            async with httpx2.AsyncClient(
                transport=httpx2.MockTransport(respond)
            ) as transport:
                client = AsyncOpenAI(
                    api_key="offline-fixture-only",
                    http_client=transport,
                    max_retries=0,
                    base_url="http://127.0.0.1:1/offline",
                )
                yield OpenAIResponsesModel(
                    model="pr32-offline-model", openai_client=client
                )

        ordinary_model = generation.sdk_model

        @asynccontextmanager
        async def report_model(model_ref, **kwargs):
            factory = model_context if model_ref == "openai:pr32-offline-report" else ordinary_model
            async with factory(model_ref, **kwargs) as model:
                yield model

        patch.setattr(manager, "sdk_model", model_context)
        patch.setattr(generation, "sdk_model", report_model)
        launch("manager-acceptance-" + uuid4().hex)
        assert telemetry_enabled()
        run = case.create()
        final = case.wait(
            run,
            lambda r: r["events_complete"],
            timeout=120,
        )
        assert final["status"] == "completed" and final["settlement"] == "settled"
        expected = 2 if args.gap else 1
        assert case.calls == {"public_signal": expected, "internal_knowledge": expected}
        assert sum(requests.values()) == (12 if args.gap else 7)
        assert len(trace_ids) == 1
        summary = {
            "run_id": run["run_id"],
            "trace_id": next(iter(trace_ids)),
            "status": final["status"],
            "settlement": final["settlement"],
            "events_complete": final["events_complete"],
            "sdk_requests": dict(requests),
            "sdk_invocations": dict(invocations),
            "tool_calls": dict(case.calls),
            "expected_sdk_llm_tokens": sum(requests.values()) * 14,
            "usage": final["usage"],
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "live_langfuse": args.base_url,
        }
        args.summary.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(
            json.dumps(
                {
                    key: summary[key]
                    for key in (
                        "run_id",
                        "status",
                        "sdk_requests",
                        "tool_calls",
                        "expected_sdk_llm_tokens",
                    )
                }
            )
        )
    finally:
        DBOS.destroy(workflow_completion_timeout_sec=3)
        shutdown_telemetry()
        close_run_client()
        patch.undo()
        settings.cache_clear()
        assert name.startswith("por_test_") and len(name) == 41
        with admin.connect() as db:
            db.execute(text("DROP DATABASE " + name + " WITH (FORCE)"))
        admin.dispose()


if __name__ == "__main__":
    main()
