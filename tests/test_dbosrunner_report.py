"""Report delivery and authorized rewind on a real PostgreSQL DBOS journal."""

import httpx
import manager_sdk_support as fixture
import pytest
from agents.testing import assistant_message
from dbos_support import retry_observed_failure
from sdk_model_support import Reply, install_inference
from sqlalchemy import text

from open_deep_research.workflow import dbos_workflow
from open_deep_research.workflow.dbos_config import domain_engine, native_client
from open_deep_research.workflow.execution import stage_context

pytestmark = pytest.mark.integration
REPORT_STAGE = "generate_final_report"


def _observe_report(monkeypatch, respond):
    def dispatch(request):
        scope = stage_context.get()
        if scope is not None and scope.name == REPORT_STAGE:
            assert not request.tools and request.schema_name is None
            return respond(request)
        return None

    install_inference(monkeypatch, dispatch)


def _usage_by_stage(run_id):
    with domain_engine().connect() as db:
        rows = db.execute(text("""
            SELECT stage_id, count(*), sum((CAST(usage AS jsonb)->>'total_tokens')::int)
            FROM por_domain.model_attempts WHERE run_id=:r GROUP BY stage_id
        """), {"r": run_id}).all()
    return {stage.rsplit(":", 1)[-1]: (calls, tokens or 0) for stage, calls, tokens in rows
            if stage.endswith((REPORT_STAGE, "manager_research", "plan_research"))}


def test_truncated_report_resumes_at_shorter_attempt_without_new_research(native_case, monkeypatch):
    case = native_case
    prompts = []

    def reply(request):
        prompts.append(request.prompt)
        if len(prompts) <= 3:
            return Reply("Partial output must never be delivered", status="length")
        return fixture.FINAL_REPORT

    _observe_report(monkeypatch, reply)
    run = case.create()
    run_id = run["run_id"]
    failed = case.wait(run, lambda r: r["events_complete"])
    assert failed["status"] == "failed" and failed["settlement"] == "settled"
    assert failed["retry_safe"] and failed["current_step"] == REPORT_STAGE
    assert not failed["report"]
    assert ["2000–4000" in prompts[0], "1200–2000" in prompts[1], "600–1000" in prompts[2]] == [True] * 3

    client = native_client()
    steps = client.list_workflow_steps(run_id)
    checkpoint, = [step for step in steps if step["function_name"] == "por.research_conclusion"]
    report_attempts = [step for step in steps if step["function_name"] == "por.generate_report"]
    assert checkpoint["function_id"] < report_attempts[0]["function_id"]
    target = dbos_workflow.failure_target(case.client.native(run_id), steps)
    assert target["start_step"] == report_attempts[-1]["function_id"] and target["requires_model"]
    usage = _usage_by_stage(run_id)
    assert usage[REPORT_STAGE] == (3, 30)

    retry_observed_failure(case, run, "report-retry", failed)
    done = case.wait(run, lambda r: r["status"] == "completed" and r["events_complete"])
    assert done["generation"] == 1 and done["settlement"] == "settled"
    assert len(prompts) == 4 and prompts[-1] == prompts[-2]
    assert case.calls == {"public_signal": 1, "internal_knowledge": 1}
    assert len(case.models) == 2
    assert done["usage"]["model_calls"] == failed["usage"]["model_calls"] + 1
    assert done["usage"]["tool_calls"] == failed["usage"]["tool_calls"]
    after_usage = _usage_by_stage(run_id)
    assert after_usage["manager_research"] == usage["manager_research"]
    assert after_usage[REPORT_STAGE] == (4, 40)
    assert done["report"].startswith(fixture.FINAL_REPORT + "\n\n---")
    assert client.retrieve_workflow(run_id).get_result()["review"] == checkpoint["output"]["review"]
    events = case.client.read_events(run_id, case.owner, 0, 10000)
    assert sum(event["type"] == "agent_report" for event in events) == 2
    assert sum(event["type"] == "research_review" for event in events) == 1
    assert sum(event["type"] == "report" for event in events) == 1
    visible_outputs = [
        event["output_chars"] for event in events
        if event.get("event") == "tool" and event.get("status") == "returned"
    ]
    assert len(visible_outputs) == 2 and min(visible_outputs) > 0
    assert "Partial output" not in str(events)
    assert events[-1]["type"] == "done" and events[-1]["status"] == "completed"


def test_wrapped_connection_error_uses_bounded_metered_retry(native_case, monkeypatch):
    prompts = []

    def reply(request):
        prompts.append(request.prompt)
        if len(prompts) == 1:
            raise RuntimeError("Provider wrapper") from httpx.ConnectError("Fixture connection lost")
        return fixture.FINAL_REPORT

    _observe_report(monkeypatch, reply)
    run = native_case.create()
    done = native_case.wait(run, lambda r: r["events_complete"])
    assert done["status"] == "completed" and done["generation"] == 0
    assert len(prompts) == 2 and prompts[0] == prompts[1]
    assert _usage_by_stage(run["run_id"])[REPORT_STAGE] == (2, 10)
    assert not done["usage"]["usage_complete"]


