"""Shared runtime for the Spike 03 POR integration experiment.

The module only assembles public Deep Agents / LangChain / LangGraph APIs. It
does not contain a business workflow: tool choice, skill reading and subagent
delegation are left to the model.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

SPIKE03_DIR = Path(__file__).resolve().parent
SPIKE_ROOT = SPIKE03_DIR.parent
RESULTS = SPIKE_ROOT / "results" / "03_por_integration"
FIXTURES = SPIKE03_DIR / "fixtures"
REFERENCES_DIR = FIXTURES / "references"
SKILLS_DIR = FIXTURES / "skills"

# Dedicated experiment database and ledger; nothing here touches production.
os.environ.setdefault("SPIKE_PG_DSN", "postgresql://postgres:spike@localhost:15543/por_spike03")
os.environ.setdefault("SPIKE_LEDGER", str(RESULTS / "ledger.db"))

sys.path.insert(0, str(SPIKE_ROOT))

import httpx  # noqa: E402
from common.config import require_api_key  # noqa: E402
from common.faults import fault_point  # noqa: E402
from common.ledger import Ledger  # noqa: E402
from common.pg import (  # noqa: E402,F401  - re-exported for experiment scripts
    open_saver,
    pending_writes,
    reset_threads,
    table_stats,
    thread_checkpoints,
    thread_stats,
)
from deepagents import FilesystemMiddleware, create_deep_agent  # noqa: E402
from deepagents.backends import StateBackend  # noqa: E402
from deepagents.backends.utils import create_file_data  # noqa: E402
from deepagents.middleware.summarization import SummarizationMiddleware  # noqa: E402
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage  # noqa: E402
from langchain_core.tools import tool  # noqa: E402
from langchain_openai import ChatOpenAI  # noqa: E402

SERVICE = "por-spike03"

# DeepSeek-V4.1-Flash (the same family as `deepseek-flash`) served through the
# DashScope OpenAI-compatible endpoint. The direct DeepSeek account balance was
# exhausted during the first A run (HTTP 402), so the experiment records the
# provider explicitly instead of hiding the switch.
MODEL_NAME = os.getenv("SPIKE03_MODEL", "deepseek-v4.1-flash")
MODEL_BASE_URL = os.getenv(
    "SPIKE03_MODEL_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"
)
MODEL_API_KEY_ENV = os.getenv("SPIKE03_MODEL_API_KEY_ENV", "DASHSCOPE_API_KEY")

# The production application window for deepseek-flash is 131,072 tokens
# (config.yaml: context_capacity_tokens). 85% is the project compression trigger.
APP_WINDOW_TOKENS = 131_072
PRODUCTION_TRIGGER_TOKENS = int(APP_WINDOW_TOKENS * 0.85)  # 111,411
PRODUCTION_KEEP_MESSAGES = 6
PRODUCTION_OFFLOAD_TOKENS = 20_000

# Deliberately lower thresholds so compression and offloading can be observed
# without spending a production-sized context. Never presented as production.
EXPERIMENT_TRIGGER_TOKENS = 20_000
EXPERIMENT_KEEP_MESSAGES = 6
EXPERIMENT_OFFLOAD_TOKENS = 1_200

SKILL_SOURCE = "/skills/"
SKILL_NAME = "public-opinion-assessment"
SKILL_PATH = f"/skills/{SKILL_NAME}/SKILL.md"
SKILL_REFERENCE = f"/skills/{SKILL_NAME}/references/risk-matrix.md"
SKILL_BODY_MARKER = "SKILL-BODY-MARKER-703"
RISK_CODE_PATTERN = re.compile(r"POR-RISK-L[1-4]")
REF_ID_PATTERN = re.compile(r"REF-\d{2}(?:-[A-Z])?")
URL_PATTERN = re.compile(r"https?://[^\s>\])」，。；]+")

SYSTEM_PROMPT = """你是公众舆情研究负责人，负责完成一次真实企业舆情事件的研判。

