"""Generate a bounded Markdown report from the committed research."""

import re

from dbos import DBOS

from open_deep_research.configuration import Configuration, business_context
from open_deep_research.llm.errors import (
    ModelInvocationError,
    is_model_connection_error,
)
from open_deep_research.llm.generation import (
    EMPTY_MODEL_OUTPUT,
    TRUNCATED_MODEL_OUTPUT,
    ModelOutputError,
    generate_text,
)
from open_deep_research.prompts import public_opinion_final_report_generation_prompt
from open_deep_research.public_opinion_agents.registry import PUBLIC_OPINION_AGENT_ORDER
from open_deep_research.runtime.agent_memory import (
    load_memory,
    references_in,
    research_result_reference,
    tool_result_reference,
)
from open_deep_research.state import ApprovedBrief, ManagerResult
from open_deep_research.workflow.execution import ExecutionControlError

_REPORT_ATTEMPTS = 3
_PROVIDER_RETRY_STATUS = {EMPTY_MODEL_OUTPUT: "empty", TRUNCATED_MODEL_OUTPUT: "truncated"}
_URL_PATTERN = r"""https?://(?:[^\s<>()\[\]"“”（）。，；、【】「」\x60]|\([^\s<>()]+\))+"""
_WEB_URL = re.compile(_URL_PATTERN, re.IGNORECASE)
_REFERENCE_PATTERN = r"\b(?:TOOL|RESEARCH|REPORT)_[A-Za-z0-9_-]+\b"
_CITATION = re.compile(
    r"\[([^\]\r\n]*)\]\(\s*<?(" + _URL_PATTERN + "|" + _REFERENCE_PATTERN
    + r")>?(?:[ \t]+[^)\r\n]+)?\s*\)|(" + _URL_PATTERN + "|" + _REFERENCE_PATTERN + ")",
    re.IGNORECASE,
)
_LINK_DEFINITION = re.compile(
    r"^ {0,3}(\[[^\]\r\n]+\]):[ \t]*<?(" + _URL_PATTERN + r")>?[^\r\n]*",
    re.IGNORECASE | re.MULTILINE,
)
_SOURCE_HEADING = re.compile(r"^--- SOURCE \d+: ([^\n]*) ---\n(?=(?:SOURCE|URL): )", re.MULTILINE)
_SOURCE_BODY = re.compile(r"^(EXCERPT|Retrieved page text|Search excerpt):\n", re.MULTILINE)
_SOURCE_COVERAGE = re.compile(
    r"(?:\n\nCoverage: [^\n]+|\n\[Additional matched sources omitted at the response limit\.\])\s*\Z"
)
_UNVERIFIED = "（来源未核实）"


def _urls(text: str) -> set[str]:
    return {match.group().rstrip(".,;") for match in _WEB_URL.finditer(text)}


def mark_unverified_citations(markdown: str, sources: set[str]) -> str:
    """Remove unsupported link destinations and mark unknown evidence IDs."""
    markdown = _LINK_DEFINITION.sub(
        lambda match: match.group() if match[2] in sources else match[1] + _UNVERIFIED,
        markdown,
    )

    def mark(match):
        if match[2] is not None:
            label = _CITATION.sub(mark, match[1])
            return match.group() if match[2] in sources and label == match[1] else label + _UNVERIFIED
        citation = match[3]
        bare = citation.rstrip(".,;")
        if bare in sources or citation in sources:
            return citation
        return _UNVERIFIED + citation[len(bare):]

    return _CITATION.sub(mark, markdown)


async def _load_research(run_id, research: ManagerResult):
    artifacts = {}
    producers = {}
    for ref in dict.fromkeys(research.research_refs):
        if not ref.startswith("RESEARCH_"):
            raise ExecutionControlError("Invalid committed research reference")
        saved = None
        for role in PUBLIC_OPINION_AGENT_ORDER:
            saved = await load_memory(run_id, role, ref)
            if saved is not None:
                break
        if saved is None or research_result_reference(run_id, role, saved) != ref:
            raise ExecutionControlError("Committed research result is unavailable")
        artifacts[ref] = saved
        for evidence in saved["result"]["evidence_refs"]:
            if evidence.startswith("TOOL_") and evidence in saved["evidence_sources"]:
                producers[evidence] = saved["evidence_sources"][evidence]

    preferred = sorted(references_in(research.conclusion) & producers.keys(), key=research.conclusion.find)
    selected = dict.fromkeys([*preferred, *producers])
    originals = {}
    for ref in selected:
        role = producers[ref]
        saved = await load_memory(run_id, role, ref)
        if saved is not None and tool_result_reference(run_id, role, saved) == ref:
            originals[ref] = saved["output"]
    return artifacts, originals


def _evidence_parts(original: str) -> list[tuple[str, str, str]]:
    """Read source passages from the RAG and web renderings, or keep opaque output whole."""
    if not original.startswith(("Local knowledge base results:\n", "Search results:\n")):
        return [("", original, "")]
    coverage = _SOURCE_COVERAGE.search(original)
    text = original[:coverage.start()] if coverage else original
    headings = list(_SOURCE_HEADING.finditer(text))
    if not headings:
        return [("", original, "")]
    parts = [("", text[:headings[0].start()].strip(), "")]
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        source, _, passage = text[heading.end():end].partition("\n")
        marker = _SOURCE_BODY.search(passage)
        if marker is None:
            return [("", original, "")]
        # Keep the source identifier and exact body together. Chunk IDs, page
        # locators, passage type and provenance belong to the original Ref.
        locator = "\n".join(filter(None, (
            heading[1], passage[:marker.start()].rstrip(), f"Passage type: {marker[1]}",
        )))
        parts.append((source, passage[marker.end():].rstrip("\n"), locator))
    if coverage:
        parts.append(("", coverage[0].strip(), ""))
    return parts


