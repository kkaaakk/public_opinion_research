"""Role-scoped SDK Session checkpoints in the real PostgreSQL domain."""

import asyncio

import pytest
from sqlalchemy import text

from open_deep_research.runtime.agent_memory import JournalSession
from open_deep_research.runtime.tool_executor import _ToolRejected
from open_deep_research.tools.memory import ProgressPatch, patch_progress
from open_deep_research.workflow.dbos_config import domain_engine
from open_deep_research.workflow.execution import ExecutionControlError


@pytest.mark.integration
def test_session_only_loads_selected_commits_and_preserves_raw_batches(pg_database):
    with domain_engine().begin() as db:
        db.execute(text(
            "INSERT INTO por_domain.requests(id, owner, request_key, session, value) "
            "VALUES ('run-a', 'owner', 'a', 'chat', '{}'), "
            "('run-b', 'owner', 'b', 'chat', '{}')"
        ))

    async def scenario():
        original = {"role": "user", "content": "First assignment"}
        session = await JournalSession.load("run-a", "public_signal", [])
        assert session.session_id == "run-a:public_signal"
        await session.add_items([original])
        ref = await session.save("specialist-1")
        assert ref == await session.save("specialist-1")
        assert await (await JournalSession.load("run-a", "public_signal", [])).get_items() == []
        followup = await JournalSession.load("run-a", "public_signal", [ref])
        assert await followup.get_items() == [original]
        await followup.add_items([{"role": "assistant", "content": "Cited evidence"}])
        assert await followup.pop_item() == {"role": "assistant", "content": "Cited evidence"}
        for run_id, role in (("run-a", "report_agent"), ("run-b", "public_signal")):
            with pytest.raises(ExecutionControlError, match="missing"):
                await JournalSession.load(run_id, role, [ref])
    asyncio.run(scenario())


def test_progress_patch_replaces_appends_removes_and_checks_role_and_version():
    current = {
        "version": 2,
        "progress": {"key_findings": ["wrong date"], "evidence_refs": ["source-a"],
                     "uncertainties": ["source pending"]},
    }
    patch = ProgressPatch(
        expected_version=2,
        set={"key_findings": ["verified date"]},
        append={"evidence_refs": ["source-a", "source-b"]},
        remove=["uncertainties"],
    )
    assert patch_progress("public_signal", current, patch) == {
        "key_findings": ["verified date"], "evidence_refs": ["source-a", "source-b"],
    }
    assert current["progress"]["key_findings"] == ["wrong date"]
    with pytest.raises(_ToolRejected, match="allowed field"):
        patch_progress("report_agent", current, patch)
    with pytest.raises(_ToolRejected, match="version is 3"):
        patch_progress("public_signal", {**current, "version": 3}, patch)
