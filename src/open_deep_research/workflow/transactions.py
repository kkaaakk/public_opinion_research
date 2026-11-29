"""Business database transactions owned by a DBOS Datasource.

Every function here is one native transaction step: the business rows it writes
and the datasource checkpoint that records its result commit in the same
database transaction. A recovered execution therefore replays the committed
outcome instead of writing a second time, and a crash before the commit leaves
no partial stage transition behind.

These transactions never perform network I/O. Model calls, tool calls and
provider receipts stay in their own ledgers.
"""

from __future__ import annotations

from functools import lru_cache

from dbos import SQLAlchemyDatasource

from open_deep_research.state import ResearchReview
from open_deep_research.web.run_data import (
    RunJSON,
    digest,
    publish_event,
    role_deliverables,
    stage_budget,
)
from open_deep_research.workflow.dbos_config import (
    SYSTEM_SCHEMA,
    domain_engine,
    settings,
)

# Stage events are inserted with a deterministic message identity.
ISOLATION = "READ COMMITTED"
STAGES = ("running", "completed", "failed")


@lru_cache(maxsize=1)
def business_datasource() -> SQLAlchemyDatasource:
    """Own the schema, engine and checkpoint table of every business transaction.

    The engine is the shared business engine, so these transactions write the
    same PostgreSQL database as the repositories they call.
    """
    return SQLAlchemyDatasource.create(
        settings().url,
        engine=domain_engine(),
        schema=SYSTEM_SCHEMA,
        serializer=RunJSON(),
    )


def prepare():
    """Register the business datasource before ``DBOS.launch()``.

    DBOS owns each datasource's checkpoint lifecycle, so it only accepts a
    datasource before launch. Rebuilding the instance binds it to the registry of
    the process epoch that is starting.
    """
    business_datasource.cache_clear()
    return business_datasource()


def stage_event(db, scope, kind, *, event_key=None, **payload):
    """Publish one business event inside the caller's transaction."""
    publish_event(
        db,
        scope.run_id,
        kind,
        step=scope.name,
        unit_id=scope.stage_id,
        execution_id=scope.execution_id,
        generation=scope.generation,
        idempotency_key=digest(
            (event_key or scope.execution_id, kind, payload.get("role"))
        ),
        **payload,
    )


def _commit_stage(scope, status, result, error):
    """Write one stage transition and its progress events atomically."""
    if status not in STAGES:
        raise ValueError(f"Unknown stage status: {status}")
    db = business_datasource().sql_session()
    if status == "running":
        stage_event(
            db,
            scope,
            "step_started",
            research_round=scope.research_round,
        )
        stage_event(
            db, scope, "status", message=f"Running {scope.name}", granularity="stage"
        )
    elif status == "failed":
        if not error or not error.get("kind"):
            raise ValueError("A failed stage transaction requires an error")
        stage_event(db, scope, "step_failed", error_kind=error["kind"], error=error)
    else:
        stage_event(db, scope, "step_completed", **stage_budget(result))
        _stage_outputs(db, scope, result)
    return {"stage": scope.name, "status": status}


def _stage_outputs(db, scope, result, *, event_key=None):
    patch = result.get("patch", {})
    for role, report in role_deliverables(result).items():
        stage_event(
            db, scope, "agent_report", role=role, content=report, event_key=event_key
        )
        stage_event(
            db,
            scope,
            "stream",
            role=role,
            node=role + "_agent",
            content=report,
            granularity="stage",
            event_key=event_key,
        )
    review = patch.get("workflow", {}).get("review")
    if review is not None:
        stage_event(
            db,
            scope,
            "research_review",
            review=ResearchReview.model_validate(review).model_dump(mode="json"),
            research_round=scope.research_round,
            event_key=event_key,
        )
    if report := patch.get("report", {}).get("final"):
        stage_event(db, scope, "report", content=report)


def publish_manager_result(publications):
    """Publish the committed SDK batch's business results on the existing relay."""
    with domain_engine().begin() as db:
        for scope, patch in publications:
            key = digest((scope.stage_id, patch))
            stage_event(
                db,
                scope,
                "step_completed",
                event_key=key,
                research_round=scope.research_round,
            )
            _stage_outputs(db, scope, {"patch": patch}, event_key=key)
            tasks = patch.get("workflow", {}).get("pending_tasks", {}).get("value", [])
            if scope.name == "research_review" and tasks:
                publish_event(
                    db,
                    scope.run_id,
                    "research_followup",
                    idempotency_key=digest((key, "research_followup")),
                    generation=scope.generation,
                    round=scope.research_round + 1,
                    roles=sorted({task.target_role for task in tasks}),
                )


def commit_stage(scope, status, *, result=None, error=None):
    """Commit one running, completed or failed stage transition."""
    return business_datasource().run_tx_step(
        {"name": "por.commit_stage", "isolation_level": ISOLATION},
        _commit_stage,
        scope,
        status,
        result,
        error,
    )


__all__ = [
    "business_datasource",
    "commit_stage",
    "prepare",
    "stage_event",
]
