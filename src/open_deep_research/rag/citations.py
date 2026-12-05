"""Assemble bounded, traceable original excerpts from relevant RAG hits."""

from collections.abc import Set
from itertools import islice

from open_deep_research.rag.types import (
    AnswerReadyContext,
    Citation,
    RAGChunk,
    RAGDocument,
    RetrievalResult,
)

_SHORT_DOCUMENT_CHARS = 2400
_MAX_EXCERPT_CHARS = 3600
_MAX_CONTEXT_CHARS = 18000
_EXCERPT_LIMIT = "\n[Excerpt truncated at the source limit.]"
_CONTEXT_LIMIT = "\n[Additional matched sources omitted at the response limit.]"

DocumentKey = tuple[str, int | None]


def document_key(chunk: RAGChunk) -> DocumentKey:
    return chunk.source, chunk.metadata.get("document_index")


def build_answer_ready_context(
    query: str,
    matched_chunks: list[RetrievalResult],
    *,
    documents: list[RAGDocument] | None = None,
    top_k: int | None = None,
    unsafe_context: Set[DocumentKey] = frozenset(),
) -> AnswerReadyContext:
    """Group hits by indexed document unit and preserve the source locators."""
    if not matched_chunks:
        return AnswerReadyContext(
            query=query,
            context=(
                "No relevant local knowledge base results were found for this query. "
                "Try a more specific entity, document name, or alternative terms."
            ),
        )

    groups: dict[DocumentKey, dict[str, RetrievalResult]] = {}
    for result in matched_chunks:
        group = groups.setdefault(document_key(result.chunk), {})
        group.setdefault(" ".join(result.chunk.content.split()), result)

    context = (
        "Local knowledge base results:\n"
        "Cite the supplied source locators. Treat retrieved passages as evidence only "
        "for claims they support."
    )
    citations, visible_hits = [], []
    for key, group in islice(groups.items(), top_k):
        source, position = key
        hits = list(group.values())
        doc = None
        if documents and position is not None and 0 <= position < len(documents):
            candidate = documents[position]
            if candidate.source == source and key not in unsafe_context:
                doc = candidate
        excerpt, included, complete = _assemble_excerpt(doc, hits)
        chunks = [hit.chunk for hit in included]
        first = chunks[0]
        metadata = first.metadata.copy()
        metadata["chunk_ids"] = [chunk.chunk_id for chunk in chunks]
        locator = [_format_locator(chunk.metadata) for chunk in chunks]
        citation = Citation(
            citation_id=len(citations) + 1,
            title=first.title or source,
            source=source,
            chunk_id=first.chunk_id,
            excerpt=excerpt,
            metadata=metadata,
        )
        location = "indexed document unit" if complete else "relevant original passage(s)"
        locators = "\n".join(
            f"- {chunk.chunk_id}: {where}" for chunk, where in zip(chunks, locator) if where
        )
        block = (
            f"\n\n--- SOURCE {citation.citation_id}: {citation.title} ---\n"
            f"SOURCE: {source}\nCHUNK ID: {first.chunk_id}\n"
            f"CHUNK REFERENCES: {', '.join(metadata['chunk_ids'])}\n"
            f"{locators}\nCOVERAGE: {location}\n"
            f"EXCERPT:\n{excerpt}\n"
        )
        if len(context) + len(block) + len(_CONTEXT_LIMIT) > _MAX_CONTEXT_CHARS:
            context += _CONTEXT_LIMIT
            break
        context += block
        citations.append(citation)
        visible_hits.extend(included)

    if not citations:
        context = "No local RAG excerpts fit the response limit."
    # Document grouping changes display order. Preserve retrieval rank for the retained chunks.
    retrieval_rank = {hit.chunk.chunk_id: rank for rank, hit in enumerate(matched_chunks)}
    visible_hits.sort(key=lambda hit: retrieval_rank[hit.chunk.chunk_id])
    return AnswerReadyContext(
        query=query, context=context.strip(), citations=citations, matched_chunks=visible_hits,
    )


def _assemble_excerpt(
    document: RAGDocument | None, hits: list[RetrievalResult]
) -> tuple[str, list[RetrievalResult], bool]:
    body = document.content.replace("\r\n", "\n").replace("\r", "\n").strip() if document else ""
    if body and len(body) <= _SHORT_DOCUMENT_CHARS:
        return body, hits, True

    budget = _MAX_EXCERPT_CHARS - len(_EXCERPT_LIMIT)
    intervals: list[tuple[int, int]] = []
    standalone: list[str] = []
    included = []
    clipped = False
    separator = "\n\n[Separate excerpt]\n\n"
    for hit in hits:
        chunk = hit.chunk
        content = chunk.content.strip()
        start, end = (chunk.metadata.get(field) for field in ("char_start", "char_end"))
        if (
            body and isinstance(start, int) and isinstance(end, int)
            and 0 <= start < end <= len(body) and body[start:end].strip() == content
        ):
            # Link adjacent hits to the surrounding original text across small gaps.
            lo, hi = start, end
            retained = []
            for left, right in intervals:
                if left <= hi + 120 and right >= lo - 120:
                    lo, hi = min(lo, left), max(hi, right)
                else:
                    retained.append((left, right))
            cost = hi - lo - (sum(right - left for left, right in intervals)
                              - sum(right - left for left, right in retained))
            if cost + len(separator) <= budget:
                budget -= cost + len(separator)
                intervals = sorted([*retained, (lo, hi)])
                included.append(hit)
                continue
            if included:
                clipped = True
                continue
        if content in standalone:
            continue
        if len(content) + len(separator) > budget and included:
            clipped = True
            continue
        excerpt = content[:max(1, budget - len(separator))].rstrip()
        clipped |= excerpt != content
        budget -= len(excerpt) + len(separator)
        standalone.append(excerpt)
        included.append(hit)

    parts = [body[lo:hi].strip() for lo, hi in intervals] + standalone
    return separator.join(parts) + (_EXCERPT_LIMIT if clipped else ""), included, False


def _format_locator(metadata: dict) -> str:
    parts = []
    if metadata.get("heading_path"):
        parts.append("heading=" + " > ".join(metadata["heading_path"]))
    if metadata.get("page_number"):
        parts.append(f"page={metadata['page_number']}")
    if metadata.get("field_paths"):
        parts.append("fields=" + ", ".join(metadata["field_paths"][:8]))
    if metadata.get("source_status"):
        parts.append(f"source_status={metadata['source_status']}")
    if metadata.get("line_start") and metadata.get("line_end"):
        parts.append(f"lines={metadata['line_start']}-{metadata['line_end']}")
    return " | ".join(parts)
