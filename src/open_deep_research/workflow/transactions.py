"""Business database transactions owned by a DBOS Datasource.

Every function here is one native transaction step: the business rows it writes
and the datasource checkpoint that records its result commit in the same
database transaction. A recovered execution therefore replays the committed
outcome instead of writing a second time, and a crash before the commit leaves
no partial stage transition behind.

These transactions commit business rows and native messages. Model and tool
admission and settlement use their own database transactions.
"""

from __future__ import annotations

from functools import lru_cache

from dbos import SQLAlchemyDatasource
from sqlalchemy import text

from open_deep_research.ids import stable_id
from open_deep_research.state import ManagerResult
from open_deep_research.web.run_data import (
    RunJSON,
    digest,
    publish_event,
    read_request,
    retry_generation,
)
from open_deep_research.workflow.dbos_config import (
    SYSTEM_SCHEMA,
    domain_engine,
    settings,
)
from open_deep_research.workflow.execution import (
    require_no_cancellation,
    stage_execution_id,
)

# Stage events are inserted with a deterministic message identity.
ISOLATION = "READ COMMITTED"
STAGES = ("running", "completed", "failed")
REPORT_STAGE = "deliver_report"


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


def _stage_event_key(execution_id, kind, role=None):
    return digest((execution_id, kind, role))


def report_delivery_committed(db, run_id):
    """Read the report message committed atomically with the delivery checkpoint."""
    execution_id = stage_execution_id(f"{run_id}:{REPORT_STAGE}", retry_generation(db, run_id))
    # DBOS 3.3 has no public message lookup by idempotency key. Consumption
    # retains the notification, whose primary key is scoped to the relay.
    message_id = f"{_stage_event_key(execution_id, 'report')}::{run_id}:events"
    table = "notifications" if db.dialect.name == "sqlite" else f"{SYSTEM_SCHEMA}.notifications"
    return bool(db.scalar(
        text(f"SELECT 1 FROM {table} WHERE message_uuid=:id"),
        {"id": message_id},
    ))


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
        idempotency_key=_stage_event_key(
            event_key or scope.execution_id, kind, payload.get("role")
        ),
        **payload,
    )


def _commit_stage(scope, status, report, error):
    """Write one stage transition and its progress events atomically."""
    if status not in STAGES:
        raise ValueError(f"Unknown stage status: {status}")
    db = business_datasource().sql_session()
    if status == "running":
        stage_event(db, scope, "step_started")
        stage_event(
            db, scope, "status", message=f"Running {scope.name}", granularity="stage"
        )
    elif status == "failed":
        if not error or not error.get("kind"):
            raise ValueError("A failed stage transaction requires an error")
        stage_event(db, scope, "step_failed", error_kind=error["kind"], error=error)
    else:
        if report is not None:
            # The delivery transaction and RunClient.cancel use the same lock.
            require_no_cancellation(read_request(scope.run_id, db=db, lock=True))
        stage_event(db, scope, "step_completed")
        if report is not None:
            stage_event(db, scope, "report", content=report)
    return {"stage": scope.name, "status": status}


def publish_agent_report(scope, role, ref, content):
    """Publish the committed specialist result on the existing relay."""
    with domain_engine().begin() as db:
        key = digest((scope.stage_id, ref))
        artifact = {"role": role, "content": content, "artifact_id": ref}
        stage_event(db, scope, "step_completed", event_key=key)
        stage_event(db, scope, "agent_report", event_key=key, **artifact)
        stage_event(db, scope, "stream", event_key=key, node=scope.name, granularity="stage", **artifact)


def _commit_research(scope, version, research):
    db = business_datasource().sql_session()
    stage_event(db, scope, "step_completed")
    # Keep the review event readable by the existing timeline. These fields
    # are a presentation projection, with no role in accepting the conclusion.
    stage_event(
        db, scope, "research_review", research_version=version,
        review={
            "confirmed_findings": ["综合研究结论（含证据局限）\n" + research["conclusion"]],
            "unresolved_claims": [], "conflicts": [], "research_gaps": [],
        },
    )
    return research


def commit_research(scope, result: ManagerResult):
    """Commit the Manager's return value for report generation and replay."""
    version = stable_id("EVIDENCE", scope.stage_id, result.research_refs, length=32)
    return business_datasource().run_tx_step(
        {"name": "por.research_conclusion", "isolation_level": ISOLATION},
        _commit_research,
        scope.for_tool("research_review", version),
        version,
        result.model_dump(mode="json"),
    )


def commit_stage(scope, status, *, report=None, error=None):
    """Commit one running, completed or failed stage transition."""
    return business_datasource().run_tx_step(
        {"name": "por.commit_stage", "isolation_level": ISOLATION},
        _commit_stage,
        scope,
        status,
        report,
        error,
    )


__all__ = [
    "business_datasource",
    "commit_stage",
    "prepare",
    "stage_event",
]
