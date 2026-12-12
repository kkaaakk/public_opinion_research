"""Exercise structured research progress over complete SDK history turns."""

import asyncio
import json

import pytest
from agents import Agent, RunContextWrapper, Usage
from agents.items import ModelResponse
from agents.run import CallModelData, ModelInputData
from budget_support import budget_scope, observe_model_usage
from sdk_model_support import Reply, install_sequence

from open_deep_research.budget import BudgetExceeded
from open_deep_research.configuration import Configuration
from open_deep_research.llm.context import (
    UNKNOWN_MODEL_CONTEXT_CAPACITY,
    get_model_token_limit,
    resolve_context_capacity,
)
from open_deep_research.llm.generation import ModelOutputError
from open_deep_research.runtime import sdk_context
from open_deep_research.runtime.compaction import ResearchProgress, summarize_history
from open_deep_research.runtime.sdk_context import (
    CONTEXT_HOOKS,
    ObservedToolResult,
    SDKContextHarness,
)
from open_deep_research.web.run_data import RunJSON, digest, dumps
from open_deep_research.workflow.execution import ExecutionControlError


def _progress(**fields):
    return ResearchProgress.model_validate({
        "findings": [], "completed_tasks": [], "evidence_gaps": [], "next_steps": [], **fields,
    })


TEST_AGENT = Agent(name="fixture")
PROGRESS = _progress(completed_tasks=["Checked the earlier sources"], next_steps=["Verify next date"])


def _harness(*, capacity=None, recent=1):
    config = Configuration(
        research_model="openai:fixture",
        context_capacity_tokens=capacity,
        memory={"recent_model_turns": recent},
    )
    return SDKContextHarness(
        role="public_signal", task_id="task-1", config=config, runtime_config={},
    )


def _unit(turn, payload):
    return [
        {"role": "assistant", "content": f"analysis {turn} {payload}"},
        {
            "type": "function_call", "call_id": f"call-{turn}", "name": "search",
            "arguments": json.dumps({"query": payload}),
        },
        {"type": "function_call_output", "call_id": f"call-{turn}", "output": payload},
    ]


def _input(unit_count=3, payload_size=400, *, capacity=4000, input_tokens=3600, recent=1):
    payload = "evidence " * payload_size
    items = [{"role": "user", "content": "initial task"}]
    harness = _harness(capacity=capacity, recent=recent)
    for turn in range(unit_count):
        unit = _unit(turn, payload)
        items.extend(unit)
        harness._response_starts.append(digest(unit[0]))
    harness.last_input_tokens = input_tokens
    return harness, ModelInputData(input=items, instructions="system prompt")


def test_summarize_history_merges_progress_and_keeps_task(monkeypatch):
    requests = install_sequence(monkeypatch, Reply(PROGRESS, 5, 3))
    with observe_model_usage() as observed:
        progress = asyncio.run(summarize_history(
            "older tool steps",
            previous_progress=_progress(evidence_gaps=["SOURCE PENDING"]).model_dump(),
            task_context="CURRENT TASK",
            model_name="openai:fixture-summary",
        ))
    assert progress == PROGRESS
    assert observed["total_tokens"] == 8 and len(requests) == 1
    request, = requests
    assert request.schema_name == "ResearchProgress"
    assert all(text in request.prompt for text in ("SOURCE PENDING", "CURRENT TASK", "older tool steps"))
    assert "Copy the exact original result ID" in request.prompt
    assert "omit empty or irrelevant results" in request.prompt
    assert "Update descriptions" in request.prompt


@pytest.mark.parametrize("empty", [False, True], ids=["missing-field", "empty-progress"])
def test_summarize_history_rejects_incomplete_update(monkeypatch, empty):
    fields = _progress().model_dump() if empty else PROGRESS.model_dump()
    if not empty:
        del fields["next_steps"]
    request = install_sequence(monkeypatch, fields)
    error = ValueError if empty else ModelOutputError
    with pytest.raises(error, match="empty research progress|Invalid structured output"):
        asyncio.run(summarize_history(
            "closed turns", previous_progress=None, task_context="task", model_name="openai:fixture-summary",
        ))
    assert len(request) == 1


@pytest.mark.parametrize("evidence", [
    "TOOL_old",
    {"ref": "TOOL_old"},
    {"ref": "TOOL_old", "description": " \t "},
    {"ref": 42, "description": "Signed notice confirms the date."},
], ids=["bare-id", "missing-description", "blank-description", "nonstring-id"])
def test_summarize_history_requires_structured_evidence(monkeypatch, evidence):
    fields = _progress().model_dump()
    fields["findings"] = [{"content": "County notice dated April 3", "evidence_refs": [evidence]}]
    requests = install_sequence(monkeypatch, fields)

    with pytest.raises(ModelOutputError, match="Invalid structured output"):
        asyncio.run(summarize_history(
            "closed turns", previous_progress=None, task_context="task", model_name="openai:fixture-summary",
        ))
    assert len(requests) == 1


