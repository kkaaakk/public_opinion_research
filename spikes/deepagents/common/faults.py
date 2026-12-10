"""Real-process fault injection helpers.

A fault point parks the child process until the parent kills it with
`taskkill /T /F`. Nothing is simulated with an exception.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

MARKER_ENV = "SPIKE_MARKERS"
ATTEMPT_ENV = "SPIKE_ATTEMPT"
FAULT_ENV = "SPIKE_FAULT_POINT"


def fault_point(name: str) -> None:
    """Block forever when the current process was told to fault at `name`."""

    if os.getenv(FAULT_ENV, "") != name:
        return
    marker_dir = Path(os.environ[MARKER_ENV])
    marker_dir.mkdir(parents=True, exist_ok=True)
    marker = marker_dir / f"{os.environ.get(ATTEMPT_ENV, '0')}-{name}.reached"
    marker.write_text(f"pid={os.getpid()}\n", encoding="utf-8")
    while True:
        time.sleep(0.2)


def spawn_child(
    script: Path,
    args: list[str],
    *,
    env: dict[str, str],
    log_path: Path,
    marker_path: Path | None,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """Run a child script, kill it when the fault marker appears, and report."""

    log_path.parent.mkdir(parents=True, exist_ok=True)
    if marker_path is not None and marker_path.exists():
        marker_path.unlink()
    merged_env = {**os.environ, **env}
    started_at = time.perf_counter()
    marker_wait_s: float | None = None
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, str(script), *args],
            cwd=str(script.parent),
            env=merged_env,
            stdout=log,
            stderr=subprocess.STDOUT,
            text=True,
        )
        marker_seen = False
        killed = False
        deadline = time.time() + timeout
        while time.time() < deadline:
            if marker_path is not None and marker_path.exists():
                marker_seen = True
                marker_wait_s = round(time.perf_counter() - started_at, 3)
                _kill_tree(proc.pid)
                killed = True
                break
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        if marker_path is not None and marker_path.exists() and not killed:
            marker_seen = True
            _kill_tree(proc.pid)
            killed = True
        if not killed:
            if proc.poll() is None:
                _kill_tree(proc.pid)
                killed = True
            else:
                proc.wait(timeout=10)
        exit_code = proc.poll()
        if exit_code is None:
            try:
                exit_code = proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                _kill_tree(proc.pid)
                exit_code = -1
    log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
    return {
        "exit_code": exit_code,
        "marker_seen": marker_seen,
        "marker_wait_s": marker_wait_s,
        "killed": killed,
        "log_tail": log_text[-2500:],
        "log_path": str(log_path),
    }


def _kill_tree(pid: int) -> None:
    subprocess.run(
        ["taskkill", "/F", "/T", "/PID", str(pid)],
        capture_output=True,
        text=True,
        timeout=30,
    )
