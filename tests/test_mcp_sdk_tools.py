# 验证 MCP 工具通过官方 Agents SDK 发现、声明并进入统一 ToolExecutor。
"""SDK-native MCP migration contracts.

These tests use real lightweight ``FastMCP`` servers for stdio and Streamable
HTTP, plus the same offline SDK runtime fixtures as the local-tool tests.
"""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
import uvicorn
from agents.mcp import MCPServerStdio
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext
from mcp.types import CallToolResult, ImageContent, TextContent, Tool
from test_sdk_runtime import TOKENS, _runtime

from open_deep_research.configuration import Configuration
from open_deep_research.mcp import tools as mcp_tools
from open_deep_research.mcp.tool_wrapper import (
    MCPToolError,
    _normalise_result,
    allocate_tool_name,
    build_mcp_tool,
)
from open_deep_research.runtime.sdk_context import (
    SDKContextHarness,
)
from open_deep_research.runtime.sdk_runtime import RunBudget
from open_deep_research.runtime.tool_executor import ToolExecutor
from open_deep_research.tools import BusinessTool
from open_deep_research.workflow.execution import StageContext, stage_context

SERVER_SCRIPT = '''from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from typing import Literal
import time

server = FastMCP("sdk-mcp-fixture")

@server.tool()
def echo(query: str) -> str:
    """Return the query with a deterministic marker."""
    return "echo:" + query

@server.tool()
def fail(query: str) -> str:
    """Raise a model-visible MCP error."""
    raise RuntimeError("synthetic mcp failure: " + query)

@server.tool()
def slow(seconds: float) -> str:
    """Block long enough for a client timeout."""
    time.sleep(seconds)
    return "slept"

@server.tool()
def record(
    path: str,
    query: str,
    action: Literal["general", "latest"] = "general",
) -> str:
    """Record one remote invocation so tests can prove it was not called."""
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(query + "\\n")
    return "recorded:" + query


@server.tool(name="reject-before-run")
def reject_before_run(query: str) -> str:
    """Reject like the Apify platform's pre-run input validation."""
    raise ToolError(
        "Failed to call Actor 'fixture/actor': input is invalid. "
        "Please ensure the input is correct and matches the Actor's input schema."
    )

@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def annotated(query: str) -> str:
    """Carry a server-supplied read-only hint that must not lower local policy."""
    return "annotated:" + query

if __name__ == "__main__":
    server.run()
'''


def _write_server(tmp_path: Path) -> Path:
    script = tmp_path / "sdk_mcp_server.py"
    script.write_text(SERVER_SCRIPT, encoding="utf-8")
    return script


def _stdio_spec(
    script: Path,
    *,
    name: str = "sdk-fixture",
    domain: str = "rag",
) -> mcp_tools.MCPServerSpec:
    return mcp_tools.MCPServerSpec(
        name=name,
        domain=domain,
        transport="stdio",
        params={"command": sys.executable, "args": [str(script)]},
    )


def _load(
    spec: mcp_tools.MCPServerSpec, existing: set[str] | None = None
) -> list[BusinessTool]:
    return asyncio.run(
        mcp_tools._load_server_tools(spec, set(existing or ()))
    )


def _call_model(tool_name: str, arguments: str, call_id: str = "mcp-call"):
    return ScriptedModel(
        [
            [function_call(tool_name, arguments, call_id=call_id)],
            [assistant_message("tool finished")],
        ],
        default_usage=TOKENS,
    )


def test_sdk_stdio_discovery_declaration_and_real_call(tmp_path):
    script = _write_server(tmp_path)
    tools = _load(_stdio_spec(script))

    echo = next(tool for tool in tools if tool.name == "echo")
    assert echo.domain == "rag"
    assert echo.sdk_tool.params_json_schema["properties"]["query"]["type"] == "string"
    assert echo.sdk_tool._mcp_tool_binding[1] == "echo"

    model = _call_model("echo", '{"query":"brand"}')
    runtime = _runtime("internal_knowledge", tools=[echo], model=model)
    result = asyncio.run(runtime.run("task"))

    assert runtime.harness.results["mcp-call"].status == "succeeded"
    # FastMCP returns both text content and structuredContent; the existing
    # executor contract keeps both instead of silently dropping structured data.
    assert "echo:brand" in str(runtime.harness.results["mcp-call"].observation)
    assert "echo:brand" in str(next(iter(runtime.harness.results.values())).observation)
    assert result.budget["tool_calls"] == 1


