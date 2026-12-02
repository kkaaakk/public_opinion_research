# 验证真实模型尝试记账、令牌聚合、预算过滤和上下文捕获隔离。
"""Budget Guard and SDK token-accounting tests."""

import asyncio
from types import SimpleNamespace

import pytest
from agents import Usage
from budget_support import observe_model_usage
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.ai import UsageMetadata, add_usage
from langchain_core.tools import tool
from sdk_model_support import Reply, install_sequence

from open_deep_research.budget import (
    BudgetManager,
    append_budget_summary,
    diff_budget_usage,
    empty_budget_usage,
    format_budget_summary,
    is_search_tool,
    merge_budget_usage,
    model_usage,
)
from open_deep_research.configuration import Configuration
from open_deep_research.llm.context import (
    context_pressure_ratio,
    estimate_context_tokens,
    estimate_text_tokens,
    truncate_text_to_token_budget,
)
from open_deep_research.llm.generation import (
    ModelOutputError,
    generate_structured,
    generate_text,
)
from open_deep_research.state import Summary


# 构造带指定令牌元数据的测试消息。
def _message(
    input_tokens: int = 13,
    output_tokens: int = 7,
    *,
    input_details: dict | None = None,
    output_details: dict | None = None,
) -> AIMessage:
    metadata: UsageMetadata = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
    }
    if input_details:
        metadata["input_token_details"] = input_details
    if output_details:
        metadata["output_token_details"] = output_details
    return AIMessage(content="done", usage_metadata=metadata)


def _model_delta(attempts, usage=None):
    reported = dict(usage or {})
    inputs = reported.pop("input_token_details", {})
    outputs = reported.pop("output_token_details", {})
    delta = model_usage(Usage(
        requests=attempts, **reported,
        input_tokens_details={
            "cached_tokens": inputs.get("cache_read", 0),
            "cache_write_tokens": inputs.get("cache_creation", 0),
        },
        output_tokens_details={"reasoning_tokens": outputs.get("reasoning", 0)},
    ))
    return {**delta, "model_calls": attempts}


@tool
def sample_search(query: str) -> str:
    """Search the web for one query."""
    return ""


# ---------------------------------------------------------------------------
# 1. UsageMetadata enters BudgetUsage
# ---------------------------------------------------------------------------


# 验证预算从官方回调读取输入输出令牌。
def test_budget_projects_official_sdk_usage():
    usage = _model_delta(1, _message(13, 7).usage_metadata)

    assert usage["model_calls"] == 1
    assert usage["input_tokens"] == 13
    assert usage["output_tokens"] == 7
    assert usage["total_tokens"] == 20


# 验证供应商响应附加字段不会作为额外令牌来源。
def test_provider_response_metadata_is_not_a_token_source():
    """Provider-specific fields outside SDK Usage do not add tokens."""
    message = AIMessage(
        content="done",
        response_metadata={
            "token_usage": {
                "prompt_tokens": 11,
                "completion_tokens": 5,
                "total_tokens": 16,
            }
        },
    )

    usage = _model_delta(1, message.usage_metadata)

    assert usage["input_tokens"] == 0
    assert usage["output_tokens"] == 0
    assert usage["total_tokens"] == 0


# 验证处理器中的全部用量记录都参与聚合。
def test_budget_aggregates_all_sdk_usage_deltas():
    """Multiple model keys are aggregated with the official ``add_usage``."""
    usage = merge_budget_usage(
        _model_delta(1, _message(10, 4).usage_metadata),
        _model_delta(1, _message(3, 6).usage_metadata),
    )

    assert usage["model_calls"] == 2
    assert usage["input_tokens"] == 13
    assert usage["output_tokens"] == 10
    assert usage["total_tokens"] == 23


# 验证缺失用量时保持零值，不生成猜测令牌。
def test_missing_usage_never_fabricates_tokens():
    usage = _model_delta(1, )

    assert usage["input_tokens"] == 0
    assert usage["output_tokens"] == 0
    assert usage["total_tokens"] == 0


@pytest.mark.parametrize("schema", [False, True])
def test_one_sdk_response_counts_once(monkeypatch, schema):
    payload = {"summary": "done", "key_excerpts": "source"} if schema else "done"
    calls = install_sequence(monkeypatch, payload)
    with observe_model_usage() as usage:
        response = asyncio.run(
            generate_structured("openai:fixture", "hi", Summary)
            if schema else generate_text("openai:fixture", "hi")
        )
    assert response is not None and len(calls) == usage["model_calls"] == 1


def test_each_structured_sdk_retry_counts_separately(monkeypatch):
    calls = install_sequence(monkeypatch, {}, {}, {"summary": "done", "key_excerpts": "source"})
    with observe_model_usage() as usage:
        result = asyncio.run(generate_structured("openai:fixture", "hi", Summary, max_attempts=3))
    assert result.summary == "done"
    assert len(calls) == usage["model_calls"] == 3


