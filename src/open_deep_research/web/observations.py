"""Read-only, owner-scoped execution views."""

from __future__ import annotations

from sqlalchemy import text

from open_deep_research.budget import merge_budget_usage
from open_deep_research.web.run_data import (
    RunNotFound,
    loads,
    public_payload,
    read_request,
    role_deliverables,
    stage_budget,
)
from open_deep_research.workflow.dbos_config import (
    MANAGER_JOURNAL_VERSIONS,
    REPORT_AGENT_JOURNAL_VERSIONS,
    RUN_BUDGET_VERSIONS,
)

_HISTORICAL_ANALYSIS_ROLES = ("risk_assessment", "response_strategy")


def execution_view(
    store, run_id, owner, workflow_id, offset, limit, workflow_offset=0, call_offset=0
):
    """Read public DBOS catalog APIs, explicitly excluding inputs/outputs/errors."""
    request = read_request(run_id, owner)
    workflow_id = workflow_id or run_id
    if workflow_id != run_id and not workflow_id.startswith(run_id + ":"):
        raise RunNotFound("Workflow not found")
    workflows = store.client.list_workflows(
        workflow_id_prefix=run_id,
        load_input=False,
        load_output=False,
        limit=limit + 1,
        offset=workflow_offset,
    )
    selected = store.client.list_workflows(
        workflow_ids=[workflow_id],
        load_input=False,
        load_output=False,
    )
    if not selected:
        raise RunNotFound("Workflow not found")
    steps = store.client.list_workflow_steps(
        workflow_id,
        load_output=False,
        offset=offset,
        limit=limit + 1,
    )
    workflow_fields = (
        "workflow_id",
        "name",
        "status",
        "queue_name",
        "app_version",
        "parent_workflow_id",
        "created_at",
        "updated_at",
        "completed_at",
        "dequeued_at",
    )
    step_fields = (
        "function_id",
        "function_name",
        "child_workflow_id",
        "started_at_epoch_ms",
        "completed_at_epoch_ms",
    )
    calls = execution_calls(
        store, run_id, request["data"].get("version"), call_offset, limit
    )
    return public_payload(
        {
            "run_id": run_id,
            "workflow_id": workflow_id,
            "workflows": [
                {key: getattr(w, key, None) for key in workflow_fields}
                for w in workflows[:limit]
                if w.workflow_id == run_id or w.workflow_id.startswith(run_id + ":")
            ],
            "workflows_has_more": len(workflows) > limit,
            "next_workflow_offset": workflow_offset + min(len(workflows), limit),
            "steps": [{key: s.get(key) for key in step_fields} for s in steps[:limit]],
            "steps_has_more": len(steps) > limit,
            "next_offset": offset + min(len(steps), limit),
            "calls": calls[:limit] if calls is not None else [],
            "calls_available": calls is not None,
            "calls_has_more": calls is not None and len(calls) > limit,
            "next_call_offset": call_offset + min(len(calls or []), limit),
            "note": "Native journal commands; absent completion time is not proof of failure. Payloads are withheld.",
        }
    )


def execution_calls(store, run_id, version, offset, limit):
    """Read only the admitted business ledger fields. Older releases may lack it."""
    from open_deep_research.web.durable import DOMAIN_LEDGER_VERSIONS

    if version not in DOMAIN_LEDGER_VERSIONS:
        return None
    with store.engine.connect() as db:
        rows = (
            db.execute(
                text("""
            SELECT * FROM (
                SELECT 'model' AS kind, id, stage_id, NULL AS name, NULL AS search,
                       COALESCE(status, CASE WHEN usage IS NULL THEN 'admitted' ELSE 'recorded' END) AS status, usage
                FROM por_domain.model_attempts WHERE run_id = :run_id
                UNION ALL
                SELECT 'tool' AS kind, id, NULL, name, search, status, NULL
                FROM por_domain.tool_calls WHERE run_id = :run_id
            ) calls ORDER BY kind, id LIMIT :limit OFFSET :offset
            """),
                {"run_id": run_id, "limit": limit + 1, "offset": offset},
            )
            .mappings()
            .all()
        )
    return [
        dict(row, usage=loads(row["usage"]) if row["usage"] else None) for row in rows
    ]


