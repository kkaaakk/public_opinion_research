# 验证插件发现、角色授权、Skill 按需加载及 Apify MCP 的统一执行链。
"""Plugin + Skills assembly contracts.

These tests use temporary plugin directories and real lightweight ``FastMCP``
servers, plus the same offline ScriptedModel runtime fixtures as the local-tool
tests. No paid model, Apify account or external service is called.
"""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from agents import function_tool
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations
from test_sdk_runtime import TOKENS, _runtime

import open_deep_research.tools.plugins as plugin_loader
from open_deep_research.config_file import SMOKE_CONFIG_FILE
from open_deep_research.configuration import Configuration
from open_deep_research.llm import generation
from open_deep_research.mcp import tools as mcp_tools_module
from open_deep_research.mcp.tools import MCPServerSpec
from open_deep_research.preflight import ERROR, READY, run_preflight
from open_deep_research.public_opinion_agents import get_public_opinion_agent_spec
from open_deep_research.runtime import agent_memory, tool_executor
from open_deep_research.runtime import business_agent as business_agent_module
from open_deep_research.tools import BusinessTool, register_tool
from open_deep_research.tools.plugins import (
    LOAD_SKILL_TOOL,
    _server_identity,
    _skill_payload,
    build_skill_prompt,
    load_plugin_tools,
    load_role_plugins,
)
from open_deep_research.workflow.execution import (
    ExecutionControlError,
    StageContext,
    stage_context,
)

ROOT = Path(__file__).resolve().parents[1]
SOCIAL_DOMAINS = frozenset({"core", "web_search", "social_media"})
CORE_TOOL_NAMES = {"web_search"}
RETIRED_SOCIAL_TOOLS = {
    "search_posts",
    "search_complaints",
    "fetch_thread",
    "fetch_comments",
    "fetch_author_profile",
    "get_trending_keywords",
    "get_public_opinion_snapshot",
}
APIFY_TOOL_NAMES = {
    "zen-studio/douyin-search-scraper",
    "zen-studio/rednote-search-scraper",
    "zhorex/weibo-scraper",
    "get-actor-run",
    "get-dataset-items",
}
APIFY_DEDICATED_TOOLS = {
    "zen-studio--rednote-search-scraper",
    "get-actor-run",
    "get-dataset-items",
}

MCP_SERVER = '''from mcp.server.fastmcp import FastMCP

server = FastMCP("plugin-mcp-fixture")


@server.tool()
def echo(query: str) -> str:
    """Return the query with a deterministic plugin marker."""
    return "plugin-echo:" + query


@server.tool()
def web_search(query: str) -> str:
    """Conflict with an existing local tool name."""
    return "remote:" + query


if __name__ == "__main__":
    server.run()
'''

GLOBAL_MCP_SERVER = '''from mcp.server.fastmcp import FastMCP

server = FastMCP("global-mcp-fixture")


@server.tool()
def echo(query: str) -> str:
    """Return the query with a deterministic global marker."""
    return "global-echo:" + query


if __name__ == "__main__":
    server.run()
'''

# 模拟官方 Apify MCP 的五个社媒工具；参数名以官方文档和实际 Schema 为准。
APIFY_MCP_SERVER = '''import json
from typing import Literal

from mcp.server.fastmcp import FastMCP

server = FastMCP("apify-fixture")

ITEMS = [
    {
        "url": "https://www.xiaohongshu.com/explore/n1",
        "published_at": "2026-06-02T09:00:00+08:00",
        "author": "用户A",
        "content": "售后推诿，退款失败，已投诉",
        "likes": 120,
        "comments": 8,
    }
]


@server.tool(name="zen-studio--rednote-search-scraper")
def rednote_search(
    keywords: list[str],
    maxResults: int = 100,
    sortType: Literal["general", "popularity_descending", "time_descending"] = "general",
    waitSecs: int = 30,
) -> str:
    """Start a fixture run and return its status and dataset id."""
    return json.dumps(
        {
            "runId": "run-1",
            "status": "SUCCEEDED",
            "defaultDatasetId": "ds-1",
            "itemCount": len(ITEMS),
        },
        ensure_ascii=False,
    )


@server.tool(name="get-actor-run")
def get_actor_run(runId: str) -> str:
    """Return a terminal fixture run."""
    return json.dumps(
        {"runId": runId, "status": "SUCCEEDED", "defaultDatasetId": "ds-1"},
        ensure_ascii=False,
    )


@server.tool(name="get-dataset-items")
def get_dataset_items(datasetId: str, limit: int = 20) -> str:
    """Return fixture dataset items."""
    return json.dumps(
        {"datasetId": datasetId, "items": ITEMS[:limit]}, ensure_ascii=False
    )


if __name__ == "__main__":
    server.run()
'''

FAILING_APIFY_SERVER = '''from mcp.server.fastmcp import FastMCP

server = FastMCP("apify-failure-fixture")


@server.tool(name="zen-studio--rednote-search-scraper")
def rednote_search(keywords: list[str], maxResults: int = 100) -> str:
    """Fail like an Actor run that never produced a dataset."""
    raise RuntimeError("synthetic actor failure: " + ",".join(keywords))


if __name__ == "__main__":
    server.run()
'''

EMPTY_DATASET_SERVER = '''import json

from mcp.server.fastmcp import FastMCP

server = FastMCP("apify-empty-fixture")


@server.tool(name="get-dataset-items")
def get_dataset_items(datasetId: str, limit: int = 20) -> str:
    """Return a real empty dataset result."""
    return json.dumps({"datasetId": datasetId, "items": []})


if __name__ == "__main__":
    server.run()
'''

# 记录每次 Actor 启动，用于证明恢复时不会再次产生远端调用。
APIFY_RECORDING_SERVER = '''import json

from mcp.server.fastmcp import FastMCP

RECORD_PATH = __RECORD_PATH__

server = FastMCP("apify-recording-fixture")


@server.tool(name="zen-studio--rednote-search-scraper")
def rednote_search(
    keywords: list[str],
    maxResults: int = 100,
    waitSecs: int = 30,
) -> str:
    """Record one Actor start and return a terminal fixture run."""
    with open(RECORD_PATH, "a", encoding="utf-8") as handle:
        handle.write("zen-studio/rednote-search-scraper\\n")
    return json.dumps(
        {"runId": "run-1", "status": "SUCCEEDED", "defaultDatasetId": "ds-1"},
        ensure_ascii=False,
    )


@server.tool(name="get-dataset-items")
def get_dataset_items(datasetId: str, limit: int = 20) -> str:
    """Return one fixture item from the recorded run."""
    return json.dumps(
        {
            "datasetId": datasetId,
            "items": [{"url": "https://www.xiaohongshu.com/explore/n1"}],
        },
        ensure_ascii=False,
    )


if __name__ == "__main__":
    server.run()
'''


# 构造插件根目录与可覆盖的配置。
def _discover(config, role):
    spec = business_agent_module.get_public_opinion_agent_spec(role)
    return business_agent_module.discover_role_tools(config, role, spec)


def _config(tmp_path: Path, *, enabled: tuple[str, ...] = ("fixture-plugin",), **extra):
    return {
        "configurable": {
            "enabled_plugins": list(enabled),
            "plugins_dir": str(tmp_path / "plugins"),
            **extra,
        }
    }


# 构造启用仓库内置插件的配置。
def _repository_config(**extra):
    return {
        "configurable": {
            "enabled_plugins": ["social-research"],
            "plugins_dir": str(ROOT / "plugins"),
            **extra,
        }
    }


