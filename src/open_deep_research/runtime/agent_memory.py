"""Immutable tool outputs and complete specialist artifacts for one Run."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from open_deep_research.web.run_data import digest, dumps
from open_deep_research.workflow.dbos_config import domain_engine
from open_deep_research.workflow.execution import ExecutionControlError, owned_io

_REF = re.compile(r"TOOL_[0-9a-f]{64}|(?:RESEARCH|REPORT)_[0-9a-f]{20}")
_REF_IN_TEXT = re.compile(rf"(?<![A-Za-z0-9_])(?:{_REF.pattern})(?![A-Za-z0-9_])")
_SELECT = text(
    "SELECT value FROM por_domain.agent_memory "
    "WHERE run_id=:run AND role=:role AND ref=:ref"
)


def tool_result_reference(run_id: str, role: str, result: dict) -> str:
    return "TOOL_" + digest((run_id, role, result))


def research_result_reference(run_id: str, role: str, result: dict) -> str:
    return "RESEARCH_" + digest((run_id, role, result))[:20]


def references_in(text: str) -> set[str]:
    return set(_REF_IN_TEXT.findall(text))


def page(content: str, offset: int, limit: int) -> dict:
    end = min(offset + limit, len(content))
    return {
        "offset": offset,
        "next_offset": end if end < len(content) else None,
        "total_chars": len(content),
        "content": content[offset:end],
    }


def _load(run_id: str, role: str, ref: str) -> dict | None:
    with domain_engine().connect() as db:
        return db.scalar(_SELECT, dict(run=run_id, role=role, ref=ref))


def _save(run_id: str, role: str, ref: str, value: Any) -> None:
    with domain_engine().begin() as db:
        keys = dict(run=run_id, role=role, ref=ref)
        inserted = db.execute(
            text(
                "INSERT INTO por_domain.agent_memory(run_id, role, ref, value) "
                "VALUES (:run, :role, :ref, CAST(:value AS jsonb)) "
                "ON CONFLICT (run_id, role, ref) DO NOTHING"
            ),
            {**keys, "value": dumps(value)},
        )
        if inserted.rowcount == 0 and db.scalar(_SELECT, keys) != value:
            raise ExecutionControlError("Conflicting Agent memory record")


async def load_memory(run_id: str, role: str, ref: str) -> dict | None:
    """Read one reference selected by the caller's visibility policy."""
    if not _REF.fullmatch(ref):
        return None
    try:
        value, cancelled = await owned_io(_load, run_id, role, ref)
    except SQLAlchemyError as exc:
        raise ExecutionControlError("Agent memory storage unavailable") from exc
    if cancelled is not None:
        raise cancelled
    return value


async def save_memory(run_id: str, role: str, ref: str, value: dict) -> None:
    if not _REF.fullmatch(ref):
        raise ValueError("Unsupported Agent memory reference")
    try:
        _, cancelled = await owned_io(_save, run_id, role, ref, value)
    except SQLAlchemyError as exc:
        raise ExecutionControlError("Agent memory storage unavailable") from exc
    if cancelled is not None:
        raise cancelled
