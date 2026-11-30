"""Report execution, publication, and native retry contracts."""


import json
from dataclasses import replace

import manager_sdk_support as fixture
import pytest
from agents.testing import assistant_message, function_call
from dbos_support import retry_observed_failure
from sdk_model_support import Reply

from open_deep_research.models import sdk
from open_deep_research.runtime.sdk_runtime import MeteredModel
from open_deep_research.state import ManagerResult
from open_deep_research.workflow.dbos_config import native_client
from open_deep_research.workflow.execution import stage_context


@pytest.mark.integration
@pytest.mark.parametrize(
    "first_reply", [Reply(""), Reply("Partial synthesis", status="length")]
)
def test_incomplete_synthesis_retries_last_response_without_repeating_roles(
    native_case, monkeypatch, first_reply
):
    case = native_case
    calls, rejections = [], []
    original_response = MeteredModel._response
    original_turn = fixture.manager_turn

    async def response(model, identity, **kwargs):
        result = await original_response(model, identity, **kwargs)
        if stage_context.get().name != "report_agent":
            return result
        calls.append(identity)
        if len(calls) != 1:
            return result
        sdk._completion.get().status = first_reply.status
        return replace(result, output=[assistant_message(first_reply.content)])

    def manager_turn(prompt, items, tools):
        outputs = fixture.manager_outputs(items)
        receipt = outputs.get("draft", "")
        if not receipt.startswith("Error executing tool:"):
            return original_turn(prompt, items, tools)
        if not rejections:
            rejections.append(receipt)
            failed = ManagerResult(approved=False, report_id="", reason="Report output incomplete.")
            return [assistant_message(failed.model_dump_json())]
        if "replacement" not in outputs:
            return [fixture.report_call("replacement")]
        result_id = json.loads(outputs["replacement"])["result_id"]
        if "audit-replacement" not in outputs:
            return [function_call(
                "get_research_result", {"result_id": result_id, "section": "markdown"},
                call_id="audit-replacement",
            )]
        approved = ManagerResult(approved=True, report_id=result_id, reason="Complete report reviewed.")
        return [assistant_message(approved.model_dump_json())]

    monkeypatch.setattr(MeteredModel, "_response", response)
    monkeypatch.setattr(fixture, "manager_turn", manager_turn)
    run = case.create()
    failed = case.wait(
        run,
        lambda r: r["status"] == "failed"
        and r["events_complete"],
    )
    assert failed["retry_safe"] and len(calls) == len(rejections) == 1
    assert failed["current_step"] == "manager_research" and not failed["report"]
    assert case.calls == {"public_signal": 1, "internal_knowledge": 1}
    retry_observed_failure(case, run, "replace-incomplete-response", failed)
    done = case.wait(
        run,
        lambda r: r["status"] == "completed"
        and r["events_complete"],
    )
    assert len(calls) == 2 and calls[0] != calls[1]
    assert case.calls == {"public_signal": 1, "internal_knowledge": 1}
    assert done["usage"]["model_calls"] == failed["usage"]["model_calls"] + 4
    assert done["completed_steps"].count("manager_research") == 1
    assert done["report"].startswith(fixture.FINAL_REPORT + "\n\n---")
    report_steps = [
        step["output"]["record"] for step in native_client().list_workflow_steps(run["run_id"])
        if step["function_name"] == "por.manager_tool"
        and step["output"]["record"]["tool_name"] == "report_agent"
    ]
    assert [record["status"] for record in report_steps] == ["failed", "succeeded"]
    assert report_steps[-1]["observation"]["markdown"] == fixture.FINAL_REPORT