@pytest.mark.parametrize("input_tokens", [None, 0, 3199])
def test_compaction_is_skipped_without_high_reported_usage(input_tokens):
    harness, data = _input(payload_size=1000, input_tokens=input_tokens)
    result = asyncio.run(harness.filter_model_input(
        CallModelData(model_data=data, agent=TEST_AGENT, context=harness.context)
    ))
    assert result is data and harness.progress_checkpoint is None


def test_compaction_keeps_three_recent_turns_and_reapplies_progress_at_low_usage(monkeypatch):
    harness, data = _input(unit_count=6, recent=3)
    ref = "TOOL_" + "a1" * 32
    data.input[3]["output"] += " " + ref
    harness.results["call-0"] = ObservedToolResult(
        "call-0", "search", "{}", 1, status="succeeded", result_ref=ref,
    )
    updated = _progress(
        findings=[{
            "content": "County notice dated April 3",
            "evidence_refs": [{"ref": ref, "description": "County register records the notice's issue date."}],
        }],
        evidence_gaps=["Verify next date"],
    )
    requests = install_sequence(monkeypatch, updated)
    before = dumps(data.input)

    async def scenario():
        result = await harness._compact_history(data, TEST_AGENT)
        assert result.input[0] == data.input[0]
        assert result.input[1]["content"] == f"<Research Progress>\n{dumps(updated.model_dump())}\n</Research Progress>"
        assert result.input[2:] == data.input[-9:]
        assert harness.progress_checkpoint["covered_history_until"] == 10
        assert harness.progress_checkpoint["progress"] == updated.model_dump()
        assert dumps(data.input) == before
        harness.last_input_tokens = 10
        assert await harness._compact_history(data, TEST_AGENT) == result
        changed = ModelInputData(
            input=[{"role": "user", "content": "changed task"}, *data.input[1:]],
            instructions=data.instructions,
        )
        assert await harness._compact_history(changed, TEST_AGENT) is changed
        assert harness.progress_checkpoint is None

    asyncio.run(scenario())
    assert len(requests) == 1


@pytest.mark.parametrize("kind", ["visible", "other-role", "invented", "altered", "inline"])
def test_progress_references_respect_existing_grants_and_can_drop_older_refs(monkeypatch, kind):
    harness, data = _input(unit_count=4, capacity=4300)
    harness.run_id = "run"
    parent = _harness()
    parent.run_id, parent.role, parent.model_turn = "run", "manager", 2
    public, internal, unused = ("TOOL_" + digit * 64 for digit in "abc")
    for role, ref, suffix in (("public_signal", public, "d"), ("internal_knowledge", internal, "e")):
        parent.results[role] = ObservedToolResult(
            role, role, "{}", 1, status="succeeded", result_ref="RESEARCH_" + suffix * 20,
            evidence_sources={ref: role},
        )
    harness.inherit_memory(parent)
    harness.results["call-0"] = ObservedToolResult(
        "call-0", "search", "{}", 1, status="succeeded", result_ref=unused,
    )
    prior = _progress(findings=[{
        "content": "Prior finding",
        "evidence_refs": [{"ref": unused, "description": "Earlier notice lists the proposed timetable."}],
    }])
    previous = {
        "progress": prior.model_dump(),
        "covered_history_until": 4,
        "prefix_digest": digest(data.input[:4]),
    }
    harness.progress_checkpoint = previous
    data.input[6]["output"] += f" {public} {internal}"
    candidate = {"other-role": internal, "invented": "TOOL_fake", "altered": f" {public}"}.get(kind, public)
    description = f"Related material {internal}" if kind == "inline" else "County register records the issue date."
    requests = install_sequence(monkeypatch, _progress(
        findings=[{"content": "Check the notice", "evidence_refs": [{"ref": candidate, "description": description}]}],
    ))
    result = asyncio.run(harness._compact_history(data, TEST_AGENT))
    assert len(requests) == 1 and unused in requests[0].prompt
    if kind == "visible":
        assert harness.progress_checkpoint["covered_history_until"] == 10
        assert public in result.input[1]["content"] and unused not in result.input[1]["content"]
        assert harness.memory_source(unused) == "public_signal"
    else:
        assert harness.progress_checkpoint == previous
        assert unused in result.input[1]["content"]
        assert result.input[2:] == data.input[4:]


