"""Own parallel tasks until every child has returned or completed its cleanup."""

from __future__ import annotations

import asyncio
import builtins
import logging
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from itertools import count
from typing import Any, Literal

from dbos import DBOS
from dbos import error as dbos_error
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from open_deep_research.web.run_data import (
    digest,
    publish_event,
    read_request,
    retry_generation,
    sdk_observation,
)
from open_deep_research.workflow.dbos_config import (
    domain_engine,
    native_client,
)

# The SDK may finish already owned I/O and evidence after its Workflow is
# cancelled. That cleanup cannot submit more native commands.
owned_cleanup: ContextVar[bool] = ContextVar("owned_cleanup", default=False)

LOGGER = logging.getLogger(__name__)

# Outcomes the tool ledger stores after admission; a call keeps its allowance.
TOOL_CALL_OUTCOMES = frozenset({"returned", "failed", "cancelled"})

# ``admitted`` charged this call once, ``duplicate`` means an earlier attempt
# already recorded the same logical call, ``rejected`` left no row behind.
ToolAdmission = Literal["admitted", "duplicate", "rejected"]


class ExecutionControlError(RuntimeError):
    """Abort SDK execution when the application cannot continue safely."""


def native_step_available() -> bool:
    """A Step inside another Step cannot create an independent checkpoint."""
    return (
        DBOS.workflow_id is not None
        and DBOS.step_id is None
        and not owned_cleanup.get()
    )


def error_chain(error):
    """Visit causes and grouped errors once, including SDK-wrapped failures."""
    pending = [error]
    seen = set()
    while pending:
        exc = pending.pop()
        if exc is None or id(exc) in seen:
            continue
        seen.add(id(exc))
        yield exc
        pending.extend((exc.__context__, exc.__cause__))
        pending.extend(getattr(exc, "exceptions", ()))


def is_cancellation(error):
    if isinstance(error, getattr(builtins, "BaseExceptionGroup", ())):
        return any(is_cancellation(item) for item in error.exceptions)
    return isinstance(
        error,
        (
            asyncio.CancelledError,
            dbos_error.DBOSWorkflowCancelledError,
            dbos_error.DBOSAwaitedWorkflowCancelledError,
        ),
    )


def _error_chain_links(error):
    """Visit causes and grouped failures, flagging implicit ``__context__`` links."""
    pending = [(error, True)]
    seen = set()
    while pending:
        exc, explicit = pending.pop()
        if exc is None or id(exc) in seen:
            continue
        seen.add(id(exc))
        yield exc, explicit
        pending.append((exc.__context__, False))
        pending.append((exc.__cause__, True))
        pending.extend((item, explicit) for item in getattr(exc, "exceptions", ()))


def is_execution_control_failure(error):
    """Return whether any error in the causal chain must abort execution.

    Budget/model wrappers and SDK/MCP transports can wrap a lower-level failure.
    Explicit causes are inspected for cancellation too, while implicit contexts
    are not: anyio reports an ordinary MCP timeout as ``McpError`` whose context
    is its internal ``CancelledError``, and that must stay a tool failure.
    """
    from open_deep_research.budget import ModelBudgetExceeded

    for cause, explicit in _error_chain_links(error):
        if isinstance(
            cause,
            (
                ModelBudgetExceeded,
                ExecutionControlError,
                SQLAlchemyError,
                dbos_error.DBOSBaseException,
                dbos_error.DBOSException,
            ),
        ):
            return True
        if explicit and is_cancellation(cause):
            return True
    return False


def persisted_control_error(error):
    """Recover the POR control error that the SDK may have wrapped."""
    from open_deep_research.budget import ModelBudgetExceeded

    causes = list(error_chain(error))
    for cause in causes:
        if isinstance(cause, (ExecutionControlError, ModelBudgetExceeded)):
            return cause
    if any(isinstance(cause, SQLAlchemyError) for cause in causes):
        return ExecutionControlError("Execution storage unavailable")
    return None


def failure_kind(error):
    """Classify business failures without publishing exception contents."""
    from open_deep_research.budget import ModelBudgetExceeded
    from open_deep_research.llm.errors import ModelInvocationError

    if any(isinstance(cause, ExecutionControlError) for cause in error_chain(error)):
        return "execution_control_error"
    if any(isinstance(cause, ModelBudgetExceeded) for cause in error_chain(error)):
        return "budget_exhausted"
    if isinstance(
        error, (TimeoutError, asyncio.TimeoutError, dbos_error.DBOSStepTimeoutError)
    ):
        return "timeout"
    if any(is_cancellation(cause) for cause in error_chain(error)):
        return "cancelled"
    if isinstance(error, ModelInvocationError):
        return "model_error"
    if type(error).__name__ == "ToolCallError":
        return "tool_or_settlement_error"
    if type(error).__module__.startswith(("agents", "openai")):
        return "model_error"
    return "error"


@asynccontextmanager
async def stage_timeout(seconds):
    """Apply the optional per-stage timeout to the live coroutine and its I/O."""
    if seconds is None:
        yield
        return
    task = asyncio.current_task()
    cancellations = task.cancelling() if hasattr(task, "cancelling") else 0
    timed_out = False

    def expire():
        nonlocal timed_out
        timed_out = True
        task.cancel()

    deadline = asyncio.get_running_loop().call_later(seconds, expire)
    try:
        yield
    except asyncio.CancelledError as exc:
        if timed_out:
            remaining = task.uncancel() if hasattr(task, "uncancel") else cancellations
            if remaining <= cancellations:
                raise TimeoutError("Business stage timed out") from exc
        raise
    finally:
        deadline.cancel()


async def finish_owned(task):
    """Wait for an already started ledger write or synchronous I/O to finish."""
    cancellation = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancellation = cancellation or exc
    return task.result(), cancellation


