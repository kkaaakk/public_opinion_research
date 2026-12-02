"""Atomic Run admission, physical call receipts and usage queries."""

from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager
from typing import Any, Mapping, cast
from uuid import uuid4

from langchain_core.messages.ai import UsageMetadata, add_usage
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from open_deep_research.configuration import Configuration
from open_deep_research.llm.errors import ModelInvocationError

BUDGET_COUNTER_FIELDS = ("model_calls", "tool_calls", "search_calls")
TOKEN_FIELDS = ("input_tokens", "output_tokens", "total_tokens")
TOKEN_DETAIL_FIELDS = ("input_token_details", "output_token_details")
BUDGET_LIST_FIELDS = ("budget_warnings", "degradation_reasons")
MODEL_LIMITS = ("model_calls", "input_tokens", "output_tokens")
TOOL_LIMITS = ("tool_calls", "search_calls")
SEARCH_TOOL_NAMES = {"web_search", "rag_search"}
CALL_OUTCOMES = frozenset({"returned", "failed", "cancelled"})


class BudgetExceeded(RuntimeError):
    """Reject a Run call before execution when a limit is exhausted."""

    def __init__(self, resource: str | None = None):
        self.resource = resource
        super().__init__(
            f"Run budget exhausted ({resource})" if resource else "Run budget exhausted"
        )


