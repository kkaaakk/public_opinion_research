"""Environment loading and the DeepSeek chat model used by every experiment."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from langchain_openai import ChatOpenAI

SPIKE_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]

# Reuse the repository credentials without importing any production runtime code.
load_dotenv(REPO_ROOT / ".env")
load_dotenv(SPIKE_ROOT / ".env", override=False)

MODEL_NAME = os.getenv("SPIKE_DEEPSEEK_MODEL", "deepseek-flash")
BASE_URL = os.getenv("DEEPSEEK_API_BASE", "https://api.deepseek.com")


def require_api_key() -> str:
    api_key = os.getenv("DEEPSEEK_API_KEY")
    if not api_key:
        raise RuntimeError(
            "DEEPSEEK_API_KEY is not set. Put it in the repository .env or in "
            "spikes/deepagents/.env."
        )
    return api_key


def create_model(
    *,
    model: str | None = None,
    temperature: float = 0.0,
    max_tokens: int = 4096,
    **kwargs,
):
    """Create the OpenAI-compatible DeepSeek chat model used by this spike."""

    return ChatOpenAI(
        model=model or MODEL_NAME,
        api_key=require_api_key(),
        base_url=BASE_URL,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout=180,
        max_retries=2,
        **kwargs,
    )


def runtime_versions() -> dict[str, str]:
    import sys
    from importlib.metadata import version

    return {
        "python": sys.version.split()[0],
        "deepagents": version("deepagents"),
        "langchain": version("langchain"),
        "langchain_core": version("langchain-core"),
        "langchain_openai": version("langchain-openai"),
        "langgraph": version("langgraph"),
        "model": MODEL_NAME,
        "base_url": BASE_URL,
    }
