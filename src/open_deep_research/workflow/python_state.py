"""Apply State patch contracts explicitly in a deterministic order."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any, cast

from langchain_core.messages import RemoveMessage, convert_to_messages

from open_deep_research.ids import stable_id
from open_deep_research.state import (
    DeepResearchState,
    agents_reducer,
    report_reducer,
    runtime_reducer,
    workflow_reducer,
)

_DOMAIN_UPDATES = {
    "workflow": workflow_reducer,
    "agents": agents_reducer,
    "report": report_reducer,
    "runtime": runtime_reducer,
}
RESEARCH_ROLES = ("public_signal", "internal_knowledge")
ANALYSIS_ROLES = ("risk_assessment", "response_strategy")


def message_identity(source: str, position: int) -> str:
    """Name one appended message by its business source and list position.

    ``source`` is the Run-scoped stage identity (Run, stage, role/round/revision,
    generation) and ``position`` is the message's index in the replayed list, so
    a recovered execution rebuilds exactly the identifiers the first attempt
    froze instead of minting fresh random ones.
    """
    return stable_id("MSG", source, position, length=32)


def apply_patch(
    state: DeepResearchState, patch: Mapping[str, Any], *, source: str
) -> None:
    """Commit one delta with the shared pure merge rules, not state channels.

    ``source`` only names messages the caller did not identify itself; an
    explicit ID from the caller always wins.
    """
    unknown = set(patch) - {*_DOMAIN_UPDATES, "messages"}
    if unknown:
        raise ValueError(f"Unknown State domains: {sorted(unknown)}")
    updates: dict[str, Any] = {
        name: merge(state.get(name, {}), deepcopy(patch[name]))
        for name, merge in _DOMAIN_UPDATES.items()
        if name in patch
    }
    if "messages" in patch:
        messages = deepcopy(list(state.get("messages", [])))
        for message in convert_to_messages(deepcopy(patch["messages"])):
            if message.id is None:
                message.id = message_identity(source, len(messages))
            index = next(
                (i for i, old in enumerate(messages) if old.id == message.id), None
            )
            if isinstance(message, RemoveMessage):
                if index is None:
                    raise ValueError(f"Cannot remove absent message {message.id}")
                messages.pop(index)
            elif index is None:
                messages.append(message)
            else:
                messages[index] = message
        updates["messages"] = messages
    state.update(cast(DeepResearchState, updates))


def copy_state(value: Mapping[str, Any], *, source: str) -> DeepResearchState:
    """Copy caller-owned values and normalize the existing message input contract."""
    state = cast(DeepResearchState, {name: {} for name in _DOMAIN_UPDATES})
    state["messages"] = []
    apply_patch(state, value, source=source)
    return state