def _evidence_blocks(originals: dict[str, str], assignment: str) -> tuple[list[str], list[str]]:
    """Share identical passages while keeping each Ref and its source locators."""
    groups: dict[tuple[str, str], dict[str, dict[str, None]]] = {}
    for ref, original in originals.items():
        for source, body, locator in _evidence_parts(original):
            groups.setdefault((source, body), {}).setdefault(locator, {})[ref] = None

    core_refs, core_urls = references_in(assignment), _urls(assignment)
    core: list[str] = []
    supporting: list[str] = []
    for (source, body), locators in groups.items():
        refs = dict.fromkeys(ref for aliases in locators.values() for ref in aliases)
        details = [
            f"{', '.join(aliases)}\n{locator}" if len(locators) > 1 else locator
            for locator, aliases in locators.items() if locator
        ]
        block = "\n".join(filter(None, (
            f"### {', '.join(refs)}", source, *details, "Evidence text:" if source else "", body,
        )))
        destination = core if core_refs.intersection(refs) or core_urls.intersection(_urls(block)) else supporting
        destination.append(block)
    return core, supporting


def report_input(
    brief: ApprovedBrief,
    research: ManagerResult,
    artifacts: dict[str, dict],
    originals: dict[str, str],
    cfg: Configuration,
    *,
    concise: bool = False,
    context_retries: int = 0,
) -> tuple[str, set[str], bool]:
    """Assemble the complete assignment and deduplicated authorized evidence."""
    base = public_opinion_final_report_generation_prompt.format(
        brief=brief.markdown,
        organization_context=business_context(cfg),
    )
    if cfg.report_structure.strip():
        base += "\nOptional report guidance:\n" + cfg.report_structure.strip() + "\n"
    if concise:
        base += (
            "\nThe prior response was truncated. Condense optional detail and remove repeated "
            "analysis or examples. Cover every required question and finish the report.\n"
        )
    base += "\nManager's final research conclusion:\n" + research.conclusion
    reports: dict[str, list[str]] = {}
    sources = set(artifacts) | originals.keys()
    links = []
    for ref, artifact in artifacts.items():
        result = artifact["result"]
        refs = dict.fromkeys(
            item for item in result["evidence_refs"]
            if item in artifact["evidence_sources"] and item in sources
        )
        if refs:
            links.append(f"{ref}: {', '.join(refs)}")
        gaps = "\n".join(result["evidence_gaps"])
        body = f"Evidence gaps:\n{gaps}\n\n{result['report']}" if gaps else result["report"]
        reports.setdefault(body, []).append(ref)
    evidence = []
    if links:
        evidence.append("Evidence linked to specialist results:\n" + "\n".join(links))
    evidence.extend(f"### {', '.join(refs)}\n{body}" for body, refs in reports.items())
    for original in originals.values():
        sources.update(_urls(original))

    core, supporting = _evidence_blocks(originals, brief.markdown + "\n" + research.conclusion)
    if context_retries:
        # Preserve the Brief, all research results and evidence cited directly
        # in the assignment or conclusion. Reduce the remaining blocks in their
        # stable input order, only after a provider rejects the window.
        supporting = supporting[:len(supporting) // 2] if context_retries == 1 else []
        base += (
            "\nSome supporting source passages were omitted after a context limit. "
            "Keep the approved scope. Cite the supplied material for what it directly supports "
            "and identify gaps where it cannot substantiate a claim.\n"
        )
    evidence.extend(core)
    evidence.extend(supporting)
    supplement = ("\n\nSupplied research and evidence:\n" + "\n\n".join(evidence)) if evidence else ""
    return base + supplement, sources, bool(supporting)


@DBOS.step(name="por.generate_report", preemptible=True)
async def _report_attempt(run_id, brief, research, config, concise, context_retries, last):
    cfg = Configuration.from_runnable_config(config)
    artifacts, originals = await _load_research(run_id, research)
    prompt, sources, can_reduce = report_input(
        brief, research, artifacts, originals, cfg, concise=concise, context_retries=context_retries,
    )
    try:
        markdown = (await generate_text(
            cfg.final_report_model,
            prompt,
            config=config,
            max_tokens=cfg.final_report_model_max_tokens,
            component="final_report",
        )).strip()
        if not markdown:
            raise ModelOutputError(EMPTY_MODEL_OUTPUT, retryable=True)
    except ModelOutputError as exc:
        if not last and exc.retryable and (status := _PROVIDER_RETRY_STATUS.get(str(exc))):
            return {"status": status}
        raise
    except Exception as exc:
        if not last and can_reduce and isinstance(exc, ModelInvocationError) and exc.context_limit:
            return {"status": "context_limit"}
        if not last and is_model_connection_error(exc):
            return {"status": "connection_error"}
        raise
    return {"status": "completed", "markdown": mark_unverified_citations(markdown, sources)}


async def generate_report(run_id, brief, research: ManagerResult, config):
    """Replay the committed attempt outcomes and keep generation bounded."""
    concise = False
    context_retries = 0
    for attempt in range(_REPORT_ATTEMPTS):
        result = await _report_attempt(
            run_id, brief, research, config, concise, context_retries,
            attempt + 1 == _REPORT_ATTEMPTS,
        )
        status = result["status"]
        if status == "completed":
            return result["markdown"]
        if status == "truncated":
            concise = True
        elif status == "context_limit":
            context_retries += 1
        elif status == "connection_error":
            await DBOS.sleep_async(1)
    raise AssertionError("The final report attempt must deliver Markdown or raise")
