"""Experiment 04: schedule the native evidence specialists in series or together."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from time import monotonic, perf_counter
from uuid import uuid4

from agents import ModelSettings
from agents.tool_context import ToolContext
from dbos import DBOS
from pytest import MonkeyPatch

from evaluation.research_benchmark.common import (
    Records,
    arguments,
    database,
    environment,
    error_type,
    now,
)
from evaluation.research_benchmark.live import (
    CASE,
    DEFAULT_CONFIG,
    RESEARCH_ROLES,
    Observations,
    assignment,
    case_metadata,
    config_from,
    credentials,
    qualified_positive,
    recall,
    score,
)
from open_deep_research.configuration import Configuration
from open_deep_research.models.sdk import sdk_model
from open_deep_research.runtime.sdk_context import SDKContextHarness
from open_deep_research.runtime.sdk_runtime import MeteredModel
from open_deep_research.runtime.tool_executor import ToolExecutor
from open_deep_research.state import ApprovedBrief, RunState
from open_deep_research.web.durable import RunClient
from open_deep_research.web.executor import launch
from open_deep_research.workflow.dbos_config import RECOVERY, VERSION
from open_deep_research.workflow.execution import StageContext, stage_context
from open_deep_research.workflow.manager import _ManagerResearch

INPUTS = dict(
    zip(
        RESEARCH_ROLES,
        [CASE["parallel_public_order"], CASE["parallel_internal_order"]],
        strict=True,
    )
)
BRIEF = (
    "# Harbor Vale HK-7 evidence brief\n\n"
    "Research this fictional, limited May 2026 kettle recall using only the supplied records. "
    "Public evidence identifies batch and geographic scope, corrects the nationwide claim, and "
    "checks hotline counts. Internal evidence identifies escalation, replacement authorization "
    "and follow-up policy. Preserve exact source URLs, signed codes and evidence limits."
)
WORKFLOW = "por.benchmark.specialists"


@DBOS.workflow(name=WORKFLOW)
async def run_specialists(run_id, arm, options):
    cfg = {"configurable": options, "research_date": CASE["research_date"]}
    state = RunState(ApprovedBrief(BRIEF, CASE["version"]))
    research = _ManagerResearch(state, cfg)
    config = Configuration.from_runnable_config(cfg)
    scope = StageContext(
        run_id,
        f"{run_id}:manager_research",
        "manager_research",
        0,
        config,
        owner_task=asyncio.current_task(),
    )
    tag = stage_context.set(scope)
    try:
        async with sdk_model(config.research_model, config=cfg) as provider:
            model = MeteredModel(provider, config.research_model, cfg)
            tools = await research._tools(
                model, model, ModelSettings(max_tokens=config.research_model_max_tokens)
            )
            catalog = {tool.name: tool for tool in tools}
            harness = SDKContextHarness(
                role="manager",
                task_id=scope.stage_id,
                config=config,
                runtime_config=cfg,
            )
            executor = ToolExecutor(
                "manager", frozenset({"core"}), cfg, catalog, coordination=True
            )
            harness.tool_executor = executor

            async def invoke(role):
                args = json.dumps(
                    {"task": assignment(INPUTS[role], large=False, role=role)}
                )
                ctx = ToolContext(
                    harness.context,
                    tool_name=role,
                    tool_call_id=f"fixed-{role}",
                    tool_arguments=args,
                )
                return await executor.invoke(catalog[role].sdk_tool, ctx, args)

            async with harness.invocation():
                started = perf_counter()
                if arm == "serial":
                    for role in RESEARCH_ROLES:
                        await invoke(role)
                else:
                    await asyncio.gather(*(invoke(role) for role in RESEARCH_ROLES))
                elapsed = perf_counter() - started
                await research._accept(harness)
            return {
                "research_stage_s": round(elapsed, 4),
                "artifacts": {
                    item.role: item.model_dump(mode="json")
                    for item in state.research_results.values()
                },
            }
    finally:
        stage_context.reset(tag)


def install_memory_scope(patch):
    original = SDKContextHarness.__init__

    def init(harness, **kwargs):
        original(harness, **kwargs)
        scope = stage_context.get()
        # This standalone phase runs under a child owner. Point production
        # memory at the same request row that the BudgetManager owns.
        if scope is not None and DBOS.workflow_id == f"{scope.run_id}:specialists":
            harness.run_id = scope.run_id

    patch.setattr(SDKContextHarness, "__init__", init)


def run_sample(observations, arm, config, sample):
    client = RunClient()
    run = client.create(
        "parallel-benchmark",
        uuid4().hex,
        {"topic": "Harbor Vale HK-7 fixed evidence"},
        {"configurable": config},
        {},
    )[0]
    run_id = run["run_id"]
    workflow = run_id + ":specialists"
    sample.update(run_id=run_id, workflow_id=workflow)
    observations.arms[run_id] = arm
    handle = client.client.enqueue(
        {
            "workflow_name": WORKFLOW,
            "queue_name": RECOVERY,
            "app_version": VERSION,
            "workflow_id": workflow,
        },
        run_id,
        arm,
        config,
    )
    try:
        finished = handle.get_result()
        sample.update(finished)
    finally:
        sample.update(observations.results(run_id))
    spans = {row["role"]: row for row in sample["specialists"]}
    if set(spans) == set(RESEARCH_ROLES):
        lo = max(s["start_s"] for s in spans.values())
        hi = min(s["end_s"] for s in spans.values())
        sample["overlap_interval_s"] = [lo, hi] if hi > lo else None
        sample["overlap_s"] = round(max(0, hi - lo), 4)
    samples = {}
    for role, ids in INPUTS.items():
        reads = [r["record_id"] for r in sample["lookups"] if r["role"] == role]
        artifact = sample["artifacts"].get(role, {})
        research = artifact.get("result", {}).get("report", "")
        checks = score(research, ids)
        samples[role] = {
            "records": reads,
            "fixed_reads": reads == ids,
            "checks": checks,
            "cited_facts": recall(checks),
            "expected_facts": len(ids),
            "evidence_collected": bool(artifact.get("evidence_collected")),
        }
        if role == "public_signal":
            samples[role]["nationwide_correction"] = qualified_positive(research)
    sample["quality"] = samples
    native = client.native(workflow)
    sample["native_status"] = native.status
    passed = (
        native.status == "SUCCESS"
        and len(spans) == len(sample["specialists"]) == len(RESEARCH_ROLES)
        and sample["ledger_matches_recorded_usage"]
        and sample["ledger"]["usage_complete"]
        and all(
            r["fixed_reads"]
            and r["evidence_collected"]
            and r["cited_facts"] == r["expected_facts"]
            for r in samples.values()
        )
        and samples["public_signal"]["nationwide_correction"]
        and bool(sample["overlap_s"]) == (arm == "parallel")
    )
    sample["status"] = "pass" if passed else "fail"


def main():
    parser = arguments(__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument(
        "--arms",
        nargs="+",
        choices=["serial", "parallel"],
        default=["serial", "parallel"],
    )
    parser.add_argument("--pilot", action="store_true")
    args = parser.parse_args()
    assert args.repetitions > 0 and len(set(args.arms)) == len(args.arms)
    config = config_from(args.config)
    failures = 0
    with (
        credentials(config, summary=False) as availability,
        database(args.postgres_port, live=True),
        MonkeyPatch.context() as patch,
    ):
        metadata = {**environment(), **case_metadata(args.config, availability)}
        output = Records(args.output, "04-parallel", metadata)
        observations = Observations()
        observations.install(patch)
        install_memory_scope(patch)
        launch("bench-parallel-" + uuid4().hex[:12], queues=[RECOVERY])
        try:
            for rep in range(args.repetitions):
                for arm in args.arms if rep % 2 == 0 else reversed(args.arms):
                    sample = {
                        "sample": f"{arm}-{rep + 1}",
                        "arm": arm,
                        "repeat": rep + 1,
                        "started_utc": now(),
                        "pilot": args.pilot,
                        "budget": {
                            k: v for k, v in config.items() if k.startswith("max_")
                        },
                    }
                    started = monotonic()
                    missing = [
                        k for k, v in availability.items() if not v["configured"]
                    ]
                    if missing:
                        sample.update(status="blocked", missing_credentials=missing)
                    else:
                        try:
                            run_sample(observations, arm, config, sample)
                        except Exception as exc:
                            sample.update(status="error", errors=error_type(exc))
                    sample["duration_s"] = round(monotonic() - started, 3)
                    output.add(sample)
                    failures += sample["status"] != "pass"
        finally:
            DBOS.destroy(workflow_completion_timeout_sec=3)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