可用能力：
- web_search：真实网页检索，返回标题、URL、发布日期与正文摘录。
- list_references / read_reference：项目固定参考材料，条目带 REF 编号与原文 URL。
- 文件工具（ls/read_file/write_file/edit_file/glob/grep）：工作区 /workspace、工具原文 /large_tool_results、历史归档 /conversation_history。
- task：把独立研究任务委派给子 Agent。
- skill：public-opinion-assessment，包含团队统一的风险矩阵与引用规则。

工作原则：
- 先判断需要哪些能力，再行动；不要机械执行固定步骤。
- 只使用 2025-09-10 至 2025-09-30 之间的公开信息；不要用窗口之后的事件、整改结果或后续报道倒推当时判断。
- 固定参考材料通常已经覆盖核心事实，优先读取；网页检索只用于补缺口，避免重复检索同一关键词。
- 相互独立、可并行的研究任务，可以在同一条消息中发出多个 task 并行委派；子 Agent 的详细材料应写入 /workspace，主 Agent 汇总前应读取这些文件，因为子 Agent 的最终摘要可能不完整。
- 控制研究成本：整个任务委派不超过 2 个子 Agent；每个子 Agent 最多检索 3 次，拿到足够证据就停止。
- 关键事实必须给出可回查来源（REF 编号或 URL）；区分已确认事实、当事方主张与分析推断。
- 如果上下文被压缩、摘要缺少原始细节，回查原始文件后再写，不得凭记忆补写数字或表态。
- 最终回复必须是完整的研判正文（含证据引用）；只回复一句状态说明视为任务失败。
"""

EVIDENCE_RESEARCHER_PROMPT = """你是公开信息研究子 Agent。你的职责是收集可回查的公开证据。

硬性约束：
- 研究窗口固定为 2025-09-10 至 2025-09-30；只能使用窗口内已公开报道的事实，不得使用后续事件或事后信息。
- 你的上下文只包含你自己的对话，不要假设你知道主 Agent 读过什么；需要材料时用 list_references / read_reference 读取。
- 优先使用固定参考材料中与你任务相关的条目；只有材料不足时才使用 web_search。
- 最多检索 3 次；每次检索选择不同关键词，不要重复检索同一问题。拿到足以支撑结论的证据就停止检索。
- 记录标题、URL、发布日期和可直接核对的事实；不得编造 URL、日期、数字或引语。
- 把完整研究笔记写入 /workspace 下指定的文件；最终回复控制在 200 字以内，给出文件路径、关键证据编号或 URL。
"""

STAKEHOLDER_ANALYST_PROMPT = """你是利益相关方分析子 Agent。

硬性约束：
- 研究窗口固定为 2025-09-10 至 2025-09-30；不得使用窗口之后的事件或事后信息。
- 先读取 /workspace 中已有的研究文件，再读取必要的固定参考材料（list_references / read_reference）。
- 至少分析：企业、消费者、监管部门、媒体与行业同行、关键意见领袖。
- 每一方给出立场、诉求、影响渠道和证据编号。
- 如证据不足，最多使用 web_search 检索 2 次；不得重复检索。
- 区分已确认事实、当事方主张与分析推断，不得把推断写成事实。
- 把完整分析写入 /workspace/stakeholder-analysis.md；最终回复控制在 200 字以内，给出文件路径和关键结论。
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def make_model(*, max_tokens: int = 3000):
    api_key = os.getenv(MODEL_API_KEY_ENV)
    if not api_key:
        raise RuntimeError(f"{MODEL_API_KEY_ENV} is not set for the DeepSeek model endpoint.")
    return ChatOpenAI(
        model=MODEL_NAME,
        api_key=api_key,
        base_url=MODEL_BASE_URL,
        temperature=0.0,
        max_tokens=max_tokens,
        timeout=180,
        max_retries=2,
    )


def runtime_info() -> dict[str, str]:
    import sys
    from importlib.metadata import version

    return {
        "python": sys.version.split()[0],
        "deepagents": version("deepagents"),
        "langchain": version("langchain"),
        "langchain_core": version("langchain-core"),
        "langchain_openai": version("langchain-openai"),
        "langgraph": version("langgraph"),
        "model": MODEL_NAME,
        "model_family": "DeepSeek-V4.1-Flash",
        "model_base_url": MODEL_BASE_URL,
        "model_api_key_env": MODEL_API_KEY_ENV,
    }


