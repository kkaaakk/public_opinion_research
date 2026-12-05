"""Return original Tavily evidence through the existing web search tool."""

import asyncio
import os
import re
from collections import deque
from html.parser import HTMLParser
from typing import Annotated, Literal
from urllib.parse import parse_qsl, urlsplit

from agents.tool_context import ToolContext
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import InjectedToolArg, tool
from pydantic import Field
from tavily import AsyncTavilyClient

from open_deep_research.tools import business_tool

TAVILY_SEARCH_DESCRIPTION = (
    "Search the public web for official sources, recent events and other facts. "
    "Returns original source text or search excerpts with URLs."
)
MAX_WEB_SOURCE_OUTPUT_CHARS = 6_000
MAX_WEB_SEARCH_OUTPUT_CHARS = 24_000
MAX_SEARCH_QUERIES_PER_CALL = 4
_MAX_SOURCES = 8
_MAX_RESULTS_PER_QUERY = 5
_TRUNCATED = "\n[TRUNCATED: source text exceeded the output limit.]"


class _PageText(HTMLParser):
    """Extract visible text from HTML results and omit common page furniture."""

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self.omitted: list[str] = []

    def handle_starttag(self, tag, attrs):
        if self.omitted:
            if tag == self.omitted[-1]:
                self.omitted.append(tag)
            return
        furniture = " ".join(
            value or "" for name, value in attrs if name in {"class", "id", "role"}
        )
        if tag in {"head", "nav", "footer", "aside", "script", "style", "form", "noscript", "svg"} or (
            tag in {"div", "section", "iframe"} and re.search(
                r"(?i)(?<!\w)(?:ad|ads|advertisement|advertising|cookie-banner|sidebar|navigation)(?!\w)",
                furniture,
            )
        ):
            self.omitted.append(tag)
        elif tag in {"br", "div", "li", "p", "tr", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.omitted:
            if tag == self.omitted[-1]:
                self.omitted.pop()
        elif tag in {"div", "li", "p", "tr", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.omitted:
            self.parts.append(data)


def _source_text(value: str | None) -> str:
    content = str(value or "").strip()
    if re.search(r"(?i)<(?:!doctype html|(?:html|nav|main|article|div|p|body|script|section)\b)", content):
        parser = _PageText()
        parser.feed(content)
        parser.close()
        content = "\n".join(line.strip() for line in "".join(parser.parts).splitlines() if line.strip())
    return content


def _url_key(url: str) -> tuple | None:
    if len(url) > 1000 or any(char.isspace() for char in url):
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            return None
    except ValueError:
        return None
    params = tuple(sorted(
        (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.casefold().startswith("utm_") and key.casefold() not in {"gclid", "fbclid"}
    ))
    return parts.netloc.lower(), parts.path or "/", params


def _attribute(value, limit):
    return " ".join(str(value or "").split())[:limit]


async def _tavily_search(
    queries: list[str],
    max_results: Annotated[int, InjectedToolArg] = 4,
    topic: Annotated[Literal["general", "news", "finance"], InjectedToolArg] = "general",
    config: RunnableConfig = None,
) -> str:
    """Fetch bounded original page text and preserve each source URL."""
    distinct_queries = list(dict.fromkeys(query.strip() for query in queries if query.strip()))
    if not distinct_queries:
        return "No valid search results: provide a nonempty query."
    responses = await tavily_search_async(
        distinct_queries[:MAX_SEARCH_QUERIES_PER_CALL],
        max_results=max(1, min(max_results, _MAX_RESULTS_PER_QUERY)),
        topic=topic,
        include_raw_content="markdown",
        config=config,
    )
    pages = {}
    ranked_queries = deque()
    for response in responses:
        ranked_urls = []
        for result in response.get("results", []):
            url = str(result.get("url") or "").strip()
            key = _url_key(url)
            if key is None:
                continue
            raw = _source_text(result.get("raw_content"))
            body = raw or _source_text(result.get("content"))
            if not body:
                continue
            ranked_urls.append(key)
            previous = pages.get(key)
            if previous is None or (bool(raw), len(body)) > (previous[2], len(previous[1])):
                pages[key] = (url, body, bool(raw), result)
        if ranked_urls:
            ranked_queries.append(iter(ranked_urls))

    if not pages:
        return "No valid search results with source text were returned for these queries."

    # Resolve each URL to its best copy before giving every query a turn.
    identities = {key: " ".join(page[1].split()) for key, page in pages.items()}
    entries, seen = [], set()
    while ranked_queries and len(entries) < _MAX_SOURCES:
        candidates = ranked_queries.popleft()
        for key in candidates:
            identity = identities[key]
            if identity in seen:
                continue
            seen.add(identity)
            entries.append(pages[key])
            ranked_queries.append(candidates)
            break

    notes = []
    if len(distinct_queries) > MAX_SEARCH_QUERIES_PER_CALL:
        notes.append(f"{len(distinct_queries) - MAX_SEARCH_QUERIES_PER_CALL} extra queries were not executed.")
    omitted = len(set(identities.values())) - len(entries)
    if omitted:
        notes.append(f"{omitted} additional sources were omitted at the source limit.")
    coverage = "\n\nCoverage: " + " ".join(notes) if notes else ""
    output = "Search results:"
    share = (MAX_WEB_SEARCH_OUTPUT_CHARS - len(output) - len(coverage)) // len(entries)
    for index, (url, body, is_page, result) in enumerate(entries, 1):
        label = "Retrieved page text" if is_page else "Search excerpt"
        header = f"\n\n--- SOURCE {index}: {_attribute(result.get('title'), 200)} ---\nURL: {url}\n"
        if published := _attribute(result.get("published_date"), 80):
            header += f"Published: {published}\n"
        if author := _attribute(result.get("author"), 160):
            header += f"Author: {author}\n"
        header += f"{label}:\n"
        budget = min(MAX_WEB_SOURCE_OUTPUT_CHARS, share - len(header) - len(_TRUNCATED))
        output += header + (body if len(body) <= budget else body[:budget].rstrip() + _TRUNCATED)
    return output + coverage


@business_tool(domain="web_search", description_override=TAVILY_SEARCH_DESCRIPTION)
async def web_search(
    context: ToolContext,
    queries: list[str],
    max_results: Annotated[int, Field(ge=1, le=5)] = 4,
) -> str:
    config = context.context.tool_executor.runtime_config
    return await _tavily_search(queries, max_results=max_results, config=config)


# Direct LangChain callers keep their existing tool name and injection contract.
tavily_search = tool("tavily_search", _tavily_search, description=TAVILY_SEARCH_DESCRIPTION)


async def tavily_search_async(
    search_queries,
    max_results: int = 5,
    topic: Literal["general", "news", "finance"] = "general",
    include_raw_content: bool | Literal["markdown", "text"] = True,
    config: RunnableConfig = None,
):
    """Execute several Tavily searches concurrently."""
    client = AsyncTavilyClient(api_key=get_tavily_api_key(config))
    return await asyncio.gather(*[
        client.search(query, max_results=max_results, include_raw_content=include_raw_content, topic=topic)
        for query in search_queries
    ])


def get_tavily_api_key(config: RunnableConfig):
    """Get the Tavily credential via the existing environment/config routing."""
    if os.getenv("GET_API_KEYS_FROM_CONFIG", "false").lower() == "true":
        return (config or {}).get("configurable", {}).get("apiKeys", {}).get("TAVILY_API_KEY")
    return os.getenv("TAVILY_API_KEY")
