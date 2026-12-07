"""Run execution identity, admission and cancellation-safe writes."""

from __future__ import annotations

import asyncio
import builtins
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any

from dbos import DBOS
from dbos import error as dbos_error
from sqlalchemy.exc import SQLAlchemyError

from open_deep_research.budget import BudgetExceeded
from open_deep_research.web.run_data import (
    RunNotFound,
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

_agent_closing: ContextVar[Callable[[], bool] | None] = ContextVar("agent_closing", default=None)

LOGGER = logging.getLogger(__name__)

class ExecutionControlError(RuntimeError):
    """Abort SDK execution when the application cannot continue safely."""


class RunCancellationRequested(ExecutionControlError):
    """The Run reached a cooperative cancellation boundary."""


def require_no_cancellation(request):
    if request["cancel_requested"]:
        raise RunCancellationRequested("Cancellation requested")


async def check_cancellation(run_id):
    def check():
        request = read_request(run_id)
        if not request["cancel_requested"]:
            return
        from open_deep_research.workflow.transactions import report_delivery_committed

        # Replay can revisit a live cancellation check in the committed prefix.
        with domain_engine().connect() as db:
            if not report_delivery_committed(db, run_id):
                require_no_cancellation(request)

    await asyncio.to_thread(check)


def stage_execution_id(stage_id, generation):
    return digest((stage_id, generation))


@contextmanager
def agent_execution(is_closing: Callable[[], bool]):
    """Fence late SDK callbacks and worker threads after local Runner exit."""
    parent = _agent_closing.get()
    token = _agent_closing.set(is_closing if parent is None else lambda: is_closing() or parent())
    try:
        yield
    finally:
        _agent_closing.reset(token)


def agent_is_closing() -> bool:
    closing = _agent_closing.get()
    return closing is not None and closing()


def native_step_available() -> bool:
    """A Step inside another Step cannot create an independent checkpoint."""
    return (
        DBOS.workflow_id is not None
        and DBOS.step_id is None
        and not agent_is_closing()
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
            RunCancellationRequested,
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
    for cause, explicit in _error_chain_links(error):
        if isinstance(
            cause,
            (
                BudgetExceeded,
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
    causes = list(error_chain(error))
    for cause in causes:
        if isinstance(cause, RunCancellationRequested):
            return cause
    for cause in causes:
        if isinstance(cause, BudgetExceeded):
            return cause
    for cause in causes:
        if isinstance(cause, ExecutionControlError):
            return cause
    if any(isinstance(cause, SQLAlchemyError) for cause in causes):
        return ExecutionControlError("Execution storage unavailable")
    return None


def failure_kind(error):
    """Classify business failures without publishing exception contents."""
    from open_deep_research.llm.errors import ModelInvocationError
    from open_deep_research.llm.generation import ModelOutputError

    control = persisted_control_error(error)
    if isinstance(control, RunCancellationRequested):
        return "cancelled"
    if isinstance(control, BudgetExceeded):
        return "budget_exhausted"
    if control is not None:
        return "execution_control_error"
    if isinstance(
        error, (TimeoutError, asyncio.TimeoutError, dbos_error.DBOSStepTimeoutError)
    ):
        return "timeout"
    if any(is_cancellation(cause) for cause in error_chain(error)):
        return "cancelled"
    if any(
        isinstance(cause, ModelInvocationError) and cause.context_limit
        for cause in error_chain(error)
    ):
        return "context_limit"
    if isinstance(error, (ModelInvocationError, ModelOutputError)):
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
    """Correlate live execution and SDK observations with one Run stage."""

    run_id: str
    stage_id: str
    name: str
    generation: int
    config: Any
    expires_at: float | None = None
    owner_task: asyncio.Task | None = None

    def for_tool(self, name, call_id):
        return replace(
            self,
            stage_id=f"{self.run_id}:{name}:{digest(call_id)[:16]}",
            name=name,
        )

    @property
    def execution_id(self):
        return stage_execution_id(self.stage_id, self.generation)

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
    try:
        request = read_request(run_id, db=db, lock=True)
    except RunNotFound as exc:
        raise ExecutionControlError("Run no longer owns execution") from exc
    require_no_cancellation(request)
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
