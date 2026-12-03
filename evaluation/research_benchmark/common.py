"""Shared isolation and public JSONL recording for the research experiments."""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path
from uuid import uuid4

from pytest import MonkeyPatch
from sqlalchemy import text
from sqlalchemy.engine import make_url

from open_deep_research.web import executor
from open_deep_research.workflow.dbos_config import VERSION, domain_engine

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests"


def arguments(description, repetitions=3):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--output", type=Path, required=True, help="New JSONL file")
    parser.add_argument("--repetitions", type=int, default=repetitions)
    parser.add_argument("--postgres-port", type=int, default=15491)
    return parser


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def git_revision(ref="HEAD"):
    return subprocess.check_output(
        ["git", "rev-parse", ref], cwd=ROOT, encoding="utf-8"
    ).strip()


def hardware():
    cpu = platform.processor()
    memory_bytes = None
    if os.name == "nt":
        import ctypes
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
        ) as key:
            cpu = winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()

        class MemoryStatus(ctypes.Structure):
            _fields_ = [
                ("length", ctypes.c_uint32),
                ("load", ctypes.c_uint32),
                ("total_physical", ctypes.c_uint64),
                ("available_physical", ctypes.c_uint64),
                ("total_page_file", ctypes.c_uint64),
                ("available_page_file", ctypes.c_uint64),
                ("total_virtual", ctypes.c_uint64),
                ("available_virtual", ctypes.c_uint64),
                ("available_extended_virtual", ctypes.c_uint64),
            ]

        memory = MemoryStatus()
        memory.length = ctypes.sizeof(memory)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory)):
            memory_bytes = memory.total_physical
    elif Path("/proc/cpuinfo").is_file():
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("model name"):
                cpu = line.partition(":")[2].strip()
                break
        memory_bytes = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    return {
        "cpu": cpu or platform.machine(),
        "logical_cores": os.cpu_count(),
        "memory_bytes": memory_bytes,
    }


def environment():
    with domain_engine().connect() as db:
        postgres = db.scalar(text("SHOW server_version"))
    return {
        "git_commit": git_revision(),
        "production_tree": git_revision("HEAD:src/open_deep_research"),
        "application": VERSION,
        "python": platform.python_version(),
        "agents_sdk": version("openai-agents"),
        "dbos": version("dbos"),
        "dbosrunner": version("dbos-openai-agents"),
        "psycopg": version("psycopg"),
        "postgresql": postgres,
        "os": f"{platform.system()} {platform.release()} ({platform.version()})",
        **hardware(),
    }


class Records:
    def __init__(self, path, experiment, environment):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.path.touch(exist_ok=False)
        self.common = {
            "schema_version": 1,
            "experiment": experiment,
            "batch_id": uuid4().hex,
            "environment": environment,
        }

    def add(self, row):
        with self.path.open("a", encoding="utf-8") as output:
            print(json.dumps({**self.common, **row}, ensure_ascii=False), file=output)
        print(
            f"{self.common['experiment']} {row['sample']} {row['status']}", flush=True
        )


@contextmanager
def database(port, *, live=False, policy=None):
    # Reuse the PostgreSQL contract fixture. The benchmark's source catalog
    # cannot be accidentally selected through the operator's DBOS_DATABASE_URL.
    sys.path.insert(0, str(TESTS))
    import pytest_socket
    from dbos_support import BASE_URL, isolated_pg_database

    with MonkeyPatch.context() as patch:
        patch.setenv("PYTHON_DOTENV_DISABLED", "1")
        patch.setenv("OPENAI_AGENTS_DISABLE_TRACING", "1")
        patch.setenv("LANGSMITH_TRACING", "false")
        patch.setenv("LANGCHAIN_TRACING_V2", "false")
        patch.setattr(executor, "_configured_tracing", lambda: False)
        import dotenv

        patch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: False)
        base = (
            make_url(os.environ["TEST_DBOS_DATABASE_URL"])
            if "TEST_DBOS_DATABASE_URL" in os.environ
            else make_url(BASE_URL).set(port=port)
        )
        if not live:
            pytest_socket.socket_allow_hosts(
                ["127.0.0.1", "::1", "localhost"], allow_unix_socket=True
            )
        try:
            with isolated_pg_database(
                patch,
                base_url=base.render_as_string(hide_password=False),
                policy=policy,
            ) as url:
                yield url
        finally:
            if not live:
                pytest_socket.enable_socket()
            sys.path.remove(str(TESTS))


def error_type(exc):
    """Record exception classes and SQLSTATE without provider payloads or DSNs."""
    from open_deep_research.workflow.execution import error_chain

    return [
        {
            "type": type(cause).__name__,
            **(
                {"sqlstate": cause.sqlstate} if getattr(cause, "sqlstate", None) else {}
            ),
        }
        for cause in error_chain(exc)
    ]