def test_character_limit_selects_whole_units_and_keeps_the_rest_verbatim(monkeypatch):
    harness, data = _input(payload_size=1)
    monkeypatch.setattr(sdk_context, "_SUMMARY_BATCH_MAX_CHARS", len(dumps(data.input[1:4])))
    batches = []

    async def summarize(history, **_kwargs):
        batches.append(json.loads(history))
        return PROGRESS

    monkeypatch.setattr(sdk_context, "summarize_history", summarize)
    result = asyncio.run(harness._compact_history(data, TEST_AGENT))
    assert batches == [data.input[1:4]]
    assert result.input[2:] == data.input[4:]


def test_compaction_preserves_call_and_output_pairing(monkeypatch):
    harness, data = _input()
    pending = {"type": "function_call", "call_id": "pending", "name": "search", "arguments": "{}"}
    harness._response_starts.append(digest(pending))
    data.input.append(pending)
    install_sequence(monkeypatch, PROGRESS)
    result = asyncio.run(harness._compact_history(data, TEST_AGENT))
    assert [
        item["call_id"] for item in result.input if item.get("type") == "function_call"
    ] == ["call-2", "pending"]
    assert [
        item["call_id"] for item in result.input if item.get("type") == "function_call_output"
    ] == ["call-2"]


def test_compaction_failure_keeps_progress_and_retries_only_after_the_slice_grows(monkeypatch, caplog):
    harness, data = _input()
    attempts = []

    async def summarize(history, **kwargs):
        attempts.append(history)
        if len(attempts) in {1, 3}:
            if len(attempts) == 3:
                assert kwargs["previous_progress"] == PROGRESS.model_dump()
            raise RuntimeError("temporary summary outage")
        return PROGRESS

    monkeypatch.setattr(sdk_context, "summarize_history", summarize)

    async def scenario():
        initial = dumps(data.input)
        assert await harness._compact_history(data, TEST_AGENT) is data
        assert await harness._compact_history(data, TEST_AGENT) is data
        assert len(attempts) == 1 and harness.progress_checkpoint is None
        assert dumps(data.input) == initial

        recent = _unit(3, "new evidence")
        harness._response_starts.append(digest(recent[0]))
        raw = [*data.input, *recent]
        extended = ModelInputData(input=raw, instructions=data.instructions)
        result = await harness._compact_history(extended, TEST_AGENT)
        assert len(attempts) == 2 and "call-2" in attempts[1] and "call-2" not in attempts[0]
        assert result.input[2:] == recent
        previous = harness.progress_checkpoint

        extra = _unit(4, "more evidence")
        harness._response_starts.append(digest(extra[0]))
        newest = ModelInputData(input=[*raw, *extra], instructions=data.instructions)
        retained = await harness._compact_history(newest, TEST_AGENT)
        assert len(attempts) == 3 and harness.progress_checkpoint == previous
        assert retained.input[1] == result.input[1] and retained.input[2:] == [*recent, *extra]

    asyncio.run(scenario())
    assert "SDK rolling compaction failed safely" in caplog.text


def test_history_without_complete_units_stays_available_for_provider_call():
    harness = _harness(capacity=200)
    harness.last_input_tokens = 3600
    data = ModelInputData(
        input=[{"role": "user", "content": "task"}, {"role": "assistant", "content": "large " * 1000}],
        instructions="",
    )
    assert asyncio.run(harness._compact_history(data, TEST_AGENT)) == data


def test_compaction_propagates_budget_exhaustion(monkeypatch):
    harness, data = _input()
    denied = BudgetExceeded("model_calls")

    async def summarize(*_args, **_kwargs):
        raise denied

    monkeypatch.setattr(sdk_context, "summarize_history", summarize)
    with pytest.raises(BudgetExceeded) as caught:
        asyncio.run(harness._compact_history(data, TEST_AGENT))
    assert caught.value is denied
    assert harness.progress_checkpoint is None and harness._failed_compaction_at is None


def test_deepseek_flash_uses_the_verified_provider_context_window():
    assert get_model_token_limit("deepseek:deepseek-flash") == 1_048_576
    assert resolve_context_capacity("deepseek:deepseek-flash") == 1_048_576


def test_explicit_application_window_overrides_the_provider_table():
    assert resolve_context_capacity("deepseek:deepseek-flash", 131_072) == 131_072


def test_unknown_model_keeps_the_conservative_application_window():
    assert UNKNOWN_MODEL_CONTEXT_CAPACITY == 32_768
    assert resolve_context_capacity("unknown:future-model") == 32_768


