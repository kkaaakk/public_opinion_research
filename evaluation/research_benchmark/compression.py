"""Experiment 01: replay the same evidence task through live POR report delivery."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

from agents import Usage
from agents.items import ModelResponse
from agents.testing import assistant_message, function_call
from dbos import DBOS
from langchain_core.messages import HumanMessage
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
    EARLY,
    Observations,
    assignment,
    case_metadata,
    config_from,
    credentials,
    qualified_positive,
    recall,
    score,
)
from open_deep_research.web import durable
from open_deep_research.web.durable import RunClient
from open_deep_research.web.executor import launch
from open_deep_research.workflow import manager
from open_deep_research.workflow.execution import stage_context

ROUNDS = CASE["public_order"]
TOPIC = "Harbor Vale HK-7 recall, public evidence and correction of the nationwide claim (synthetic)"
TASK = assignment(ROUNDS, large=True, role="public_signal")
BRIEF = f"""# Harbor Vale HK-7 public recall research

## Objective
Verify the scope and timeline of the fictional Harbor Vale HK-7 kettle recall and assess the public response.

## Scope
Only the supplied synthetic public records about this incident. The public_signal specialist owns evidence collection. No live sources are needed.

## Core questions
Which units and places are affected, what contradicts nationwide coverage, which incident counts and remedies are confirmed, and what is still unresolved?

## Constraints
Manager: dispatch public_signal once with the following exact evidence assignment. Do not omit the ordered reads or original-source checks.

{TASK}

