"""Experiment 03: contend for one Run's PostgreSQL budget and reconcile receipts."""

from __future__ import annotations

import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from queue import Empty, Queue
from threading import Barrier, BoundedSemaphore, Event, Lock
from time import monotonic, perf_counter
from uuid import uuid4

import psycopg
from agents.usage import Usage
from dbos import DBOS, SetWorkflowID
from sqlalchemy import text
from sqlalchemy.engine import make_url

from evaluation.research_benchmark.common import (
    Records,
    arguments,
    database,
    environment,
    error_type,
    now,
)
from open_deep_research.budget import (
    TOKEN_FIELDS,
    BudgetExceeded,
    BudgetManager,
    model_usage,
)
from open_deep_research.configuration import Configuration
from open_deep_research.web.durable import RunClient
from open_deep_research.web.executor import launch
from open_deep_research.web.run_data import loads
from open_deep_research.workflow.dbos_config import RECOVERY, domain_engine
from open_deep_research.workflow.execution import StageContext

LIMITS = {"model_calls": 4, "tool_calls": 4, "search_calls": 3}
CALL_FIELD = {"model": "model_calls", "tool": "tool_calls", "search": "search_calls"}


@DBOS.workflow(name="por.benchmark.budget_ownership")
def hold_ownership():
    return DBOS.recv("release", timeout_seconds=180)


@contextmanager
def claims(executor_id, limits):
    client = RunClient()
    with_owned_run = []
    scopes = []
    try:
        for overrides in limits:
            key = uuid4().hex
            cfg = Configuration(
                budget_enabled=True,
                **{f"max_{key}": value for key, value in overrides.items()},
            )
            run = client.create(
                "budget-benchmark",
                key,
                {"topic": "Synthetic budget contention"},
                {"configurable": cfg.model_dump(mode="json")},
                {},
            )[0]
            run_id = run["run_id"]
            workflow_id = run_id + ":budget"
            with SetWorkflowID(workflow_id):
                handle = DBOS.start_workflow(hold_ownership)
            with_owned_run.append((workflow_id, handle))
            scope = StageContext(run_id, workflow_id, "budget_benchmark", 0, cfg)
            assert client.native(workflow_id).status == "PENDING"
            assert client.native(workflow_id).executor_id == executor_id
            scopes.append(scope)
        yield scopes
    finally:
        for workflow_id, handle in with_owned_run:
            DBOS.send(workflow_id, "release", topic="release")
            handle.get_result()


def admit(scope, executor_id, kind):
    start = perf_counter()
    try:
        identity = (scope, scope.stage_id, executor_id)
        if kind == "model":
            receipt = BudgetManager.admit_model(*identity)
        else:
            name = "web_search" if kind == "search" else "benchmark_lookup"
            receipt = BudgetManager.admit_tool(
                *identity,
                name,
                search=kind == "search",
                internal=False,
            )
    except BudgetExceeded as exc:
        result = {"decision": "rejected", "resource": exc.resource}
    except Exception as exc:
        result = {"decision": "error", "errors": error_type(exc)}
    else:
        result = {"decision": "admitted", "receipt": receipt}
    return {**result, "admission_ms": round((perf_counter() - start) * 1000, 3)}


def snapshot(scope):
    with domain_engine().connect() as db:
        params = {"r": scope.run_id}
        model_rows = db.execute(
            text(
                "SELECT id,status,usage FROM por_domain.model_attempts WHERE run_id=:r ORDER BY id"
            ),
            params,
        ).mappings()
        models = {
            row["id"]: [
                row["status"],
                loads(row["usage"]) if row["usage"] is not None else None,
            ]
            for row in model_rows
        }
        tools = {
            row["id"]: [row["status"], row["search"]]
            for row in db.execute(
                text(
                    "SELECT id,status,search FROM por_domain.tool_calls WHERE run_id=:r ORDER BY id"
                ),
                params,
            ).mappings()
        }
        return {
            "usage": BudgetManager.get_usage(db, scope.run_id),
            "models": models,
            "tools": tools,
        }


def percentiles(values):
    values = sorted(values)
    result = {}
    for p in (50, 95, 99):
        index = (len(values) - 1) * p / 100
        before = int(index)
        after = min(before + 1, len(values) - 1)
        result[f"p{p}"] = round(
            values[before] + (values[after] - values[before]) * (index - before), 3
        )
    return result


class ControlledFailure(RuntimeError):
    pass


