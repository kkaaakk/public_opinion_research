"""Rebuild public statistics and a sample log from the raw JSONL files."""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from statistics import mean, median

from evaluation.research_benchmark.live import DIRECTORY
from open_deep_research.budget import TOKEN_FIELDS

DEEPSEEK_PRICING = "https://api-docs.deepseek.com/quick_start/pricing/"
ARK_PRICING = (
    "https://console.volcengine.com/ark/region%3Acn-beijing/docs/model-pricing"
)


def distribution(values):
    data = list(values)
    if not data:
        return {}
    return {
        "n": len(data),
        "min": min(data),
        "median": round(median(data), 4),
        "max": max(data),
        "mean": round(mean(data), 4),
        "sum": round(sum(data), 4),
    }


def field_stats(rows, *fields):
    return {
        key: distribution(row[key] for row in rows if row.get(key) is not None)
        for key in fields
    }


def aggregate_counts(rows, key):
    totals = Counter()
    for row in rows:
        totals.update(row.get(key, {}))
    return dict(totals)


def percentage(base, changed):
    return round((base - changed) / base * 100, 4)


def status_counts(rows):
    return dict(Counter(row["status"] for row in rows))


def budget(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["case"]].append(row)
    return {
        "statuses": status_counts(rows),
        "request_count": sum(row.get("request_count", 0) for row in rows),
        "decisions": aggregate_counts(rows, "decision_counts"),
        "duplicate_settlements": sum(
            row.get("duplicate_settlements", 0) for row in rows
        ),
        "hard_limit_violations": sum(
            row.get("hard_limit_violations", 0) for row in rows
        ),
        "database_errors": sum(row.get("database_errors", 0) for row in rows),
        "reconciled_samples": sum(
            row.get("all_receipts_reconciled", False) for row in rows
        ),
        "duplicate_settlement_change_samples": sum(
            row.get("unexpected_changes_after_duplicate_per_run", 0) for row in rows
        ),
        "groups": {
            key: {
                "statuses": status_counts(group),
                "decisions": aggregate_counts(group, "decision_counts"),
                "admission_ms_across_samples": {
                    p: distribution(
                        row["admission_ms"][p] for row in group if "admission_ms" in row
                    )
                    for p in ("p50", "p95", "p99")
                },
                "max_simultaneous_waiting_pg_backends": max(
                    (
                        row["lock_wait"]["max_waiting_backends"]
                        for row in group
                        if "lock_wait" in row
                    ),
                    default=0,
                ),
                "admission_errors_by_cause": dict(
                    Counter(
                        " → ".join(e["type"] for e in call["errors"])
                        for row in group
                        for call in row.get("requests", [])
                        if "errors" in call
                    )
                ),
            }
            for key, group in groups.items()
        },
    }


def recovery(rows):
    groups = defaultdict(list)
    for row in rows:
        if row["case"] != "control":
            groups[row["case"]].append(row)
    crashes = [
        row for group in groups.values() for row in group if row.get("kill_verified")
    ]
    recovered = [row for row in crashes if row["status"] == "pass"]
    return {
        "statuses_with_control": status_counts(rows),
        "boundaries_attempted": len(groups),
        "planned_crash_samples": sum(map(len, groups.values())),
        "verified_process_kills": len(crashes),
        "successful_recoveries": len(recovered),
        "verified_crash_recovery_pct": round(len(recovered) / len(crashes) * 100, 4)
        if crashes
        else None,
        "latency_s": field_stats(
            crashes, "restart_ready_s", "restart_to_progress_s", "restart_to_terminal_s"
        ),
        "committed_specialist_steps_reused": sum(
            row["committed_specialist_steps_reused"]
            for row in recovered
            if row["before"]["native"] != "SUCCESS"
        ),
        "specialists_in_already_completed_roots": sum(
            row.get(
                "specialists_in_already_completed_root",
                row["committed_specialist_steps_reused"],
            )
            for row in recovered
            if row["before"]["native"] == "SUCCESS"
        ),
        "committed_specialists_reexecuted": sum(
            row.get("committed_specialists_reexecuted", 0) for row in crashes
        ),
        "legitimate_specialist_reruns": sum(
            row.get("legitimate_specialist_reruns", 0) for row in crashes
        ),
        "legitimate_manager_model_reruns": sum(
            row.get("legitimate_manager_model_reruns", 0) for row in crashes
        ),
        "duplicate_deliveries": sum(
            row.get("duplicate_deliveries", 0) for row in crashes
        ),
        "reported_terminal_inconsistencies": sum(
            row.get("terminal_consistent") is False for row in crashes
        ),
        "reported_budget_inconsistencies": sum(
            row.get("budget_consistent") is False for row in crashes
        ),
        "groups": {
            key: {
                "statuses": status_counts(group),
                **field_stats(
                    group,
                    "restart_to_progress_s",
                    "restart_to_terminal_s",
                    "new_model_calls",
                    "new_tool_receipts",
                    "new_business_tool_calls",
                ),
                "samples": [
                    {
                        name: row.get(name)
                        for name in (
                            "sample",
                            "status",
                            "milestone",
                            "restart_to_progress_s",
                            "restart_to_terminal_s",
                            "new_model_calls",
                            "new_tool_receipts",
                            "new_business_tool_calls",
                        )
                    }
                    for row in group
                ],
            }
            for key, group in groups.items()
        },
    }


