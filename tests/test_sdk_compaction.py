"""Verify the single rolling history compaction used by SDK Agent invocations."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from agents.run import CallModelData, ModelInputData
from budget_support import budget_scope, observe_model_usage
from sdk_model_support import Reply, install_sequence

from open_deep_research.budget import BudgetExceeded
from open_deep_research.configuration import Configuration
from open_deep_research.llm.context import (
    UNKNOWN_MODEL_CONTEXT_CAPACITY,
    estimate_text_tokens,
    get_model_token_limit,
    resolve_context_capacity,
)
from open_deep_research.runtime import sdk_context
from open_deep_research.runtime.agent_memory import tool_result_reference
from open_deep_research.runtime.compaction import (
    RollingCompactOutput,
    summarize_history,
)
from open_deep_research.runtime.sdk_context import (
    ObservedToolResult,
    SDKContextHarness,
    SDKContextLimitExceeded,
)
from open_deep_research.web.run_data import RunJSON, digest


def _harness(*, capacity=None, recent=1):
    config = Configuration(
        research_model="openai:fixture",
        context_capacity_tokens=capacity,
        memory={"recent_model_turns": recent},
    )
    return SDKContextHarness(
        role="public_signal",
        task_id="task-1",
        config=config,
        runtime_config={},
    )


def _unit(turn, payload):
    return [
        {"role": "assistant", "content": f"analysis {turn} {payload}"},
        {
            "type": "function_call",
            "call_id": f"call-{turn}",
            "name": "search",
            "arguments": json.dumps({"query": payload}),
        },
        {
            "type": "function_call_output",
            "call_id": f"call-{turn}",
            "output": payload,
        },
    ]


def _input(unit_count=3, payload_size=400, *, capacity=None):
    payload = "evidence " * payload_size
    items = [{"role": "user", "content": "initial task"}]
    harness = _harness(capacity=capacity)
    starts = []
    for turn in range(unit_count):
        unit = _unit(turn, payload)
        items.extend(unit)
        starts.append(digest(unit[0]))
    harness._response_starts = starts
    return harness, ModelInputData(input=items, instructions="system prompt")


def test_summarize_history_merges_previous_summary_and_keeps_task(monkeypatch):
    requests = install_sequence(monkeypatch, Reply({
        "rolling_summary": "MERGED SUMMARY", "research_progress": "VERIFY NEXT SOURCE",
    }, 5, 3))
    with observe_model_usage() as observed:
        summary = asyncio.run(
            summarize_history(
                "older tool steps",
                previous_summary="PREVIOUS",
                progress_text="SOURCE PENDING",
                task_context="CURRENT TASK",
                model_name="openai:fixture-summary",
            )
        )
    assert summary == RollingCompactOutput(
        rolling_summary="MERGED SUMMARY", research_progress="VERIFY NEXT SOURCE"
    )
    assert observed["total_tokens"] == 8
    prompt = requests[0].prompt
    assert "PREVIOUS" in prompt
    assert "SOURCE PENDING" in prompt
    assert "CURRENT TASK" in prompt
    assert "older tool steps" in prompt
    assert "Research Graph" not in prompt


@pytest.mark.parametrize("missing", ["rolling_summary", "research_progress"])
def test_summarize_history_rejects_incomplete_update(monkeypatch, missing):
    fields = dict(rolling_summary="summary", research_progress="progress")
    fields[missing] = "  "
    install_sequence(monkeypatch, fields)
    with pytest.raises(ValueError, match="empty summary or research progress"):
        asyncio.run(
            summarize_history(
                "steps",
                previous_summary="",
                task_context="task",
                model_name="openai:fixture-summary",
            )
        )


def test_compaction_is_skipped_below_the_threshold():
    harness, data = _input(unit_count=1, payload_size=1)
    agent = SimpleNamespace(tools=[])
    result = asyncio.run(harness.filter_model_input(
        CallModelData(model_data=data, agent=agent, context=harness.context)
    ))
    assert result is data
    assert harness.history_summary is None


def test_compaction_summarizes_older_turns_and_keeps_recent_raw(monkeypatch):
    harness, data = _input()
    harness.config = Configuration(
        research_model="openai:fixture",
        context_capacity_tokens=4000,
        memory={"recent_model_turns": 1},
    )
    ref = "TOOL_" + "a1" * 32
    data.input[3]["output"] += " " + ref
    harness.run_id = "run"
    harness.results["call-0"] = ObservedToolResult(
        "call-0", "search", "{}", 1,
        status="succeeded", result_ref=ref, description="County notice dated April 3.",
    )

    async def summarize(*_args, **_kwargs):
        return RollingCompactOutput(
            rolling_summary="older research summarized",
            research_progress="sources checked; verify the next date",
        )

    monkeypatch.setattr(sdk_context, "summarize_history", summarize)
    agent = SimpleNamespace(tools=[])
    before = json.dumps(data.input)
    result = asyncio.run(harness._compact_history(data, agent))

    texts = [json.dumps(item, ensure_ascii=False) for item in result.input]
    assert any("older research summarized" in text for text in texts)
    # Newest complete unit stays raw; older calls are compacted away.
    assert any("call-2" in text for text in texts)
    assert not any("call-0" in text or "call-1" in text for text in texts)
    assert harness.history_summary["covered_history_until"] == 7
    assert harness.history_summary["text"].startswith("older research summarized")
    assert f"{ref}: County notice dated April 3." in harness.history_summary["text"]
    assert harness.history_summary["progress"] == "sources checked; verify the next date"
    assert any("verify the next date" in text for text in texts)
    assert json.dumps(data.input) == before


@pytest.mark.parametrize("role", ["manager", "public_signal", "internal_knowledge"])
def test_compaction_preserves_only_visible_references_from_the_slice_and_prior_progress(
    monkeypatch, role
):
    harness, data = _input(unit_count=4, capacity=4300)
    harness.run_id, harness.role = "run", role
    own, public_tool, internal_tool, unseen, forged, failed, embedded = (
        "TOOL_" + digit * 64 for digit in "abcdef0"
    )
    public, internal = ("RESEARCH_" + digit * 20 for digit in "ab")
    parent = harness if role == "manager" else _harness()
    parent.run_id = "run"
    parent.role = "manager"
    parent.model_turn = 2
    parent.results["public"] = ObservedToolResult(
        "public", "public_signal", "{}", 1, status="succeeded", result_ref=public,
        evidence_sources={ref: "public_signal" for ref in (public_tool, unseen, embedded)},
    )
    parent.results["internal"] = ObservedToolResult(
        "internal", "internal_knowledge", "{}", 1, status="succeeded", result_ref=internal,
        evidence_sources={internal_tool: "internal_knowledge"},
    )
    if parent is not harness:
        harness.inherit_memory(parent)
    harness.results["call-1"] = ObservedToolResult(
        "call-1", "load_skill", "{}", 2, status="succeeded", result_ref=own,
    )
    harness.results["failed"] = ObservedToolResult(
        "failed", "search", "{}", 2, status="failed", result_ref=failed,
    )
    data.input[6]["output"] += " " + " ".join((own, public, internal, forged, failed, embedded + "f"))
    harness.history_summary = {
        "text": f"Earlier accepted findings\n{public}: Public notice research.\n{internal}: Internal policy research.",
        "progress": f"{public_tool}: Published notice.\n{internal_tool}: Policy excerpt.",
        "covered_history_until": 4,
        "prefix_digest": digest(data.input[:4]),
        "version": 1,
    }

    async def summarize(*_args, **_kwargs):
        return RollingCompactOutput(rolling_summary="Merged history", research_progress=f"Check {own}")

    monkeypatch.setattr(sdk_context, "summarize_history", summarize)
    result = asyncio.run(harness._compact_history(data, SimpleNamespace(tools=[])))
    expected = {own, public, public_tool}
    if role != "public_signal":
        expected.update((internal, internal_tool))
    memory = result.input[1]["content"]
    assert sdk_context.references_in(memory) == expected
    assert memory.count(own) == 1
    assert f"{public_tool}: Published notice." in memory
    assert harness.history_summary["covered_history_until"] == 10


def test_successive_compactions_retain_an_inherited_reference_description(monkeypatch):
    harness = _harness()
    harness.run_id = "run"
    harness.config = harness.config.model_copy(update={"rolling_compaction_model_max_tokens": 115})
    raw = {"output": "County notice dated April 3. " + "Further notice details. " * 60}
    ref = tool_result_reference("run", "public_signal", raw)
    parent = _harness()
    parent.run_id = "run"
    parent.role = "manager"
    parent.model_turn = 2
    parent.results["public"] = ObservedToolResult(
        "public", "public_signal", "{}", 1, status="succeeded",
        result_ref="RESEARCH_" + "a" * 20, evidence_sources={ref: "public_signal"},
    )
    harness.inherit_memory(parent)
    reads = []

    async def load(run_id, role, key):
        reads.append((run_id, role, key))
        return raw

    monkeypatch.setattr(sdk_context, "load_memory", load)
    first = RollingCompactOutput(rolling_summary="Opened the notice.", research_progress="Check the date.")
    saved = asyncio.run(harness._retain_references(first, f"Read {ref}.", "", ""))
    second = RollingCompactOutput(rolling_summary=f"Check {ref}.", research_progress="Continue verification.")
    merged = asyncio.run(harness._retain_references(second, "Another research turn.", saved, first.research_progress))
    for text, draft in [(saved, first), (merged, second)]:
        assert f"{ref}: County notice dated April 3." in text
        assert raw["output"] not in text
        assert estimate_text_tokens(text + "\n" + draft.research_progress) <= 115
    assert reads == [("run", "public_signal", ref)]


@pytest.mark.parametrize("bound", ["summary", "model_input"])
def test_reference_repair_respects_both_limits_without_advancing_cursor(monkeypatch, bound):
    harness, data = _input(unit_count=4)
    harness.run_id = "run"
    ref = "TOOL_" + "a" * 64
    harness.results["call-1"] = ObservedToolResult(
        "call-1", "load_skill", "{}", 2, status="succeeded", result_ref=ref, description="Skill guidance.",
    )
    data.input[6]["output"] += " " + ref
    previous = {
        "text": "Earlier summary", "progress": "Earlier progress", "version": 1,
        "covered_history_until": 4, "prefix_digest": digest(data.input[:4]),
    }
    harness.history_summary = previous
    summary = RollingCompactOutput(rolling_summary="Compact", research_progress="Next")
    agent = SimpleNamespace(tools=[])
    unrepaired = harness._render_input(data, 1, {
        "text": summary.rolling_summary, "progress": summary.research_progress, "covered_history_until": 10,
    })
    harness.config = harness.config.model_copy(update={
        "context_capacity_tokens": (
            harness._estimate(unrepaired, agent) + 128 if bound == "model_input" else 4300
        ),
        "rolling_compaction_model_max_tokens": (
            estimate_text_tokens("Compact\nNext") if bound == "summary" else 2048
        ),
    })
    calls = []

    async def summarize(history, **_kwargs):
        calls.append(history)
        return summary

    monkeypatch.setattr(sdk_context, "summarize_history", summarize)
    with pytest.raises(SDKContextLimitExceeded, match="Original history retained"):
        asyncio.run(harness._compact_history(data, agent))
    assert len(calls) == 1 and ref in calls[0]
    assert harness.history_summary is previous


def test_history_masks_only_old_outputs_before_asking_for_a_summary(monkeypatch):
    harness, data = _input(payload_size=1)
    for turn, index in enumerate((3, 6, 9)):
        item = data.input[index]
        item["output"] = f"Source {turn}. " + "full evidence " * 300
        call = ObservedToolResult(
            item["call_id"], "search", "{}", turn + 1, status="succeeded",
            result_ref="TOOL_" + str(turn) * 64,
        )
        harness.results[call.tool_call_id] = call
        harness.set_tool_view(call, item["output"])
    original = json.dumps(data.input)
    agent = SimpleNamespace(tools=[])
    paged = harness._estimate(harness._tool_view(data), agent)
    masked = harness._estimate(harness._tool_view(data, shadow_before=7), agent)
    capacity = int((paged + masked) / (2 * harness.config.memory.compact_threshold)) + 128
    harness.config = harness.config.model_copy(update={"context_capacity_tokens": capacity})

    async def unexpected(*_args, **_kwargs):
        pytest.fail("The first pages and old-turn masking already fit")

    monkeypatch.setattr(sdk_context, "summarize_history", unexpected)
    result = asyncio.run(harness._compact_history(data, agent))
    assert json.dumps(data.input) == original
    for index in (3, 6, 9):
        assert result.input[index - 1] == data.input[index - 1]
        assert result.input[index]["call_id"] == data.input[index]["call_id"]
    old = json.loads(result.input[3]["output"])
    assert old["result_ref"] == "TOOL_" + "0" * 64 and old["description"].startswith("Source 0")
    recent = json.loads(result.input[9]["output"])
    assert recent["content"] == data.input[9]["output"][:harness.config.memory.tool_result_max_chars]
    assert recent["next_offset"] == harness.config.memory.tool_result_max_chars


def test_compaction_preserves_call_and_output_pairing(monkeypatch):
    harness, data = _input()
    harness.config = Configuration(
        research_model="openai:fixture",
        context_capacity_tokens=4000,
        memory={"recent_model_turns": 1},
    )

    pending = {"type": "function_call", "call_id": "pending", "name": "search", "arguments": "{}"}
    harness._response_starts.append(digest(pending))
    data.input.append(pending)

    async def summarize(*_args, **_kwargs):
        return RollingCompactOutput(rolling_summary="summary", research_progress="check next source")

    monkeypatch.setattr(sdk_context, "summarize_history", summarize)
    agent = SimpleNamespace(tools=[])
    result = asyncio.run(harness._compact_history(data, agent))
    calls = sorted(
        item["call_id"] for item in result.input if item.get("type") == "function_call"
    )
    outputs = sorted(
        item["call_id"]
        for item in result.input
        if item.get("type") == "function_call_output"
    )
    assert calls == ["call-2", "pending"]
    assert outputs == ["call-2"]


def test_compaction_failure_keeps_original_history_and_raises(monkeypatch, caplog):
    harness, data = _input()
    harness.config = Configuration(
        research_model="openai:fixture",
        context_capacity_tokens=4000,
        memory={"recent_model_turns": 1},
    )

    async def summarize(*_args, **_kwargs):
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(sdk_context, "summarize_history", summarize)
    agent = SimpleNamespace(tools=[])
    original = json.dumps(data.input)
    with pytest.raises(SDKContextLimitExceeded, match="Original history retained"):
        asyncio.run(harness._compact_history(data, agent))
    assert harness.history_summary is None
    assert json.dumps(data.input) == original
    assert "SDK rolling compaction failed safely" in caplog.text


def test_compaction_retries_only_after_the_failed_slice_grows(monkeypatch):
    harness, data = _input()
    agent = SimpleNamespace(tools=[])
    harness.config = Configuration(
        research_model="openai:fixture",
        context_capacity_tokens=int(harness._estimate(data, agent) * 1.3),
        memory={"recent_model_turns": 1, "compact_threshold": 0.6},
    )
    attempts = []

    async def summarize(history, **kwargs):
        attempts.append(history)
        if len(attempts) in {1, 3}:
            if len(attempts) == 3:
                assert kwargs["previous_summary"] == "Earlier evidence and call parameters retained."
                assert kwargs["progress_text"] == "Check counterevidence next."
            raise RuntimeError("temporary summary outage")
        return RollingCompactOutput(
            rolling_summary="Earlier evidence and call parameters retained.",
            research_progress="Check counterevidence next.",
        )

    monkeypatch.setattr(sdk_context, "summarize_history", summarize)

    async def scenario():
        assert (await harness._compact_history(data, agent)).input == data.input
        assert (await harness._compact_history(data, agent)).input == data.input
        assert len(attempts) == 1
        assert harness.history_summary is None

        recent = _unit(3, "new evidence " * 200)
        harness._response_starts.append(digest(recent[0]))
        raw = [*data.input, *recent]
        extended = ModelInputData(input=raw, instructions=data.instructions)
        result = await harness._compact_history(extended, agent)
        assert len(attempts) == 2
        assert "call-2" in attempts[1] and "call-2" not in attempts[0]
        assert sum("<History Summary>" in str(item.get("content")) for item in result.input) == 1
        assert result.input[-3:] == recent
        assert extended.input == raw
        previous = harness.history_summary
        extra = _unit(4, "more evidence " * 550)
        harness._response_starts.append(digest(extra[0]))
        newest = ModelInputData(input=[*raw, *extra], instructions=data.instructions)
        retained = await harness._compact_history(newest, agent)
        assert len(attempts) == 3
        assert harness.history_summary == previous
        assert retained.input[-6:] == [*recent, *extra]

    asyncio.run(scenario())


def test_compaction_rejects_summary_that_is_not_smaller(monkeypatch):
    harness, data = _input()
    harness.config = Configuration(
        research_model="openai:fixture",
        context_capacity_tokens=4000,
        memory={"recent_model_turns": 1},
    )
    huge = "detail " * 2400

    async def summarize(*_args, **_kwargs):
        return RollingCompactOutput(rolling_summary=huge, research_progress="progress")

    monkeypatch.setattr(sdk_context, "summarize_history", summarize)
    agent = SimpleNamespace(tools=[])
    with pytest.raises(SDKContextLimitExceeded, match="cannot fit"):
        asyncio.run(harness._compact_history(data, agent))
    assert harness.history_summary is None


def test_history_without_complete_units_raises_instead_of_dropping():
    harness = _harness()
    harness.config = Configuration(
        research_model="openai:fixture",
        context_capacity_tokens=200,
        memory={"recent_model_turns": 1},
    )
    data = ModelInputData(
        input=[
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": "large " * 1000},
        ],
        instructions="",
    )
    agent = SimpleNamespace(tools=[])
    with pytest.raises(SDKContextLimitExceeded, match="cannot be safely discarded"):
        asyncio.run(harness._compact_history(data, agent))


def test_rolling_output_model_is_the_only_compaction_schema():
    assert RollingCompactOutput.model_fields.keys() == {"rolling_summary", "research_progress"}


def test_compaction_propagates_budget_exhaustion(monkeypatch):
    harness, data = _input(capacity=4000)
    denied = BudgetExceeded("model_calls")

    async def summarize(*_args, **_kwargs):
        raise denied

    monkeypatch.setattr(sdk_context, "summarize_history", summarize)
    with pytest.raises(BudgetExceeded) as caught:
        asyncio.run(harness._compact_history(data, SimpleNamespace(tools=[])))
    assert caught.value is denied
    assert harness.history_summary is None and harness._summary_failed_at is None


def test_deepseek_flash_uses_the_verified_provider_context_window():
    # DeepSeek-V4.1-Flash (served as deepseek-flash) documents a 1M window.
    assert get_model_token_limit("deepseek:deepseek-flash") == 1_048_576
    assert resolve_context_capacity("deepseek:deepseek-flash") == 1_048_576


def test_explicit_application_window_overrides_the_provider_table():
    assert (
        resolve_context_capacity("deepseek:deepseek-flash", 131_072)
        == 131_072
    )


def test_unknown_model_keeps_the_conservative_application_window():
    assert UNKNOWN_MODEL_CONTEXT_CAPACITY == 32_768
    assert resolve_context_capacity("unknown:future-model") == 32_768


def test_context_limit_diagnostics_contain_only_bounded_metrics():
    harness = _harness()
    harness.config = Configuration(
        research_model="openai:fixture",
        context_capacity_tokens=200,
        memory={"recent_model_turns": 1},
    )
    data = ModelInputData(
        input=[
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": "private analysis " * 1000},
        ],
        instructions="",
    )
    agent = SimpleNamespace(tools=[])

    with pytest.raises(SDKContextLimitExceeded) as caught:
        asyncio.run(harness._compact_history(data, agent))

    message = str(caught.value)
    diagnostics = json.loads(message.split("diagnostics=", 1)[1])
    assert set(diagnostics) == {
        "estimated_input_tokens",
        "context_capacity_tokens",
        "reserved_output_tokens",
        "compact_threshold",
        "recent_model_turns",
        "eligible_compaction_units",
    }
    assert diagnostics["estimated_input_tokens"] > 0
    assert diagnostics["context_capacity_tokens"] == 200
    assert diagnostics["compact_threshold"] == 0.80
    assert diagnostics["recent_model_turns"] == 1
    assert diagnostics["eligible_compaction_units"] == 0

    assert "private analysis" not in message


@pytest.mark.parametrize("summary", ["saved summary", ""], ids=["success", "failure"])
def test_context_step_replays_window_without_rebilling_summary(monkeypatch, budget_db, summary):
    requests = install_sequence(
        monkeypatch, Reply({"rolling_summary": summary, "research_progress": "Progress saved"}, 5, 3)
    )
    serializer = RunJSON()
    saved = None

    async def step(options, prepare):
        nonlocal saved
        assert options == {"name": "por.agent_context", "preemptible": True}
        if saved is None:
            try:
                payload = await prepare()
            except SDKContextLimitExceeded as exc:
                payload = exc
            saved = serializer.serialize(payload)
        payload = serializer.deserialize(saved)
        if isinstance(payload, SDKContextLimitExceeded):
            raise payload
        assert set(payload) == {
            "shadow_before", "summary", "summary_failed_at"
        }
        return payload

    monkeypatch.setattr(sdk_context.DBOS, "run_step_async", step)
    agent = SimpleNamespace(tools=[])
    for _ in range(2):
        harness, original = _input(capacity=4000)
        data = CallModelData(model_data=original, agent=agent, context=harness.context)
        with budget_scope(harness.config):
            if summary:
                result = asyncio.run(harness.durable_filter_model_input(data))
                assert result.instructions == original.instructions
                assert result.input[0] == original.input[0]
                assert result.input[-3:] == original.input[-3:]
                assert len(result.input) == 5
                assert summary in result.input[1]["content"]
                assert harness.history_summary["covered_history_until"] == 7
                assert harness.history_summary["progress"] == "Progress saved"
                assert "Progress saved" in result.input[1]["content"]
            else:
                with pytest.raises(SDKContextLimitExceeded, match="Original history retained"):
                    asyncio.run(harness.durable_filter_model_input(data))
                assert harness.history_summary is None
        assert (harness.history_summary["text"] if harness.history_summary else "") == summary
        assert budget_db.usage()["model_calls"] == 1
        assert budget_db.usage()["total_tokens"] == 8
        assert len(requests) == 1