async def owned_io(operation, *args, **kwargs):
    """Drain a real control commit even if its asyncio awaiter is cancelled."""
    return await finish_owned(
        asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    )


@dataclass
class StageContext:
    """In-memory correlation for budget policy and public SDK events."""

    run_id: str
    stage_id: str
    name: str
    generation: int
    config: Any
    initial_usage: dict
    reserve_report: int = 0
    expires_at: float | None = None
    max_model_output_tokens: int | None = None
    estimated_model_input_tokens: int | None = None
    ordinals: dict = field(default_factory=dict)
    unsettled: bool = False

    def for_tool(self, name, call_id):
        return replace(
            self,
            stage_id=f"{self.run_id}:{name}:{digest(call_id)[:16]}",
            name=name,
            ordinals={},
        )

    @property
    def execution_id(self):
        return digest((self.stage_id, self.generation))

    def call_id(self, category):
        slot = (DBOS.workflow_id, DBOS.step_id, category)
        ordinal = next(self.ordinals.setdefault(slot, count(1)))
        return digest((slot, ordinal, self.generation))

    def observation_id(self, kind, payload):
        """Name one observation by the business facts it reports.

        The identity must not depend on a Step that no longer exists, so it is
        derived from the stage execution and the reported facts. An identical
        report inside one stage execution is the same fact, and the native
        message idempotency key makes the second write a no-op.
        """
        detail = sdk_observation(payload)
        detail.pop("duration_ms", None)
        return digest((self.execution_id, kind, detail))

    async def observe(self, kind, payload, *, call_id=None):
        detail = sdk_observation(payload)
        event_id = (
            digest((self.execution_id, kind, call_id))
            if call_id is not None
            else self.observation_id(kind, detail)
        )

        def publish():
            with domain_engine().begin() as db:
                publish_event(
                    db,
                    self.run_id,
                    "sdk_event",
                    event=kind,
                    idempotency_key=event_id,
                    step=self.name,
                    unit_id=self.stage_id,
                    execution_id=self.execution_id,
                    generation=self.generation,
                    **detail,
                )

        # Progress is best effort. The model and tool ledgers remain authoritative.
        try:
            await asyncio.to_thread(publish)
        except SQLAlchemyError:
            LOGGER.warning("Could not publish an SDK observation.", exc_info=True)


stage_context: ContextVar[StageContext | None] = ContextVar(
    "stage_context", default=None
)


def require_live_execution(db, run_id, workflow_id, executor_id, generation):
    """Lock the Run before admitting work for its current native executor."""
    if workflow_id != run_id and not (workflow_id or "").startswith(run_id + ":"):
        raise ExecutionControlError("Native workflow does not own this Run")
    request = read_request(run_id, db=db, lock=True)
    if request["cancel_requested"]:
        raise dbos_error.DBOSWorkflowCancelledError("Cancellation requested")
    if retry_generation(db, run_id) != generation:
        raise ExecutionControlError("Run generation no longer owns execution")
    workflows = native_client().list_workflows(
        workflow_ids=[workflow_id], load_input=False, load_output=False
    )
    if not workflows or workflows[0].status == "CANCELLED":
        raise dbos_error.DBOSWorkflowCancelledError("Workflow is cancelled")
    if workflows[0].status != "PENDING" or workflows[0].executor_id != executor_id:
        raise ExecutionControlError("Native executor no longer owns this Run")
    return workflows[0]


def admit_tool_call(
    configurable, run_id, workflow_id, executor_id, call_id, name, search, *, generation, internal=False
) -> ToolAdmission:
    """Admit and record one tool call against the Run-wide tool/search ceiling.

    The record is the authority for how often a tool ran, so it is written for
    every admitted call whether or not budget enforcement is enabled; the
    configured ceiling only decides whether the call is allowed. The request row
    lock serializes concurrent Producers. A repeated identity within one
    attempt keeps its original charge. A new specialist attempt uses a new
    ledger namespace, so actual calls after Step re-entry are billed again.
    """
    from open_deep_research.budget import can_spend_tool_call, tool_ledger

    keys = {"r": run_id, "id": call_id}
    increment = {"tool_calls": 1, "search_calls": int(bool(search))}
    with domain_engine().begin() as db:
        require_live_execution(db, run_id, workflow_id, executor_id, generation)
        if db.scalar(
            text("SELECT 1 FROM por_domain.tool_calls WHERE run_id=:r AND id=:id"),
            keys,
        ):
            return "duplicate"
        if not internal and not can_spend_tool_call(
            configurable, tool_ledger(db, run_id), increment
        ):
            return "rejected"
        db.execute(
            text(
                "INSERT INTO por_domain.tool_calls(run_id, id, name, search, internal) "
                "VALUES (:r, :id, :name, :search, :internal)"
            ),
            dict(keys, name=name, search=bool(search) and not internal, internal=internal),
        )
        return "admitted"


def finish_tool_call(run_id, tool_call_id, status):
    """Record one terminal tool-call outcome without releasing its allowance.

    Returns whether a row explains the outcome. A replay of an already settled
    call writes nothing and still returns ``True``; the committed admission row
    stays charged whatever the tool did.
    """
    if status not in TOOL_CALL_OUTCOMES:
        return False
    keys = {"r": run_id, "id": tool_call_id}
    with domain_engine().begin() as db:
        if db.execute(
            text(
                "UPDATE por_domain.tool_calls SET status=:status "
                "WHERE run_id=:r AND id=:id AND status='admitted'"
            ),
            dict(keys, status=status),
        ).rowcount:
            return True
        return bool(
            db.scalar(
                text("SELECT 1 FROM por_domain.tool_calls WHERE run_id=:r AND id=:id"),
                keys,
            )
        )
