"""Public tools return source text with bounded coverage and no inference."""

import asyncio
from urllib.parse import urlsplit

from sdk_model_support import install_sequence

from open_deep_research.search import tavily


def test_search_round_robins_across_four_queries(monkeypatch):
    queries = ["q1", "q2", "q3", "q4"]

    async def search(requested, *, max_results, **kwargs):
        assert requested == queries and max_results == 4
        return [
            {"results": [
                {"url": f"https://example.test/{query}/{rank}", "content": f"Evidence {query}/{rank}"}
                for rank in range(1, 5)
            ]}
            for query in queries
        ]

    monkeypatch.setattr(tavily, "tavily_search_async", search)
    result = asyncio.run(tavily._tavily_search(queries))
    paths = [urlsplit(line.removeprefix("URL: ")).path for line in result.splitlines()
             if line.startswith("URL: ")]
    assert paths == [f"/{query}/{rank}" for rank in (1, 2) for query in queries]
    assert "8 additional sources were omitted" in result


def test_search_skips_duplicates_and_invalid_rows_before_yielding_a_query_turn(monkeypatch):
    async def search(*args, **kwargs):
        return [
            {"results": [
                {"url": "https://example.test/shared", "content": "Less complete preview."},
                *[
                    {"url": f"https://example.test/first/{i}", "content": f"First query result {i}."}
                    for i in range(2, 5)
                ],
            ]},
            {"results": [
                {"url": "https://example.test/shared?utm_source=s", "content": "Provider preview",
                 "raw_content": "A more complete source text. The second sentence must survive.",
                 "published_date": "2026-11-29"},
                {"url": "https://mirror.test/shared", "content": "A more complete source text.  The second sentence must survive."},
                {"url": "https://example.test/second/3", "content": "Second query result 3."},
                {"url": "https://example.test/second/4", "content": "Second query result 4."},
            ]},
            {"results": []},
            {"results": [
                {"url": "file://example.test/invalid", "content": "Invalid source."},
                {"url": "https://example.test/empty", "title": "Title only"},
                {"url": "https://example.test/fourth/3", "content": "Fourth query result 3."},
                {"url": "https://example.test/fourth/4", "content": "Fourth query result 4."},
            ]},
        ]

    monkeypatch.setattr(tavily, "tavily_search_async", search)
    result = asyncio.run(tavily._tavily_search(["first", "second", "third", "fourth"]))
    paths = [urlsplit(line.removeprefix("URL: ")).path for line in result.splitlines()
             if line.startswith("URL: ")]
    assert paths == [
        "/shared", "/second/3", "/fourth/3", "/first/2", "/second/4", "/fourth/4",
        "/first/3", "/first/4",
    ]
    assert result.count("The second sentence must survive.") == 1
    assert "Published: 2026-11-29" in result and "Less complete preview." not in result
    assert "mirror.test" not in result and "Invalid source." not in result
    assert "additional sources were omitted" not in result


def test_single_web_source_preserves_original_text_up_to_its_own_limit(monkeypatch):
    async def search(*args, **kwargs):
        return [{"results": [{"url": "https://example.test/long", "raw_content": "原" * 7000}]}]

    monkeypatch.setattr(tavily, "tavily_search_async", search)
    result = asyncio.run(tavily._tavily_search(["one query"]))
    body, marker, _ = result.split("Retrieved page text:\n", 1)[1].partition("\n[TRUNCATED:")
    assert body == "原" * 6000 and marker


def test_search_preserves_original_web_text_and_deduplicates_results(monkeypatch):
    requests = install_sequence(monkeypatch)
    expected = "公告原文：该批次召回自 2026 年 11 月 29 日开始。"
    page = (
        "<html><body><nav>Home | Subscribe</nav>"
        f"<article><p>{expected}</p><div class='advertisement'>Sign up for offers</div>"
        "<p>以登记记录为准。</p></article><footer>Quick links</footer></body></html>"
    )

    async def search(queries, **kwargs):
        assert queries == ["recall", "official notice"]
        assert kwargs["include_raw_content"] == "markdown"
        assert kwargs["max_results"] == 4
        return [
            {"results": [
                {"url": "https://example.test/recall", "content": "short preview"},
                {"url": "https://example.test/alert", "content": "A second original excerpt.",
                 "title": "Other notice"},
            ]},
            {"results": [
                {"url": "https://example.test/recall?utm_source=feed", "title": "Recall",
                 "raw_content": page, "published_date": "2026-11-29", "author": "Authority",
                 "score": 0.9, "query": "off-topic metadata"},
                {"url": "https://mirror.test/recall", "raw_content": page},
                {"url": "https://example.test/no-evidence", "content": ""},
            ]},
        ]

    monkeypatch.setattr(tavily, "tavily_search_async", search)
    result = asyncio.run(tavily._tavily_search(["recall", "recall", "official notice"]))
    assert result.count("--- SOURCE") == 2
    assert result.count(expected) == 1
    assert "以登记记录为准。" in result and "A second original excerpt." in result
    assert "Published: 2026-11-29" in result and "Author: Authority" in result
    assert "https://example.test/recall" in result and "Search excerpt:" in result
    assert "Retrieved page text:" in result
    assert all(noise not in result for noise in (
        "Subscribe", "Sign up for offers", "Quick links", "short preview",
        "off-topic metadata", "mirror.test", "no-evidence",
    ))
    assert not requests


def test_search_bounds_queries_results_and_visible_text(monkeypatch):
    called = []

    async def search(queries, max_results, **kwargs):
        called.append((queries, max_results))
        return [{"results": [
            {"url": f"https://example.test/{i}", "raw_content": f"Original source {i}\n" + "原文" * 5000}
            for i in range(15)
        ]}]

    monkeypatch.setattr(tavily, "tavily_search_async", search)
    result = asyncio.run(tavily._tavily_search([str(i) for i in range(7)], max_results=80))
    assert called == [(["0", "1", "2", "3"], 5)]
    assert result.count("[TRUNCATED:") == result.count("Retrieved page text:") == 8
    assert all(f"https://example.test/{i}\n" in result for i in range(8))
    assert "7 additional sources" in result and "3 extra queries" in result
    assert len(result) <= tavily.MAX_WEB_SEARCH_OUTPUT_CHARS


def test_empty_web_sources_are_not_evidence(monkeypatch):
    async def search(*args, **kwargs):
        return [{"results": [{"url": "https://example.test", "title": "Metadata only"}]}]

    monkeypatch.setattr(tavily, "tavily_search_async", search)
    assert asyncio.run(tavily._tavily_search(["empty"])).startswith("No valid search results")