def stage_errors(client, run_id, version):
    """Read safe error summaries from failed native business workflows."""
    if version in MANAGER_JOURNAL_VERSIONS:
        error = client.get_event(run_id, "failure", 0)
        return [error] if error else []
    failed = client.list_workflows(
        workflow_id_prefix=run_id + ":",
        status="ERROR",
        name=["por.plan", "por.research", "por.role"],
        load_input=False,
        load_output=False,
    )
    return [
        error
        for workflow in sorted(
            failed, key=lambda wf: wf.completed_at or 0, reverse=True
        )
        if (error := client.get_event(workflow.workflow_id, "failure", 0))
    ]


def stage_results(client, run_id, version):
    """Read the new Run and relay, or project retained native historical results."""
    if version not in MANAGER_JOURNAL_VERSIONS:
        return _historical_stage_results(client, run_id)
    stages = client.get_event(run_id, "completed_stages", 0) or []
    current = client.get_event(run_id, "current_stage", 0) or ""
    relay = run_id + ":events"
    delivery = client.get_event(relay, "delivery", 0) or {}
    reports = []
    for stage_id, offset in sorted(
        delivery.get("role_reports", {}).items(), key=lambda item: item[1]
    ):
        frame = client.read_stream_offset(
            relay, "events", offset - 1, timeout_seconds=0
        )
        reports.append(
            dict(
                role=frame["role"],
                content=frame["content"],
                stage_id=stage_id,
                completed_at=frame["timestamp"],
            )
        )
    result = {}
    if version not in RUN_BUDGET_VERSIONS:
        usage = {}
        for _, notes in stages:
            usage = merge_budget_usage(usage, notes)
        result["stage_usage"] = usage
        stages = [name for name, _ in stages]
    return {
        **result,
        "completed_steps": [
            *stages,
            *(f"{report['role']}_agent" for report in reports),
            *(["research_review"] if delivery.get("review") else []),
            *(["report_agent"] if version in REPORT_AGENT_JOURNAL_VERSIONS and delivery.get("review") else []),
        ],
        "current_step": current,
        "role_reports": reports,
        "report": client.get_event(run_id, "report", 0) or "",
    }


def _historical_stage_results(client, run_id):
    """Read retired workflow results for history only."""
    completed, roles, active = [], [], []
    outputs = []
    other_stages = []
    usage = {}
    for workflow in client.list_workflows(
        workflow_id_prefix=run_id + ":",
        name=["por.role"],
        load_input=False,
        load_output=True,
    ):
        role = workflow.workflow_id[len(run_id) + 1 :].split(":")[0]
        step = role + "_agent"
        if workflow.status == "PENDING":
            active.append((workflow.updated_at or 0, step))
        if workflow.status != "SUCCESS" or not workflow.output:
            continue
        outputs.append((workflow.workflow_id, step, workflow.output))

    for workflow in client.list_workflows(
        workflow_id_prefix=run_id + ":",
        name=["por.plan", "por.research"],
        load_input=False,
        load_output=False,
    ):
        stages = client.get_event(workflow.workflow_id, "completed_stages", 0) or {}
        other_stages.extend(stages.items())
        if workflow.name == "por.research":
            for role in _HISTORICAL_ANALYSIS_ROLES:
                result = client.get_event(workflow.workflow_id, f"analysis:{role}", 0)
                if result is None:
                    continue
                step = role + "_agent"
                if result.get("running"):
                    if workflow.status == "PENDING":
                        active.append((workflow.updated_at or 0, step))
                else:
                    outputs.append((f"{run_id}:{role}", step, result))
            if (
                workflow.status == "PENDING"
                and "generate_final_report" not in stages
                and client.get_event(workflow.workflow_id, "report_started", 0)
            ):
                active.append((workflow.updated_at or 0, "generate_final_report"))
        elif workflow.status == "PENDING":
            active.append(
                (workflow.updated_at or 0, workflow.name.removeprefix("por."))
            )

    for stage_id, step, result in outputs:
        if not result.get("observation", {}).get("skipped"):
            completed.append(step)
        roles.extend(
            dict(
                role=role,
                content=content,
                stage_id=stage_id,
                completed_at="",
            )
            for role, content in role_deliverables(result).items()
        )
        # Tool and search counts are read from the admission ledger, never from
        # this projection; only business notes are aggregated here.
        usage = merge_budget_usage(usage, stage_budget(result))
    for step, notes in other_stages:
        completed.append(step)
        usage = merge_budget_usage(usage, notes)

    return {
        "completed_steps": completed,
        "current_step": max(active, default=(0, ""))[1],
        "role_reports": roles,
        "report": client.get_event(run_id + ":research", "report", 0) or "",
        "stage_usage": usage,
    }


__all__ = ["execution_view", "stage_errors", "stage_results"]
