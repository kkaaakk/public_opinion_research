"""The standalone Tavily export keeps retrieval independent of model routing."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sdk_model_support import install_sequence

from open_deep_research.search import tavily as utils


def test_direct_tavily_returns_verbatim_text_without_model_routing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 返回固定网页来源与正文，隔离实际 Tavily 请求。
    async def fake_search(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return [
            {
                "query": "q",
                "results": [
                    {
                        "url": "https://example.test",
                        "title": "Example",
                        "content": "snippet",
                        "raw_content": "page body",
                    }
                ],
            }
        ]

    monkeypatch.setattr(utils, "tavily_search_async", fake_search)
    requests = install_sequence(monkeypatch)
    output = asyncio.run(utils.tavily_search.coroutine(
        ["q"],
        config={
            "configurable": {
                "rolling_compaction_model": "volcengine:doubao-seed-2-0-mini-260428"
            }
        },
    ))
    assert output.endswith("Retrieved page text:\npage body")
    assert "https://example.test" in output and not requests