def compression(rows):
    comparisons = {}
    groups = {}
    for arm in "ABC":
        all_attempts = [r for r in rows if r["arm"] == arm]
        valid = [r for r in all_attempts if r["status"] == "pass"]
        delivered = [r for r in all_attempts if r.get("api_status") == "completed"]
        groups[arm] = {
            "statuses": status_counts(all_attempts),
            "accepted_samples": len(valid),
            "delivered": len(delivered),
            "observed_facts_for_all_delivered": field_stats(
                delivered, "research_facts_cited", "report_facts_cited"
            ),
            "l2_observed_failed_candidates": sum(
                row.get("l2_failures", 0) for row in all_attempts
            ),
            "primary_usage": {
                k: distribution(
                    row.get("provider_usage", row["ledger"])[k] for row in valid
                )
                for k in (*TOKEN_FIELDS, "model_calls")
            },
            "summary_usage": {
                k: distribution(row["summary_usage"][k] for row in valid)
                for k in (*TOKEN_FIELDS, "model_calls")
            },
            **field_stats(
                valid,
                "peak_input_tokens",
                "l1_previews",
                "l2_completed",
                "original_reads",
                "research_facts_cited",
                "report_facts_cited",
                "research_stage_s",
                "approval_to_delivery_s",
            ),
        }
    for base, changed in (("A", "B"), ("B", "C"), ("A", "C")):
        a, b = groups[base], groups[changed]
        if not a["accepted_samples"] or not b["accepted_samples"]:
            continue
        stats = {
            k: percentage(a["primary_usage"][k]["mean"], b["primary_usage"][k]["mean"])
            for k in TOKEN_FIELDS
            if a["primary_usage"][k]["mean"]
        }
        stats["peak_input_tokens"] = percentage(
            a["peak_input_tokens"]["mean"], b["peak_input_tokens"]["mean"]
        )
        comparisons[f"{base}_to_{changed}"] = {
            "lower_is_improvement_pct": stats,
            "matching_minimum_sample_count_met": min(
                a["accepted_samples"], b["accepted_samples"]
            )
            >= 3,
        }
    return {"groups": groups, "comparisons_using_group_mean": comparisons}


def parallel(rows):
    groups = {}
    for arm in ("serial", "parallel"):
        all_attempts = [r for r in rows if r["arm"] == arm]
        valid = [r for r in all_attempts if r["status"] == "pass"]
        groups[arm] = {
            "statuses": status_counts(all_attempts),
            "accepted_samples": len(valid),
            "usage": {
                k: distribution(row["ledger"][k] for row in valid)
                for k in (*TOKEN_FIELDS, "model_calls", "tool_calls")
            },
            "roles": {
                role: distribution(
                    span["duration_s"]
                    for row in valid
                    for span in row["specialists"]
                    if span["role"] == role
                )
                for role in ("public_signal", "internal_knowledge")
            },
            **field_stats(valid, "research_stage_s", "overlap_s"),
        }
    s, p = (groups[arm]["research_stage_s"] for arm in ("serial", "parallel"))
    paired = defaultdict(dict)
    for row in rows:
        if row["status"] == "pass":
            paired[row["repeat"]][row["arm"]] = row["research_stage_s"]
    return {
        "groups": groups,
        "median_improvement_pct": percentage(s["median"], p["median"])
        if s and p
        else None,
        "median_speedup": round(s["median"] / p["median"], 4) if s and p else None,
        "paired_improvement_pct": {
            repeat: percentage(times["serial"], times["parallel"])
            for repeat, times in paired.items()
            if len(times) == 2
        },
    }