def contend(scopes, calls, executor_id, url, *, soft=False, admission_slots=None):
    all_ready = Barrier(len(calls) + 1, timeout=20)
    release = Event()
    observations = Queue()
    ordinal_by_target = Counter()
    lock = Lock()
    gate = BoundedSemaphore(admission_slots) if admission_slots else nullcontext()

    def invoke(index, target, kind):
        all_ready.wait()
        arrival = perf_counter()
        with gate:
            queued_ms = round((perf_counter() - arrival) * 1000, 3)
            row = {
                "request": index,
                "run": target,
                "kind": kind,
                "benchmark_gate_wait_ms": queued_ms,
                **admit(scopes[target], executor_id, kind),
            }
        if row["decision"] != "admitted":
            observations.put(row)
            return row
        with lock:
            ordinal_by_target[target, kind] += 1
            ordinal = ordinal_by_target[target, kind]
        row["executed"] = True
        observations.put(row)
        if not release.wait(timeout=50):
            raise TimeoutError("Benchmark did not release the controlled call")
        try:
            if not soft and ordinal == 1:
                raise ControlledFailure()
            outcome = "returned"
        except ControlledFailure:
            outcome = "failed"
        settled = {**row, "outcome": outcome}
        if kind == "model":
            usage = None
            if soft:
                usage = Usage(input_tokens=80, output_tokens=12, total_tokens=92)
            elif ordinal > 2:
                usage = Usage(
                    input_tokens=40 + ordinal,
                    output_tokens=8,
                    total_tokens=48 + ordinal,
                )
            settled["usage"] = model_usage(usage)
        return settled

    sampled_events = Counter()
    waiting_pids = set()
    max_waiting = samples = 0
    pg_url = (
        make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)
    )
    with (
        psycopg.connect(pg_url, autocommit=True) as observer,
        ThreadPoolExecutor(len(calls)) as pool,
    ):
        futures = [
            pool.submit(invoke, i, target, kind)
            for i, (target, kind) in enumerate(calls)
        ]
        try:
            all_ready.wait()
            observed = []
            deadline = monotonic() + 35
            while len(observed) < len(calls) and monotonic() < deadline:
                try:
                    observed.append(observations.get(timeout=0.01))
                except Empty:
                    waits = observer.execute(
                        "SELECT pid,wait_event FROM pg_stat_activity "
                        "WHERE datname=current_database() AND wait_event_type='Lock'"
                    ).fetchall()
                    samples += 1
                    max_waiting = max(max_waiting, len(waits))
                    for pid, wait_event in waits:
                        waiting_pids.add(pid)
                        sampled_events[wait_event] += 1
            if len(observed) != len(calls):
                raise TimeoutError("Missing admission decisions")
            before = [snapshot(scope) for scope in scopes]
            pairs = sorted(set(calls))
            probes = (
                []
                if soft
                else [
                    {
                        "run": target,
                        "kind": kind,
                        **admit(scopes[target], executor_id, kind),
                    }
                    for target, kind in pairs
                ]
            )
        finally:
            release.set()
        rows = [future.result() for future in futures]
    locks = {
        "samples": samples,
        "max_waiting_backends": max_waiting,
        "unique_waiting_backends": len(waiting_pids),
        "wait_event_observations": dict(sampled_events),
    }
    return rows, before, probes, locks


async def settle(scopes, rows, times=1):
    async def record(row):
        scope = scopes[row["run"]]
        try:
            params = (scope.run_id, row["receipt"], row["outcome"])
            if row["kind"] == "model":
                await BudgetManager.settle_model(*params, row["usage"])
            else:
                assert await asyncio.to_thread(BudgetManager.settle_tool, *params)
        except Exception as exc:
            return error_type(exc)
        return None

    return await asyncio.gather(*(record(row) for _ in range(times) for row in rows))


def reconcile(snapshot_, rows):
    models = {
        r["receipt"]: [r["outcome"], r["usage"]] for r in rows if r["kind"] == "model"
    }
    tools = {
        r["receipt"]: [r["outcome"], r["kind"] == "search"]
        for r in rows
        if r["kind"] != "model"
    }
    usage = snapshot_["usage"]
    return (
        models == snapshot_["models"]
        and tools == snapshot_["tools"]
        and usage["model_calls"] == len(models)
        and usage["tool_calls"] == len(tools)
        and usage["search_calls"] == sum(row[1] for row in tools.values())
        and all(
            usage[field] == sum(row[1][field] for row in models.values())
            for field in TOKEN_FIELDS
        )
        and usage["usage_complete"]
        == all(row[1]["usage_complete"] for row in models.values())
    )


