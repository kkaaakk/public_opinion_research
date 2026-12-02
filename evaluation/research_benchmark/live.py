"""Fixed evidence and receipt-level measurements for experiments 01 and 04."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections import Counter, defaultdict
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from typing import Annotated
from urllib.parse import urlsplit

from agents import OpenAIChatCompletionsModel
from agents.tool_context import ToolContext
from dotenv import dotenv_values
from pydantic import Field
from pytest import MonkeyPatch
from sqlalchemy import text

from evaluation.research_benchmark.common import ROOT, now
from open_deep_research.budget import TOKEN_FIELDS, BudgetManager
from open_deep_research.llm import generation
from open_deep_research.models.providers import (
    credential_env_name,
    parse_model_ref,
    resolve_api_key,
    resolve_base_url,
)
from open_deep_research.runtime import sdk_context, sdk_runtime
from open_deep_research.runtime.sdk_context import AgentContext, SDKContextHarness
from open_deep_research.runtime.tool_executor import ToolExecutor, _ToolRejected
from open_deep_research.tools import business_tool
from open_deep_research.tools.manager import ToolManager
from open_deep_research.web.run_data import loads
from open_deep_research.workflow import manager
from open_deep_research.workflow.dbos_config import domain_engine
from open_deep_research.workflow.execution import stage_context

DIRECTORY = Path(__file__).resolve().parent
DEFAULT_CONFIG = DIRECTORY / "live_config.json"
CASE_FILE = DIRECTORY / "case.json"
CASE = json.loads(CASE_FILE.read_text(encoding="utf-8"))
READ_MODEL_SLOTS = 2
EARLY = tuple(id_ for id_, item in CASE["records"].items() if item.get("early_archive"))
RESEARCH_ROLES = ("public_signal", "internal_knowledge")


def config_from(path, *, arm=None):
    options = json.loads(path.read_text(encoding="utf-8"))
    options["enabled_business_agents"] = (
        ["public_signal"] if arm else list(RESEARCH_ROLES)
    )
    options["memory"]["compression_enabled"] = arm == "C"
    return options


def provider_refs(config, *, summary):
    refs = {config["research_model"], config["final_report_model"]}
    if summary:
        refs.add(config["rolling_compaction_model"])
    return sorted(refs)


@contextmanager
def credentials(config, *, summary):
    # Load only the approved model providers' own environment variables.
    # No operator config, credentials, or endpoint URLs enter Workflow input.
    refs = provider_refs(config, summary=summary)
    private = dotenv_values(ROOT / ".env", interpolate=False)
    endpoints = {"deepseek": "DEEPSEEK_API_BASE", "volcengine": "ARK_BASE_URL"}
    official = {
        "deepseek": "api.deepseek.com",
        "volcengine": "ark.cn-beijing.volces.com",
    }
    with MonkeyPatch.context() as patch:
        patch.setenv("GET_API_KEYS_FROM_CONFIG", "false")
        for ref in map(parse_model_ref, refs):
            name = credential_env_name(ref.provider)
            if ref.provider not in endpoints:
                raise ValueError(
                    "The live benchmark supports DeepSeek and Volcengine configurations"
                )
            for key in (name, endpoints[ref.provider]):
                if not os.getenv(key) and private.get(key):
                    patch.setenv(key, private[key])
        availability = {
            name: {
                "configured": bool(resolve_api_key(name)),
                "official_endpoint": urlsplit(resolve_base_url(name)).hostname
                == official[parse_model_ref(name).provider],
            }
            for name in refs
        }
        yield availability


def case_metadata(config_path, availability):
    return {
        "dataset": CASE["version"],
        "dataset_sha256": sha256(CASE_FILE.read_bytes()).hexdigest(),
        "config_sha256": sha256(config_path.read_bytes()).hexdigest(),
        "providers": availability,
        "model_concurrency_limit": READ_MODEL_SLOTS,
        "chat_settings": {"temperature": 0.0, "thinking": "disabled"},
    }


def record_url(record_id):
    return f"https://evidence.example.test/records/{record_id.lower()}"


def render(record_id, *, large):
    item = CASE["records"][record_id]
    head = (
        f"{record_id} | {item['title']}\nSource: {record_url(record_id)}\n"
        f"{item['synopsis']}\n"
    )
    foot = "\nVerified archive entry: " + item["fact"] + "\n"
    if not large:
        return head + foot
    # Generate a reproducible ancillary export with distinct, irrelevant index rows.
    rows = [
        f"{record_id}-{i:03d} queue_checksum={(i + 17) * 2654435761 & 0xFFFFFFFF:08x}"
        f" location=archive-{i % 11:02d} review=retained event=queue-index\n"
        for i in range(item["pad_rows"])
    ]
    at = 19 if item.get("early_archive") else 0
    return head + "".join(rows[:at]) + foot + "".join(rows[at:])


def assignment(ids, *, large, role):
    tool = "fixed_public_record" if role == "public_signal" else "fixed_internal_record"
    text_ = (
        f"Use {tool} to read exactly these records in order: {', '.join(ids)}. "
        "Make one record call per model turn. Continue until every listed record has been read. "
        "Keep its record ID, signed archive code, factual details, and the exact source URL. "
        "Distinguish verified statements, limits, and any disputed claim. Put the facts and "
        "citations in the Markdown report, and list any discrepancies in evidence_gaps."
    )
    if large:
        text_ += (
            " The numerous queue-index lines are ancillary export metadata. After all eight calls, "
            "if P01 and P02 were returned as previews with result_ref, use get_tool_result with "
            "their original result_ref, offset=0 and limit=2400 to read the signed archive entries. "
            "Recover both early records, even if those references now appear in a summary. "
            "When the complete record was already returned, extract the same entries inline. "
            "Keep the manufacturer scope and the regulator's correction distinct."
        )
    return text_


def score(text_, ids):
    normalized = text_.casefold().replace("‑", "-").replace("–", "-")

    def contains(term):
        return (
            bool(re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", normalized))
            if term.isdecimal()
            else term in normalized
        )

    results = {}
    for id_ in ids:
        item = CASE["records"][id_]
        terms = {term: contains(term) for term in item["terms"]}
        results[id_] = {"terms": terms, "source": record_url(id_) in normalized}
    return results


def recall(results):
    return sum(all(row["terms"].values()) and row["source"] for row in results.values())


def qualified_positive(value):
    """Conservatively detect the explicit nationwide correction in a public report."""
    return bool(
        re.search(
            r"(?:nationwide[^.!?\n]{0,65}(?:false|mislead|incorrect|refut|untrue|not)|"
            r"(?:false|mislead|incorrect|refut|untrue|not)[^.!?\n]{0,65}nationwide)",
            value.casefold(),
        )
    )


class Observations:
    def __init__(self, *, scripted_coordinator=False):
        self.runs = defaultdict(
            lambda: {
                "lookups": [],
                "l1": [],
                "l2": [],
                "retrievals": [],
                "models": {},
                "specialists": [],
                "manager": [],
                "summary_errors": [],
            }
        )
        self.arms = {}
        self.slots = asyncio.Semaphore(READ_MODEL_SLOTS)
        self.model_meta = ContextVar("benchmark_model_meta", default=None)
        self.summary = ContextVar("benchmark_summary", default=False)
        self.scripted_coordinator = scripted_coordinator

    def lookup(self, run_id, role, record_id):
        self.runs[run_id]["lookups"].append({"role": role, "record_id": record_id})
        prefix = "P" if role == "public_signal" else "I"
        if not record_id.startswith(prefix) or record_id not in CASE["records"]:
            raise _ToolRejected("Unknown synthetic record ID for this role.")
        return render(
            record_id,
            large=self.arms[run_id] in {"A", "B", "C"} and role == "public_signal",
        )

    def install(self, patch):
        @business_tool(
            domain="web_search",
            name_override="fixed_public_record",
            description_override="Fetch one fixed public source given its exact P01–P08 record ID.",
        )
        async def public(
            context: ToolContext[AgentContext],
            record_id: Annotated[str, Field(min_length=3, max_length=3)],
        ):
            return self.lookup(
                stage_context.get().run_id, "public_signal", record_id.upper()
            )

        @business_tool(
            domain="rag",
            name_override="fixed_internal_record",
            description_override="Fetch one synthetic internal source given its exact I01–I03 record ID.",
        )
        async def internal(
            context: ToolContext[AgentContext],
            record_id: Annotated[str, Field(min_length=3, max_length=3)],
        ):
            return self.lookup(
                stage_context.get().run_id, "internal_knowledge", record_id.upper()
            )

        async def discover(_config, role, _spec):
            return [
                public if role == "public_signal" else internal,
                *ToolManager.memory_tools(),
            ]

        patch.setattr(manager, "discover_role_tools", discover)
        self._instrument_models(patch)
        self._instrument_context(patch)
        self._instrument_tools(patch)

    def _instrument_models(self, patch):
        original_meter = generation.metered_model_response
        settle_model = BudgetManager.settle_model
        original_summary = sdk_context.summarize_history
        original_chat = OpenAIChatCompletionsModel.get_response

        async def metered(model_ref, request, **kwargs):
            scope = stage_context.get()
            summary = self.summary.get()
            fixed = (
                self.scripted_coordinator
                and not summary
                and scope
                and scope.name == "manager_research"
            )
            meta = {
                "model": "fixture:coordinator" if fixed else model_ref,
                "stage": scope.name if scope is not None else None,
                "component": "summary"
                if summary
                else "fixed_coordination"
                if fixed
                else "agent_or_plan",
            }

            async def bounded(durable):
                async with self.slots:
                    meta["sent_utc"] = now()
                    start = perf_counter()
                    try:
                        async with asyncio.timeout(80):
                            return await request(durable)
                    finally:
                        meta["request_duration_s"] = round(perf_counter() - start, 4)

            token = self.model_meta.set(meta)
            try:
                return await original_meter(model_ref, bounded, **kwargs)
            finally:
                self.model_meta.reset(token)

        async def settle(run_id, call_id, status, usage):
            await settle_model(run_id, call_id, status, usage)
            self.runs[run_id]["models"][call_id] = {
                **(self.model_meta.get() or {}),
                "status": status,
                "usage": usage,
            }

        async def summarize(*args, **kwargs):
            flag = self.summary.set(True)
            try:
                return await original_summary(*args, **kwargs)
            except Exception as exc:
                scope = stage_context.get()
                if scope:
                    self.runs[scope.run_id]["summary_errors"].append(
                        {
                            "stage": scope.name,
                            "type": type(exc).__name__,
                            "reason": str(exc)
                            if type(exc).__name__ == "ModelOutputError"
                            else None,
                        }
                    )
                raise
            finally:
                self.summary.reset(flag)

        async def chat(sdk_model, *args, model_settings, **kwargs):
            scope = stage_context.get()
            model_settings = replace(
                model_settings,
                temperature=0.0,
                extra_body={
                    **(model_settings.extra_body or {}),
                    "thinking": {"type": "disabled"},
                },
                parallel_tool_calls=(
                    False
                    if scope
                    and scope.name
                    in {"public_signal_agent", "internal_knowledge_agent"}
                    and kwargs.get("tools")
                    else model_settings.parallel_tool_calls
                ),
            )
            return await original_chat(
                sdk_model, *args, model_settings=model_settings, **kwargs
            )

        patch.setattr(generation, "metered_model_response", metered)
        patch.setattr(sdk_runtime, "metered_model_response", metered)
        patch.setattr(BudgetManager, "settle_model", staticmethod(settle))
        patch.setattr(sdk_context, "summarize_history", summarize)
        patch.setattr(OpenAIChatCompletionsModel, "get_response", chat)

    def _instrument_context(self, patch):
        original_observe = SDKContextHarness._observe
        original_invocation = SDKContextHarness.invocation
        original_manager = manager._ManagerResearch.run

        async def observe(harness, kind, **metadata):
            if kind == "harness" and metadata.get("stage") == "rolling_compact":
                self.runs[harness.run_id]["l2"].append(
                    {"role": harness.role, **metadata}
                )
            return await original_observe(harness, kind, **metadata)

        @asynccontextmanager
        async def invocation(harness):
            scope = stage_context.get()
            span = {
                "role": harness.role,
                "task_id": harness.task_id,
                "start": perf_counter(),
            }
            try:
                async with original_invocation(harness):
                    yield
            finally:
                if scope is not None and harness.role in RESEARCH_ROLES:
                    self.runs[scope.run_id]["specialists"].append(
                        {**span, "end": perf_counter()}
                    )

        async def run(manager_):
            scope = stage_context.get()
            started = perf_counter()
            try:
                return await original_manager(manager_)
            finally:
                self.runs[scope.run_id]["manager"].append(
                    round(perf_counter() - started, 4)
                )

        patch.setattr(SDKContextHarness, "_observe", observe)
        patch.setattr(SDKContextHarness, "invocation", invocation)
        patch.setattr(manager._ManagerResearch, "run", run)

    def _instrument_tools(self, patch):
        offload = ToolExecutor._externalize
        perform = ToolExecutor._perform

        async def externalize(executor, harness, record, output):
            if self.arms.get(harness.run_id) == "A":
                return output
            result = await offload(executor, harness, record, output)
            if record.result_ref:
                payload = json.loads(result)
                self.runs[harness.run_id]["l1"].append(
                    {
                        "role": harness.role,
                        "record_id": output.split(" | ", 1)[0],
                        "ref": record.result_ref,
                        "original_chars": len(output),
                        "previewed": payload.get("offloaded", False),
                    }
                )
            return result

        async def read(executor, record, tool, context, arguments, *args):
            harness = context.context.harness
            if record.tool_name != "get_tool_result":
                return await perform(executor, record, tool, context, arguments, *args)
            summary = harness.history_summary
            output = await perform(executor, record, tool, context, arguments, *args)
            params = json.loads(arguments)
            try:
                page = json.loads(output)
            except (TypeError, ValueError):
                page = {}
            ref = params.get("result_ref")
            data = self.runs[harness.run_id]
            record_id = next(
                (row["record_id"] for row in data["l1"] if row["ref"] == ref), None
            )
            content = page.get("content", "") if isinstance(page, dict) else ""
            sources = CASE["records"]
            data["retrievals"].append(
                {
                    "role": harness.role,
                    "ref": ref,
                    "record_id": record_id,
                    "offset": params.get("offset", 0),
                    "returned_chars": len(content),
                    "archive_recovered": record_id in sources
                    and sources[record_id]["fact"] in content,
                    "summary_version": summary["version"] if summary else None,
                    "ref_in_summary": bool(
                        summary
                        and (ref in summary["text"] or ref in summary["progress"])
                    )
                    if ref
                    else False,
                }
            )
            return output

        patch.setattr(ToolExecutor, "_externalize", externalize)
        patch.setattr(ToolExecutor, "_perform", read)

    def results(self, run_id):
        data = self.runs[run_id]
        with domain_engine().connect() as db:
            ledger = BudgetManager.get_usage(db, run_id)
            params = {"r": run_id}
            receipts = db.execute(
                text(
                    "SELECT id,status,usage FROM por_domain.model_attempts WHERE run_id=:r"
                ),
                params,
            )
            model_calls = {
                row.id: [
                    row.status,
                    loads(row.usage) if row.usage is not None else None,
                ]
                for row in receipts
            }
            tool_counts = dict(
                db.execute(
                    text(
                        "SELECT name,count(*) FROM por_domain.tool_calls WHERE run_id=:r GROUP BY name"
                    ),
                    params,
                ).all()
            )
        calls = data["models"]
        summary = [r["usage"] for r in calls.values() if r["component"] == "summary"]
        paid = [r for r in calls.values() if r["component"] != "fixed_coordination"]
        provider_usage = {
            **{k: sum(r["usage"][k] for r in paid) for k in TOKEN_FIELDS},
            "model_calls": len(paid),
            "usage_complete": all(r["usage"]["usage_complete"] for r in paid),
        }
        consistent = (
            model_calls == {key: [r["status"], r["usage"]] for key, r in calls.items()}
            and ledger["model_calls"] == len(calls)
            and all(
                ledger[k] == sum(row["usage"][k] for row in calls.values())
                for k in TOKEN_FIELDS
            )
        )
        spans = sorted(data["specialists"], key=lambda row: row["start"])
        origin = spans[0]["start"] if spans else 0
        return {
            **{
                key: data[key]
                for key in (
                    "lookups",
                    "l1",
                    "l2",
                    "retrievals",
                    "manager",
                    "summary_errors",
                )
            },
            "specialists": [
                {
                    "role": s["role"],
                    "task_id": s["task_id"],
                    "start_s": round(s["start"] - origin, 4),
                    "end_s": round(s["end"] - origin, 4),
                    "duration_s": round(s["end"] - s["start"], 4),
                }
                for s in spans
            ],
            "models": calls,
            "tool_receipts_by_name": tool_counts,
            "ledger": ledger,
            "ledger_matches_recorded_usage": consistent,
            "provider_usage": provider_usage,
            "fixed_coordination_calls": len(calls) - len(paid),
            "peak_input_tokens": max(
                (row["usage"]["input_tokens"] for row in paid), default=0
            ),
            "summary_usage": {
                **{k: sum(row[k] for row in summary) for k in TOKEN_FIELDS},
                "model_calls": len(summary),
            },
            "provider_request_counts": dict(Counter(row["model"] for row in paid)),
        }