## Completion criteria
After the evidence assignment, direct the Report Agent to write a concise Markdown response with a table covering all eight source IDs, signed archive codes and factual details. Include exact source URLs, the explicit nationwide-claim correction, remaining uncertainty, risk and response. Review the complete candidate through the native report-reading tool, then approve it if supported.
"""


def wait_for(client, run_id, owner, predicate, timeout):
    end = monotonic() + timeout
    while monotonic() < end:
        result = client.get(run_id, owner)
        if predicate(result):
            return result
        if result.get("events_complete"):
            return result
        sleep(0.1)
    raise TimeoutError("Live Run state was not observed in time")


def evaluate(rows, arm):
    lookups = [
        row["record_id"] for row in rows["lookups"] if row["role"] == "public_signal"
    ]
    saved = [row for row in rows["l1"] if row["previewed"]]
    l2 = [row for row in rows["l2"] if row["status"] == "completed"]
    public_l2 = sum(row["role"] == "public_signal" for row in l2)
    recovered = {
        r["record_id"]
        for r in rows["retrievals"]
        if r["archive_recovered"] and r["role"] == "public_signal"
    }
    via_summary = {
        r["record_id"]
        for r in rows["retrievals"]
        if r["ref_in_summary"]
        and r["archive_recovered"]
        and r["role"] == "public_signal"
    }
    return {
        "all_records_in_order": lookups == ROUNDS,
        "l1_saved": len(rows["l1"]),
        "l1_previews": len(saved),
        "l2_completed": len(l2),
        "l2_public_signal_completed": public_l2,
        "l2_failures": sum(row["status"] == "failed" for row in rows["l2"]),
        "original_reads": len(rows["retrievals"]),
        "early_originals_recovered": sorted(recovered.intersection(EARLY)),
        "early_originals_recovered_via_summary": sorted(
            via_summary.intersection(EARLY)
        ),
        "l1_verified": len(saved) == (0 if arm == "A" else len(ROUNDS)),
        "l2_verified": bool(public_l2) if arm == "C" else not l2,
        "original_recovery_verified": set(EARLY) <= recovered
        if arm != "A"
        else not rows["retrievals"],
    }


def treatment_config(path, arm, *, summary_model, real_manager):
    cfg = config_from(path, arm=arm)
    if not real_manager:
        cfg.update(
            research_model_max_tokens=3600,
            final_report_model_max_tokens=4200,
            rolling_compaction_model_max_tokens=1800,
            report_structure=(
                "Use English and stay below 900 words, including an eight-row cited evidence "
                "table, a short risk and uncertainty section, and a practical response. "
                "Include each source's archive code and numeric or qualifying details."
            ),
        )
        cfg["memory"]["compact_threshold"] = 0.20
    if summary_model:
        cfg["rolling_compaction_model"] = summary_model
    return cfg


def fixed_coordination(patch):
    original = manager.sdk_model

    @asynccontextmanager
    async def factory(*args, **kwargs):
        async with original(*args, **kwargs) as model:
            native = model.get_response
            turn = 0
            candidate = None

            async def respond(**params):
                nonlocal turn, candidate
                scope = stage_context.get()
                if not scope or scope.name != "manager_research":
                    return await native(**params)
                turn += 1
                outputs = {
                    item["call_id"]: item["output"]
                    for item in params["input"]
                    if item.get("type") == "function_call_output"
                }
                if turn == 1:
                    items = [
                        function_call(
                            "public_signal",
                            {
                                "task": TASK
                                + " Keep the final research report under 950 words."
                            },
                            call_id="fixed-public",
                        )
                    ]
                elif turn == 2 and "fixed-public" in outputs:
                    receipt = parse_receipt(outputs, "fixed-public")
                    items = [
                        function_call(
                            "report_agent",
                            {
                                "review": {
                                    "research_complete": True,
                                    "confirmed_findings": receipt.get("summary", []),
                                    "unresolved_claims": [],
                                    "conflicts": [],
                                    "research_gaps": receipt.get("coverage_gaps", []),
                                },
                                "feedback": None,
                            },
                            call_id="fixed-draft",
                        )
                    ]
                elif turn == 3 and (
                    candidate := parse_receipt(outputs, "fixed-draft")
                ).get("result_id"):
                    items = [
                        function_call(
                            "get_research_result",
                            {
                                "result_id": candidate["result_id"],
                                "section": "markdown",
                                "offset": start,
                            },
                            call_id=f"fixed-read-{start}",
                        )
                        for start in range(
                            0, candidate["total_chars"], candidate["page_chars"]
                        )
                    ]
                else:
                    items = [
                        assistant_message(
                            json.dumps(
                                {
                                    "approved": turn == 4
                                    and bool(candidate and candidate.get("result_id")),
                                    "report_id": candidate.get("result_id", "")
                                    if candidate
                                    else "",
                                    "reason": "Fixed dispatch; the native Manager checks the complete candidate and evidence version.",
                                }
                            )
                        )
                    ]
                return ModelResponse(
                    output=items,
                    response_id=None,
                    usage=Usage(input_tokens=1, output_tokens=1, total_tokens=2),
                )

            model.get_response = respond
            yield model

    patch.setattr(manager, "sdk_model", factory)


def parse_receipt(outputs, key):
    try:
        value = json.loads(outputs.get(key, "null"))
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def run_sample(observations, arm, config, result):
    client = RunClient()
    owner = "compression-benchmark"
    run = client.create(
        owner,
        uuid4().hex,
        {"topic": TOPIC},
        {"configurable": config},
        {"messages": [HumanMessage(content=f"{TOPIC}\n\n{BRIEF}", id="fixture-input")]},
    )[0]
    run_id = run["run_id"]
    result["run_id"] = run_id
    observations.arms[run_id] = arm
    research_start = None
    try:
        plan = wait_for(client, run_id, owner, lambda v: v.get("can_approve"), 100)
        if plan.get("can_approve"):
            previous_version = plan["plan"]["version"]
            client.approve(
                run_id, owner, previous_version, "edit", BRIEF, key="fixed-brief"
            )
            plan = wait_for(
                client,
                run_id,
                owner,
                lambda v: v.get("can_approve")
                and v["plan"]["version"] != previous_version
                and v["plan"]["brief"].strip() == BRIEF.strip(),
                25,
            )
        if plan.get("can_approve"):
            research_start = monotonic()
            client.approve(
                run_id, owner, plan["plan"]["version"], "approve", key="approve"
            )
        view = wait_for(client, run_id, owner, lambda v: v["events_complete"], 240)
    finally:
        result.update(observations.results(run_id))
        result.update(evaluate(result, arm))
    if research_start is not None:
        result["approval_to_delivery_s"] = round(monotonic() - research_start, 3)
    result["api_status"] = view["status"]
    if view.get("error"):
        result["workflow_error_kind"] = view["error"].get("kind")
        result["workflow_error_step"] = view["error"].get("step")
    frames = client.read_events(run_id, owner, 0, 10000)
    research = "\n\n".join(
        event["content"]
        for event in frames
        if event["type"] == "agent_report" and event["role"] == "public_signal"
    )
    research_scores = score(research, ROUNDS)
    result.update(
        research_markdown=research,
        research_checks=research_scores,
        research_facts_cited=recall(research_scores),
        fact_count=len(ROUNDS),
        correction_in_research=qualified_positive(research),
        research_stage_s=sum(result["manager"]),
    )
    if view["status"] != "completed":
        result["status"] = "fail"
        return
    report = view["report"]
    report_scores = score(report, ROUNDS)
    root = client.client.retrieve_workflow(run_id).get_result()
    result.update(
        report_markdown=report,
        report_checks=report_scores,
        report_facts_cited=recall(report_scores),
        correction_in_report=qualified_positive(report),
        report_deliveries=sum(frame["type"] == "report" for frame in frames),
        delivered_usage_matches=(view["usage"] == result["ledger"]),
        fixed_brief_locked=view["plan"]["locked"]
        and view["plan"]["brief"].strip() == BRIEF.strip(),
        manager_approved=bool(root["report_approval"]["approved"]),
    )
    passed = (
        result["report_deliveries"] == 1
        and result["manager_approved"]
        and result["fixed_brief_locked"]
        and result["ledger_matches_recorded_usage"]
        and result["delivered_usage_matches"]
        and result["ledger"]["usage_complete"]
        and result["all_records_in_order"]
        and result["l1_verified"]
        and result["l2_verified"]
        and result["original_recovery_verified"]
    )
    result["status"] = "pass" if passed else "fail"


def main():
    parser = arguments(__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--arms", nargs="+", choices=list("ABC"), default=list("ABC"))
    parser.add_argument(
        "--summary-model",
        help="Use the same alternative compaction model for the batch",
    )
    parser.add_argument(
        "--real-manager",
        action="store_true",
        help="Replay the exploratory all-provider Manager variant",
    )
    parser.add_argument("--first-repetition", type=int, default=1)
    parser.add_argument("--pilot", action="store_true")
    args = parser.parse_args()
    assert (
        args.repetitions > 0
        and args.first_repetition > 0
        and len(set(args.arms)) == len(args.arms)
    )
    base = treatment_config(
        args.config,
        "A",
        summary_model=args.summary_model,
        real_manager=args.real_manager,
    )
    failures = 0
    with (
        credentials(base, summary="C" in args.arms) as availability,
        database(args.postgres_port, live=True, policy={"RUN_TIMEOUT_SECONDS": 225}),
        MonkeyPatch.context() as patch,
    ):
        metadata = {**environment(), **case_metadata(args.config, availability)}
        output = Records(args.output, "01-compression", metadata)
        observations = Observations(scripted_coordinator=not args.real_manager)
        observations.install(patch)
        if not args.real_manager:
            fixed_coordination(patch)
        patch.setattr(durable, "get_today_str", lambda: CASE["research_date"])
        launch("bench-compression-" + uuid4().hex[:12])
        try:
            for rep in range(
                args.first_repetition - 1, args.first_repetition - 1 + args.repetitions
            ):
                shift = rep % len(args.arms)
                for arm in [*args.arms[shift:], *args.arms[:shift]]:
                    config = treatment_config(
                        args.config,
                        arm,
                        summary_model=args.summary_model,
                        real_manager=args.real_manager,
                    )
                    sample = {
                        "sample": f"{arm}-{rep + 1}",
                        "arm": arm,
                        "repeat": rep + 1,
                        "started_utc": now(),
                        "pilot": args.pilot,
                        "l1_enabled": arm != "A",
                        "l2_enabled": arm == "C",
                        "coordinator": "provider"
                        if args.real_manager
                        else "fixed_dispatch",
                        "research_model": config["research_model"],
                        "report_model": config["final_report_model"],
                        "summary_model": config["rolling_compaction_model"],
                        "output_caps": {
                            k: v
                            for k, v in config.items()
                            if k.endswith("model_max_tokens")
                        },
                        "budget": {
                            k: v for k, v in config.items() if k.startswith("max_")
                        },
                        "memory": config["memory"],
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
