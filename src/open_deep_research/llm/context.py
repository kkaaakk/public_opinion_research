# 管理模型上下文窗口查询及超限后的消息历史裁剪。
"""Model context limits and message-history trimming."""

import logging
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, MessageLikeRepresentation
from langchain_core.messages.utils import count_tokens_approximately

LOGGER = logging.getLogger(__name__)

MODEL_TOKEN_LIMITS = {
    "openai:gpt-4.1-mini": 1047576,
    "openai:gpt-4.1-nano": 1047576,
    "openai:gpt-4.1": 1047576,
    "openai:gpt-4o-mini": 128000,
    "openai:gpt-4o": 128000,
    "openai:o4-mini": 200000,
    "openai:o3-mini": 200000,
    "openai:o3": 200000,
    "openai:o3-pro": 200000,
    "openai:o1": 200000,
    "openai:o1-pro": 200000,
    "anthropic:claude-opus-4": 200000,
    "anthropic:claude-sonnet-4": 200000,
    "anthropic:claude-3-7-sonnet": 200000,
    "anthropic:claude-3-5-sonnet": 200000,
    "anthropic:claude-3-5-haiku": 200000,
    "google:gemini-1.5-pro": 2097152,
    "google:gemini-1.5-flash": 1048576,
    "google:gemini-pro": 32768,
    "cohere:command-r-plus": 128000,
    "cohere:command-r": 128000,
    "cohere:command-light": 4096,
    "cohere:command": 4096,
    "mistral:mistral-large": 32768,
    "mistral:mistral-medium": 32768,
    "mistral:mistral-small": 32768,
    "mistral:mistral-7b-instruct": 32768,
    "ollama:codellama": 16384,
    "ollama:llama2:70b": 4096,
    "ollama:llama2:13b": 4096,
    "ollama:llama2": 4096,
    "ollama:mistral": 32768,
    "bedrock:us.amazon.nova-premier-v1:0": 1000000,
    "bedrock:us.amazon.nova-pro-v1:0": 300000,
    "bedrock:us.amazon.nova-lite-v1:0": 300000,
    "bedrock:us.amazon.nova-micro-v1:0": 128000,
    "bedrock:us.anthropic.claude-3-7-sonnet-20250219-v1:0": 200000,
    "bedrock:us.anthropic.claude-sonnet-4-20250514-v1:0": 200000,
    "bedrock:us.anthropic.claude-opus-4-20250514-v1:0": 200000,
    "anthropic.claude-opus-4-1-20250805-v1:0": 200000,
    "deepseek:deepseek-chat": 131072,
    "deepseek:deepseek-reasoner": 131072,
    # DeepSeek-V4.1-Flash (served as deepseek-flash): 1M provider window.
    # config.yaml keeps a smaller application-safe window via
    # context_capacity_tokens; this table records the provider limit only.
    "deepseek:deepseek-flash": 1048576,
    # Legacy alias served by DeepSeek-V4.1-Flash (same 1M provider window).
    "deepseek:deepseek-v4-flash": 1048576,
}

# Unknown deployment aliases still get a bounded application window. This is
# not a claim about the provider's context limit.
UNKNOWN_MODEL_CONTEXT_CAPACITY = 32_768


# 按模型标识查找上下文令牌上限；未知模型返回 None。
def get_model_token_limit(model_string):
    """Look up the token limit for a specific model.

    Args:
        model_string: The model identifier string to look up

    Returns:
        Token limit as integer if found, None if model not in lookup table
    """
    # Search through known model token limits
    for model_key, token_limit in MODEL_TOKEN_LIMITS.items():
        if model_key in model_string:
            return token_limit

    # Model not found in lookup table
    return None


# 按显式应用窗口、已知供应商窗口、未知模型保守上限的顺序解析上下文容量。
def resolve_context_capacity(model_string, configured=None):
    """Return the application context window for one model reference.

    An explicit ``context_capacity_tokens`` is the application's safe working
    window and takes precedence over the provider's maximum. Unknown models
    keep the existing conservative bound instead of receiving a large window.
    """
    if configured:
        return int(configured)
    return get_model_token_limit(model_string) or UNKNOWN_MODEL_CONTEXT_CAPACITY

# 移除最后一条 AI 消息及其后的历史，以缩减超限请求的上下文。
def remove_up_to_last_ai_message(messages: list[MessageLikeRepresentation]) -> list[MessageLikeRepresentation]:
    """Truncate message history by removing up to the last AI message.

    This is useful for handling token limit exceeded errors by removing recent context.

    Args:
        messages: List of message objects to truncate

    Returns:
        Truncated message list up to (but not including) the last AI message
    """
    # Search backwards through messages to find the last AI message
    for i in range(len(messages) - 1, -1, -1):
        if isinstance(messages[i], AIMessage):
            # Return everything up to (but not including) the last AI message
            return messages[:i]

    # No AI messages found, return original list
    return messages


# 估算真实消息和绑定工具结构的输入令牌量，用于请求前的上下文检查。
def estimate_context_tokens(
    messages: Any,
    *,
    tools: list[Any] | None = None,
) -> int:
    """Estimate the tokens the next model request will carry.

    Delegates to LangChain's ``count_tokens_approximately`` over the real message
    objects (never ``str(messages)``) and includes bound tool schemas when the
    model call sends them.  Tools that cannot be converted to a provider schema
    (for example a custom non-BaseTool wrapper) are ignored rather than failing
    the run.
    """
    if not tools:
        return count_tokens_approximately(messages)
    try:
        return count_tokens_approximately(messages, tools=tools)
    except Exception:  # noqa: BLE001 - a tool schema must never break the estimate
        LOGGER.debug(
            "Tool schema is not convertible for token estimation.", exc_info=True
        )
        return count_tokens_approximately(messages)


# 通过 LangChain 近似计数器估算单段纯文本的令牌数。
def estimate_text_tokens(text: str) -> int:
    """Estimate tokens for one plain text block via LangChain's approximate counter."""
    if not text:
        return 0
    return count_tokens_approximately([HumanMessage(content=text)])


# 计算预估输入相对模型窗口的占用比例。
def context_pressure_ratio(estimated_tokens: int, context_window: int | None) -> float:
    """Return how full the next request is relative to the model context window."""
    if not context_window or context_window <= 0 or estimated_tokens <= 0:
        return 0.0
    return estimated_tokens / context_window


# 按近似令牌计数裁剪文本，返回裁剪后的内容及是否发生截断。
def truncate_text_to_token_budget(text: str, token_budget: int) -> tuple[str, bool]:
    """Approximate-truncate text to fit within a token budget.

    The token count comes from LangChain's ``count_tokens_approximately``; the
    character cut is derived from that count instead of a fixed char-per-token
    ratio.
    """
    if token_budget <= 0:
        return "", bool(text)
    total_tokens = estimate_text_tokens(text)
    if total_tokens <= token_budget:
        return text, False
    keep_chars = max(1, int(len(text) * token_budget / total_tokens))
    candidate = text[:keep_chars]
    while keep_chars > 1 and estimate_text_tokens(candidate) > token_budget:
        keep_chars = max(1, keep_chars - max(1, keep_chars // 10))
        candidate = text[:keep_chars]
    return candidate.rstrip(), True