class BudgetManager:
    """Own the Run's counters and the receipts that guard settlement."""

    @staticmethod
    def initialize(db, run_id):
        db.execute(
            text("INSERT INTO por_domain.run_budget(run_id) VALUES (:r)"),
            {"r": run_id},
        )

    @staticmethod
    def _row(db, run_id, *, lock=False):
        from open_deep_research.workflow.execution import ExecutionControlError

        query = "SELECT * FROM por_domain.run_budget WHERE run_id=:r"
        row = (
            db.execute(text(query + (" FOR UPDATE" if lock else "")), {"r": run_id})
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise ExecutionControlError("Run budget is missing")
        return row

    @classmethod
    def get_usage(cls, db, run_id, *, lock=False):
        row = cls._row(db, run_id, lock=lock)
        usage = normalize_budget_usage(row)
        cache = {
            name: row[column]
            for name, column in (
                ("cache_read", "cache_read_tokens"),
                ("cache_creation", "cache_creation_tokens"),
            )
            if row[column]
        }
        if cache:
            usage["input_token_details"] = cache
        if reasoning := row["reasoning_tokens"]:
            usage["output_token_details"] = {"reasoning": reasoning}
        usage["usage_complete"] = row["models_with_usage"] == row["model_calls"]
        return usage

    @staticmethod
    def has_unsettled_calls(db, run_id):
        return bool(db.scalar(
            text("""SELECT EXISTS (
                SELECT 1 FROM por_domain.model_attempts WHERE run_id=:r AND status='admitted'
                UNION ALL
                SELECT 1 FROM por_domain.tool_calls WHERE run_id=:r AND status='admitted'
            )"""),
            {"r": run_id},
        ))

    @staticmethod
    def require_available(config, usage, resources):
        """Check the requested limits against already admitted or settled work."""
        if config.budget_enabled:
            for resource in resources:
                limit = getattr(config, f"max_{resource}")
                if limit is not None and usage[resource] >= limit:
                    raise BudgetExceeded(resource)

    @classmethod
    @contextmanager
    def _admission(cls, scope, workflow_id, executor_id):
        from open_deep_research.workflow.dbos_config import domain_engine
        from open_deep_research.workflow.execution import (
            ExecutionControlError,
            agent_is_closing,
            require_live_execution,
        )

        if scope.owner_task is not None and scope.owner_task.cancelling():
            raise asyncio.CancelledError()
        if agent_is_closing():
            raise asyncio.CancelledError()
        try:
            with domain_engine().begin() as db:
                # Live execution, cancellation and retry share this request lock.
                require_live_execution(
                    db, scope.run_id, workflow_id, executor_id, scope.generation
                )
                yield db
        except SQLAlchemyError as exc:
            raise ExecutionControlError("Budget admission storage unavailable") from exc

    @classmethod
    def admit_model(cls, scope, workflow_id, executor_id):
        from open_deep_research.web.run_data import db_time

        with cls._admission(scope, workflow_id, executor_id) as db:
            if scope.expires_at is not None and db_time(db) >= scope.expires_at:
                raise ModelInvocationError("BriefApprovalExpired")
            cls.require_available(scope.config, cls._row(db, scope.run_id, lock=True), MODEL_LIMITS)
            call_id = uuid4().hex
            db.execute(
                text("""UPDATE por_domain.run_budget
                    SET model_calls=model_calls+1, updated_at=clock_timestamp() WHERE run_id=:r"""),
                {"r": scope.run_id},
            )
            db.execute(
                text("""INSERT INTO por_domain.model_attempts(run_id,id,stage_id,status)
                    VALUES (:r,:id,:stage,'admitted')"""),
                {"r": scope.run_id, "id": call_id, "stage": scope.stage_id},
            )
            return call_id

    @classmethod
    def admit_tool(cls, scope, workflow_id, executor_id, name, *, search, internal):
        search = search and not internal
        with cls._admission(scope, workflow_id, executor_id) as db:
            if not internal:
                cls.require_available(
                    scope.config, cls._row(db, scope.run_id, lock=True),
                    TOOL_LIMITS if search else TOOL_LIMITS[:1],
                )
                db.execute(
                    text("""UPDATE por_domain.run_budget
                        SET tool_calls=tool_calls+1, search_calls=search_calls+:search,
                            updated_at=clock_timestamp() WHERE run_id=:r"""),
                    {"r": scope.run_id, "search": int(search)},
                )
            call_id = uuid4().hex
            db.execute(
                text("""INSERT INTO por_domain.tool_calls(run_id,id,name,search,internal)
                    VALUES (:r,:id,:name,:search,:internal)"""),
                {
                    "r": scope.run_id,
                    "id": call_id,
                    "name": name,
                    "search": search,
                    "internal": internal,
                },
            )
            return call_id

    @classmethod
    def admit_agent(cls, scope, workflow_id, executor_id):
        """Check execution ownership without allocating a business tool receipt."""
        with cls._admission(scope, workflow_id, executor_id):
            pass

    @classmethod
    async def settle_model(cls, run_id, call_id, status, usage):
        """Finish the owned write, retrying the same receipt after a lost ACK."""
        from open_deep_research.workflow.dbos_config import FACT_WRITE_GRACE_SECONDS
        from open_deep_research.workflow.execution import (
            ExecutionControlError,
            finish_owned,
        )

        async def commit():
            deadline = time.monotonic() + FACT_WRITE_GRACE_SECONDS
            while True:
                try:
                    await asyncio.to_thread(
                        cls._settle_model, run_id, call_id, status, usage
                    )
                    return
                except SQLAlchemyError as exc:
                    if time.monotonic() >= deadline:
                        raise ExecutionControlError(
                            "Could not record model usage"
                        ) from exc
                    await asyncio.sleep(0.5)

        _, cancellation = await finish_owned(asyncio.create_task(commit()))
        if cancellation is not None:
            raise cancellation

    @classmethod
    def _settle_model(cls, run_id, call_id, status, usage):
        from open_deep_research.web.run_data import dumps
        from open_deep_research.workflow.dbos_config import domain_engine
        from open_deep_research.workflow.execution import ExecutionControlError

        if status not in CALL_OUTCOMES:
            raise ValueError(f"Invalid model outcome: {status}")
        keys = {"r": run_id, "id": call_id}
        receipt = dumps(usage)
        with domain_engine().begin() as db:
            cls._row(db, run_id, lock=True)
            changed = db.execute(
                text("""UPDATE por_domain.model_attempts SET status=:status, usage=:usage
                    WHERE run_id=:r AND id=:id AND status='admitted'"""),
                dict(keys, status=status, usage=receipt),
            ).rowcount
            if not changed:
                previous = db.execute(
                    text(
                        "SELECT status,usage FROM por_domain.model_attempts WHERE run_id=:r AND id=:id"
                    ),
                    keys,
                ).one_or_none()
                if previous != (status, receipt):
                    raise ExecutionControlError("Conflicting model usage receipt")
                return
            inputs = usage.get("input_token_details", {})
            outputs = usage.get("output_token_details", {})
            db.execute(
                text("""UPDATE por_domain.run_budget SET input_tokens=input_tokens+:input_tokens,
                    output_tokens=output_tokens+:output_tokens, total_tokens=total_tokens+:total_tokens,
                    cache_read_tokens=cache_read_tokens+:cache_read,
                    cache_creation_tokens=cache_creation_tokens+:cache_creation,
                    reasoning_tokens=reasoning_tokens+:reasoning,
                    models_with_usage=models_with_usage+:complete, updated_at=clock_timestamp()
                    WHERE run_id=:r"""),
                {
                    "r": run_id,
                    **{field: usage[field] for field in TOKEN_FIELDS},
                    "cache_read": inputs.get("cache_read", 0),
                    "cache_creation": inputs.get("cache_creation", 0),
                    "reasoning": outputs.get("reasoning", 0),
                    "complete": int(usage["usage_complete"]),
                },
            )

    @staticmethod
    def settle_tool(run_id, call_id, status):
        from open_deep_research.workflow.dbos_config import domain_engine

        if status not in CALL_OUTCOMES:
            raise ValueError(f"Invalid tool outcome: {status}")
        keys = {"r": run_id, "id": call_id}
        with domain_engine().begin() as db:
            if db.execute(
                text("""UPDATE por_domain.tool_calls SET status=:status
                    WHERE run_id=:r AND id=:id AND status='admitted'"""),
                dict(keys, status=status),
            ).rowcount:
                return True
            return (
                db.scalar(
                    text(
                        "SELECT 1 FROM por_domain.tool_calls WHERE run_id=:r AND id=:id"
                    ),
                    keys,
                )
                is not None
            )


def model_usage(sdk_usage: Any, *, complete: bool | None = None) -> dict[str, Any]:
    """Project actual provider usage for one physical model response."""
    usage = {field: int(getattr(sdk_usage, field, 0) or 0) for field in TOKEN_FIELDS}
    usage["usage_complete"] = any(usage.values()) if complete is None else complete
    for field, names in (
        (
            "input",
            {"cache_read": "cached_tokens", "cache_creation": "cache_write_tokens"},
        ),
        ("output", {"reasoning": "reasoning_tokens"}),
    ):
        details = getattr(sdk_usage, f"{field}_tokens_details", None)
        reported = {
            label: int(count)
            for label, name in names.items()
            if (count := getattr(details, name, 0))
        }
        if reported:
            usage[f"{field}_token_details"] = reported
    return usage


def is_search_tool(name: str, declaration) -> bool:
    """Classify only by registered names and trusted catalog metadata."""
    metadata = getattr(declaration, "metadata", None) or {}
    return (
        name in SEARCH_TOOL_NAMES
        or metadata.get("type") == "search"
        or metadata.get("name") in SEARCH_TOOL_NAMES
    )


def empty_budget_usage() -> dict[str, Any]:
    """Return the public usage fields, including historical display fields."""
    return {
        **dict.fromkeys((*BUDGET_COUNTER_FIELDS, *TOKEN_FIELDS), 0),
        "budget_warnings": [],
        "degradation_reasons": [],
    }


def normalize_budget_usage(value: Any) -> dict[str, Any]:
    """Normalize partial or absent usage for current and historical displays."""
    usage = empty_budget_usage()
    if hasattr(value, "model_dump"):
        value = value.model_dump()
    if not isinstance(value, Mapping):
        return usage

    for field in (*BUDGET_COUNTER_FIELDS, *TOKEN_FIELDS):
        try:
            usage[field] = int(value.get(field, 0) or 0)
        except (TypeError, ValueError):
            usage[field] = 0
    for field in TOKEN_DETAIL_FIELDS:
        details = value.get(field) or {}
        if isinstance(details, Mapping):
            counts = {
                str(key): item
                for key, item in details.items()
                if isinstance(item, int) and not isinstance(item, bool)
            }
            if counts:
                usage[field] = counts
    for field in BUDGET_LIST_FIELDS:
        items = value.get(field) or []
        if isinstance(items, str):
            items = [items]
        usage[field] = [str(item) for item in items if str(item)]
    return usage


def merge_budget_usage(current_value: Any, new_value: Any = None) -> dict[str, Any]:
    """Aggregate historical usage or standalone diagnostics."""
    current = normalize_budget_usage(current_value)
    incoming = normalize_budget_usage(new_value)
    for field in BUDGET_COUNTER_FIELDS:
        current[field] += incoming[field]
    fields = (*TOKEN_FIELDS, *TOKEN_DETAIL_FIELDS)
    current.update(
        cast(
            dict,
            add_usage(
                cast(
                    UsageMetadata,
                    {field: current[field] for field in fields if field in current},
                ),
                cast(
                    UsageMetadata,
                    {field: incoming[field] for field in fields if field in incoming},
                ),
            ),
        )
    )
    for field in BUDGET_LIST_FIELDS:
        current[field] = list(dict.fromkeys(current[field] + incoming[field]))
    return current


def diff_budget_usage(total_value: Any, baseline_value: Any) -> dict[str, Any]:
    """Extract the non-negative usage difference for archived RunFacts."""
    total = normalize_budget_usage(total_value)
    baseline = normalize_budget_usage(baseline_value)
    difference = empty_budget_usage()
    for field in (*BUDGET_COUNTER_FIELDS, *TOKEN_FIELDS):
        difference[field] = max(0, total[field] - baseline[field])
    for field in TOKEN_DETAIL_FIELDS:
        prior = baseline.get(field, {})
        counts = total.get(field, {})
        if counts:
            difference[field] = {
                key: max(0, value - prior.get(key, 0)) for key, value in counts.items()
            }
    for field in BUDGET_LIST_FIELDS:
        difference[field] = [
            item for item in total[field] if item not in baseline[field]
        ]
    return difference


def format_budget_summary(config: Configuration, usage: Any) -> str:
    """Format actual usage for the delivered report."""
    normalized = normalize_budget_usage(usage)
    lines = ["### Budget usage"]
    for field, label in (
        ("model_calls", "Model calls"),
        ("tool_calls", "Tool calls"),
        ("search_calls", "Search calls"),
        ("input_tokens", "Input tokens"),
        ("output_tokens", "Output tokens"),
    ):
        limit = getattr(config, f"max_{field}") if config.budget_enabled else None
        suffix = f" / {limit}" if limit is not None else ""
        lines.append(f"- {label}: {normalized[field]}{suffix}")

    details = normalized.get("input_token_details", {})
    cache_read = details.get("cache_read", 0)
    cache_creation = details.get("cache_creation", 0)
    if cache_read or cache_creation:
        lines.append(f"- Cache tokens (read/creation): {cache_read} / {cache_creation}")
    if reasoning := normalized.get("output_token_details", {}).get("reasoning"):
        lines.append(f"- Reasoning tokens: {reasoning}")
    if not usage.get("usage_complete", True):
        lines.append("- Some model calls have incomplete token usage.")
    return "\n".join(lines)


def append_budget_summary(report: str, config: Configuration, usage: dict) -> str:
    return f"{report.rstrip()}\n\n---\n\n{format_budget_summary(config, usage)}"
