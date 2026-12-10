"""Stream-event capture and result files for the spike experiments.

The recorder only observes framework events. It does not execute tools or alter
agent behavior.
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from langchain_core.messages import BaseMessage

from common.config import SPIKE_ROOT, require_api_key, runtime_versions

RESULTS_ROOT = SPIKE_ROOT / "results" / "01_native_harness"
_SECRET_PATTERN = re.compile(r"sk-[A-Za-z0-9_-]{8,}")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clip(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + f"... [truncated, {len(text)} chars total]"


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(str(block.get("text", "")))
                elif block.get("type") in {"image", "audio", "video", "file"}:
                    parts.append(f"[{block.get('type')} block]")
        return "\n".join(parts)
    return str(content)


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


def message_digest(message: Any, *, preview: int = 500) -> dict[str, Any]:
    text = _content_text(_field(message, "content", ""))
    tool_calls = _field(message, "tool_calls", None) or []
    digest: dict[str, Any] = {
        "type": _message_type(message),
        "name": _field(message, "name", None),
        "content_chars": len(text),
        "content_preview": _clip(text, preview),
    }
    if tool_calls:
        digest["tool_calls"] = [
            {
                "name": call.get("name"),
                "id": call.get("id"),
                "args": _clip(call.get("args", {}), 400),
            }
            for call in tool_calls
        ]
    tool_call_id = _field(message, "tool_call_id", None)
    if tool_call_id:
        digest["tool_call_id"] = tool_call_id
    status = _field(message, "status", None)
    if status:
        digest["status"] = status
    return digest


def messages_digest(messages: Iterable[Any], *, preview: int = 500) -> list[dict[str, Any]]:
    return [message_digest(message, preview=preview) for message in messages]


def _input_messages(event_input: Any) -> list[Any]:
    messages = event_input.get("messages") if isinstance(event_input, dict) else event_input
    if not isinstance(messages, list):
        return []
    # Chat-model callbacks may receive a batch: [[SystemMessage, HumanMessage]].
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


class EventRecorder:
    """Collects a compact, sanitized projection of `astream_events` output."""

    def __init__(self, name: str, *, probes: Iterable[str] = ()) -> None:
        self.name = name
        self.probes = list(probes)
        self.events: list[dict[str, Any]] = []
        self.usage = {
            "model_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
        }
        self._started = time.perf_counter()
        self._tool_starts: dict[str, float] = {}
        self._seen_model_ends: set[str] = set()

    # ------------------------------------------------------------------
    # Event handling
    # ------------------------------------------------------------------
    async def stream(self, agent, agent_input: Any, config: dict[str, Any]) -> None:
        async for event in agent.astream_events(agent_input, config, version="v2"):
            self.handle(event)

    def handle(self, event: dict[str, Any]) -> None:
        kind = event.get("event")
        if kind not in {"on_chat_model_start", "on_chat_model_end", "on_tool_start", "on_tool_end"}:
            return
        record: dict[str, Any] = {
            "seq": len(self.events) + 1,
            "event": kind,
            "t": round(time.perf_counter() - self._started, 3),
            "name": event.get("name"),
            "run_id": event.get("run_id"),
            "parent_ids": list(event.get("parent_ids") or [])[-2:],
            "agent": _selected_metadata(event).get("lc_agent_name"),
            "metadata": _selected_metadata(event),
        }
        data = event.get("data") or {}

        if kind == "on_chat_model_start":
            messages = _input_messages(data.get("input"))
            full_text = "\n".join(_content_text(_field(message, "content", "")) for message in messages)
            system_text = ""
            if messages and _message_type(messages[0]) in {"system", "developer"}:
                system_text = _content_text(_field(messages[0], "content", ""))
            record["model"] = data.get("model") or event.get("name")
            record["message_count"] = len(messages)
            record["system_chars"] = len(system_text)
            record["system_preview"] = _clip(system_text, 1200)
            record["messages"] = messages_digest(messages)
            if self.probes:
                record["probe_hits"] = {probe: probe in full_text for probe in self.probes}
        elif kind == "on_chat_model_end":
            if event.get("run_id") in self._seen_model_ends:
                return
            self._seen_model_ends.add(event.get("run_id"))
            output = data.get("output")
            record["response"] = message_digest(output, preview=800)
            usage = _field(output, "usage_metadata", None) or {}
            if usage:
                self.usage["input_tokens"] += int(usage.get("input_tokens") or 0)
                self.usage["output_tokens"] += int(usage.get("output_tokens") or 0)
                self.usage["total_tokens"] += int(usage.get("total_tokens") or 0)
                record["usage"] = dict(usage)
            self.usage["model_calls"] += 1
        elif kind == "on_tool_start":
            self._tool_starts[event.get("run_id")] = time.perf_counter()
            record["input"] = _clip(data.get("input"), 800)
        elif kind == "on_tool_end":
            started = self._tool_starts.pop(event.get("run_id"), None)
            if started is not None:
                record["started_at"] = round(started - self._started, 3)
                record["duration_s"] = round(time.perf_counter() - started, 3)
                record["t_end"] = round(started - self._started + record["duration_s"], 3)
            record["output"] = _clip(data.get("output"), 900)

        self.events.append(record)

    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------
    def export(self, evidence: dict[str, Any], notes: list[str] | None = None) -> dict[str, Any]:
        return {
            "experiment": self.name,
            "generated_at": _utc_now(),
            "runtime": runtime_versions(),
            "notes": notes or [],
            "usage": self.usage,
            "evidence": evidence,
            "events": self.events,
        }

    def summary_line(self) -> str:
        return (
            f"model_calls={self.usage['model_calls']} "
            f"input_tokens={self.usage['input_tokens']} "
            f"output_tokens={self.usage['output_tokens']} "
            f"total_tokens={self.usage['total_tokens']} "
            f"events={len(self.events)}"
        )


def state_evidence(values: dict[str, Any], *, preview: int = 600) -> dict[str, Any]:
    """Summarize a LangGraph state snapshot for result JSON."""

    from langchain_core.messages import AIMessage

    messages = list(values.get("messages") or [])
    files = values.get("files") or {}
    summarization = values.get("_summarization_event")
    summary_evidence = None
    if summarization:
        summary_evidence = {
            "cutoff_index": summarization.get("cutoff_index"),
            "created_at_index": summarization.get("created_at_index"),
            "file_path": summarization.get("file_path"),
            "summary_message": message_digest(summarization.get("summary_message"), preview=preview)
            if summarization.get("summary_message")
            else None,
        }

    final_text = ""
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            text = _content_text(message.content).strip()
            if text:
                final_text = text
                break

    return {
        "message_count": len(messages),
        "messages": messages_digest(messages, preview=preview),
        "files": {
            path: {
                "chars": len(_content_text((data or {}).get("content", ""))),
                "preview": _clip(_content_text((data or {}).get("content", "")), preview),
            }
            for path, data in files.items()
        },
        "skills_metadata": values.get("skills_metadata"),
        "summarization_event": summary_evidence,
        "final_ai_text": final_text,
    }


def _sanitize(value: Any, secrets: list[str]) -> Any:
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, "***")
        return _SECRET_PATTERN.sub("sk-***", value)
    if isinstance(value, list):
        return [_sanitize(item, secrets) for item in value]
    if isinstance(value, dict):
        return {str(key): _sanitize(item, secrets) for key, item in value.items()}
    return value


def save_result(name: str, payload: dict[str, Any]) -> Path:
    RESULTS_ROOT.mkdir(parents=True, exist_ok=True)
    path = RESULTS_ROOT / f"{name}.json"
    clean = _sanitize(payload, [require_api_key()])
    path.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def save_raw_log(name: str, events: list[dict[str, Any]]) -> Path:
    raw_dir = RESULTS_ROOT / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    path = raw_dir / f"{name}.jsonl"
    with path.open("w", encoding="utf-8") as handle:
        for event in events:
            handle.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
    return path