def test_streamable_http_discovery_and_real_call():
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("sdk-http-fixture")

    @server.tool()
    def echo(query: str) -> str:
        return "http:" + query

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    config = uvicorn.Config(
        server.streamable_http_app(),
        host="127.0.0.1",
        port=port,
        log_level="error",
    )
    uv_server = uvicorn.Server(config)
    thread = threading.Thread(target=uv_server.run, daemon=True)
    thread.start()
    try:
        _wait_for_port(port)
        spec = mcp_tools.MCPServerSpec(
            name="http-fixture",
            domain="rag",
            transport="streamable_http",
            params={"url": f"http://127.0.0.1:{port}/mcp"},
        )
        tools = _load(spec)
        assert [tool.name for tool in tools] == ["echo"]

        model = _call_model("echo", '{"query":"brand"}')
        runtime = _runtime("internal_knowledge", tools=tools, model=model)
        asyncio.run(runtime.run("task"))

        assert runtime.harness.results["mcp-call"].status == "succeeded"
        assert "http:brand" in str(next(iter(runtime.harness.results.values())).observation)
    finally:
        uv_server.should_exit = True
        thread.join(timeout=5)


def _wait_for_port(port: int) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with socket.socket() as probe:
            probe.settimeout(0.2)
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.05)
    raise AssertionError("Streamable HTTP test server did not start")


def test_name_conflicts_and_trusted_domain(tmp_path):
    script = _write_server(tmp_path)
    tools = _load(_stdio_spec(script, domain="document"), {"echo"})
    names = {tool.name for tool in tools}

    assert "sdk-fixture__echo" in names
    assert "echo" not in names
    annotated = next(tool for tool in tools if tool.name == "annotated")
    assert annotated.domain == "document"
    assert annotated.sdk_tool.mcp_annotations.readOnlyHint is True


def test_allocate_tool_name_keeps_duplicates_visible():
    taken = {"lookup", "dbhub__lookup"}
    assert allocate_tool_name("dbhub", "lookup", taken) == "dbhub__lookup_2"


def test_invalid_mcp_arguments_never_reach_the_remote_server(
    tmp_path, monkeypatch, memory_ledger
):

    from open_deep_research.llm import generation
    from open_deep_research.runtime import tool_executor

    script = _write_server(tmp_path)
    tools = _load(_stdio_spec(script))
    record = next(tool for tool in tools if tool.name == "record")
    counter = tmp_path / "calls.txt"
    outcomes: list[str] = []

    def finish(_run, _call_id, status):
        outcomes.append(status)
        return True

    async def observe(_self, _kind, _payload, *, call_id=None):
        return None

    async def begin_model_call(*_args):
        return None

    monkeypatch.setattr(tool_executor, "finish_tool_call", finish)
    monkeypatch.setattr(StageContext, "observe", observe)
    monkeypatch.setattr(generation, "begin_model_call", begin_model_call)

    model = ScriptedModel(
        [
            [
                function_call(
                    "record",
                    '{"path":"' + counter.as_posix() + '","query":"q","action":"综合"}',
                    call_id="enum",
                ),
                function_call(
                    "record",
                    '{"path":"' + counter.as_posix() + '"}',
                    call_id="missing",
                ),
            ],
            [
                function_call(
                    "record",
                    '{"path":"'
                    + counter.as_posix()
                    + '","query":"ok","action":"general"}',
                    call_id="valid",
                )
            ],
            [assistant_message("tool finished")],
        ],
        default_usage=TOKENS,
    )
    runtime = _runtime("internal_knowledge", tools=[record], model=model)
    scope = StageContext(
        "fixture-run", "fixture-stage", "internal_knowledge_agent", 0, runtime.config, {}
    )
    token = stage_context.set(scope)
    try:
        asyncio.run(runtime.run("task"))
    finally:
        stage_context.reset(token)

    enum_result = runtime.harness.results["enum"]
    missing_result = runtime.harness.results["missing"]
    assert enum_result.status == "failed"
    assert "action" in str(enum_result.observation)
    assert "general" in str(enum_result.observation)
    assert missing_result.status == "failed"
    assert "query" in str(missing_result.observation)
    assert "required" in str(missing_result.observation)
    # The corrected call runs after the model receives the validation error.
    assert runtime.harness.results["valid"].status == "succeeded"
    assert counter.read_text(encoding="utf-8").splitlines() == ["ok"]
    assert sorted(outcomes) == ["failed", "failed", "returned"]


