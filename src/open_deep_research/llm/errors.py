# 统一识别不同模型供应商返回的令牌或上下文超限异常。
"""Provider-specific context limit detection."""

import httpx
from openai import APIConnectionError


class ModelInvocationError(RuntimeError):
    """Safe replay classification for a completed, failed provider attempt."""

    def __init__(self, error_type, *, context_limit=False):
        super().__init__("Model context window exceeded" if context_limit else error_type)
        self.error_type = error_type
        self.context_limit = context_limit


def is_model_connection_error(error: BaseException) -> bool:
    """Recognize transport failures through the normal model exception wrappers."""
    from open_deep_research.workflow.execution import (
        error_chain,
        is_execution_control_failure,
    )

    return not is_execution_control_failure(error) and any(
        isinstance(cause, (
            APIConnectionError, ConnectionError, httpx.NetworkError,
            httpx.TimeoutException, httpx.RemoteProtocolError,
        ))
        for cause in error_chain(error)
    )


# 结合模型名称和异常信息判断是否超出上下文限制。
def is_token_limit_exceeded(exception: Exception, model_name: str = None) -> bool:
    """Determine if an exception indicates a token/context limit was exceeded.

    Args:
        exception: The exception to analyze
        model_name: Optional model name to optimize provider detection

    Returns:
        True if the exception indicates a token limit was exceeded, False otherwise
    """
    if isinstance(exception, ModelInvocationError):
        return exception.context_limit
    error_str = str(exception).lower()

    # Compatible endpoints now raise OpenAI SDK errors for every provider.
    if _check_openai_token_limit(exception, error_str):
        return True
    provider = str(model_name or "").lower().partition(":")[0]
    if provider == "anthropic":
        return _check_anthropic_token_limit(exception, error_str)
    if provider in {"gemini", "google", "google_genai"}:
        return _check_gemini_token_limit(exception, error_str)
    return provider != "openai" and (
        _check_anthropic_token_limit(exception, error_str)
        or _check_gemini_token_limit(exception, error_str)
    )


# 识别 OpenAI 异常类型及错误文本中的上下文超限信号。
def _check_openai_token_limit(exception: Exception, error_str: str) -> bool:
    """Check if exception indicates OpenAI token limit exceeded."""
    # Analyze exception metadata
    exception_type = str(type(exception))
    class_name = exception.__class__.__name__
    module_name = getattr(exception.__class__, "__module__", "")

    # Check if this is an OpenAI exception
    is_openai_exception = (
        "openai" in exception_type.lower() or "openai" in module_name.lower()
    )

    # Check for typical OpenAI token limit error types
    is_request_error = class_name in ["BadRequestError", "InvalidRequestError"]

    if is_openai_exception and is_request_error:
        # Look for token-related keywords in error message
        token_keywords = (
            "context length",
            "context window",
            "context limit",
            "prompt is too long",
            "input token count exceeds",
            "input token limit",
            "maximum input length",
        )
        if any(keyword in error_str for keyword in token_keywords):
            return True

    # Check for specific OpenAI error codes
    return getattr(exception, "code", None) == "context_length_exceeded"


# 识别 Anthropic 返回的输入过长和令牌上限错误。
def _check_anthropic_token_limit(exception: Exception, error_str: str) -> bool:
    """Check if exception indicates Anthropic token limit exceeded."""
    # Analyze exception metadata
    exception_type = str(type(exception))
    class_name = exception.__class__.__name__
    module_name = getattr(exception.__class__, "__module__", "")

    # Check if this is an Anthropic exception
    is_anthropic_exception = (
        "anthropic" in exception_type.lower() or "anthropic" in module_name.lower()
    )

    # Check for Anthropic-specific error patterns
    is_bad_request = class_name == "BadRequestError"

    if is_anthropic_exception and is_bad_request:
        # Anthropic uses specific error messages for token limits
        if "prompt is too long" in error_str:
            return True

    return False


# 识别 Google/Gemini 返回的上下文长度或令牌限制错误。
def _check_gemini_token_limit(exception: Exception, error_str: str) -> bool:
    """Check if exception indicates Google/Gemini token limit exceeded."""
    # Analyze exception metadata
    exception_type = str(type(exception))
    class_name = exception.__class__.__name__
    module_name = getattr(exception.__class__, "__module__", "")

    # Check if this is a Google/Gemini exception
    is_google_exception = (
        "google" in exception_type.lower() or "google" in module_name.lower()
    )

    # Check for Google-specific resource exhaustion errors
    is_resource_exhausted = class_name in [
        "ResourceExhausted",
        "GoogleGenerativeAIFetchError",
    ]

    if is_google_exception and is_resource_exhausted:
        return True

    # Check for specific Google API resource exhaustion patterns
    if "google.api_core.exceptions.resourceexhausted" in exception_type.lower():
        return True

    return False


# NOTE: This may be out of date or not applicable to your models. Please update this as needed.
