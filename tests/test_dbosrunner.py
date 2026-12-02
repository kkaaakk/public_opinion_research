"""Official Runner compatibility and physical checkpoint/restart evidence."""

import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
from dbos import DBOSClient

from open_deep_research.web.run_data import RunJSON


@pytest.mark.integration
@pytest.mark.parametrize("window", ["model-committed", "tool-committed", "budget"])
def test_official_runner_process_reuses_model_and_tool(pg_database, tmp_path, window):
    from test_dbos_process import kill_owned

    def launch():
        output = (tmp_path / "poc.log").open("a", encoding="utf-8")
        proc = subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).with_name("dbosrunner_fixture.py")),
                str(tmp_path),
                window,
            ],
            env={**os.environ, "DBOS_DATABASE_URL": pg_database},
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        output.close()
        return proc

    def until(predicate, proc):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if predicate():
                return
            assert proc.poll() is None, (tmp_path / "poc.log").read_text(
                encoding="utf-8"
            )
            time.sleep(0.05)
        pytest.fail((tmp_path / "poc.log").read_text(encoding="utf-8"))

    client = DBOSClient(
        system_database_url=pg_database,
        application_name="runner-poc",
        dbos_system_schema="por_dbos",
        serializer=RunJSON(),
    )
    if window == "budget":
        from sqlalchemy import text

        from open_deep_research.budget import BudgetManager
        from open_deep_research.workflow.dbos_config import domain_engine

        with domain_engine().begin() as db:
            db.execute(text("""INSERT INTO por_domain.requests(id,owner,request_key,session,value)
                           VALUES ('poc-producer', 'fixture', 'key', 'session', '{}')"""))
            BudgetManager.initialize(db, "poc-producer")

    proc = launch()
    try:
        # enqueue via public client; the child owns actual execution.
        client.enqueue(
            {
                "workflow_name": "poc.producer",
                "queue_name": "_dbos_internal_queue",
                "workflow_id": "poc-producer",
                "app_version": "poc-v1",
            }
        )
        until(lambda: (tmp_path / "ready").exists(), proc)
        steps = client.list_workflow_steps("poc-producer")
        assert any(
            ("por.agent_context" if window == "budget" else "_model_call_step")
            in s["function_name"]
            for s in steps
        )
        kill_owned(proc)
        (tmp_path / "released").touch()
        proc = launch()
        until(
            lambda: client.list_workflows(workflow_ids=["poc-producer"])[0].status
            == "SUCCESS",
            proc,
        )
        expected = (
            {"model_calls": 2, "settled": True} if window == "budget" else "complete"
        )
        assert client.retrieve_workflow("poc-producer").get_result() == expected
        with sqlite3.connect(tmp_path / "calls.db") as db:
            assert dict(
                db.execute("SELECT kind,count(*) FROM calls GROUP BY kind")
            ) == (
                {"context-model": 2}
                if window == "budget"
                else {"model-first": 1, "model-final": 1, "tool": 1}
            )
    finally:
        kill_owned(proc)
        client.destroy()