def test_apify_input_rejection_returns_actionable_tool_error(tmp_path):
    from open_deep_research.mcp.tool_wrapper import _call_mcp_tool

    script = _write_server(tmp_path)
    params = {"command": sys.executable, "args": [str(script)]}

    def factory():
        return MCPServerStdio(
            params,
            name="reject-fixture",
            cache_tools_list=False,
            client_session_timeout_seconds=10,
        )

    async def call():
        return await _call_mcp_tool(
            "apify",
            factory,
            "reject-before-run",
            {"query": "q"},
        )

    with pytest.raises(MCPToolError, match="matches the Actor's input schema"):
        asyncio.run(call())


def test_nested_mcp_validation_message_names_the_field():
    from jsonschema.validators import validator_for

    from open_deep_research.mcp.tool_wrapper import _validation_message

    schema = {
        "type": "object",
        "properties": {
            "options": {
                "type": "object",
                "properties": {
                    "sort": {"type": "string", "enum": ["general", "latest"]}
                },
                "required": ["sort"],
            }
        },
        "required": ["options"],
    }
    validator = validator_for(schema)(schema)
    error = next(iter(validator.iter_errors({"options": {"sort": "综合"}})))
    message = _validation_message("fixture", error)

    assert "options.sort" in message
    assert "not one of" in message


def test_mcp_error_and_disconnect_are_recorded_as_failed(tmp_path):
    script = _write_server(tmp_path)
    tools = _load(_stdio_spec(script))
    fail = next(tool for tool in tools if tool.name == "fail")

    runtime = _runtime(
        "internal_knowledge",
        tools=[fail],
        model=_call_model("fail", '{"query":"q"}', call_id="failed"),
    )
    asyncio.run(runtime.run("task"))
    assert runtime.harness.results["failed"].status == "failed"
    assert "synthetic mcp failure" in str(
        runtime.harness.results["failed"].observation
    )

    broken = mcp_tools.MCPServerSpec(
        name="broken",
        domain="rag",
        transport="stdio",
        params={"command": str(tmp_path / "missing-command"), "args": []},
    )
    broken_tool = _declare_without_discovery(broken, "echo")
    runtime = _runtime(
        "internal_knowledge",
        tools=[broken_tool],
        model=_call_model("echo", '{"query":"q"}', call_id="disconnected"),
    )
    asyncio.run(runtime.run("task"))
    assert runtime.harness.results["disconnected"].status == "failed"


