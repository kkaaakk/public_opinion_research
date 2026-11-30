"""Persist immutable role checkpoints whose visibility is owned by the Journal."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from agents.items import TResponseInputItem
from agents.memory.session import SessionABC
from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError

from open_deep_research.web.run_data import digest, dumps
from open_deep_research.workflow.dbos_config import domain_engine
from open_deep_research.workflow.execution import ExecutionControlError, owned_io


def _load(run_id: str, role: str, refs: list[str], refs_only: bool) -> dict[str, Any]:
    with domain_engine().connect() as db:
        return dict(
            db.execute(
                text(
                    "SELECT ref, CASE WHEN :refs_only THEN NULL ELSE value END "
                    "FROM por_domain.agent_memory "
                    "WHERE run_id=:run AND role=:role AND ref IN :refs"
                ).bindparams(bindparam("refs", expanding=True)),
                dict(run=run_id, role=role, refs=refs, refs_only=refs_only),
            )
            .tuples()
            .all()
        )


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
        if inserted.rowcount == 0:
            previous = db.scalar(
                text(
                    "SELECT value FROM por_domain.agent_memory "
                    "WHERE run_id=:run AND role=:role AND ref=:ref"
                ),
                keys,
            )
            if previous != value:
                raise ExecutionControlError("Conflicting Agent memory checkpoint")


def history_reference(position: int, item: TResponseInputItem) -> str:
    return "HISTORY_" + digest((position, item))[:32]


async def load_memory(
    run_id: str, role: str, refs: list[str], *, refs_only: bool = False
) -> dict[str, Any]:
    if not refs:
        return {}
    try:
        saved, cancelled = await owned_io(_load, run_id, role, refs, refs_only)
    except SQLAlchemyError as exc:
        raise ExecutionControlError("Agent memory storage unavailable") from exc
    if cancelled is not None:
        raise cancelled
    return saved


async def save_memory(run_id: str, role: str, ref: str, value: Any) -> None:
    try:
        _, cancelled = await owned_io(_save, run_id, role, ref, value)
    except SQLAlchemyError as exc:
        raise ExecutionControlError("Agent memory storage unavailable") from exc
    if cancelled is not None:
        raise cancelled


class JournalSession(SessionABC):
    """Buffer SDK writes and inherit only batches referenced by settled Steps.

    Runner appends input before inference and intermediate items before later
    model calls. Those writes stay local so re-entry cannot load its own output.
    The owning Step publishes the reference to the completed PostgreSQL batch.
    """

    def __init__(
        self, run_id: str, role: str, batches: list[list[list[TResponseInputItem]]]
    ):
        self.session_id = f"{run_id}:{role}"
        self.run_id = run_id
        self.role = role
        self.batches = batches
        self.initial = [item for batch in batches for turn in batch for item in turn]
        self.pending: list[list[TResponseInputItem]] = []

    @classmethod
    async def load(cls, run_id: str, role: str, refs: list[str]) -> JournalSession:
        stored = await load_memory(run_id, role, refs)
        if any(ref not in stored for ref in refs):
            raise ExecutionControlError("Committed Agent Session batch is missing")
        return cls(run_id, role, [stored[ref] for ref in refs])

    async def get_items(self, limit: int | None = None) -> list[TResponseInputItem]:
        items = [*self.initial, *(item for turn in self.pending for item in turn)]
        return deepcopy(items if limit is None else items[-limit:] if limit > 0 else [])

    async def add_items(self, items: list[TResponseInputItem]) -> None:
        if items:
            self.pending.append(deepcopy(items))

    async def pop_item(self) -> TResponseInputItem | None:
        if self.pending:
            item = self.pending[-1].pop()
            if not self.pending[-1]:
                self.pending.pop()
            return item
        if not self.initial:
            return None
        # Mutations to the SDK view do not rewrite immutable Journal batches.
        turns = self.batches[-1]
        item = turns[-1].pop()
        if not turns[-1]:
            turns.pop()
        if not turns:
            self.batches.pop()
        self.initial.pop()
        return item

    async def clear_session(self) -> None:
        self.initial.clear()
        self.batches.clear()
        self.pending.clear()

    async def save(self, invocation: str) -> str | None:
        if not self.pending:
            return None
        ref = "SESSION_" + digest((invocation, self.pending))
        await save_memory(self.run_id, self.role, ref, self.pending)
        return ref