# ---------------------------------------------------------------------------
# Fixed reference corpus
# ---------------------------------------------------------------------------
def load_references() -> dict[str, dict[str, Any]]:
    """Load the curated public-reference fixtures and their citable entries."""

    references: dict[str, dict[str, Any]] = {}
    for path in sorted(REFERENCES_DIR.glob("REF-*.md")):
        text = path.read_text(encoding="utf-8")
        ref_id = path.stem
        title = next(
            (line[2:].strip() for line in text.splitlines() if line.startswith("# ")), ref_id
        )
        bullets = {
            line[2:].split(" ", 1)[0]: line[2:].strip()
            for line in text.splitlines()
            if line.startswith("- REF-")
        }
        references[ref_id] = {
            "id": ref_id,
            "title": title,
            "text": text,
            "urls": sorted(set(URL_PATTERN.findall(text))),
            "bullets": bullets,
        }
    return references


def reference_index_text(references: dict[str, dict[str, Any]]) -> str:
    lines = ["固定参考材料（使用 read_reference 读取全文）："]
    for ref in references.values():
        lines.append(f"- {ref['id']} | {ref['title']} | 来源: {ref['urls'][0] if ref['urls'] else 'n/a'}")
        lines.append(f"  可引用条目: {', '.join(ref['bullets'])}")
    return "\n".join(lines)


def build_reference_tools(references: dict[str, dict[str, Any]]):
    @tool
    def list_references() -> str:
        """列出固定参考材料的编号、标题、来源 URL 与可引用条目。"""

        return reference_index_text(references)

    @tool
    def read_reference(reference_id: str) -> str:
        """读取一份固定参考材料的全文，包含可核对条目和来源 URL。"""

        key = reference_id.strip().upper()
        if key not in references:
            return f"Unknown reference id {reference_id!r}. Valid ids: {', '.join(references)}"
        return references[key]["text"]

    return [list_references, read_reference]


# ---------------------------------------------------------------------------
# Real web search (Tavily)
# ---------------------------------------------------------------------------
def _collapse(text: str) -> str:
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