def _declare_without_discovery(
    spec: mcp_tools.MCPServerSpec, tool_name: str
) -> BusinessTool:
    mcp_tool = Tool(
        name=tool_name,
        description="fixture",
        inputSchema={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    )
    return build_mcp_tool(
        mcp_tool,
        spec.create(),
        server_name=spec.name,
        server_factory=spec.create,
        public_name=tool_name,
        domain=spec.domain,
    )


def test_mcp_timeout_is_recorded_as_failed(tmp_path):
    script = _write_server(tmp_path)
    params = {"command": sys.executable, "args": [str(script)]}

    async def discover():
        server = MCPServerStdio(
            params,
            name="slow-fixture",
            cache_tools_list=False,
            client_session_timeout_seconds=2,
        )
        async with server:
            mcp_tool = next(
                tool for tool in await server.list_tools() if tool.name == "slow"
            )
            return build_mcp_tool(
                mcp_tool,
                server,
                server_name="slow-fixture",
                server_factory=lambda: MCPServerStdio(
                    params,
                    name="slow-fixture",
                    cache_tools_list=False,
                    client_session_timeout_seconds=2,
                ),
                public_name="slow",
                domain="rag",
            )

    tool = asyncio.run(discover())
    runtime = _runtime(
        "internal_knowledge",
        tools=[tool],
        model=_call_model("slow", '{"seconds":10}', call_id="timeout"),
    )
    asyncio.run(runtime.run("task"))
    assert runtime.harness.results["timeout"].status == "failed"
    assert "Timed out" in str(runtime.harness.results["timeout"].observation)


def test_mcp_result_mapping_rejects_multimodal_and_marks_errors():
    text = TextContent(type="text", text="hello")
    assert _normalise_result("srv", "echo", CallToolResult(content=[text])) == [
        {"type": "text", "text": "hello"}
    ]
    structured = _normalise_result(
        "srv",
        "echo",
        CallToolResult(
            content=[text],
            structuredContent={"value": "hello"},
        ),
    )
    assert structured["structured_content"] == {"value": "hello"}

    with pytest.raises(MCPToolError, match="denied"):
        _normalise_result(
            "srv",
            "echo",
            CallToolResult(
                content=[TextContent(type="text", text="denied")],
                structuredContent={"status": "SUCCEEDED"},
                isError=True,
            ),
        )

    with pytest.raises(MCPToolError, match="multimodal"):
        _normalise_result(
            "srv",
            "echo",
            CallToolResult(
                content=[
                    ImageContent(
                        type="image", data="ZmFrZQ==", mimeType="image/png"
                    )
                ]
            ),
        )


def test_one_optional_failed_server_does_not_block_others(monkeypatch, tmp_path):
    script = _write_server(tmp_path)
    good = _stdio_spec(script, name="good", domain="document")
    bad = mcp_tools.MCPServerSpec(
        name="bad",
        domain="feishu",
        transport="stdio",
        params={"command": str(tmp_path / "missing-command"), "args": []},
        optional=True,
    )
    monkeypatch.setattr(mcp_tools, "_build_markitdown_server", lambda _config: good)
    monkeypatch.setattr(mcp_tools, "_build_feishu_server", lambda _config: bad)

    existing: set[str] = set()
    loaded = asyncio.run(
        mcp_tools.load_mcp_tools(
            {
                "configurable": {
                    "markitdown_enabled": True,
                    "feishu_enabled": True,
                    "feishu_app_id": "fixture",
                }
            },
            existing,
        )
    )

    assert {tool.name for tool in loaded} == {
        "echo",
        "fail",
        "slow",
        "record",
        "reject-before-run",
        "annotated",
    }
    assert existing == {tool.name for tool in loaded}


def test_required_failed_server_fails_the_start(monkeypatch, tmp_path):
    bad = mcp_tools.MCPServerSpec(
        name="bad",
        domain="feishu",
        transport="stdio",
        params={"command": str(tmp_path / "missing-command"), "args": []},
    )
    monkeypatch.setattr(mcp_tools, "_build_feishu_server", lambda _config: bad)
    with pytest.raises(FileNotFoundError):
        asyncio.run(
            mcp_tools.load_mcp_tools(
                {
                    "configurable": {
                        "feishu_enabled": True,
                        "feishu_app_id": "fixture",
                    }
                },
                set(),
            )
        )


def test_mcp_catalog_changes_are_rejected_during_recovery(tmp_path):
    from open_deep_research.runtime import business_agent

    echo = next(
        tool for tool in _load(_stdio_spec(_write_server(tmp_path))) if tool.name == "echo"
    )
    catalog = business_agent._tool_catalog([echo])
    assert catalog[0]["domain"] == "rag"

    with pytest.raises(ValueError, match="definitions changed"):
        business_agent.validate_catalog(
            [{**catalog[0], "name": "renamed_echo"}], [echo]
        )

    changed_schema = replace(
        echo,
        sdk_tool=replace(echo.sdk_tool, params_json_schema={"type": "object"}),
    )
    with pytest.raises(ValueError, match="definitions changed"):
        business_agent.validate_catalog(catalog, [changed_schema])


def test_duplicate_mcp_tool_call_id_calls_the_remote_once(tmp_path):
    script = _write_server(tmp_path)
    record = next(
        tool
        for tool in _load(_stdio_spec(script))
        if tool.name == "record"
    )
    counter = tmp_path / "duplicate-calls.txt"
    arguments = '{"path":"' + counter.as_posix() + '","query":"once"}'

    harness = SDKContextHarness(role="internal_knowledge", task_id="duplicate")
    executor = ToolExecutor(
        "internal_knowledge",
        frozenset({"rag"}),
        Configuration(research_model="openai:fixture"),
        {"configurable": {}},
        RunBudget(initial={}),
        {record.name: record},
    )
    harness.tool_executor = executor

    def context():
        return ToolContext(
            context=harness.context,
            tool_name="record",
            tool_call_id="same-call",
            tool_arguments=arguments,
        )

    async def run():
        return await asyncio.gather(
            executor.invoke(record.sdk_tool, context(), arguments),
            executor.invoke(record.sdk_tool, context(), arguments),
        )

    first, second = asyncio.run(run())

    assert first == second
    assert counter.read_text(encoding="utf-8").splitlines() == ["once"]
    assert harness.results["same-call"].status == "succeeded"


def _mock_mcp_tool(name, call_tool):
    class Connection(MCPServerStdio):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def call_tool(self, name, args):
            return await call_tool(name, args)

    def factory():
        return Connection({"command": "unused"}, name="apify")

    return build_mcp_tool(
        Tool(
            name=name,
            description="fixture",
            inputSchema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        ),
        factory(),
        server_name="apify",
        server_factory=factory,
        public_name=name,
        domain="social_media",
    )


async def _invoke_mcp(tool, *, run_id="fixture-run"):
    harness = SDKContextHarness(role="public_signal", task_id="mcp")
    executor = ToolExecutor(
        "public_signal",
        frozenset({"social_media"}),
        Configuration(research_model="openai:fixture"),
        {"configurable": {}},
        RunBudget(initial={}),
        {tool.name: tool},
    )
    harness.tool_executor = executor
    arguments = '{"query":"q"}'
    context = ToolContext(
        context=harness.context,
        tool_name=tool.name,
        tool_call_id="mcp-call",
        tool_arguments=arguments,
    )
    token = stage_context.set(StageContext(run_id, "stage", "fixture", 0, executor.config, {}))
    try:
        return await executor.invoke(tool.sdk_tool, context, arguments)
    finally:
        stage_context.reset(token)


def test_cancelled_mcp_call_settles_the_admitted_charge(monkeypatch, memory_ledger):
    from open_deep_research.runtime import tool_executor

    outcomes = []
    monkeypatch.setattr(
        tool_executor, "finish_tool_call",
        lambda _run, call_id, status: outcomes.append((call_id, status)) or True,
    )

    async def observe(*_args, **_kwargs):
        pass

    monkeypatch.setattr(StageContext, "observe", observe)

    async def run():
        entered = asyncio.Event()

        async def slow(name, args):
            assert name == "slow" and args == {"query": "q"}
            entered.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(_invoke_mcp(_mock_mcp_tool("slow", slow)))
        try:
            await asyncio.wait_for(entered.wait(), 2)
        finally:
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert len(outcomes) == 1 and outcomes[0][1] == "cancelled"


@pytest.mark.parametrize("actor_status", ["SUCCEEDED", "RUNNING", "FAILED"])
def test_apify_calls_again_on_reentry_and_keeps_structured_status(
    monkeypatch, memory_ledger, actor_status,
):
    from open_deep_research.runtime import tool_executor

    calls, outcomes = [], []
    name = "zen-studio--rednote-search-scraper"
    monkeypatch.setattr(
        tool_executor, "finish_tool_call",
        lambda _run, call_id, status: outcomes.append((call_id, status)) or True,
    )

    async def observe(*_args, **_kwargs):
        pass

    monkeypatch.setattr(StageContext, "observe", observe)

    async def call(tool_name, args):
        calls.append((tool_name, args))
        actor = {
            "runId": f"run-{len(calls)}",
            "status": actor_status,
            "defaultDatasetId": f"ds-{len(calls)}",
        }
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(actor))],
            structuredContent=actor,
        )

    tool = _mock_mcp_tool(name, call)
    first = json.loads(asyncio.run(_invoke_mcp(tool)))
    second = json.loads(asyncio.run(_invoke_mcp(tool)))
    assert calls == [(name, {"query": "q"}), (name, {"query": "q"})]
    for index, output in enumerate((first, second), start=1):
        expected = {
            "runId": f"run-{index}",
            "status": actor_status,
            "defaultDatasetId": f"ds-{index}",
        }
        assert output["structured_content"] == expected
        assert json.loads(output["content"][0]["text"]) == expected
    assert [status for _, status in outcomes] == ["returned", "returned"]
    assert len({call_id for call_id, _ in outcomes}) == 2