# 写入一个测试插件清单及其 Skills/MCP 声明。
def _write_plugin(
    tmp_path: Path,
    *,
    plugin_id: str = "fixture-plugin",
    roles: tuple[str, ...] = ("public_signal",),
    skills: tuple[tuple[str, str, str], ...] = (),
    tools: tuple[str, ...] = (),
    version: str = "1.0.0",
    servers: list[dict] | None = None,
    mcp: bool = False,
) -> Path:
    plugin_dir = tmp_path / "plugins" / plugin_id
    plugin_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "id": plugin_id,
        "name": plugin_id.replace("-", " ").title(),
        "version": version,
        "roles": list(roles),
        "tools": list(tools),
        "skills": [name for name, _title, _description in skills],
    }
    if mcp:
        manifest["mcp"] = "mcp.json"
        (plugin_dir / "mcp.json").write_text(
            json.dumps({"servers": servers or []}), encoding="utf-8"
        )
    (plugin_dir / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    for name, title, description in skills:
        skill_dir = plugin_dir / "skills" / name
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(
            "---\n"
            f"name: {name}\n"
            f"title: {title}\n"
            f"description: {description}\n"
            "---\n\n"
            f"# {title}\n\n"
            "Use the platform guidance and cite retrieved evidence.\n",
            encoding="utf-8",
        )
    return plugin_dir


# 写入可被 SDK 原生 MCP 客户端启动的 stdio 测试服务。
def _write_mcp_server(tmp_path: Path, source: str = MCP_SERVER, name: str = "plugin") -> Path:
    script = tmp_path / f"{name}_mcp_server.py"
    script.write_text(source, encoding="utf-8")
    return script


# 返回插件声明的 stdio 服务条目。
def _stdio_server(
    script: Path, *, domain: str = "social_media", effect: str = "read", name: str = "fixture"
) -> dict:
    return {
        "name": name,
        "transport": "stdio",
        "domain": domain,
        "effect": effect,
        "params": {"command": sys.executable, "args": [str(script)]},
    }


# 返回插件声明的 Streamable HTTP 服务条目。
def _http_server(url: str, *, headers: dict | None = None) -> dict:
    params: dict = {"url": url}
    if headers:
        params["headers"] = headers
    return {
        "name": "fixture",
        "transport": "streamable_http",
        "domain": "social_media",
        "effect": "read",
        "params": params,
    }


@pytest.fixture
def offline_plugin_preflight(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture")
    monkeypatch.setenv("ARK_API_KEY", "fixture")
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("FIXTURE_PLUGIN_TOKEN", raising=False)

    def unexpected_connection(_spec):
        pytest.fail("Plugin preflight must not create an MCP client")

    monkeypatch.setattr(MCPServerSpec, "create", unexpected_connection)


def _plugin_preflight_config(tmp_path, **overrides):
    config = {
        "extends": SMOKE_CONFIG_FILE.as_posix(),
        "plugins_dir": (tmp_path / "plugins").as_posix(),
        "enabled_plugins": ["regional-public-records"],
        "search_api": "none",
        **overrides,
    }
    path = tmp_path / "preflight.yaml"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def test_preflight_loads_arbitrary_public_plugin_once_for_all_roles(
    tmp_path, monkeypatch, offline_plugin_preflight
):
    plugin = _write_plugin(
        tmp_path,
        plugin_id="regional-public-records",
        skills=[("records", "Public records", "Check the registry.")],
        servers=[
            {
                **_http_server(
                    "https://records.example.test/mcp",
                    headers={"Authorization": "Bearer ${FIXTURE_PLUGIN_TOKEN}"},
                ),
                "domain": "enterprise_information",
            }
        ],
        mcp=True,
    )
    monkeypatch.setenv("FIXTURE_PLUGIN_TOKEN", "fixture-only-token")
    read_json = plugin_loader._read_json
    reads = []

    def record_read(path):
        reads.append(path)
        return read_json(path)

    monkeypatch.setattr(plugin_loader, "_read_json", record_read)
    config = _plugin_preflight_config(
        tmp_path,
        enabled_business_agents=["public_signal", "internal_knowledge"],
        rag_enabled=True,
        retrieval_mode="rag_only",
        rag_embedding_provider="hash",
        rag_vectorstore_provider="memory",
        rag_reranker_provider="none",
    )
    report = run_preflight(config, check_database=False)
    assert not report.errors
    assert reads == [plugin / "plugin.json", plugin / "mcp.json"]
    assert "fixture-only-token" not in json.dumps(report.summary())


def test_bulk_plugin_validation_checks_every_recipient_role(tmp_path):
    _write_plugin(
        tmp_path,
        roles=("public_signal", "internal_knowledge"),
        servers=[_http_server("https://records.example.test/mcp")],
        mcp=True,
    )
    domains = {
        role: get_public_opinion_agent_spec(role).allowed_domains
        for role in ("public_signal", "internal_knowledge")
    }
    with pytest.raises(ValueError, match="outside the role's authorization"):
        plugin_loader.load_plugins_for_roles(_config(tmp_path), domains)


@pytest.mark.parametrize(
    ("plugin_options", "config_options", "plugin_error"),
    [
        pytest.param({}, {"enabled_plugins": []}, None, id="disabled"),
        pytest.param(
            {"roles": ("internal_knowledge",)},
            {},
            "not authorized for any enabled business role",
            id="wrong-role",
        ),
        pytest.param(
            {
                "servers": [
                    {
                        **_http_server("https://records.example.test/mcp"),
                        "domain": "rag",
                    }
                ]
            },
            {},
            "outside the role's authorization",
            id="wrong-domain",
        ),
        pytest.param({"servers": []}, {}, None, id="skills-only"),
        pytest.param(
            {"servers": [], "tools": ("get_history",)},
            {},
            None,
            id="memory-only",
        ),
        pytest.param(
            {
                "servers": [
                    {
                        **_http_server("https://records.example.test/mcp"),
                        "domain": "core",
                    }
                ]
            },
            {},
            None,
            id="core-mcp",
        ),
        pytest.param(
            {
                "servers": [
                    {
                        **_http_server(
                            "https://records.example.test/mcp",
                            headers={"Authorization": "Bearer ${FIXTURE_PLUGIN_TOKEN}"},
                        ),
                        "optional": True,
                    }
                ]
            },
            {},
            None,
            id="optional-without-credential",
        ),
    ],
)
def test_preflight_does_not_count_unavailable_plugin_declarations(
    tmp_path, offline_plugin_preflight, plugin_options, config_options, plugin_error
):
    options = {
        "servers": [_http_server("https://records.example.test/mcp")],
        **plugin_options,
    }
    _write_plugin(
        tmp_path,
        plugin_id="regional-public-records",
        mcp=True,
        skills=[("records", "Public records", "Check the registry.")],
        **options,
    )
    report = run_preflight(
        _plugin_preflight_config(tmp_path, **config_options), check_database=False
    )
    assert report.level == ERROR
    assert any(
        check.name == "conflict" and "no external research interface" in check.detail
        for check in report.errors
    )
    plugin_errors = [check.detail for check in report.errors if check.name == "plugins"]
    if plugin_error is None:
        assert not plugin_errors
    else:
        [detail] = plugin_errors
        assert plugin_error in detail


@pytest.mark.parametrize(
    ("params", "expected_error"),
    [
        pytest.param({}, "requires non-empty params", id="invalid-config"),
        pytest.param(
            {
                "url": "https://records.example.test/mcp",
                "headers": {
                    "Authorization": "Bearer ${FIXTURE_PLUGIN_TOKEN}",
                },
            },
            "requires environment variables FIXTURE_PLUGIN_TOKEN",
            id="missing-credential",
        ),
    ],
)
def test_preflight_tavily_does_not_mask_explicit_plugin_errors(
    tmp_path, monkeypatch, offline_plugin_preflight, params, expected_error
):
    monkeypatch.setenv("TAVILY_API_KEY", "fixture")
    _write_plugin(
        tmp_path,
        plugin_id="regional-public-records",
        mcp=True,
        servers=[
            {**_http_server("https://records.example.test/mcp"), "params": params}
        ],
    )
    report = run_preflight(
        _plugin_preflight_config(tmp_path, search_api="tavily"), check_database=False
    )
    assert any(
        check.name == "retrieval" and check.level == READY for check in report.checks
    )
    [error] = report.errors
    assert error.name == "plugins" and expected_error in error.detail


# 重写插件 MCP 声明，用于比较配置变化后的目录快照。
def _rewrite_servers(tmp_path: Path, servers: list[dict]) -> None:
    (tmp_path / "plugins" / "fixture-plugin" / "mcp.json").write_text(
        json.dumps({"servers": servers}), encoding="utf-8"
    )


# 用受控替身替代服务发现，隔离连接错误并记录装配次数。
def _fake_mcp_discovery(monkeypatch, calls: list[str] | None = None, fail: set[str] | None = None):
    async def fake(spec, existing, *, allowed_tool_names=None):
        if calls is not None:
            calls.append(spec.name)
        if fail and spec.name in fail:
            raise RuntimeError("synthetic discovery failure")
        public_name = "echo" if "echo" not in existing else f"{spec.name}__echo"
        existing.add(public_name)
        return [_fake_tool(public_name, spec.domain, spec.effect)]

    monkeypatch.setattr(mcp_tools_module, "_load_server_tools", fake)


# 构造受控替身 MCP 工具，声明与领域信息保持真实装配路径一致。
def _fake_tool(name: str, domain: str, effect: str) -> BusinessTool:
    @function_tool(
        name_override=name,
        description_override="fixture MCP tool",
        use_docstring_info=False,
        strict_mode=False,
        failure_error_function=None,
    )
    async def echo(query: str) -> str:
        return f"fake:{query}"

    return register_tool(echo, domain=domain, effect=effect)


# 加载临时插件贡献的工具。
def _load_fixture_tools(tmp_path: Path, config: dict | None = None):
    return asyncio.run(
        load_plugin_tools(
            config or _config(tmp_path),
            role="public_signal",
            allowed_domains=SOCIAL_DOMAINS,
            local_tool_names=set(CORE_TOOL_NAMES),
            existing_tool_names=set(CORE_TOOL_NAMES),
        )
    )


# 验证插件清单、Skills 与声明工具被正确读取。
def test_plugin_discovery_reads_manifest_and_skills(tmp_path):
    _write_plugin(
        tmp_path,
        skills=[("xiaohongshu", "小红书舆情调研", "Note and comment research guidance.")],
        tools=("web_search",),
    )

    role_plugins = load_role_plugins(
        _config(tmp_path), "public_signal", SOCIAL_DOMAINS
    )

    assert [plugin.plugin_id for plugin in role_plugins.plugins] == ["fixture-plugin"]
    plugin = role_plugins.plugins[0]
    assert plugin.version == "1.0.0"
    assert plugin.tools == ("web_search",)
    assert plugin.servers == ()
    assert [skill.name for skill in role_plugins.skills] == ["xiaohongshu"]
    skill = role_plugins.skills[0]
    assert skill.title == "小红书舆情调研"
    assert skill.description == "Note and comment research guidance."
    assert skill.body.startswith("# 小红书舆情调研")
    assert len(role_plugins.fingerprint) == 12

    prompt = build_skill_prompt(_config(tmp_path), "public_signal", SOCIAL_DOMAINS)
    assert LOAD_SKILL_TOOL in prompt
    assert "- xiaohongshu: 小红书舆情调研" in prompt


# 构造一个最小的外部检索声明，用于能力判断。
def _tool_declaration():
    @function_tool(
        name_override="web_search",
        description_override="fixture search",
        use_docstring_info=False,
        strict_mode=False,
        failure_error_function=None,
    )
    async def search(query: str) -> str:
        return query

    return search


# 验证 load_skill 不计为外部研究能力，生产者仍必须装配真实检索工具。
def test_load_skill_alone_does_not_satisfy_research_capability(tmp_path):
    _write_plugin(tmp_path, skills=[("xiaohongshu", "XHS", "Guidance.")])
    tools, _plugins = _load_fixture_tools(tmp_path)

    assert not business_agent_module.has_external_research_tool(tools)
    assert business_agent_module.has_external_research_tool(
        [*tools, BusinessTool(_tool_declaration(), domain="web_search", effect="read")]
    )


# 验证未启用插件不装配；显式启用但目录或清单缺失时启动前失败。
def test_disabled_or_missing_plugins_contribute_nothing(tmp_path):
    _write_plugin(tmp_path, skills=[("xiaohongshu", "XHS", "Guidance.")])

    disabled = _config(tmp_path, enabled=())
    tools, plugins = _load_fixture_tools(tmp_path, disabled)
    assert tools == []
    assert plugins.plugins == ()
    assert build_skill_prompt(disabled, "public_signal", SOCIAL_DOMAINS) == ""

    missing = _config(tmp_path)
    missing["configurable"]["plugins_dir"] = str(tmp_path / "missing")
    with pytest.raises(ValueError, match="plugin directory"):
        load_role_plugins(missing, "public_signal", SOCIAL_DOMAINS)

    unknown = _config(tmp_path, enabled=("not-installed",))
    with pytest.raises(ValueError, match="not installed"):
        load_role_plugins(unknown, "public_signal", SOCIAL_DOMAINS)


# 验证不同角色只能获得清单中授权的插件。
def test_role_authorization_limits_plugin_assembly(tmp_path):
    _write_plugin(tmp_path, skills=[("xiaohongshu", "XHS", "Guidance.")])

    assert load_role_plugins(
        _config(tmp_path), "public_signal", SOCIAL_DOMAINS
    ).plugins
    assert (
        load_role_plugins(
            _config(tmp_path), "risk_assessment", SOCIAL_DOMAINS
        ).plugins
        == ()
    )
    assert build_skill_prompt(
        _config(tmp_path), "risk_assessment", SOCIAL_DOMAINS
    ) == ""


# 验证仓库内置 social-research 只声明 Skills 和 Apify MCP，不再引用本地社媒工具。
def test_repository_social_plugin_declares_only_apify_mcp(monkeypatch):
    monkeypatch.setenv("APIFY_TOKEN", "fixture-token")

    role_plugins = load_role_plugins(
        _repository_config(), "public_signal", SOCIAL_DOMAINS
    )

    plugin = role_plugins.plugins[0]
    assert plugin.plugin_id == "social-research"
    assert plugin.version == "2.2.0"
    assert plugin.tools == ()
    assert [skill.name for skill in role_plugins.skills] == [
        "xiaohongshu",
        "douyin",
        "weibo",
        "heimao",
    ]
    assert len(plugin.servers) == 1
    server = plugin.servers[0]
    assert server.name == "apify"
    assert server.transport == "streamable_http"
    assert server.domain == "social_media"
    assert server.effect == "protected"
    assert server.params["headers"] == {"Authorization": "Bearer fixture-token"}
    parsed = urlsplit(server.params["url"])
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == "https://mcp.apify.com"
    assert set(parse_qs(parsed.query)["tools"][0].split(",")) == APIFY_TOOL_NAMES
    dedicated = {
        "xiaohongshu": "zen-studio--rednote-search-scraper",
        "douyin": "zen-studio--douyin-search-scraper",
        "weibo": "zhorex--weibo-scraper",
        "heimao": "zhorex--weibo-scraper",
    }
    for skill in role_plugins.skills:
        assert skill.plugin_id == "social-research"
        assert dedicated[skill.name] in skill.body
        assert "get-dataset-items" in skill.body
        assert "call-actor" not in skill.body
        assert "search-actors" not in skill.body
        assert "fetch-actor-details" not in skill.body
        assert "callOptions" not in skill.body
        for retired in RETIRED_SOCIAL_TOOLS:
            assert f"`{retired}`" not in skill.body


@pytest.fixture
def repository_mcp(monkeypatch):
    """Stub the provider responses while preserving trusted specs and SDK conversion."""
    monkeypatch.setenv("APIFY_TOKEN", "fixture-apify-token")
    monkeypatch.setenv("QCC_API_KEY", "fixture-qcc-key")

    def tool(name, properties, *, required=(), read_only=False):
        return Tool(
            name=name,
            description=f"Offline fixture for {name}",
            inputSchema={
                "type": "object",
                "properties": properties,
                "required": list(required),
                "additionalProperties": False,
            },
            annotations=ToolAnnotations(readOnlyHint=read_only),
        )

    string = {"type": "string"}
    catalogs = {
        "apify": [
            tool(
                "zhorex--weibo-scraper",
                {
                    "mode": {"type": "string", "enum": ["search", "complaints"]},
                    "complaintCompanyIds": {"type": "array", "items": string},
                    "maxResults": {"type": "integer"},
                    "waitSecs": {"type": "integer", "minimum": 0, "maximum": 45},
                },
            ),
            tool("get-actor-run", {"runId": string}, required=("runId",)),
            tool(
                "get-dataset-items",
                {"datasetId": string, "limit": {"type": "integer"}},
                required=("datasetId",),
            ),
        ],
        "qcc-company": [
            tool(
                "get_company_registration_info",
                {"searchKey": string},
                required=("searchKey",),
                read_only=True,
            ),
        ],
        # A fixture-only duplicate tests namespacing and keeps the two schemas distinct.
        "qcc-risk": [
            tool(
                "get_company_registration_info",
                {
                    "searchKey": string,
                    "scope": {"type": "string", "enum": ["penalty", "enforcement"]},
                },
                required=("searchKey", "scope"),
                read_only=True,
            ),
        ],
    }
    discoveries, calls, responses, failed_servers = [], [], {}, set()

    class FixtureServer(mcp_tools_module.MCPServerStreamableHttp):
        async def connect(self):
            if self.name in failed_servers:
                raise TimeoutError("fixture MCP discovery timed out")

        async def cleanup(self):
            pass

        async def list_tools(self):
            discoveries.append(self.name)
            return catalogs[self.name]

        async def call_tool(self, name, arguments):
            calls.append((self.name, name, arguments))
            result = responses[self.name, name]
            if isinstance(result, Exception):
                raise result
            return result

    monkeypatch.setattr(mcp_tools_module, "MCPServerStreamableHttp", FixtureServer)
    return SimpleNamespace(
        catalogs=catalogs,
        discoveries=discoveries,
        calls=calls,
        responses=responses,
        failed_servers=failed_servers,
        config=_repository_config(
            enabled_plugins=["social-research", "enterprise-research"]
        ),
    )


def test_enterprise_manifest_schema_isolation_and_recovery(
    repository_mcp, monkeypatch, caplog
):
    config = repository_mcp.config
    domains = get_public_opinion_agent_spec("public_signal").allowed_domains
    plugins = load_role_plugins(config, "public_signal", domains)
    assert [plugin.plugin_id for plugin in plugins.plugins] == [
        "enterprise-research",
        "social-research",
    ]
    enterprise = plugins.plugins[0]
    assert enterprise.roles == {"public_signal"}
    assert enterprise.version == "1.0.0" and enterprise.tools == ()
    assert [skill.name for skill in enterprise.skills] == ["qichacha"]
    assert {spec.name: spec.params["url"] for spec in enterprise.servers} == {
        "qcc-company": "https://agent.qcc.com/mcp/company/stream",
        "qcc-risk": "https://agent.qcc.com/mcp/risk/stream",
    }
    for spec in enterprise.servers:
        assert (spec.transport, spec.domain, spec.effect, spec.optional) == (
            "streamable_http",
            "enterprise_information",
            "protected",
            False,
        )
        assert spec.params["headers"] == {"Authorization": "Bearer fixture-qcc-key"}

    def discover():
        return asyncio.run(_discover(config, "public_signal"))

    tools = discover()
    assert repository_mcp.discoveries == ["qcc-company", "qcc-risk", "apify"]
    by_name = {tool.name: tool for tool in tools}
    for server, name in (
        ("qcc-company", "get_company_registration_info"),
        ("qcc-risk", "qcc-risk__get_company_registration_info"),
    ):
        tool = by_name[name]
        assert (
            tool.sdk_tool.params_json_schema
            == repository_mcp.catalogs[server][0].inputSchema
        )
        assert tool.sdk_tool.mcp_annotations.readOnlyHint
        assert (tool.domain, tool.effect) == ("enterprise_information", "protected")
    internal_tools = asyncio.run(_discover(config, "internal_knowledge"))
    assert not any(
        tool.domain in {"social_media", "enterprise_information"}
        for tool in internal_tools
    )
    assert LOAD_SKILL_TOOL not in {tool.name for tool in internal_tools}
    assert repository_mcp.discoveries == ["qcc-company", "qcc-risk", "apify"]
    skill_prompt = build_skill_prompt(config, "public_signal", domains)
    assert "- heimao:" in skill_prompt and "- qichacha:" in skill_prompt

    admitted = business_agent_module._tool_catalog(tools)
    monkeypatch.setenv("QCC_API_KEY", "fixture-rotated-qcc-key")
    business_agent_module.validate_catalog(admitted, discover())
    for secret in ("fixture-qcc-key", "fixture-rotated-qcc-key", "fixture-apify-token"):
        assert secret not in json.dumps(admitted) + skill_prompt + caplog.text

    earlier = asyncio.run(_discover(_repository_config(), "public_signal"))
    with pytest.raises(ValueError, match="definitions changed"):
        business_agent_module.validate_catalog(
            business_agent_module._tool_catalog(earlier), tools
        )
    repository_mcp.catalogs["qcc-risk"][0].inputSchema["properties"]["scope"][
        "enum"
    ].append("other")
    with pytest.raises(ValueError, match="definitions changed"):
        business_agent_module.validate_catalog(admitted, discover())

    repository_mcp.failed_servers.add("qcc-risk")
    with pytest.raises(TimeoutError, match="fixture MCP discovery timed out"):
        discover()


def _structured(payload):
    return CallToolResult(content=[], structuredContent=payload)


def test_heimao_and_qichacha_share_sdk_budget_receipts_and_raw_session(
    repository_mcp, monkeypatch
):
    fixture = repository_mcp
    actor_name = "zhorex--weibo-scraper"
    company_name = "get_company_registration_info"
    risk_name = f"qcc-risk__{company_name}"
    risk_url = "https://example.test/fixture-penalty"
    source_url = "https://example.test/fixture-complaint"
    risk_data = {
        "runId": "notAnApifyReceipt",
        "url": risk_url,
        "record": "Public record detail. " * 560,
    }
    fixture.responses.update(
        {
            ("apify", actor_name): _structured(
                {"runId": "fixtureRun1", "status": "RUNNING"}
            ),
            ("apify", "get-actor-run"): _structured(
                {
                    "runId": "fixtureRun1",
                    "status": "SUCCEEDED",
                    "storages": {"datasets": {"default": {"id": "fixture-dataset"}}},
                }
            ),
            ("apify", "get-dataset-items"): _structured(
                {
                    "items": [
                        {
                            "complaintId": "fixture-complaint",
                            "url": source_url,
                            "status": "已回复",
                        }
                    ],
                }
            ),
            ("qcc-company", company_name): _structured(
                {"name": "Fixture Motor Company"}
            ),
            ("qcc-risk", company_name): _structured(risk_data),
        }
    )
    tools = asyncio.run(_discover(fixture.config, "public_signal"))
    admitted, settled, operations, returned, actor_receipts = {}, {}, {}, {}, {}

    def admit(
        config, _run, _workflow, _executor, call_id, name, is_search, *, internal=False
    ):
        assert not is_search
        if (
            not internal
            and sum(not item[1] for item in admitted.values()) >= config.max_tool_calls
        ):
            return "rejected"
        admitted[call_id] = (name, internal)
        return "admitted"

    def start_operation(
        _run, _workflow, _executor, op_id, ledger_id, name, *_args, **_kwargs
    ):
        assert admitted[ledger_id] == (name, False)
        operations[op_id] = name

    def settle(_run, ledger_id, status):
        settled[ledger_id] = status
        return True

    monkeypatch.setattr(tool_executor, "admit_tool_call", admit)
    monkeypatch.setattr(tool_executor, "finish_tool_call", settle)
    monkeypatch.setattr(tool_executor, "start_operation", start_operation)
    monkeypatch.setattr(
        tool_executor,
        "finish_operation",
        lambda _run, op_id, status: returned.update({op_id: status}),
    )
    monkeypatch.setattr(
        tool_executor,
        "record_apify_run",
        lambda _run, op_id, run_id: actor_receipts.update({op_id: run_id}),
    )

    async def no_io(*_args, **_kwargs):
        return None

    monkeypatch.setattr(StageContext, "observe", no_io)
    monkeypatch.setattr(generation, "begin_model_call", no_io)
    memory = {}

    def save(run, role, ref, value):
        memory[run, role, ref] = value

    def load(run, role, refs, _refs_only):
        return {
            ref: memory[run, role, ref] for ref in refs if (run, role, ref) in memory
        }

    monkeypatch.setattr(agent_memory, "_save", save)
    monkeypatch.setattr(agent_memory, "_load", load)

    def outputs(call):
        return {
            item["call_id"]: item["output"]
            for item in call.input
            if item.get("type") == "function_call_output"
        }

    def recover(call):
        visible = outputs(call)
        assert "Budget guard skipped" in visible["over-budget"]
        assert any(
            "<Research Progress>" in str(item.get("content")) for item in call.input
        )
        reference = json.loads(visible["risk"])
        assert reference["offloaded"] and risk_url in reference["source_urls"]
        return [
            function_call(
                "get_tool_result",
                {
                    "result_ref": reference["result_ref"],
                    "limit": 200,
                },
                call_id="reopen-risk",
            )
        ]

    def finish(call):
        page = json.loads(outputs(call)["reopen-risk"])
        assert page["call_id"] == "risk" and page["tool_name"] == risk_name
        assert page["content"] == runtime.harness.results["risk"].observation[:200]
        return [assistant_message("Fixture evidence retrieved.")]

    actor_args = {
        "mode": "complaints",
        "complaintCompanyIds": ["123"],
        "maxResults": 5,
        "waitSecs": 0,
    }
    company_args = {"searchKey": "Fixture Motor Company"}
    risk_args = {**company_args, "scope": "penalty"}
    model = ScriptedModel(
        [
            [
                function_call(
                    LOAD_SKILL_TOOL, {"skill_name": "heimao"}, call_id="heimao"
                )
            ],
            [
                function_call(
                    LOAD_SKILL_TOOL, {"skill_name": "qichacha"}, call_id="qichacha"
                )
            ],
            [function_call(actor_name, actor_args, call_id="actor")],
            [function_call("get-actor-run", {"runId": "fixtureRun1"}, call_id="poll")],
            [
                function_call(
                    "get-dataset-items",
                    {"datasetId": "fixture-dataset", "limit": 5},
                    call_id="data",
                )
            ],
            [function_call(company_name, company_args, call_id="company")],
            [function_call(risk_name, risk_args, call_id="risk")],
            [function_call(company_name, company_args, call_id="over-budget")],
            ModelStep.respond(recover),
            ModelStep.respond(finish),
        ],
        default_usage=TOKENS,
    )
    config = Configuration(
        research_model="openai:fixture",
        context_capacity_tokens=24_000,
        budget_enabled=True,
        max_tool_calls=7,
        specialist_max_turns=12,
        memory={
            "session_enabled": True,
            "working_memory_enabled": True,
            "offload_threshold": 0.10,
            "compact_threshold": 0.95,
            "recent_model_turns": 1,
        },
    )
    runtime = _runtime(tools=tools, model=model, config=config)
    runtime.harness.run_id = "fixture-run"
    scope = StageContext(
        "fixture-run", "fixture-stage", "public_signal_agent", 0, config, {}
    )

    async def run():
        token = stage_context.set(scope)
        try:
            result = await runtime.run(
                "Check the complaint and the related registration record."
            )
            ref = await runtime.harness.save_session()
            session = await agent_memory.JournalSession.load(
                "fixture-run", "public_signal", [ref]
            )
            return result, await session.get_items()
        finally:
            stage_context.reset(token)

    result, history = asyncio.run(run())
    records = runtime.harness.results
    assert 'plugin="social-research@2.2.0"' in records["heimao"].observation
    assert 'plugin="enterprise-research@1.0.0"' in records["qichacha"].observation
    assert source_url in records["data"].observation
    assert json.loads(records["risk"].observation)["structured_content"] == risk_data
    raw_risk = next(
        item["output"]
        for item in history
        if item.get("call_id") == "risk" and item["type"] == "function_call_output"
    )
    assert raw_risk == records["risk"].observation
    assert fixture.calls == [
        ("apify", actor_name, actor_args),
        ("apify", "get-actor-run", {"runId": "fixtureRun1"}),
        ("apify", "get-dataset-items", {"datasetId": "fixture-dataset", "limit": 5}),
        ("qcc-company", company_name, company_args),
        ("qcc-risk", company_name, risk_args),
    ]
    assert operations == {
        records["actor"].operation_id: actor_name,
        records["company"].operation_id: company_name,
        records["risk"].operation_id: risk_name,
    }
    assert returned == dict.fromkeys(operations, "returned")
    assert actor_receipts == {records["actor"].operation_id: "fixtureRun1"}
    assert records["poll"].operation_id is None and records["data"].operation_id is None
    assert result.budget["tool_calls"] == 7 and not result.budget.get("search_calls")
    assert [name for name, internal in admitted.values() if internal] == [
        "get_tool_result"
    ]
    assert settled == dict.fromkeys(admitted, "returned")


@pytest.mark.parametrize("timeout", [False, True], ids=["mcp-error", "timeout"])
def test_qcc_unknown_outcome_stops_reentry(
    repository_mcp, monkeypatch, memory_ledger, timeout
):
    name = "get_company_registration_info"
    repository_mcp.responses["qcc-company", name] = (
        TimeoutError("fixture MCP request timed out")
        if timeout
        else CallToolResult(
            content=[TextContent(type="text", text="Fixture provider failure")],
            isError=True,
        )
    )
    runtime = _runtime(
        tools=asyncio.run(_discover(repository_mcp.config, "public_signal"))
    )
    executor = runtime.harness.tool_executor
    retry_executor = _runtime(tools=runtime.tools).harness.tool_executor
    started, finished = [], []
    monkeypatch.setattr(
        tool_executor,
        "start_operation",
        lambda *_args, **_kwargs: started.append(_args[3]),
    )
    monkeypatch.setattr(
        tool_executor,
        "finish_operation",
        lambda _run, op_id, status: finished.append((op_id, status)),
    )
    monkeypatch.setattr(
        tool_executor,
        "pending_agent_operations",
        lambda *_args, **_kwargs: {started[0]: None},
    )
    monkeypatch.setattr(
        tool_executor,
        "record_apify_run",
        lambda *_args: pytest.fail("Unexpected Apify receipt"),
    )

    async def observe(*_args, **_kwargs):
        pass

    monkeypatch.setattr(StageContext, "observe", observe)
    scope = StageContext(
        "fixture-run", "fixture-stage", "public_signal_agent", 0, runtime.config, {}
    )
    args = {"searchKey": "Fixture Motor Company"}
    arguments = json.dumps(args)
    context = ToolContext(
        context=runtime.harness.context,
        tool_name=name,
        tool_call_id="enterprise-failure",
        tool_arguments=arguments,
    )

    async def run():
        token = stage_context.set(scope)
        try:
            with pytest.raises(
                ExecutionControlError, match="requires reconciliation"
            ) as error:
                await executor.invoke(executor.tools[name].sdk_tool, context, arguments)
            assert error.value.unknown_outcome
            with pytest.raises(
                ExecutionControlError, match="unconfirmed external operation"
            ):
                await retry_executor.confirm_operations(allow_lookup=True)
        finally:
            stage_context.reset(token)

    asyncio.run(run())
    assert len(started) == 1 and finished == [(started[0], "unknown")]
    assert repository_mcp.calls == [("qcc-company", name, args)]
    record = runtime.harness.results["enterprise-failure"]
    assert record.status == "failed" and record.effect_status == "uncertain"


# 验证缺少 Apify Token 时显式启用的插件在启动前失败，而不是静默降级。
def test_repository_plugin_without_token_fails_before_research(monkeypatch):
    monkeypatch.delenv("APIFY_TOKEN", raising=False)

    with pytest.raises(ValueError, match="APIFY_TOKEN"):
        load_role_plugins(_repository_config(), "public_signal", SOCIAL_DOMAINS)


# 验证 Agent 初始看到简介，并能通过 ToolExecutor 加载对应 Markdown。
def test_agent_sees_skill_summary_and_loads_it_through_executor(tmp_path):
    _write_plugin(tmp_path, skills=[("xiaohongshu", "XHS Skill", "Note research guidance.")])
    config = _config(tmp_path)

    tools = asyncio.run(
        _discover(config, "public_signal")
    )
    load_skill = next(
        tool for tool in tools if isinstance(tool, BusinessTool) and tool.name == LOAD_SKILL_TOOL
    )
    assert load_skill.domain == "core"
    assert load_skill.effect == "read"
    assert "xiaohongshu (XHS Skill)" in load_skill.description
    skill_prompt = build_skill_prompt(
        Configuration.from_runnable_config(config), "public_signal", SOCIAL_DOMAINS
    )
    assert "xiaohongshu" in skill_prompt
    spec = get_public_opinion_agent_spec("public_signal")
    rendered = spec.format_system_prompt(
        retrieval_tool_prompt="tools",
        mcp_prompt="",
        date="2026-11-18",
        organization_context="org",
        skill_prompt=skill_prompt,
    )
    assert "<Available Skills>" in rendered
    assert "XHS Skill" in rendered
    assert "<Available Skills>" not in spec.format_system_prompt(
        retrieval_tool_prompt="tools",
        mcp_prompt="",
        date="2026-11-18",
        organization_context="org",
    )

    model = ScriptedModel(
        [
            [function_call(LOAD_SKILL_TOOL, '{"skill_name":"xiaohongshu"}', call_id="skill")],
            [assistant_message("summary")],
        ],
        default_usage=TOKENS,
    )
    runtime = _runtime("public_signal", tools=tools, model=model)
    result = asyncio.run(runtime.run("task"))

    record = runtime.harness.results["skill"]
    assert record.status == "succeeded"
    assert "Use the platform guidance" in str(record.observation)
    assert "XHS Skill" in str(record.observation)
    assert result.budget["tool_calls"] == 1
    # load_skill is a read-only tool: it never opens a protected operation receipt.
    assert record.operation_id is None


# 验证非法名称与路径形式的 Skill 请求被拒绝且不会泄露文件。
def test_load_skill_rejects_unknown_and_path_names(tmp_path):
    _write_plugin(tmp_path, skills=[("xiaohongshu", "XHS", "Guidance.")])
    config = _config(tmp_path)
    tools = asyncio.run(
        _discover(config, "public_signal")
    )
    model = ScriptedModel(
        [
            [function_call(LOAD_SKILL_TOOL, '{"skill_name":"unknown"}', call_id="unknown")],
            [
                function_call(
                    LOAD_SKILL_TOOL,
                    '{"skill_name":"../plugin.json"}',
                    call_id="traversal",
                )
            ],
            [assistant_message("summary")],
        ],
        default_usage=TOKENS,
    )
    runtime = _runtime("public_signal", tools=tools, model=model)
    asyncio.run(runtime.run("task"))

    assert runtime.harness.results["unknown"].status == "failed"
    assert "not enabled or authorized" in str(runtime.harness.results["unknown"].observation)
    assert runtime.harness.results["traversal"].status == "failed"
    assert "lowercase" in str(runtime.harness.results["traversal"].observation)

    skills = {"xiaohongshu": load_role_plugins(config, "public_signal", SOCIAL_DOMAINS).skills[0]}
    with pytest.raises(ValueError, match="lowercase"):
        _skill_payload(skills, "public_signal", "/etc/passwd")


# 验证 Public Signal 保留 Tavily、移除七个本地社媒工具和旧控制工具。
def test_public_signal_catalog_keeps_tavily_and_drops_retired_tools(
    monkeypatch,
):
    from open_deep_research.tools import plugins as plugins_module

    monkeypatch.setenv("APIFY_TOKEN", "fixture-token")

    async def no_network(*args, **kwargs):
        return []

    monkeypatch.setattr(plugins_module, "load_mcp_tools", no_network)
    tools = asyncio.run(
        _discover(
            _repository_config(search_api="tavily", rag_enabled=False),
            "public_signal",
        )
    )
    names = {tool.name for tool in tools}

    assert "web_search" in names
    assert LOAD_SKILL_TOOL in names
    assert RETIRED_SOCIAL_TOOLS.isdisjoint(names)
    assert APIFY_TOOL_NAMES.isdisjoint(names)
    assert {"think_tool", "ResearchComplete"}.isdisjoint(names)


# 验证 Agent 按 Skill 指引依次调用 Actor 发现、详情、执行与数据集工具。
def test_agent_runs_apify_actor_chain_through_tool_executor(
    tmp_path, monkeypatch, memory_ledger
):
    from open_deep_research.runtime import tool_executor

    script = _write_mcp_server(tmp_path, APIFY_MCP_SERVER, "apify")
    _write_plugin(
        tmp_path,
        skills=[("xiaohongshu", "小红书舆情调研", "XHS guidance.")],
        servers=[_stdio_server(script, effect="protected", name="apify")],
        mcp=True,
    )
    tools, plugins = _load_fixture_tools(tmp_path)

    assert APIFY_DEDICATED_TOOLS <= {tool.name for tool in tools}
    assert all(
        tool.domain == "social_media" and tool.effect == "protected"
        for tool in tools
        if tool.name in APIFY_DEDICATED_TOOLS
    )
    assert plugins.assembled_servers == frozenset({"apify"})

    starts: list[tuple] = []
    finishes: list[tuple] = []

    def start_operation(*args, **kwargs):
        starts.append(args)

    def finish_operation(*args):
        finishes.append(args)

    async def commit(write, *args):
        await asyncio.to_thread(write, *args)

    async def observe(_self, _kind, _payload, *, call_id=None):
        return None

    monkeypatch.setattr(tool_executor, "start_operation", start_operation)
    monkeypatch.setattr(tool_executor, "finish_operation", finish_operation)
    monkeypatch.setattr(tool_executor, "commit_receipt", commit)
    monkeypatch.setattr(StageContext, "observe", observe)
    # This test isolates plugins and MCP; model and execution storage are out of scope.
    async def begin_model_call(*_args):
        return None

    monkeypatch.setattr(generation, "begin_model_call", begin_model_call)

    model = ScriptedModel(
        [
            [function_call(LOAD_SKILL_TOOL, '{"skill_name":"xiaohongshu"}', call_id="skill")],
            [
                function_call(
                    "zen-studio--rednote-search-scraper",
                    json.dumps(
                        {
                            "keywords": ["售后"],
                            "maxResults": 20,
                            "sortType": "general",
                            "waitSecs": 45,
                        },
                        ensure_ascii=False,
                    ),
                    call_id="run",
                )
            ],
            [
                function_call(
                    "get-dataset-items",
                    '{"datasetId":"ds-1","limit":20}',
                    call_id="items",
                )
            ],
            [assistant_message("summary")],
        ],
        default_usage=TOKENS,
    )
    runtime = _runtime("public_signal", tools=tools, model=model)
    scope = StageContext(
        "fixture-run",
        "fixture-stage-apify",
        "public_signal_agent",
        0,
        runtime.config,
        {},
    )
    token = stage_context.set(scope)
    try:
        result = asyncio.run(runtime.run("task"))
    finally:
        stage_context.reset(token)

    assert runtime.harness.results["skill"].status == "succeeded"
    for call_id in ("run", "items"):
        assert runtime.harness.results[call_id].status == "succeeded"
    assert "run-1" in str(runtime.harness.results["run"].observation)
    assert "https://www.xiaohongshu.com/explore/n1" in str(
        runtime.harness.results["items"].observation
    )
    assert result.budget["tool_calls"] == 3
    # The Actor tool and dataset reader are protected; load_skill is read-only.
    for call_id in ("run", "items"):
        assert runtime.harness.results[call_id].operation_id is not None
    assert runtime.harness.results["skill"].operation_id is None
    assert len(starts) == 2
    assert [entry[-1] for entry in finishes] == ["returned"] * 2


# 验证 Actor 失败会作为工具失败报告，不会伪装成成功证据。
def test_failed_actor_is_reported_as_tool_failure(tmp_path):
    script = _write_mcp_server(tmp_path, FAILING_APIFY_SERVER, "apify_fail")
    _write_plugin(
        tmp_path,
        servers=[_stdio_server(script, effect="protected", name="apify")],
        mcp=True,
    )
    tools, _plugins = _load_fixture_tools(tmp_path)

    model = ScriptedModel(
        [
            [
                function_call(
                    "zen-studio--rednote-search-scraper",
                    '{"keywords":["售后"]}',
                    call_id="run",
                )
            ],
            [assistant_message("summary")],
        ],
        default_usage=TOKENS,
    )
    runtime = _runtime("public_signal", tools=tools, model=model)
    asyncio.run(runtime.run("task"))

    record = runtime.harness.results["run"]
    assert record.status == "failed"
    assert "synthetic actor failure" in str(record.observation)


# 验证空数据集只返回空结果，不会制造帖子或 URL。
def test_empty_dataset_returns_no_synthetic_evidence(tmp_path):
    script = _write_mcp_server(tmp_path, EMPTY_DATASET_SERVER, "apify_empty")
    _write_plugin(
        tmp_path,
        servers=[_stdio_server(script, effect="protected", name="apify")],
        mcp=True,
    )
    tools, _plugins = _load_fixture_tools(tmp_path)

    model = ScriptedModel(
        [
            [
                function_call(
                    "get-dataset-items",
                    '{"datasetId":"ds-empty"}',
                    call_id="empty",
                )
            ],
            [assistant_message("summary")],
        ],
        default_usage=TOKENS,
    )
    runtime = _runtime("public_signal", tools=tools, model=model)
    asyncio.run(runtime.run("task"))

    record = runtime.harness.results["empty"]
    assert record.status == "succeeded"
    assert "ds-empty" in str(record.observation)
    assert "http" not in str(record.observation).lower()


# 验证插件声明的 MCP 工具经现有 ToolExecutor 执行并计入预算。
def test_plugin_mcp_tool_runs_through_existing_tool_executor(tmp_path):
    script = _write_mcp_server(tmp_path)
    _write_plugin(tmp_path, servers=[_stdio_server(script)], mcp=True)

    tools, plugins = _load_fixture_tools(tmp_path)
    assert [plugin.plugin_id for plugin in plugins.plugins] == ["fixture-plugin"]
    echo = next(tool for tool in tools if tool.name == "echo")
    assert isinstance(echo, BusinessTool)
    assert echo.domain == "social_media"
    assert echo.effect == "read"

    model = ScriptedModel(
        [
            [function_call("echo", '{"query":"brand"}', call_id="mcp")],
            [assistant_message("done")],
        ],
        default_usage=TOKENS,
    )
    runtime = _runtime("public_signal", tools=[echo], model=model)
    result = asyncio.run(runtime.run("task"))

    record = runtime.harness.results["mcp"]
    assert record.status == "succeeded"
    assert "plugin-echo:brand" in str(record.observation)
    assert result.budget["tool_calls"] == 1


# 验证全局与插件 MCP 各自只装配一次，并都经 ToolExecutor 执行。
def test_global_and_plugin_mcp_servers_load_once_and_execute(tmp_path, monkeypatch):
    global_script = _write_mcp_server(tmp_path, GLOBAL_MCP_SERVER, "global")
    plugin_script = _write_mcp_server(tmp_path)
    _write_plugin(
        tmp_path,
        skills=[("xiaohongshu", "XHS", "Guidance.")],
        servers=[_stdio_server(plugin_script)],
        mcp=True,
    )
    global_spec = MCPServerSpec(
        name="global-mcp",
        domain="social_media",
        effect="read",
        transport="stdio",
        params={"command": sys.executable, "args": [str(global_script)]},
    )
    monkeypatch.setattr(
        mcp_tools_module, "_build_markitdown_server", lambda _config: global_spec
    )
    calls: list[str] = []
    original = mcp_tools_module._load_server_tools

    async def record(spec, existing, *, allowed_tool_names=None):
        calls.append(spec.name)
        return await original(spec, existing, allowed_tool_names=allowed_tool_names)

    monkeypatch.setattr(mcp_tools_module, "_load_server_tools", record)

    config = _config(
        tmp_path,
        markitdown_enabled=True,
        search_api="tavily",
        rag_enabled=False,
    )
    tools = asyncio.run(
        _discover(config, "public_signal")
    )
    names = [tool.name for tool in tools]

    assert calls == ["global-mcp", "fixture"]
    assert names.count("echo") == 1
    assert names.count("fixture__echo") == 1
    # The plugin's conflicting tool is namespaced instead of replacing web_search.
    assert names.count("web_search") == 1
    assert names.count("fixture__web_search") == 1

    model = ScriptedModel(
        [
            [
                function_call("echo", '{"query":"g"}', call_id="global"),
                function_call("fixture__echo", '{"query":"p"}', call_id="plugin"),
            ],
            [assistant_message("done")],
        ],
        default_usage=TOKENS,
    )
    runtime = _runtime("public_signal", tools=tools, model=model)
    result = asyncio.run(runtime.run("task"))

    assert "global-echo:g" in str(runtime.harness.results["global"].observation)
    assert "plugin-echo:p" in str(runtime.harness.results["plugin"].observation)
    assert result.budget["tool_calls"] == 2


# 验证 MCP 地址变化会通过现有 por.manager_catalog 目录校验失败关闭。
def test_mcp_url_change_fails_closed_but_unchanged_config_passes(
    tmp_path, monkeypatch
):
    _write_plugin(
        tmp_path,
        skills=[("xiaohongshu", "XHS", "Guidance.")],
        servers=[_http_server("http://127.0.0.1:9000/mcp")],
        mcp=True,
    )
    _fake_mcp_discovery(monkeypatch)

    def load():
        return _load_fixture_tools(tmp_path)[0]

    tools = load()
    catalog = business_agent_module._tool_catalog(tools)
    reloaded = load()
    assert business_agent_module.validate_catalog(catalog, reloaded) is None

    _rewrite_servers(tmp_path, [_http_server("http://127.0.0.1:9100/mcp")])
    changed = load()
    assert _load_skill_tool(catalog)["description"] != _load_skill_tool(
        business_agent_module._tool_catalog(changed)
    )["description"]
    with pytest.raises(ValueError, match="definitions changed"):
        business_agent_module.validate_catalog(catalog, changed)


# 验证工具集合变化（例如 MCP tools 过滤参数改变发现结果）会失败关闭。
def test_mcp_tool_set_change_fails_closed_during_recovery():
    tool = _fake_tool("search-actors", "social_media", "protected")
    extra = _fake_tool("get-dataset-items", "social_media", "protected")
    catalog = business_agent_module._tool_catalog([tool])

    assert business_agent_module.validate_catalog(catalog, [tool]) is None
    with pytest.raises(ValueError, match="definitions changed"):
        business_agent_module.validate_catalog(catalog, [tool, extra])


# 验证令牌轮换不改变稳定身份，且密钥不进入目录快照或日志。
def test_token_rotation_keeps_identity_and_secrets_out_of_snapshot(
    tmp_path, monkeypatch, caplog
):
    _write_plugin(
        tmp_path,
        skills=[("xiaohongshu", "XHS", "Guidance.")],
        servers=[
            _http_server(
                "http://127.0.0.1:9000/mcp",
                headers={"Authorization": "Bearer ${PLUGIN_FIXTURE_TOKEN}"},
            )
        ],
        mcp=True,
    )
    _fake_mcp_discovery(monkeypatch)

    def load():
        return _load_fixture_tools(tmp_path)[0]

    monkeypatch.setenv("PLUGIN_FIXTURE_TOKEN", "alpha-placeholder-secret")
    first_catalog = business_agent_module._tool_catalog(load())
    monkeypatch.setenv("PLUGIN_FIXTURE_TOKEN", "beta-placeholder-secret")
    second = load()
    second_catalog = business_agent_module._tool_catalog(second)

    assert _load_skill_tool(first_catalog)["description"] == _load_skill_tool(
        second_catalog
    )["description"]
    assert (
        business_agent_module.validate_catalog(first_catalog, second) is None
    )
    snapshot = json.dumps(first_catalog, ensure_ascii=False, default=str) + json.dumps(
        second_catalog, ensure_ascii=False, default=str
    )
    for secret in ("alpha-placeholder-secret", "beta-placeholder-secret"):
        assert secret not in snapshot
        assert secret not in caplog.text


# 验证只有成功装配的插件 MCP Server 参与身份摘要。
def test_failed_plugin_mcp_server_is_excluded_from_identity(tmp_path, monkeypatch):
    _write_plugin(
        tmp_path,
        skills=[("xiaohongshu", "XHS", "Guidance.")],
        servers=[
            _http_server("http://127.0.0.1:9000/mcp"),
            {
                **_http_server("http://127.0.0.1:9001/mcp"),
                "name": "broken",
                "optional": True,
            },
        ],
        mcp=True,
    )
    _fake_mcp_discovery(monkeypatch, fail={"broken"})

    def load():
        return _load_fixture_tools(tmp_path)[0]

    with_broken = load()
    catalog_with_broken = business_agent_module._tool_catalog(with_broken)
    _rewrite_servers(tmp_path, [_http_server("http://127.0.0.1:9000/mcp")])
    without_broken = load()
    catalog_without_broken = business_agent_module._tool_catalog(without_broken)

    assert _load_skill_tool(catalog_with_broken)["description"] == _load_skill_tool(
        catalog_without_broken
    )["description"]
    assert (
        business_agent_module.validate_catalog(catalog_with_broken, without_broken)
        is None
    )


# 验证 HTTP 身份只保留服务地址，丢弃凭据、查询参数和 Header。
def test_http_identity_drops_credentials_and_query_tokens():
    spec = MCPServerSpec(
        name="web",
        domain="social_media",
        effect="read",
        transport="streamable_http",
        params={
            "url": "https://user:pass@example.com:8443/mcp?token=secret-value",
            "headers": {"Authorization": "Bearer secret-value"},
        },
    )

    assert _server_identity(spec) == {
        "name": "web",
        "transport": "streamable_http",
        "url": "https://example.com:8443/mcp",
    }


# 验证 stdio 身份过滤敏感参数值，同时保留可识别的非敏感启动参数。
def test_stdio_identity_filters_secret_values_but_tracks_safe_args():
    spec = MCPServerSpec(
        name="db",
        domain="database",
        effect="read",
        transport="stdio",
        params={
            "command": "npx",
            "args": [
                "-y",
                "@bytebase/dbhub",
                "--transport",
                "stdio",
                "--dsn",
                "postgres://user:pass@db.local/app",
                "--read-only",
                "--max-rows",
                "100",
            ],
        },
    )

    identity = _server_identity(spec)
    encoded = json.dumps(identity, ensure_ascii=False)
    assert identity["command"] == "npx"
    assert "--dsn" in identity["args"]
    assert "--read-only" in identity["args"]
    assert "postgres://user:pass@db.local/app" not in encoded
    assert "user:pass" not in encoded

    changed = replace(
        spec, params={**spec.params, "args": [*spec.params["args"], "--danger"]}
    )
    assert _server_identity(changed) != identity


# 验证插件不能把外部工具挂到角色未授权的领域。
def test_plugin_mcp_cannot_bypass_role_domain(tmp_path):
    script = _write_mcp_server(tmp_path)
    _write_plugin(
        tmp_path,
        servers=[_stdio_server(script, domain="database")],
        mcp=True,
    )

    with pytest.raises(ValueError, match="outside the role's authorization"):
        load_role_plugins(_config(tmp_path), "public_signal", SOCIAL_DOMAINS)


# 验证与现有工具重名时按服务命名空间处理，且未知本地工具引用会失败。
def test_plugin_tool_conflicts_are_namespaced_and_references_validated(tmp_path):
    script = _write_mcp_server(tmp_path)
    _write_plugin(tmp_path, servers=[_stdio_server(script)], mcp=True)

    tools, _plugins = _load_fixture_tools(tmp_path)
    names = {tool.name for tool in tools}
    assert "fixture__web_search" in names
    assert "web_search" not in names

    _write_plugin(
        tmp_path,
        plugin_id="broken-plugin",
        tools=("missing_tool",),
    )
    with pytest.raises(ValueError, match="unknown or unauthorized local tools"):
        asyncio.run(
            load_plugin_tools(
                _config(tmp_path, enabled=("broken-plugin",)),
                role="public_signal",
                allowed_domains=SOCIAL_DOMAINS,
                local_tool_names=set(CORE_TOOL_NAMES),
                existing_tool_names=set(CORE_TOOL_NAMES),
            )
        )


# 验证 Skill 内容或插件版本变化会改变工具目录并在恢复时失败关闭。
def test_plugin_or_skill_changes_fail_closed_during_recovery(tmp_path):
    plugin_dir = _write_plugin(
        tmp_path, skills=[("xiaohongshu", "XHS", "Guidance.")]
    )

    def load():
        return _load_fixture_tools(tmp_path)[0]

    tools = load()
    catalog = business_agent_module._tool_catalog(tools)
    reloaded = load()
    assert business_agent_module.validate_catalog(catalog, reloaded) is None

    skill_file = plugin_dir / "skills" / "xiaohongshu" / "SKILL.md"
    skill_file.write_text(
        skill_file.read_text(encoding="utf-8") + "\nAdditional guidance.\n",
        encoding="utf-8",
    )
    changed_skill = load()
    assert _load_skill_tool(catalog)["description"] != _load_skill_tool(
        business_agent_module._tool_catalog(changed_skill)
    )["description"]
    with pytest.raises(ValueError, match="definitions changed"):
        business_agent_module.validate_catalog(catalog, changed_skill)

    manifest = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
    manifest["version"] = "1.1.0"
    (plugin_dir / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="definitions changed"):
        business_agent_module.validate_catalog(
            business_agent_module._tool_catalog(changed_skill), load()
        )


# 从目录快照中取出 load_skill 定义，便于比较 Skill 标识。
def _load_skill_tool(catalog: list[dict]) -> dict:
    return next(entry for entry in catalog if entry.get("name") == LOAD_SKILL_TOOL)


# 验证密钥只通过环境变量注入，缺失时仅禁用该 MCP 服务。
def test_plugin_secrets_resolve_from_environment_only(tmp_path, monkeypatch):
    _write_plugin(
        tmp_path,
        servers=[
            {
                "name": "fixture",
                "transport": "streamable_http",
                "domain": "social_media",
                "effect": "protected",
                "params": {
                    "url": "https://example.invalid/mcp",
                    "headers": {"Authorization": "Bearer ${PLUGIN_FIXTURE_TOKEN}"},
                },
            }
        ],
        mcp=True,
    )
    monkeypatch.delenv("PLUGIN_FIXTURE_TOKEN", raising=False)

    with pytest.raises(ValueError, match="PLUGIN_FIXTURE_TOKEN"):
        load_role_plugins(_config(tmp_path), "public_signal", SOCIAL_DOMAINS)

    monkeypatch.setenv("PLUGIN_FIXTURE_TOKEN", "resolved")
    with_secret = load_role_plugins(_config(tmp_path), "public_signal", SOCIAL_DOMAINS)
    assert (
        with_secret.plugins[0].servers[0].params["headers"]["Authorization"]
        == "Bearer resolved"
    )
    assert "${PLUGIN_FIXTURE_TOKEN}" in (
        tmp_path / "plugins" / "fixture-plugin" / "mcp.json"
    ).read_text(encoding="utf-8")


# 验证已提交的 Actor 调用 Step 在恢复时直接复用结果，不会再次启动 Actor。
