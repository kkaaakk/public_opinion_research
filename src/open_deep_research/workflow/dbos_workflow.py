"""The Run, event relay and Finalizer registered with DBOS."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from copy import deepcopy

from dbos import DBOS
from dbos import error as dbos_error

from open_deep_research.budget import (
    RESEARCH_RESERVE,
    append_budget_summary,
    merge_budget_usage,
)
from open_deep_research.configuration import Configuration
from open_deep_research.llm.generation import ModelOutputError
from open_deep_research.observability.telemetry import (
    annotate,
    correlation,
    dbos_scope,
)
from open_deep_research.state import ApprovedBrief, RunState
from open_deep_research.web.run_data import (
    RunConflict,
    db_time,
    digest,
    dumps,
    finalizer_id,
    initial_budget,
    public_payload,
    read_request,
    retry_generation,
    stage_budget,
    timestamp,
)
from open_deep_research.workflow import intake
from open_deep_research.workflow.dbos_config import (
    ACTIVE,
    BUSINESS,
    CONTROL,
    SETTLEMENT_GRACE_SECONDS,
    VERSION,
    domain_engine,
    native_client,
)
from open_deep_research.workflow.execution import (
    StageContext,
    error_chain,
    failure_kind,
    is_cancellation,
    owned_io,
    stage_context,
    stage_timeout,
)
from open_deep_research.workflow.transactions import commit_stage, stage_event

LOGGER = logging.getLogger(__name__)


def _interaction_now():
    with domain_engine().connect() as db:
        return db_time(db)


async def send_event(run_id, event_type, **data):
    # A replayed send retains its original message, generation and timestamp.
    if "generation" not in data:
        data["generation"] = await asyncio.to_thread(run_generation, run_id)
    if "observed_at" not in data:
        data["observed_at"] = timestamp(await asyncio.to_thread(_interaction_now))
    await DBOS.send_async(
        run_id + ":events", dict(type=event_type, **data), topic="events"
    )


def run_generation(run_id):
    with domain_engine().connect() as db:
        return retry_generation(db, run_id)


def stage_scope():
    """Return the stage identity of the code currently running in a Workflow."""
    scope = stage_context.get()
    if scope is None:
        raise RuntimeError("No active stage scope in this Workflow")
    return scope


async def publish_stage(scope, result):
    """Commit public business output, then publish the native facts reading it.

    The approved report is exposed before publishing the stage transaction, so a
    publication failure preserves the verified artifact for recovery.
    """
    if report := result.get("report"):
        await DBOS.set_event_async("report", report)
    await asyncio.to_thread(commit_stage, scope, "completed", result=result)
    steps = await DBOS.get_event_async(DBOS.workflow_id, "completed_stages", 0) or []
    await DBOS.set_event_async(
        "completed_stages", [*steps, (scope.name, stage_budget(result))]
    )
    await DBOS.set_event_async("current_stage", "")


@asynccontextmanager
async def observe_stage(
    run_id,
    name,
    config,
    *,
    stage_id=None,
    reserve_report=RESEARCH_RESERVE,
    expires_at=None,
    timeout=None,
):
    """Publish stage progress and apply the existing business deadline."""
    scope = StageContext(
        run_id,
        stage_id or f"{DBOS.workflow_id}:{name}",
        name,
        await asyncio.to_thread(run_generation, run_id),
        Configuration.from_runnable_config(config),
        config["initial_budget"],
        reserve_report,
        expires_at,
    )
    token = stage_context.set(scope)
    try:
        with correlation(
            run_id=run_id,
            unit_id=scope.stage_id,
            step=name,
            execution_id=scope.execution_id,
            generation=scope.generation,
        ):
            try:
                await DBOS.set_event_async("current_stage", name)
                _, cancelled = await owned_io(commit_stage, scope, "running")
                if cancelled is not None:
                    raise cancelled
                async with stage_timeout(
                    timeout or scope.config.workflow_step_timeout_seconds
                ):
                    yield config
            except BaseException as exc:
                if scope.unsettled:
                    exc.unsettled = True
                if isinstance(exc, dbos_error.DBOSWorkflowConflictIDError):
                    raise
                kind = failure_kind(exc)
                annotate(
                    failure_kind=kind,
                    status="cancelled" if kind == "cancelled" else "failed",
                )
                unknown = scope.unsettled or any(
                    getattr(cause, "unknown_outcome", False)
                    for cause in error_chain(exc)
                )
                error = dict(
                    kind=kind,
                    error_type=type(exc).__name__,
                    step=name,
                    unknown_outcome=unknown,
                    model_reserve=next(
                        (cause.model_reserve for cause in error_chain(exc) if hasattr(cause, "model_reserve")),
                        scope.reserve_report,
                    ),
                )
                if any(
                    isinstance(cause, ModelOutputError) for cause in error_chain(exc)
                ):
                    error["invalid_model_output"] = True
                if is_cancellation(exc):
                    # DBOS cancellation revokes journal ownership before local
                    # cleanup finishes. The relay can still accept this observation.
                    with suppress(Exception):
                        await owned_io(record_cancelled_stage, scope, error)
                else:
                    await owned_io(commit_stage, scope, "failed", error=error)
                    await DBOS.set_event_async("failure", error)
                raise
    finally:
        stage_context.reset(token)


def record_cancelled_stage(scope, error):
    with domain_engine().begin() as db:
        stage_event(db, scope, "step_failed", error_kind=error["kind"], error=error)


def business_config(request):
    config = deepcopy(request["data"]["config"])
    config["initial_budget"] = initial_budget(request["data"])
    config["research_date"] = request["data"]["research_date"]
    return config


async def enrich_images(run_id, messages, config, usage):
    async with observe_stage(run_id, "enrich_query_images", config):
        message, delta = await intake.enrich_query_images(
            [await uploaded_query_message(run_id)], config, usage
        )
        await publish_stage(stage_scope(), {"budget": delta})
        if message is not None:
            await DBOS.set_event_async("query_image_context", message.content)
            messages.append(message)
        return merge_budget_usage(usage, delta)


async def uploaded_query_message(run_id):
    """Read the admitted image bytes for the intake stage without journaling them."""
    from base64 import b64encode

    from langchain_core.messages import HumanMessage

    from open_deep_research.web.run_data import read_request_images

    images = await asyncio.to_thread(read_request_images, run_id)
    if not images:
        raise RuntimeError("Accepted query images are unavailable")
    return HumanMessage(
        content=[
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:{mime};base64,{b64encode(content).decode('ascii')}"
                },
            }
            for mime, content in images
        ],
    )


@DBOS.step(name="por.load_request")
async def load_request(run_id):
    from open_deep_research.web.durable import validate_request

    req = await asyncio.to_thread(read_request, run_id)
    validate_request(req)
    return req


@DBOS.step(name="por.clock")
async def clock():
    """Return the database clock for every durable interaction deadline."""
    return await asyncio.to_thread(_interaction_now)


async def approval_deadline(request):
    """Extend the frozen approval window from one committed clock reading."""
    return await clock() + request["data"]["approval_seconds"]


async def receive_interaction(topic, owner, interaction):
    deadline = interaction["expires_at"]
    while True:
        # recv replays its recorded timeout. Use the live clock if the Executor
        # stopped before arming this wait, including after discarding a message.
        remaining = deadline - await asyncio.to_thread(_interaction_now)
        command = await DBOS.recv_async(topic, timeout_seconds=max(0, remaining))
        if command is None or await clock() >= deadline:
            return None
        if (
            isinstance(command, dict)
            and command.get("owner") == owner
            and command.get("version") == interaction["version"]
        ):
            return command


async def end_approval(run_id, reason):
    await DBOS.set_event_async("approval_end", reason)
    await send_event(run_id, "approval_ended", decision=reason)
    return {"approval": reason}


async def prepare_research(run_id, req, messages, config):
    """Prepare, approve and lock the Brief within the owning Workflow."""
    from langchain_core.messages import HumanMessage

    from open_deep_research.workflow.brief import (
        MAX_BRIEF_REVISIONS,
        MAX_CLARIFICATION_ROUNDS,
        brief_metadata,
        validate_brief,
    )

    usage = config["initial_budget"]
    for round_ in range(1, MAX_CLARIFICATION_ROUNDS + 2):
        await DBOS.set_event_async("phase", "planning")
        await send_event(run_id, "run_status", status="running")
        if round_ == 1 and req["data"]["request"].get("images"):
            usage = await enrich_images(run_id, messages, config, usage)
        source = f"{run_id}:plan:{round_}"
        async with observe_stage(
            run_id, "plan_research", config, stage_id=source
        ):
            decision, delta = await intake.plan_research(messages, config, usage)
            await publish_stage(stage_scope(), {"budget": delta})
            usage = merge_budget_usage(usage, delta)
        if decision.action == "ready":
            break
        if round_ > MAX_CLARIFICATION_ROUNDS:
            raise ValueError("Planner requested clarification at the round limit")
        challenge = dict(
            questions=[question.model_dump(mode="json") for question in decision.questions],
            round=round_,
            max_rounds=MAX_CLARIFICATION_ROUNDS,
            expires_at=await approval_deadline(req),
        )
        challenge["version"] = digest(dict(run_id=run_id, **challenge))
        await DBOS.set_event_async("clarification", challenge)
        await DBOS.set_event_async("phase", "awaiting_clarification")
        await send_event(
            run_id,
            "run_status",
            status="awaiting_clarification",
            clarification_version=challenge["version"],
        )
        reply = await receive_interaction("clarification", req["owner"], challenge)
        if reply is None:
            await DBOS.set_event_async("approval_end", "expired")
            await send_event(run_id, "clarification_ended", decision="expired")
            return {"clarification": "expired"}, usage
        # Structured control was validated by admission. It is task data, never system instructions.
        messages.append(
            HumanMessage(
                id="clarification-" + challenge["version"],
                additional_kwargs={"clarification_skipped": reply["skip"]},
                content=(
                    "Clarification questions: "
                    + dumps(challenge["questions"])
                    + "\nUser response: "
                    + (
                        "Skipped. Continue with existing information; do not invent unspecified details."
                        if reply["skip"]
                        else dumps(reply["answers"])
                    )
                ),
            )
        )

    brief = validate_brief(decision.brief_md)
    plan = dict(
        brief=brief,
        expires_at=await approval_deadline(req),
        **brief_metadata(brief, 1, run_id),
    )
    plan["ai_revision"] = {"used": 0, "error": None}
    while True:
        await DBOS.set_event_async("plan", plan)
        await DBOS.set_event_async("phase", "awaiting_approval")
        await send_event(
            run_id,
            "run_status",
            status="awaiting_approval",
            plan_version=plan["version"],
        )
        command = await receive_interaction("approval", req["owner"], plan)
        if command is None:
            return await end_approval(run_id, "expired"), usage
        decision = command.get("decision")
        if decision == "reject":
            return await end_approval(run_id, "reject"), usage
        if decision == "edit":
            brief = validate_brief(command["brief_md"])
            plan = dict(
                plan,
                brief=brief,
                ai_revision=dict(plan["ai_revision"], error=None),
                **brief_metadata(brief, plan["revision"] + 1, run_id),
            )
            continue
        if decision == "revise":
            revision = plan["ai_revision"]
            key_hash = command.get("revision_key_hash")
            if not key_hash or revision["used"] >= MAX_BRIEF_REVISIONS:
                continue
            await DBOS.set_event_async("phase", "revising_brief")
            await send_event(run_id, "run_status", status="running")
            source = f"{run_id}:brief-revision:{key_hash}"
            async with observe_stage(
                run_id,
                "revise_brief",
                config,
                stage_id=source,
                expires_at=plan["expires_at"],
            ):
                brief, error, delta = await intake.revise_brief(
                    plan["brief"], messages, config, usage, feedback=command["feedback"]
                )
                await publish_stage(stage_scope(), {"budget": delta})
                usage = merge_budget_usage(usage, delta)
            if await clock() >= plan["expires_at"]:
                return await end_approval(run_id, "expired"), usage
            plan = dict(plan, ai_revision=dict(revision, error=error))
            if error is None:
                plan.update(
                    brief=brief, **brief_metadata(brief, plan["revision"] + 1, run_id)
                )
                plan["ai_revision"]["used"] += 1
            continue
        if decision == "approve":
            break
    await DBOS.set_event_async("brief_locked", plan["version"])
    await DBOS.set_event_async("phase", "research")
    await send_event(run_id, "run_status", status="running")
    return ApprovedBrief(plan["brief"], plan["version"]), usage


@DBOS.workflow(name="por.run")
@dbos_scope
async def run_workflow(run_id):
    from open_deep_research.workflow.manager import physical_usage, run_manager
    from open_deep_research.workflow.reporting import require_approved_report

    generation = await asyncio.to_thread(run_generation, run_id)
    notify = True
    try:
        request = await load_request(run_id)
        config = business_config(request)
        messages = list(request["data"]["messages"])
        brief, usage = await prepare_research(run_id, request, messages, config)
        if not isinstance(brief, ApprovedBrief):
            return brief
        state = RunState(brief)
        async with observe_stage(
            run_id, "manager_research", config, timeout=request["data"]["run_seconds"]
        ):
            decision, notes = await run_manager(run_id, state, config, usage)
            await publish_stage(stage_scope(), {"budget": notes})

        async with observe_stage(run_id, "deliver_report", config, reserve_report=0) as cfg:
            candidate = require_approved_report(state, decision)
            usage = await DBOS.run_step_async(
                {"name": "por.manager_usage"},
                physical_usage,
                run_id,
                config["initial_budget"],
                merge_budget_usage(usage, notes),
            )
            report = append_budget_summary(candidate.markdown, Configuration.from_runnable_config(cfg), usage)
            await publish_stage(stage_scope(), {"report": report})
        return {
            "report": {"final": report},
            "report_approval": decision.model_dump(mode="json"),
            "review": candidate.review.model_dump(mode="json"),
        }
    except BaseException as exc:
        notify = not getattr(exc, "unsettled", False)
        raise
    finally:
        # Native cancellation can revoke the journal owner before the tool
        # commits. Report local exit even if DBOS discarded its result. The
        # Finalizer only accepts the signal from the recorded Executor.
        if notify:
            try:
                await owned_io(
                    native_client().send,
                    finalizer_id(run_id, generation),
                    {"settled_by": DBOS.executor_id},
                    topic="finalize",
                    idempotency_key=f"{run_id}:settled:{generation}:{DBOS.executor_id}",
                )
            except Exception:
                LOGGER.warning(
                    "Could not notify the Finalizer of Run exit.", exc_info=True
                )


def public_event(event, fallback_at):
    """Shape one relayed message for egress without reading the clock again."""
    return public_payload(
        dict(event, timestamp=event.get("observed_at") or fallback_at)
    )


@DBOS.workflow(name="por.events")
@dbos_scope
async def events_workflow(run_id):
    """Merge native mailboxes into one append-only Stream for all readers."""
    delivery = {"offset": 0, "generation": 0}
    terminal = None
    # Producers stamp observed_at when they send. The relay never asks the
    # clock itself: a fallback is resolved once, and only a legacy message
    # that predates the stamp can ever reach it.
    fallback_at = timestamp(await asyncio.to_thread(_interaction_now))

    async def append(event):
        # DBOS assigns the native offset. This single writer counts its
        # checkpointed appends so GET can expose a delivered-prefix watermark.
        await DBOS.write_stream_async("events", public_event(event, fallback_at))
        delivery["offset"] += 1
        if event["type"] == "agent_report":
            delivery.setdefault("role_reports", {})[event["unit_id"]] = delivery[
                "offset"
            ]
        elif event["type"] == "research_review":
            delivery["review"] = delivery["offset"]

    while True:
        event = await DBOS.recv_async(
            "events", timeout_seconds=0 if terminal is not None else 86400
        )
        if event is None:
            # recv orders by millisecond, with no tie breaker. A terminal
            # notification is a fence: consume the committed mailbox prefix
            # before writing any terminal frames.
            if terminal is None:
                continue
            observed = terminal.get("observed_at") or fallback_at
            for frame in terminal["frames"]:
                await append(
                    dict(
                        frame,
                        observed_at=observed,
                        generation=delivery["generation"],
                    )
                )
            # The final frame is done. Its one-based offset lets history read
            # that frame directly from the delivered prefix.
            delivery.update(terminal=delivery["offset"], pause=None)
            await DBOS.set_event_async("delivery", delivery)
            if terminal["close"] and (
                delivery["generation"]
                == await asyncio.to_thread(run_generation, run_id)
            ):
                await DBOS.close_stream_async("events")
                return
            terminal = None
            continue

        generation = event["generation"]
        if generation < delivery["generation"]:
            continue
        if generation > delivery["generation"]:
            delivery = {
                "offset": delivery["offset"],
                "generation": generation,
                **{
                    key: delivery[key]
                    for key in ("role_reports", "review")
                    if key in delivery
                },
            }
            terminal = None
        kind = event["type"]
        if delivery.get("terminal"):
            continue
        if kind == "_terminal":
            terminal = event
            continue
        if kind == "run_status" and (
            version := event.get("plan_version") or event.get("clarification_version")
        ):
            delivery["pause"] = {"phase": event["status"], "version": version}
        await append(event)
        await DBOS.set_event_async("delivery", delivery)


@DBOS.step(name="por.completion_facts", retries_allowed=True, max_attempts=5)
async def completion_facts(run_id):
    from open_deep_research.web.durable import NATIVE_TERMINAL, get_run_client

    def read():
        store = get_run_client()
        native = store.native(run_id)
        request = read_request(run_id)
        outcome = None
        if native.status in NATIVE_TERMINAL:
            view = store._outcome(request, native)
            outcome = {
                key: view[key]
                for key in (
                    "status",
                    "native_status",
                    "settlement",
                    "usage",
                    "error",
                    "current_step",
                )
            }
        return {
            "status": native.status,
            "completed_at": native.completed_at,
            "executor": native.executor_id,
            "started": store.client.get_event(run_id, "phase", 0) is not None,
            "cancel_requested": request["cancel_requested"],
            "outcome": outcome,
        }

    return await asyncio.to_thread(read)


def commit_status(step):
    """Read the stage transition a committed ``por.commit_stage`` recorded.

    The transaction returns its transition, and that value is journaled with the
    Step, so one unified transaction stays distinguishable in the journal. A
    failed transaction recorded no output; it is a target in its own right and
    never needs to be classified further.
    """
    if step.get("function_name") != "por.commit_stage" or step.get("error") is not None:
        return None
    output = step.get("output")
    return output.get("status") if isinstance(output, dict) else None


MODEL_STEPS = {"por.llm", "_model_call_step"}


def failure_target(workflow, steps=None):
    """Select the first Step that must run again after the committed prefix."""
    client = native_client()
    if steps is None:
        steps = client.list_workflow_steps(workflow.workflow_id)
    by_id = {step["function_id"]: step for step in steps}
    anchor = next(
        (
            step
            for step in reversed(steps)
            if commit_status(step) in {"running", "completed"}
        ),
        None,
    )
    start = anchor["function_id"] + 1 if anchor else 1
    # Bounded LLM callers may catch a provider error before making another
    # successful attempt in the same stage. Keep those handled errors too.
    last_answer = max(
        (
            step["function_id"]
            for step in steps
            if step["function_name"] == "por.llm" and step.get("error") is None
        ),
        default=0,
    )
    last_model = None
    for step in steps:
        if step["function_id"] < start:
            continue
        errored = step.get("error") is not None
        handled = step["function_name"] == "por.llm" and start < last_answer
        if (
            step["function_id"] > start
            or (errored and not handled)
            or commit_status(step) == "failed"
        ):
            break
        if step["function_name"] in MODEL_STEPS and not errored:
            last_model = step
        start += 1

    failure = client.get_event(workflow.workflow_id, "failure", 0) or {}
    output = last_model.get("output") if last_model else None
    rejected = (
        last_model
        and last_model["function_name"] == "por.llm"
        and isinstance(output, (list, tuple))
        and len(output) == 3
        and output[2]
    )
    if (
        last_model
        and by_id.get(start, {}).get("error") is None
        and (rejected or failure.get("invalid_model_output"))
    ):
        start = last_model["function_id"]
    step_name = by_id.get(start, {}).get("function_name")
    stage_name = (anchor or {}).get("output", {}).get("stage")
    return dict(
        workflow_id=workflow.workflow_id,
        start_step=start,
        model_reserve=failure.get(
            "model_reserve",
            0 if stage_name == "deliver_report" else RESEARCH_RESERVE,
        )
        if step_name in MODEL_STEPS or step_name == "por.manager_tool"
        else None,
        completed_at=workflow.completed_at,
    )


@DBOS.step(name="por.reopen_events", retries_allowed=True, max_attempts=5)
async def reopen_events(run_id):
    """Resume the same append-only Stream at its recorded close."""

    def reopen():
        client = native_client()
        relay_id = run_id + ":events"
        relay = client.retrieve_workflow(relay_id).get_status()
        if relay.app_version != VERSION:
            raise RunConflict("The event relay requires its original release")
        if relay.status in ACTIVE:
            return
        steps = client.list_workflow_steps(relay_id, load_output=False)
        start = steps[-1]["function_id"] if steps else 0
        if not steps or steps[-1]["function_name"] != "DBOS.closeStream":
            start += 1
        client.rewind_workflow(
            relay_id, start_step=start, application_version=VERSION, queue_name=CONTROL
        )

    await asyncio.to_thread(reopen)


@DBOS.step(name="por.retry_execution", retries_allowed=True, max_attempts=5)
async def retry_execution(run_id, target):
    """Apply one authorized cut, fenced by the prior native completion."""

    def rewind():
        with domain_engine().begin() as db:
            req = read_request(run_id, db=db, lock=True)
            if req["cancel_requested"]:
                return False
            client = native_client()
            wf = client.retrieve_workflow(run_id).get_status()
            if target["workflow_id"] != run_id or wf.app_version != VERSION:
                raise RunConflict("The Run journal requires its original release")
            # If rewind committed before this Step's ACK, the old completion
            # is already gone and the original grant must not rewind it again.
            if wf.status == "ERROR" and wf.completed_at == target["completed_at"]:
                client.rewind_workflow(
                    wf.workflow_id,
                    start_step=target["start_step"],
                    application_version=VERSION,
                    queue_name=BUSINESS,
                    queue_partition_key=req["owner"],
                )
            return True

    return await asyncio.to_thread(rewind)


async def apply_retry(run_id, generation, target):
    await reopen_events(run_id)
    await send_event(run_id, "retry_started", generation=generation)
    try:
        outcome = "applied" if await retry_execution(run_id, target) else "cancelled"
    except Exception:
        outcome = "blocked"
    await DBOS.set_event_async(
        "retry_applied", dict(generation=generation, outcome=outcome)
    )


def terminal_frames(result):
    status, usage = result["status"], result["usage"]
    yield dict(
        type="settlement",
        status=result["settlement"],
        usage=usage,
        error=result["error"],
    )
    yield dict(
        type="usage",
        **{
            key: usage.get(key, 0)
            for key in ("model_calls", "input_tokens", "output_tokens", "total_tokens")
        },
    )
    if error := result["error"]:
        yield dict(
            type="error",
            message="Research requires review.",
            kind=error["kind"],
            failed_stage=result["current_step"],
        )
    yield dict(type="run_status", status=status)
    yield dict(type="done", status=status)


@DBOS.workflow(name="por.finalize")
@dbos_scope
async def finalize_workflow(run_id, generation=0, target=None):
    if target is not None:
        await apply_retry(run_id, generation, target)
    settled_by = set()
    cancelled = False
    cancelled_while_queued = False
    while True:
        try:
            facts = await completion_facts(run_id)
        except Exception:
            await DBOS.sleep_async(5)
            continue
        if facts["cancel_requested"] and facts["status"] in ACTIVE and not cancelled:
            cancelled_while_queued = facts["status"] != "PENDING"
            await DBOS.cancel_workflow_async(run_id)
            cancelled = True
            continue

        result = facts["outcome"]
        if result is not None and result["settlement"] != "pending":
            await_cleanup = (
                facts["status"] == "CANCELLED"
                and facts["started"]
                and not cancelled_while_queued
                and facts["executor"] not in settled_by
            )
            if not await_cleanup:
                break
            if await clock() >= facts["completed_at"] / 1000 + SETTLEMENT_GRACE_SECONDS:
                await DBOS.set_event_async("unconfirmed_exit", True)
                result = (await completion_facts(run_id))["outcome"]
                break

        # A committed cancel request and a drained Run both wake this mailbox.
        # The idle timeout also covers a crash before the exit signal.
        signal = await DBOS.recv_async(
            "finalize", timeout_seconds=1 if result is not None or settled_by else 30
        )
        if isinstance(signal, dict) and "settled_by" in signal:
            settled_by.add(signal["settled_by"])

    if generation == await asyncio.to_thread(run_generation, run_id):
        await send_event(
            run_id,
            "_terminal",
            generation=generation,
            frames=list(terminal_frames(result)),
            close=result["native_status"] != "ERROR" or result["status"] == "cancelled",
        )