@pytest.mark.parametrize("content", ["{}", "invalid JSON"])
def test_invalid_sdk_structured_output_raises_and_is_billed(monkeypatch, content):
    install_sequence(monkeypatch, content)
    with observe_model_usage() as usage, pytest.raises(ModelOutputError, match="Invalid structured output"):
        asyncio.run(generate_structured("openai:fixture", "hi", Summary))
    assert usage["model_calls"] == 1


# ---------------------------------------------------------------------------
# 2. Cache / reasoning token details
# ---------------------------------------------------------------------------


# 验证缓存和推理令牌明细按上报值保留与合并。
def test_token_details_are_preserved_and_merged_without_guessing():
    left = _model_delta(
        1,
        _message(
            10, 4, input_details={"cache_read": 3, "cache_creation": 2},
            output_details={"reasoning": 1},
        ).usage_metadata,
    )
    right = _model_delta(
        1,
        _message(6, 2, input_details={"cache_read": 1}).usage_metadata,
    )

    merged = merge_budget_usage(left, right)

    assert merged["input_token_details"] == {"cache_read": 4, "cache_creation": 2}
    assert merged["output_token_details"] == {"reasoning": 1}


# 验证没有令牌明细时不报错，也不伪造明细字段。
def test_missing_token_details_do_not_error_or_appear():
    usage = merge_budget_usage(
        _model_delta(1, _message().usage_metadata),
        empty_budget_usage(),
    )

    assert "input_token_details" not in usage
    assert "output_token_details" not in usage


# 验证格式化只展示供应商实际提供的令牌明细。
def test_token_details_formatting_only_shows_provider_reported_values():
    usage = _model_delta(
        1,
        _message(10, 4, input_details={"cache_read": 3}, output_details={"reasoning": 2}).usage_metadata,
    )
    configurable = Configuration(budget_enabled=True)

    summary = format_budget_summary(configurable, usage)

    assert "Cache tokens (read/creation): 3 / 0" in summary
    assert "Reasoning tokens: 2" in summary


# ---------------------------------------------------------------------------
# 3. add_usage aggregation semantics
# ---------------------------------------------------------------------------


# 验证预算令牌合并遵循 LangChain 官方聚合语义。
def test_merge_matches_langchain_add_usage_semantics():
    left = _model_delta(
        1, _message(10, 4, input_details={"cache_read": 2}).usage_metadata
    )
    right = _model_delta(
        1, _message(3, 6, output_details={"reasoning": 5}).usage_metadata
    )

    merged = merge_budget_usage(left, right)
    expected = add_usage(
        {
            "input_tokens": 10,
            "output_tokens": 4,
            "total_tokens": 14,
            "input_token_details": {"cache_read": 2},
        },
        {
            "input_tokens": 3,
            "output_tokens": 6,
            "total_tokens": 9,
            "output_token_details": {"reasoning": 5},
        },
    )

    assert merged["input_tokens"] == expected["input_tokens"]
    assert merged["output_tokens"] == expected["output_tokens"]
    assert merged["total_tokens"] == expected["total_tokens"]
    assert merged["input_token_details"] == expected["input_token_details"]
    assert merged["output_token_details"] == expected["output_token_details"]


# ---------------------------------------------------------------------------
# Historical RunFacts retain the higher observed usage without double counting.


def test_historical_lower_bound_does_not_add_prior_usage_again():
    baseline = _model_delta(1, _message(10, 2).usage_metadata)
    lower_bound = merge_budget_usage(baseline, _model_delta(1, _message(4, 1).usage_metadata))
    remaining = diff_budget_usage(lower_bound, baseline)
    assert remaining["model_calls"] == 1
    assert remaining["input_tokens"] == 4
    assert remaining["output_tokens"] == 1
    assert merge_budget_usage(baseline, remaining) == lower_bound


# 验证嵌套模型请求不会因捕获和外层统计重复记账。
def test_nested_model_call_records_once_without_double_count(monkeypatch):
    install_sequence(monkeypatch, Reply("nested", 3, 2))
    with observe_model_usage() as captured_usage:
        asyncio.run(generate_text("openai:fixture", "hi"))

    assert captured_usage["model_calls"] == 1
    assert captured_usage["input_tokens"] == 3
    assert captured_usage["output_tokens"] == 2


# ---------------------------------------------------------------------------
# Trusted search tool classification
# ---------------------------------------------------------------------------


def test_search_classification_uses_names_and_catalog_metadata():
    assert is_search_tool("web_search", None)
    assert is_search_tool("rag_search", None)
    assert is_search_tool("lookup", SimpleNamespace(metadata={"type": "search"}))
    assert not is_search_tool("lookup", SimpleNamespace(metadata={}, args={"type": "search"}))