def test_mixed_report_errors_share_limit_and_replay_corrections_on_authorized_rewind(native_case, monkeypatch):
    case = native_case
    prompts = []
    replies = iter((
        Reply(" "),
        Reply(fixture.FINAL_REPORT.replace("https://example.test", "https://unverified.test")),
        Reply("Invalid Markdown"),
        Reply(fixture.FINAL_REPORT),
    ))

    def reply(request):
        prompts.append(request.prompt)
        return next(replies)

    _observe_report(monkeypatch, reply)
    run = case.create()
    run_id = run["run_id"]
    failed = case.wait(run, lambda r: r["events_complete"])
    assert failed["status"] == "failed" and failed["settlement"] == "settled"
    assert failed["current_step"] == REPORT_STAGE and failed["retry_safe"]
    assert not failed["report"] and len(prompts) == 3
    assert all("2000–4000" in prompt for prompt in prompts)
    assert "complete report as nonempty Markdown" in prompts[1]
    assert "Remove unsupported references" in prompts[2]
    assert not any(event["type"] == "report" for event in case.client.read_events(run_id, case.owner, 0, 10000))

    client = native_client()
    steps = client.list_workflow_steps(run_id)
    attempts = [step for step in steps if step["function_name"] == "por.generate_report"]
    conclusion = next(step["output"] for step in steps if step["function_name"] == "por.research_conclusion")
    assert [step["output"] for step in attempts[:-1]] == [
        {"status": "empty"}, {"status": "invalid_citation"},
    ]
    assert attempts[-1]["error"] is not None
    target = dbos_workflow.failure_target(case.client.native(run_id), steps)
    assert target["start_step"] == attempts[-1]["function_id"] and target["requires_model"]
    assert _usage_by_stage(run_id)[REPORT_STAGE] == (3, 30)

    retry_observed_failure(case, run, "mixed-report-retry", failed)
    done = case.wait(run, lambda r: r["status"] == "completed" and r["events_complete"])
    assert done["generation"] == 1 and done["report"].startswith(fixture.FINAL_REPORT)
    assert len(prompts) == 4 and prompts[-1] == prompts[-2]
    assert done["usage"]["model_calls"] == failed["usage"]["model_calls"] + 1
    assert done["usage"]["tool_calls"] == failed["usage"]["tool_calls"]
    assert _usage_by_stage(run_id)[REPORT_STAGE] == (4, 40)
    assert case.calls == {"public_signal": 1, "internal_knowledge": 1}
    assert client.retrieve_workflow(run_id).get_result()["review"] == conclusion["review"]


def test_cannot_deliver_partial_report_when_budget_runs_out(native_case, monkeypatch):
    case = native_case
    case.cfg["configurable"]["max_model_calls"] = 8
    _observe_report(monkeypatch, lambda _: Reply("Truncated", status="length"))
    run = case.create()
    failed = case.wait(run, lambda r: r["events_complete"])
    assert failed["status"] == "failed" and not failed["report"]
    assert failed["usage"]["model_calls"] == 8
    assert failed["error"]["kind"] == "budget_exhausted" and not failed["retry_safe"]
    assert _usage_by_stage(run["run_id"])[REPORT_STAGE] == (1, 10)


def test_gap_report_is_valid_and_committed_report_survives_delivery_retry(native_case, monkeypatch):
    case = native_case
    replacement = "# Recall inquiry\n\n## Conclusion\nThe target material could not be verified.\n\n## Limits\nNo source verified the target."
    prompts = []
    renders = []

    def reply(request):
        prompts.append(request.prompt)
        assert "The target notice was unavailable." in request.prompt
        assert "https://example.test/recall" in request.prompt
        return replacement

    def render(*args):
        renders.append(1)
        if len(renders) == 1:
            raise RuntimeError("Fixture delivery failure after report commit")
        return original(*args)

    _observe_report(monkeypatch, reply)
    original_turn = fixture.manager_turn

    def conclude_gap(prompt, items, tools):
        if not fixture.manager_outputs(items):
            return original_turn(prompt, items, tools)
        return [assistant_message(fixture.research_conclusion(gap=True).model_dump_json())]

    monkeypatch.setattr(fixture, "manager_turn", conclude_gap)
    original = dbos_workflow.render_report
    monkeypatch.setattr(dbos_workflow, "render_report", render)
    run = case.create()
    failed = case.wait(run, lambda r: r["events_complete"])
    assert failed["status"] == "failed" and failed["current_step"] == "deliver_report"
    assert not failed["report"]
    assert case.calls == {"public_signal": 1, "internal_knowledge": 1}
    retry_observed_failure(case, run, "deliver-committed", failed)
    done = case.wait(run, lambda r: r["status"] == "completed" and r["events_complete"])
    assert len(renders) == 2 and len(prompts) == 1
    assert done["usage"] == failed["usage"]
    assert case.calls == {"public_signal": 1, "internal_knowledge": 1}
    assert done["report"].startswith(replacement)