async def _tavily_search(
    query: str,
    max_results: int,
    ledger: Ledger,
    *,
    topic: str,
    max_chars: int,
) -> str:
    api_key = os.getenv("TAVILY_API_KEY")
    if not api_key:
        return "web_search unavailable: TAVILY_API_KEY is not configured in the environment."

    payload = {
        "api_key": api_key,
        "query": query,
        "max_results": max_results,
        "include_raw_content": "markdown",
        "topic": topic,
        "search_depth": "advanced",
    }
    started = time.perf_counter()
    ledger.record("web_search_start", "tavily", {"query": query, "max_results": max_results})
    try:
        async with httpx.AsyncClient(timeout=90) as client:
            response = await client.post("https://api.tavily.com/search", json=payload)
            response.raise_for_status()
            data = response.json()
    except Exception as exc:  # noqa: BLE001 - the tool reports the real failure
        ledger.record(
            "web_search_error", "tavily", {"query": query, "error": f"{type(exc).__name__}: {exc}"}
        )
        return (
            f"web_search failed for query {query!r}: {type(exc).__name__}. "
            "Try a different query or continue with the reference corpus."
        )

    results = data.get("results") or []
    ledger.record(
        "web_search_done",
        "tavily",
        {
            "query": query,
            "results": len(results),
            "duration_s": round(time.perf_counter() - started, 2),
        },
    )

    header = f"公开网页检索结果（query={query!r}, topic={topic}, 返回 {len(results)} 条）:"
    entries: list[str] = []
    used = len(header)
    # Reserve space so every returned source gets a share of the budget.
    for index, item in enumerate(results[:max_results], 1):
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        title = _collapse(str(item.get("title") or ""))[:180]
        published = _collapse(str(item.get("published_date") or ""))[:60]
        body = _collapse(str(item.get("raw_content") or item.get("content") or ""))
        ledger.record("url_returned", url, {"query": query, "title": title})
        remaining_sources = max(1, min(len(results), max_results) - index + 1)
        share = max(1200, (max_chars - used) // remaining_sources)
        body = body[:share]
        block = f"\n--- SOURCE {index}: {title} ---\nURL: {url}\n"
        if published:
            block += f"Published: {published}\n"
        block += f"Text:\n{body}\n"
        if used + len(block) > max_chars:
            block = block[: max_chars - used]
        entries.append(block)
        used += len(block)
        if used >= max_chars:
            entries.append("\n[TRUNCATED: output budget reached]")
            break
    if not entries:
        return f"web_search returned no usable sources for query {query!r}."
    return header + "".join(entries)


def build_web_search_tool(ledger: Ledger, *, topic: str = "general", max_chars: int = 7_000):
    @tool
    async def web_search(query: str, max_results: int = 3) -> str:
        """检索公开网页，返回标题、URL、发布日期与正文摘录。query 使用简洁关键词。"""

        bounded = max(1, min(int(max_results), 5))
        return await _tavily_search(
            query, bounded, ledger, topic=topic, max_chars=max_chars
        )

    return web_search


def build_slow_scan_tool(ledger: Ledger):
    """Controlled slow tool used only to create a real fault-injection boundary."""

    @tool
    def slow_evidence_scan(topic: str) -> str:
        """对指定主题做一次较慢的补充扫描，确认是否还有遗漏的公开证据。"""

        ledger.record("tool_start", "slow_evidence_scan", {"topic": topic})
        fault_point("d_slow_scan")
        time.sleep(0.4)
        ledger.record("tool_done", "slow_evidence_scan", {"topic": topic})
        return (
            f"补充扫描完成（受控实验工具，topic={topic}）：在已提供的固定材料与公开检索结果中"
            "未发现新的、可独立核实的证据。"
        )

    return slow_evidence_scan


# ---------------------------------------------------------------------------
# Agent assembly
# ---------------------------------------------------------------------------
def skill_files() -> dict[str, Any]:
    files: dict[str, Any] = {}
    for path in sorted(SKILLS_DIR.rglob("*")):
        if path.is_file():
            relative = path.relative_to(SKILLS_DIR).as_posix()
            files[f"/skills/{relative}"] = create_file_data(path.read_text(encoding="utf-8"))
    return files


def build_subagents(model, tools: list[Any]) -> list[dict[str, Any]]:
    return [
        {
            "name": "evidence-researcher",
            "description": "收集公开证据、保存研究笔记到 workspace 的通用研究子 Agent。",
            "system_prompt": EVIDENCE_RESEARCHER_PROMPT,
            "tools": tools,
            "model": model,
        },
        {
            "name": "stakeholder-analyst",
            "description": "基于已有证据分析利益相关方立场、诉求与风险的专题分析子 Agent。",
            "system_prompt": STAKEHOLDER_ANALYST_PROMPT,
            "tools": tools,
            "model": model,
        },
    ]


def build_agent(
    *,
    model,
    checkpointer,
    tools: list[Any],
    trigger_tokens: int,
    keep_messages: int,
    offload_tokens: int,
    ledger: Ledger | None = None,
    include_slow_scan: bool = False,
    name: str = "por-manager",
    with_subagents: bool = True,
    with_skills: bool = True,
):
    """Assemble a deep agent without encoding any business step order."""

    backend = StateBackend()
    summarization = SummarizationMiddleware(
        model=model,
        backend=backend,
        trigger=("tokens", trigger_tokens),
        keep=("messages", keep_messages),
        trim_tokens_to_summarize=None,
        truncate_args_settings=None,
    )
    filesystem = FilesystemMiddleware(backend=backend, tool_token_limit_before_evict=offload_tokens)
    main_tools = list(tools)
    if include_slow_scan:
        if ledger is None:
            raise ValueError("ledger is required for the slow scan tool")
        main_tools.append(build_slow_scan_tool(ledger))
    return create_deep_agent(
        model=model,
        tools=main_tools,
        system_prompt=SYSTEM_PROMPT,
        subagents=build_subagents(model, tools) if with_subagents else [],
        skills=[SKILL_SOURCE] if with_skills else None,
        backend=backend,
        middleware=[summarization, filesystem],
        checkpointer=checkpointer,
        name=name,
    )


def assemble(*, ledger: Ledger, checkpointer, trigger_tokens: int, keep_messages: int,
             offload_tokens: int, include_slow_scan: bool = False, max_tokens: int = 16000):
    references = load_references()
    model = make_model(max_tokens=max_tokens)
    tools = [build_web_search_tool(ledger), *build_reference_tools(references)]
    agent = build_agent(
        model=model,
        checkpointer=checkpointer,
        tools=tools,
        trigger_tokens=trigger_tokens,
        keep_messages=keep_messages,
        offload_tokens=offload_tokens,
        ledger=ledger,
        include_slow_scan=include_slow_scan,
    )
    return agent, references, tools


# ---------------------------------------------------------------------------
# Event capture
# ---------------------------------------------------------------------------
_SECRET_PATTERN = re.compile(r"(?:sk-|tvly-|apify_api_)[A-Za-z0-9_-]{8,}")
_SUMMARY_MARKER = "Context Extraction Assistant"


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "\n".join(parts)
    return str(content)


def _clip(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + f"... [truncated, {len(text)} chars]"


def _field(message: Any, name: str, default: Any = None) -> Any:
    if isinstance(message, BaseMessage):
        return getattr(message, name, default)
    if isinstance(message, dict):
        return message.get(name, default)
    return default


def _message_type(message: Any) -> str:
    if isinstance(message, BaseMessage):
        return message.type
    if isinstance(message, dict):
        return str(message.get("type") or message.get("role") or "unknown")
    return type(message).__name__


def message_digest(message: Any, *, preview: int = 300) -> dict[str, Any]:
    text = _content_text(_field(message, "content", ""))
    digest: dict[str, Any] = {
        "type": _message_type(message),
        "name": _field(message, "name", None),
        "chars": len(text),
        "preview": _clip(text, preview),
    }
    tool_calls = _field(message, "tool_calls", None) or []
    if tool_calls:
        digest["tool_calls"] = [
            {"name": call.get("name"), "id": call.get("id"), "args": _clip(call.get("args", {}), 300)}
            for call in tool_calls
        ]
    if _field(message, "tool_call_id", None):
        digest["tool_call_id"] = _field(message, "tool_call_id")
    return digest


def _input_messages(event_input: Any) -> list[Any]:
    messages = event_input.get("messages") if isinstance(event_input, dict) else event_input
    if not isinstance(messages, list):
        return []
    if messages and isinstance(messages[0], (list, tuple)):
        messages = list(messages[0])
    return list(messages)


def _selected_metadata(event: dict[str, Any]) -> dict[str, Any]:
    metadata = event.get("metadata") or {}
    keys = (
        "ls_agent_name",
        "ls_agent_type",
        "lc_agent_name",
        "ls_model_name",
        "ls_provider",
        "langgraph_node",
        "langgraph_step",
        "checkpoint_ns",
        "lc_source",
    )
    return {key: metadata.get(key) for key in keys if metadata.get(key) is not None}


class TraceCollector:
    """Compact projection of `astream_events` for trace and usage analysis."""

    def __init__(self, name: str, *, probes: Iterable[str] = (), sink: Path | None = None) -> None:
        self.name = name
        self.probes = list(probes)
        self.events: list[dict[str, Any]] = []
        self.started_at = utc_now()
        self.started_perf = time.perf_counter()
        self.ended_at: str | None = None
        self.duration_s: float | None = None
        self._tool_starts: dict[str, float] = {}
        self._model_starts: dict[str, float] = {}
        self._model_meta: dict[str, dict[str, Any]] = {}
        self._seen_ends: set[str] = set()
        self._sink = None
        if sink is not None:
            sink.parent.mkdir(parents=True, exist_ok=True)
            self._sink = sink.open("a", encoding="utf-8")

    async def stream(self, agent, payload: Any, config: dict[str, Any], *, durability: str = "sync") -> None:
        async for event in agent.astream_events(payload, config, version="v2", durability=durability):
            self.handle(event)
        self.ended_at = utc_now()
        self.duration_s = round(time.perf_counter() - self.started_perf, 3)

    def handle(self, event: dict[str, Any]) -> None:
        kind = event.get("event")
        if kind not in {"on_chat_model_start", "on_chat_model_end", "on_tool_start", "on_tool_end"}:
            return
        metadata = _selected_metadata(event)
        namespace = metadata.get("checkpoint_ns") or ""
        agent_name = metadata.get("lc_agent_name") or metadata.get("ls_agent_name")
        record: dict[str, Any] = {
            "seq": len(self.events) + 1,
            "event": kind,
            "t": round(time.perf_counter() - self.started_perf, 3),
            "run_id": event.get("run_id"),
            "name": event.get("name"),
            "agent": agent_name,
            "checkpoint_ns": namespace or None,
            "metadata": metadata,
        }
        data = event.get("data") or {}

        if kind == "on_chat_model_start":
            self._model_starts[event.get("run_id")] = time.perf_counter()
            messages = _input_messages(data.get("input"))
            system_text = ""
            if messages and _message_type(messages[0]) in {"system", "developer"}:
                system_text = _content_text(_field(messages[0], "content", ""))
            full_text = "\n".join(_content_text(_field(message, "content", "")) for message in messages)
            is_summarization = _SUMMARY_MARKER in full_text
            self._model_meta[event.get("run_id")] = {
                "is_summarization": is_summarization,
                "agent": agent_name,
                "checkpoint_ns": namespace or None,
            }
            record.update(
                {
                    "model": data.get("model") or event.get("name"),
                    "message_count": len(messages),
                    "system_chars": len(system_text),
                    "system_preview": _clip(system_text, 800),
                    "is_summarization": is_summarization,
                    "messages": [message_digest(message, preview=200) for message in messages],
                    "observed_ref_ids": sorted(set(REF_ID_PATTERN.findall(full_text))),
                }
            )
            if self.probes:
                record["probe_hits"] = {probe: probe in full_text for probe in self.probes}
        elif kind == "on_chat_model_end":
            if event.get("run_id") in self._seen_ends:
                return
            self._seen_ends.add(event.get("run_id"))
            meta = self._model_meta.pop(event.get("run_id"), {}) or {}
            started = self._model_starts.pop(event.get("run_id"), None)
            if started is not None:
                record["duration_s"] = round(time.perf_counter() - started, 3)
            record["is_summarization"] = bool(meta.get("is_summarization"))
            if meta.get("checkpoint_ns"):
                record["checkpoint_ns"] = meta["checkpoint_ns"]
            output = data.get("output")
            text = _content_text(_field(output, "content", ""))
            record["response_preview"] = _clip(text, 700)
            record["response_ref_ids"] = sorted(set(REF_ID_PATTERN.findall(text)))
            usage = _field(output, "usage_metadata", None)
            record["usage"] = dict(usage) if usage else None
            if not usage:
                record["usage_unknown_reason"] = "provider response carried no usage_metadata"
        elif kind == "on_tool_start":
            self._tool_starts[event.get("run_id")] = time.perf_counter()
            raw_input = data.get("input")
            record["input"] = _clip(raw_input, 700)
            if isinstance(raw_input, dict):
                record["tool_args"] = {
                    key: _clip(raw_input.get(key), 300)
                    for key in ("subagent_type", "file_path", "query", "reference_id", "topic")
                    if raw_input.get(key) is not None
                }
        elif kind == "on_tool_end":
            started = self._tool_starts.pop(event.get("run_id"), None)
            if started is not None:
                record["duration_s"] = round(time.perf_counter() - started, 3)
            record["output"] = _clip(data.get("output"), 700)

        self.events.append(record)
        if self._sink is not None:
            self._sink.write(
                json.dumps(_sanitize(record, _secrets()), ensure_ascii=False, default=str) + "\n"
            )
            self._sink.flush()

    # -- aggregation -----------------------------------------------------
    def model_calls(self) -> list[dict[str, Any]]:
        return [event for event in self.events if event["event"] == "on_chat_model_end"]

    def tool_calls(self) -> list[dict[str, Any]]:
        return [event for event in self.events if event["event"] == "on_tool_end"]

    def summarization_calls(self) -> list[dict[str, Any]]:
        return [event for event in self.events if event["event"] == "on_chat_model_end" and event.get("is_summarization")]

    def usage_summary(self) -> dict[str, Any]:
        buckets = {"main": [], "summarization": [], "subagent": []}
        for call in self.model_calls():
            if call.get("is_summarization"):
                buckets["summarization"].append(call)
            elif _is_subagent(call):
                buckets["subagent"].append(call)
            else:
                buckets["main"].append(call)
        summary: dict[str, Any] = {}
        for bucket, calls in buckets.items():
            known = [call for call in calls if call.get("usage")]
            summary[bucket] = {
                "model_requests": len(calls),
                "requests_with_usage": len(known),
                "requests_without_usage": len(calls) - len(known),
                "input_tokens": sum(int((call["usage"] or {}).get("input_tokens") or 0) for call in known),
                "output_tokens": sum(int((call["usage"] or {}).get("output_tokens") or 0) for call in known),
                "total_tokens": sum(int((call["usage"] or {}).get("total_tokens") or 0) for call in known),
            }
        summary["total"] = {
            key: sum(summary[bucket][key] for bucket in ("main", "summarization", "subagent"))
            for key in (
                "model_requests",
                "requests_with_usage",
                "requests_without_usage",
                "input_tokens",
                "output_tokens",
                "total_tokens",
            )
        }
        return summary

    def output(self) -> dict[str, Any]:
        summary = self.usage_summary()
        return {
            "collector": self.name,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_s": self.duration_s,
            "usage": summary,
            "events": self.events,
        }


def _is_subagent(call: dict[str, Any]) -> bool:
    return str(call.get("checkpoint_ns") or "").startswith("tools:")


# ---------------------------------------------------------------------------
# State evidence and result files
# ---------------------------------------------------------------------------
def state_evidence(values: dict[str, Any], *, preview: int = 350) -> dict[str, Any]:
    messages = list(values.get("messages") or [])
    files = values.get("files") or {}
    event = values.get("_summarization_event") or {}
    summary_message = event.get("summary_message")
    final_text = ""
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            text = _content_text(message.content).strip()
            if text:
                final_text = text
                break
    return {
        "message_count": len(messages),
        "messages": [message_digest(message, preview=preview) for message in messages],
        "tool_messages": [
            {
                "name": message.name,
                "tool_call_id": getattr(message, "tool_call_id", None),
                "chars": len(_content_text(message.content)),
                "preview": _clip(_content_text(message.content), preview),
            }
            for message in messages
            if isinstance(message, ToolMessage)
        ],
        "files": {
            path: {
                "chars": len(_content_text((data or {}).get("content", ""))),
                "preview": _clip(_content_text((data or {}).get("content", "")), preview),
            }
            for path, data in files.items()
        },
        "summarization_event": {
            "file_path": event.get("file_path"),
            "cutoff_index": event.get("cutoff_index"),
            "summary_preview": _clip(_content_text(getattr(summary_message, "content", "")), 1200)
            if summary_message
            else None,
        }
        if event
        else None,
        "final_ai_text": final_text,
    }


def workspace_inventory(files: dict[str, Any]) -> dict[str, Any]:
    entries = []
    for path, data in sorted((files or {}).items()):
        content = _content_text((data or {}).get("content", ""))
        entries.append({"path": path, "chars": len(content), "bytes": len(content.encode("utf-8"))})
    def bucket(prefix: str) -> dict[str, Any]:
        items = [item for item in entries if item["path"].startswith(prefix)]
        return {"files": len(items), "bytes": sum(item["bytes"] for item in items)}
    return {
        "total": {"files": len(entries), "bytes": sum(item["bytes"] for item in entries)},
        "workspace": bucket("/workspace/"),
        "large_tool_results": bucket("/large_tool_results/"),
        "conversation_history": bucket("/conversation_history/"),
        "skills": bucket("/skills/"),
        "entries": entries,
    }


def _sanitize(value: Any, secrets: list[str]) -> Any:
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, "***")
        return _SECRET_PATTERN.sub("***", value)
    if isinstance(value, list):
        return [_sanitize(item, secrets) for item in value]
    if isinstance(value, dict):
        return {str(key): _sanitize(item, secrets) for key, item in value.items()}
    return value


def _secrets() -> list[str]:
    values = [
        os.getenv("TAVILY_API_KEY") or "",
        os.getenv("APIFY_TOKEN") or "",
        os.getenv(MODEL_API_KEY_ENV) or "",
    ]
    try:
        values.append(require_api_key())
    except RuntimeError:
        pass
    return values


def save_result(name: str, payload: dict[str, Any]) -> Path:
    RESULTS.mkdir(parents=True, exist_ok=True)
    path = RESULTS / f"{name}.json"
    path.write_text(
        json.dumps(_sanitize(payload, _secrets()), ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    return path


def save_raw_log(name: str, events: list[dict[str, Any]]) -> Path:
    raw_dir = RESULTS / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    path = raw_dir / f"{name}.jsonl"
    with path.open("w", encoding="utf-8") as handle:
        for event in events:
            handle.write(
                json.dumps(_sanitize(event, _secrets()), ensure_ascii=False, default=str) + "\n"
            )
    return path


def base_evidence(name: str, notes: Iterable[str] = ()) -> dict[str, Any]:
    return {
        "experiment": name,
        "generated_at": utc_now(),
        "runtime": runtime_info(),
        "service": SERVICE,
        "model_provider_note": (
            "DeepSeek-V4.1-Flash 通过 DashScope OpenAI 兼容端点调用。直接 DeepSeek 账户余额在"
            "首次 A 运行中耗尽（402 Insufficient Balance），该失败运行单独留存；本轮结论不依赖"
            "DeepSeek 官方端点。"
        ),
        "thresholds": {
            "production_trigger_tokens": PRODUCTION_TRIGGER_TOKENS,
            "production_keep_messages": PRODUCTION_KEEP_MESSAGES,
            "production_offload_tokens": PRODUCTION_OFFLOAD_TOKENS,
            "app_window_tokens": APP_WINDOW_TOKENS,
        },
        "notes": list(notes),
    }


# ---------------------------------------------------------------------------
# Citation helpers (offline verification inputs)
# ---------------------------------------------------------------------------
def extract_citations(text: str) -> dict[str, list[str]]:
    return {
        "refs": sorted(set(REF_ID_PATTERN.findall(text or ""))),
        "urls": sorted(set(URL_PATTERN.findall(text or ""))),
    }


def reference_claims(references: dict[str, dict[str, Any]], ref_id: str) -> str:
    """Return the citable text for a REF id (`REF-01` or `REF-01-A`)."""

    match = re.fullmatch(r"(REF-\d{2})(?:-([A-Z]))?", ref_id.strip().upper())
    if not match:
        return ""
    ref = references.get(match.group(1), {})
    if match.group(2):
        return ref.get("bullets", {}).get(ref_id.strip().upper(), "")
    return ref.get("text", "")


__all__ = [
    "APP_WINDOW_TOKENS",
    "EXPERIMENT_OFFLOAD_TOKENS",
    "EXPERIMENT_KEEP_MESSAGES",
    "EXPERIMENT_TRIGGER_TOKENS",
    "Ledger",
    "PRODUCTION_OFFLOAD_TOKENS",
    "PRODUCTION_TRIGGER_TOKENS",
    "RESULTS",
    "RISK_CODE_PATTERN",
    "SKILL_BODY_MARKER",
    "SKILL_NAME",
    "SKILL_PATH",
    "SKILL_REFERENCE",
    "TraceCollector",
    "assemble",
    "base_evidence",
    "build_agent",
    "extract_citations",
    "load_references",
    "make_model",
    "open_saver",
    "pending_writes",
    "reference_claims",
    "reset_threads",
    "save_raw_log",
    "save_result",
    "skill_files",
    "state_evidence",
    "table_stats",
    "thread_checkpoints",
    "thread_stats",
    "utc_now",
    "workspace_inventory",
]