def run_trial(executor_id, url, calls, limits, *, soft=False, admission_slots=None):
    with claims(executor_id, limits) as scopes:
        rows, before, probes, locks = contend(
            scopes,
            calls,
            executor_id,
            url,
            soft=soft,
            admission_slots=admission_slots,
        )
        executed = [row for row in rows if row.get("executed")]
        unexpected_probe_calls = [
            {**probe, "outcome": "returned", "usage": model_usage(None)}
            for probe in probes
            if probe["decision"] == "admitted"
        ]
        settled_rows = executed + unexpected_probe_calls
        settlement = asyncio.run(settle(scopes, settled_rows))
        once = [snapshot(scope) for scope in scopes]
        duplicated = asyncio.run(settle(scopes, settled_rows, times=2))
        final = [snapshot(scope) for scope in scopes]
        soft_probe = admit(scopes[0], executor_id, "model") if soft else None

    only = [row["usage"] for row in final]
    overs = sum(
        1
        for totals, cap in zip(only, limits, strict=True)
        for key in CALL_FIELD.values()
        if key in cap and totals[key] > cap[key]
    )
    capacity = [
        {
            "run": target,
            "kind": kind,
            "expected": expected,
            "actual": sum(
                row["kind"] == kind and row["run"] == target for row in executed
            ),
        }
        for (target, kind), count in Counter(calls).items()
        for expected in [min(count, limits[target][CALL_FIELD[kind]])]
    ]
    all_reconciled = all(
        reconcile(observed, [r for r in settled_rows if r["run"] == target])
        for target, observed in enumerate(final)
    )
    before_all_in_flight = all(
        all(
            value[0] == "admitted"
            for value in (*data["models"].values(), *data["tools"].values())
        )
        and len(data["models"]) + len(data["tools"])
        == sum(row["run"] == target for row in executed)
        for target, data in enumerate(before)
    )
    db_errors = sum(
        row["decision"] == "error"
        for row in [*rows, *probes, *([soft_probe] if soft else [])]
    )
    changed_after_duplicate = sum(a != b for a, b in zip(once, final, strict=True))
    if soft:
        correct_probes = (
            soft_probe["decision"] == "rejected"
            and soft_probe["resource"] == "input_tokens"
            and before[0]["usage"]["input_tokens"] == 0
            and only[0]["input_tokens"] == 160
        )
    else:
        correct_probes = all(
            probe["decision"] == "rejected"
            and probe["resource"] == CALL_FIELD[probe["kind"]]
            for probe in probes
        )
    passed = (
        all(c["actual"] == c["expected"] for c in capacity)
        and overs == 0
        and all_reconciled
        and before_all_in_flight
        and correct_probes
        and db_errors == 0
        and not any(settlement)
        and not any(duplicated)
        and not changed_after_duplicate
    )
    return {
        "status": "pass" if passed else "fail",
        "initial_limits": limits,
        "request_count": len(calls),
        "benchmark_admission_slots": admission_slots,
        "requests": rows,
        "decision_counts": dict(Counter(row["decision"] for row in rows)),
        "executed_count": len(executed),
        "database_errors": db_errors,
        "admission_ms": percentiles([row["admission_ms"] for row in rows]),
        "lock_wait": locks,
        "capacity": capacity,
        "hard_limit_violations": overs,
        "all_receipts_reconciled": all_reconciled,
        "duplicate_settlements": len(duplicated),
        "unexpected_changes_after_duplicate_per_run": changed_after_duplicate,
        "settlement_errors": [err for err in (*settlement, *duplicated) if err],
        "probes_correct": correct_probes,
        "in_flight_probes": probes,
        "admitted_calls_still_in_flight": before_all_in_flight,
        "before_release": before,
        "after_settlement": final,
        "soft_token_after_settlement_probe": soft_probe,
    }


def main():
    parser = arguments(__doc__)
    parser.add_argument("--concurrency", type=int, nargs="+", default=[10, 50, 100])
    parser.add_argument(
        "--admission-slots",
        type=int,
        help="Diagnostic only: bound simultaneous DB admissions after the common arrival barrier",
    )
    args = parser.parse_args()
    assert (
        all(n > max(LIMITS.values()) for n in args.concurrency) and args.repetitions > 0
    )
    assert args.admission_slots is None or args.admission_slots > 0
    failures = 0
    with database(args.postgres_port) as url:
        metadata = environment()
        metadata["admission_pool"] = domain_engine().pool.status()
        metadata["model"] = "controlled usage and failure fixture"
        output = Records(args.output, "03-budget", metadata)
        executor_id = "bench-budget-" + uuid4().hex[:12]
        launch(executor_id, queues=[RECOVERY])
        saturations = [
            (f"{kind}-{n}", [(0, kind)] * n, [LIMITS], False)
            for n in args.concurrency
            for kind in CALL_FIELD
        ]
        controls = [
            (
                "run-isolation",
                [(i % 2, "model") for i in range(20)],
                [LIMITS, LIMITS],
                False,
            ),
            (
                "soft-token",
                [(0, "model")] * 2,
                [{"model_calls": 10, "input_tokens": 100}],
                True,
            ),
        ]
        try:
            for repeat in range(1, args.repetitions + 1):
                for case, calls, limits, soft in (*saturations, *controls):
                    started = now()
                    clock = perf_counter()
                    try:
                        result = run_trial(
                            executor_id,
                            url,
                            calls,
                            limits,
                            soft=soft,
                            admission_slots=args.admission_slots,
                        )
                    except Exception as exc:
                        result = {"status": "error", "errors": error_type(exc)}
                    output.add(
                        {
                            "sample": f"{case}-{repeat}",
                            "case": case,
                            "repeat": repeat,
                            "started_utc": started,
                            "duration_s": round(perf_counter() - clock, 3),
                            **result,
                        }
                    )
                    failures += result["status"] != "pass"
        finally:
            DBOS.destroy(workflow_completion_timeout_sec=2)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