def test_disabled_budget_allows_a_call_at_the_limit():
    config = Configuration(budget_enabled=False, max_model_calls=1)
    BudgetManager.require_available(config, {"model_calls": 100}, ("model_calls",))


# ---------------------------------------------------------------------------
# 6./7. Context estimation uses LangChain utilities
# ---------------------------------------------------------------------------


# 验证上下文估算使用真实消息与官方近似计数器。
def test_context_estimate_uses_langchain_message_utility():
    messages = [SystemMessage(content="sys"), HumanMessage(content="hello " * 50)]

    assert estimate_context_tokens(messages) == pytest.approx(
        estimate_text_tokens("sys") + estimate_text_tokens("hello " * 50),
        abs=8,
    )
    assert estimate_context_tokens(messages) > estimate_text_tokens("hello " * 50)


# 验证绑定工具结构也计入下一次请求的输入估算。
def test_tool_schemas_are_part_of_the_context_estimate():
    messages = [HumanMessage(content="find brand risk")]

    without_tools = estimate_context_tokens(messages)
    with_tools = estimate_context_tokens(messages, tools=[sample_search])

    assert with_tools > without_tools


# 验证无法转换的工具结构不会中断上下文估算。
def test_unconvertible_tool_schema_does_not_break_the_estimate():
    # 提供无法转换为工具结构的对象，验证估算容错。
    class NotATool:
        name = "mystery"

    messages = [HumanMessage(content="hello")]

    assert estimate_context_tokens(messages, tools=[NotATool()]) == estimate_context_tokens(
        messages
    )


# 验证文本截断依据官方令牌近似计数，而非固定字符比例。
def test_truncate_text_to_token_budget_uses_official_counter():
    text = "brand risk analysis " * 500
    budget = 100

    truncated, changed = truncate_text_to_token_budget(text, budget)

    assert changed is True
    assert estimate_text_tokens(truncated) <= budget
    unchanged, changed_again = truncate_text_to_token_budget("short text", 100)
    assert unchanged == "short text"
    assert changed_again is False


# ---------------------------------------------------------------------------
# 8. Context pressure
# ---------------------------------------------------------------------------


# 验证上下文压力在零值、边界和超限输入下的行为。
def test_context_pressure_ratio_boundaries():
    assert context_pressure_ratio(0, 1000) == 0.0
    assert context_pressure_ratio(100, None) == 0.0
    assert context_pressure_ratio(600, 1000) == pytest.approx(0.6)
    assert context_pressure_ratio(1000, 1000) == pytest.approx(1.0)


# 验证模型输入阈值和工具结果长度使用各自的配置。
def test_configuration_validates_memory_limits():
    configurable = Configuration(memory={"compact_threshold": 0.75})
    assert configurable.memory.compact_threshold == 0.75

    with pytest.raises(ValueError, match="compact_threshold"):
        Configuration(memory={"compact_threshold": 1})
    with pytest.raises(ValueError, match="tool_result_preview_chars"):
        Configuration(memory={"tool_result_max_chars": 1000, "tool_result_preview_chars": 1000})



def test_report_shows_usage_even_with_disabled_limits():
    report = "final report"
    observed = _model_delta(1, _message().usage_metadata)
    unbounded = append_budget_summary(report, Configuration(budget_enabled=False, max_model_calls=2), observed)
    assert "- Model calls: 1\n" in unbounded
    appended = append_budget_summary(
        report,
        Configuration(budget_enabled=True, max_model_calls=2),
        observed,
    )
    assert appended.startswith(report)
    assert "### Budget usage" in appended


# 验证空文本可以安全估算令牌数量。
def test_estimate_text_tokens_handles_empty_text():
    assert estimate_text_tokens("") == 0
    assert estimate_context_tokens([]) == 0


# 验证运行状态合并保留列表信息和令牌统计。
def test_budget_merge_keeps_degradation_notes_without_model_calls():
    first = merge_budget_usage(
        {},
        {"degradation_reasons": ["first reason"]},
    )
    second = merge_budget_usage(
        {},
        {"degradation_reasons": ["second reason"]},
    )

    usage = merge_budget_usage(first, second)
    assert usage["degradation_reasons"] == ["first reason", "second reason"]
    assert usage["model_calls"] == 0


# 验证工具消息不会被误当作模型令牌用量来源。
def test_tool_messages_do_not_contribute_token_usage():
    """Only AIMessage usage reaches the handler; tool outputs never bill tokens."""
    assert not hasattr(ToolMessage(content="x", tool_call_id="call-1", name="web_search"), "usage_metadata")

    usage = model_usage(None)

    assert usage["total_tokens"] == 0