def charge(call):
    model, usage = call["model"], call["usage"]
    if not usage["usage_complete"] or not call.get("sent_utc"):
        return None
    cached = usage.get("input_token_details", {}).get("cache_read", 0)
    miss = usage["input_tokens"] - cached
    if model == "deepseek:deepseek-flash":
        t = datetime.fromisoformat(call["sent_utc"])
        peak = t.weekday() < 5 and (1 <= t.hour < 4 or 6 <= t.hour < 10)
        multiplier = 2 if peak else 1
        amount = multiplier * (
            cached * 0.003 + miss * 0.15 + usage["output_tokens"] * 0.60
        )
        return "USD", amount / 1_000_000
    if model == "volcengine:doubao-seed-2-0-mini-260428":
        multiplier = (
            1
            if usage["input_tokens"] <= 32000
            else 2
            if usage["input_tokens"] <= 128000
            else 4
        )
        amount = multiplier * (
            cached * 0.04 + miss * 0.2 + usage["output_tokens"] * 2.0
        )
        return "CNY", amount / 1_000_000
    return None


def cost(rows):
    estimated = defaultdict(dict)
    for row in rows:
        for call in row.get("models", {}).values():
            if call["component"] == "fixed_coordination":
                continue
            name = call["model"]
            cohort = estimated[row["experiment"]].setdefault(
                name,
                {
                    "calls": 0,
                    "unknown_usage_or_price": 0,
                    "cached_input_tokens": 0,
                    **dict.fromkeys(TOKEN_FIELDS, 0),
                    "estimated": 0.0,
                    "currency": None,
                },
            )
            cohort["calls"] += 1
            usage = call["usage"]
            for k in TOKEN_FIELDS:
                cohort[k] += usage[k]
            cohort["cached_input_tokens"] += usage.get("input_token_details", {}).get(
                "cache_read", 0
            )
            endpoint = row["environment"]["providers"].get(name, {})
            amount = charge(call) if endpoint.get("official_endpoint") else None
            if amount is None:
                cohort["unknown_usage_or_price"] += 1
            else:
                cohort["currency"], value = amount
                cohort["estimated"] += value
    for cohort in estimated.values():
        for result in cohort.values():
            result["estimated"] = round(result["estimated"], 6)
    return {
        "usage_and_list_price_estimates_including_pilots": dict(estimated),
        "pricing_sources": [DEEPSEEK_PRICING, ARK_PRICING],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", type=Path, default=DIRECTORY / "results" / "raw")
    parser.add_argument(
        "--output", type=Path, default=DIRECTORY / "results" / "summary.json"
    )
    parser.add_argument(
        "--log", type=Path, default=DIRECTORY / "results" / "run-log.txt"
    )
    args = parser.parse_args()
    log = []
    files = defaultdict(list)
    all_rows = []
    for path in sorted(args.raw.glob("*.jsonl")):
        with path.open(encoding="utf-8") as file:
            for line in file:
                row = json.loads(line)
                all_rows.append(row)
                cohort = (
                    "pilot"
                    if "pilot" in path.stem
                    else "diagnostic"
                    if "diagnostic" in path.stem
                    else "formal"
                )
                files[row["experiment"], cohort].append(row)
                reason = row.get("boundary_failure") or row.get("workflow_error_kind")
                if reason is None and row.get("errors"):
                    reason = " → ".join(error["type"] for error in row["errors"])
                log.append(
                    f"{row['started_utc']} {path.name} {row['sample']} {row['status']}"
                    f" {row.get('duration_s', 0):.2f}s"
                    + (f" {reason}" if reason else "")
                )
    result = {
        "schema_version": 1,
        "compression": compression(files["01-compression", "formal"]),
        "recovery": recovery(files["02-dbos-recovery", "formal"]),
        "budget": budget(files["03-budget", "formal"]),
        "budget_diagnostic": budget(files["03-budget", "diagnostic"]),
        "parallel": parallel(files["04-parallel", "formal"]),
        "sample_counts_by_cohort": {
            f"{key[0]}/{key[1]}": status_counts(rows) for key, rows in files.items()
        },
        **cost(all_rows),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    args.log.write_text("\n".join(sorted(log)) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
