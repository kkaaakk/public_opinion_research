"""Experiment A extension: durability ordering under slow checkpoint writes.

A test-only AsyncPostgresSaver subclass delays `aput`/`aput_writes`. The same
tool-entry kill point then shows the ordering difference between `sync` and
`async` durability without patching framework source.

Run from the spike project root:

    uv run python 02_durable_execution/a_durability_delay.py
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.evidence import RESULTS_ROOT, save_evidence, utc_now
from common.faults import spawn_child
from common.ledger import Ledger
from common.pg import thread_stats

DELAY_SECONDS = 2.0


def _read(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"error": "child result missing"}
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> None:
    stamp = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    work = RESULTS_ROOT / "child"
    markers = RESULTS_ROOT / "markers"
    a_script = Path(__file__).resolve().parent / "a_checkpoint_basics.py"
    results: dict[str, Any] = {}

    for mode in ("sync", "async"):
        experiment = f"spike02-a-delay-{stamp}-{mode}"
        thread = experiment
        marker = markers / f"delay-{mode}-durability_tool_start.reached"
        initial_result = work / f"a_delay_{mode}_initial.json"
        initial = spawn_child(
            a_script,
            [
                "--child",
                "durability",
                "--mode",
                mode,
                "--phase",
                "initial",
                "--thread",
                thread,
                "--experiment",
                experiment,
            ],
            env={
                "SPIKE_FAULT_POINT": "durability_tool_start",
                "SPIKE_MARKERS": str(markers),
                "SPIKE_ATTEMPT": f"delay-{mode}",
                "SPIKE_DELAY_SAVER": str(DELAY_SECONDS),
                "SPIKE_CHILD_RESULT": str(initial_result),
            },
            log_path=work / f"a_delay_{mode}_initial.log",
            marker_path=marker,
            timeout=120,
        )
        after_kill_counts = Ledger(experiment).summary()
        checkpoints_after_kill = thread_stats(thread)["checkpoints"]["rows"]
        resume_result = work / f"a_delay_{mode}_resume.json"
        resume = spawn_child(
            a_script,
            [
                "--child",
                "durability",
                "--mode",
                mode,
                "--phase",
                "resume",
                "--thread",
                thread,
                "--experiment",
                experiment,
            ],
            env={"SPIKE_CHILD_RESULT": str(resume_result)},
            log_path=work / f"a_delay_{mode}_resume.log",
            marker_path=None,
            timeout=120,
        )
        resumed = _read(resume_result)
        final_counts = Ledger(experiment).summary()
        results[mode] = {
            "experiment": experiment,
            "thread": thread,
            "delay_seconds": DELAY_SECONDS,
            "initial_child": initial,
            "marker_wait_s": initial["marker_wait_s"],
            "checkpoints_after_kill": checkpoints_after_kill,
            "ledger_after_kill": after_kill_counts,
            "resume_child": resume,
            "resume_result": resumed,
            "ledger_after_resume": final_counts,
            "checkpoints_after_resume": thread_stats(thread)["checkpoints"]["rows"],
        }

    checks = {
        "sync_has_durable_checkpoint_at_kill": results["sync"]["checkpoints_after_kill"] > 0
        and results["sync"]["resume_result"].get("error") is None,
        "async_loses_all_checkpoints_at_kill": results["async"]["checkpoints_after_kill"] == 0,
        "async_cannot_resume_without_input": bool(
            results["async"]["resume_result"].get("error")
        ),
        "sync_has_more_checkpoints_than_async": results["sync"]["checkpoints_after_kill"]
        > results["async"]["checkpoints_after_kill"],
    }

    payload = {
        "experiment": "A extension: durability ordering with slow checkpoint writes",
        "generated_at": utc_now(),
        "delay_seconds": DELAY_SECONDS,
        "results": results,
        "checks": checks,
        "notes": [
            "The delay is a test-only wrapper around AsyncPostgresSaver.aput/aput_writes.",
            "sync waits for the checkpoint write before the next step; async schedules it and continues.",
            "A lost checkpoint is not necessarily a lost model call: resume behavior is recorded separately.",
        ],
    }
    path = save_evidence("a_durability_delay", payload)
    print(f"evidence: {path}")
    for mode, item in results.items():
        print(
            f"{mode}: marker_wait={item['marker_wait_s']}s checkpoints_after_kill="
            f"{item['checkpoints_after_kill']} resume_error={item['resume_result'].get('error')}"
        )
    for name, passed in checks.items():
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")


if __name__ == "__main__":
    main()
