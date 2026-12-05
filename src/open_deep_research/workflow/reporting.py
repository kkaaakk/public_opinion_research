"""Generate a bounded Markdown report from the committed research."""

import re

from dbos import DBOS

from open_deep_research.configuration import Configuration, business_context
from open_deep_research.llm.context import (
    estimate_text_tokens,
    resolve_context_capacity,
    truncate_text_to_token_budget,
)
from open_deep_research.llm.errors import is_model_connection_error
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

_REPORT_LENGTHS = ("2000–4000", "1200–2000", "600–1000")
_PROVIDER_RETRY_STATUS = {EMPTY_MODEL_OUTPUT: "empty", TRUNCATED_MODEL_OUTPUT: "truncated"}
_MAX_ORIGINALS = 4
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
    extracts = {}
    for ref in list(selected)[:_MAX_ORIGINALS]:
        role = producers[ref]
        saved = await load_memory(run_id, role, ref)
        if saved is not None and tool_result_reference(run_id, role, saved) == ref:
            extracts[ref] = saved["output"]
    return artifacts, extracts


def report_input(
    brief: ApprovedBrief,
    research: ManagerResult,
    artifacts: dict[str, dict],
    extracts: dict[str, str],
    cfg: Configuration,
    target_length: str,
) -> tuple[str, int, set[str]]:
    """Fit the Brief, conclusion, research and selected originals in the model window."""
    base = public_opinion_final_report_generation_prompt.format(
        brief=brief.markdown,
        organization_context=business_context(cfg),
        report_structure=cfg.report_structure,
        target_length=target_length,
    )
    base += "\nManager's final research conclusion:\n" + research.conclusion
    reports = {}
    allowed_refs = set(artifacts) | extracts.keys()
    for ref, artifact in artifacts.items():
        result = artifact["result"]
        refs = list(dict.fromkeys(
            item for item in result["evidence_refs"]
            if item in artifact["evidence_sources"] and item in allowed_refs
        ))
        body = (
            "Evidence references: " + (", ".join(refs) or "None")
            + "\nEvidence gaps:\n" + ("\n".join(result["evidence_gaps"]) or "None")
            + "\n\n" + result["report"]
        )
        reports.setdefault(body, []).append(ref)
    evidence = [(refs, body) for body, refs in reports.items()]
    evidence.extend(([ref], body) for ref, body in extracts.items())

    capacity = resolve_context_capacity(cfg.final_report_model, cfg.context_capacity_tokens)
    available = capacity - estimate_text_tokens(base) - 384
    reserve = min(max(0, available // 4), 256 * len(evidence))
    output = min(cfg.final_report_model_max_tokens, available - reserve)
    if output < 256:
        raise ModelOutputError("The report assignment does not fit the model context window")
    remaining = available - output
    blocks = []
    sources = references_in(base) & allowed_refs
    for index, (refs, content) in enumerate(evidence):
        header = f"### {', '.join(refs)}\n"
        limit = remaining // (len(evidence) - index) - estimate_text_tokens(header) - 24
        if limit < 1:
            break
        excerpt, clipped = truncate_text_to_token_budget(content, limit)
        block = header + excerpt + ("\n[Excerpt limited by the model window.]" if clipped else "")
        remaining -= estimate_text_tokens(block) + 8
        blocks.append(block)
        sources.update(references_in(block) & allowed_refs)
        if refs[0] in extracts:
            # A clipped URL and URLs in model-written analysis are unverified.
            sources.update(_urls(excerpt) & _urls(content))

    return base + "\n\nSupplied research and evidence:\n" + "\n\n".join(blocks), output, sources


@DBOS.step(name="por.generate_report", preemptible=True)
async def _report_attempt(run_id, brief, research, config, length, last):
    cfg = Configuration.from_runnable_config(config)
    artifacts, extracts = await _load_research(run_id, research)
    prompt, output, sources = report_input(brief, research, artifacts, extracts, cfg, length)
    try:
        markdown = (await generate_text(
            cfg.final_report_model,
            prompt,
            config=config,
            max_tokens=output,
            component="final_report",
        )).strip()
        if not markdown:
            raise ModelOutputError(EMPTY_MODEL_OUTPUT, retryable=True)
    except ModelOutputError as exc:
        if not last and exc.retryable and (status := _PROVIDER_RETRY_STATUS.get(str(exc))):
            return {"status": status}
        raise
    except Exception as exc:
        if not last and is_model_connection_error(exc):
            return {"status": "connection_error"}
        raise
    return {"status": "completed", "markdown": mark_unverified_citations(markdown, sources)}


async def generate_report(run_id, brief, research: ManagerResult, config):
    """Replay the committed attempt outcomes and keep generation bounded."""
    shortened = 0
    for attempt in range(len(_REPORT_LENGTHS)):
        result = await _report_attempt(
            run_id, brief, research, config, _REPORT_LENGTHS[shortened],
            attempt + 1 == len(_REPORT_LENGTHS),
        )
        status = result["status"]
        if status == "completed":
            return result["markdown"]
        if status == "truncated":
            shortened += 1
        elif status == "connection_error":
            await DBOS.sleep_async(1)
    raise AssertionError("The final report attempt must deliver Markdown or raise")