@pytest.mark.parametrize("complete", [True, False], ids=["success", "failure"])
def test_context_checkpoint_replays_progress_without_rebilling(monkeypatch, budget_db, complete):
    ref = "TOOL_" + "b" * 64
    progress = _progress(findings=[{
        "content": "County notice dated April 3",
        "evidence_refs": [{"ref": ref, "description": "County register lists the issue date of the signed notice."}],
    }]) if complete else _progress()
    requests = install_sequence(monkeypatch, Reply(progress, 5, 3))
    serializer = RunJSON()
    model_record = serializer.serialize(ModelResponse(
        output=[], response_id=None, usage=Usage(input_tokens=3600),
        raw_usage={"prompt_tokens": 3600},
    ))
    saved = None

    async def step(options, prepare):
        nonlocal saved
        assert options == {"name": "por.agent_context", "preemptible": True}
        if saved is None:
            saved = serializer.serialize(await prepare())
        payload = serializer.deserialize(saved)
        assert set(payload) == {"checkpoint", "failed_at"}
        return payload

    monkeypatch.setattr(sdk_context.DBOS, "run_step_async", step)
    windows = []
    for _ in range(2):
        harness, original = _input(input_tokens=None)
        original.input[3]["output"] += f" {ref}"
        harness.results["call-0"] = ObservedToolResult(
            "call-0", "search", "{}", 1, status="succeeded", result_ref=ref,
        )
        asyncio.run(CONTEXT_HOOKS.on_llm_end(
            RunContextWrapper(context=harness.context), TEST_AGENT, serializer.deserialize(model_record),
        ))
        assert harness.last_input_tokens == 3600
        data = CallModelData(model_data=original, agent=TEST_AGENT, context=harness.context)
        with budget_scope(harness.config):
            result = asyncio.run(harness.durable_filter_model_input(data))
            windows.append(result)
            if complete:
                assert result.instructions == original.instructions
                assert result.input[0] == original.input[0] and result.input[2:] == original.input[-3:]
                assert harness.progress_checkpoint["covered_history_until"] == 7
                assert harness.progress_checkpoint["progress"] == progress.model_dump()
            else:
                assert harness.progress_checkpoint is None and result.input == original.input
        assert budget_db.usage()["model_calls"] == 1 and budget_db.usage()["total_tokens"] == 8
        assert len(requests) == 1
    assert windows[0] == windows[1]

    if complete:
        original.input[0]["content"] = "changed task"
        with pytest.raises(ExecutionControlError, match="does not match SDK history"):
            asyncio.run(harness.durable_filter_model_input(data))


def test_legacy_checkpoint_replays_and_is_available_to_the_next_summary(monkeypatch):
    harness, original = _input()
    ref = "TOOL_" + "a" * 64
    legacy = _progress().model_dump()
    legacy["findings"] = [{"content": "Prior finding", "evidence_refs": [ref]}]
    serializer = RunJSON()
    saved = serializer.serialize({
        "failed_at": None,
        "checkpoint": {
            "progress": legacy,
            "covered_history_until": 4,
            "prefix_digest": digest(original.input[:4]),
        },
    })

    async def replay(_options, _prepare):
        return serializer.deserialize(saved)

    monkeypatch.setattr(sdk_context.DBOS, "run_step_async", replay)
    requests = install_sequence(monkeypatch, _progress(evidence_gaps=[f"Verify source {ref}"]))
    harness.results["call-0"] = ObservedToolResult(
        "call-0", "search", "{}", 1, status="succeeded", result_ref=ref,
    )
    data = CallModelData(model_data=original, agent=TEST_AGENT, context=harness.context)

    async def scenario():
        replayed = await harness.durable_filter_model_input(data)
        assert replayed.input[1]["content"] == f"<Research Progress>\n{dumps(legacy)}\n</Research Progress>"
        assert not requests
        await harness.filter_model_input(data)

    asyncio.run(scenario())
    request, = requests
    assert dumps(legacy) in request.prompt
    assert harness.progress_checkpoint["progress"]["evidence_gaps"] == [f"Verify source {ref}"]


def test_end_hook_distinguishes_zero_and_missing_usage_across_invocations():
    first, second = _harness(), _harness()
    unknown = ModelResponse(output=[], response_id=None, usage=Usage(output_tokens=2))
    zero = ModelResponse(output=[], response_id=None, usage=Usage(), raw_usage={"input_tokens": 0})
    positive = ModelResponse(output=[], response_id=None, usage=Usage(input_tokens=3600))

    async def end(harness, response):
        await CONTEXT_HOOKS.on_llm_end(
            RunContextWrapper(context=harness.context), TEST_AGENT, response,
        )

    async def scenario():
        await asyncio.gather(end(first, positive), end(second, zero))
        assert (first.last_input_tokens, second.last_input_tokens) == (3600, 0)
        await end(first, unknown)
        assert (first.last_input_tokens, second.last_input_tokens) == (None, 0)

    asyncio.run(scenario())
