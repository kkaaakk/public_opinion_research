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


def report_input(
    brief: ApprovedBrief,
    research: ManagerResult,
    artifacts: dict[str, dict],
    originals: dict[str, str],
    cfg: Configuration,
    *,
    concise: bool = False,
) -> tuple[str, int, set[str]]:
    """Fit the approved scope, linked specialist results and originals in priority order."""
    base = public_opinion_final_report_generation_prompt.format(
        brief=brief.markdown,
        organization_context=business_context(cfg),
    )
    if cfg.report_structure.strip():
        base += "\nOptional report guidance:\n" + cfg.report_structure.strip() + "\n"
    if concise:
        base += "\nThe prior response was truncated. Condense optional detail to finish the report.\n"
    base += "\nManager's final research conclusion:\n" + research.conclusion
    reports = {}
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
    for ref, original in originals.items():
        evidence.append(f"### {ref}\n{original}")
        # Only authorized originals supply URLs. Clipping the prompt does
        # not change the authority of an existing reference or source URL.
        sources.update(_urls(original))

    supplement = ("\n\nSupplied research and evidence:\n" + "\n\n".join(evidence)) if evidence else ""
    capacity = resolve_context_capacity(cfg.final_report_model, cfg.context_capacity_tokens)
    available = capacity - estimate_text_tokens(base) - 384
    # An output cap larger than the remaining window must leave room for
    # evidence. Reserve only the space it can use under the existing share.
    reserve = min(estimate_text_tokens(supplement), max(0, available // 4))
    output = min(cfg.final_report_model_max_tokens, available - reserve)
    if output <= 0:
        raise ModelOutputError("The report assignment does not fit the model context window")
    remaining = available - output
    if estimate_text_tokens(base + supplement) > capacity - output - 384:
        note = "\n\n[Excerpt limited by the model window.]"
        note_cost = estimate_text_tokens(note)
        if remaining >= note_cost:
            supplement, _ = truncate_text_to_token_budget(supplement, remaining - note_cost)
            supplement += note
        else:
            supplement = ""
    return base + supplement, output, sources


@DBOS.step(name="por.generate_report", preemptible=True)
async def _report_attempt(run_id, brief, research, config, concise, last):
    cfg = Configuration.from_runnable_config(config)
    artifacts, originals = await _load_research(run_id, research)
    prompt, output, sources = report_input(brief, research, artifacts, originals, cfg, concise=concise)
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
    concise = False
    for attempt in range(_REPORT_ATTEMPTS):
        result = await _report_attempt(
            run_id, brief, research, config, concise, attempt + 1 == _REPORT_ATTEMPTS,
        )
        status = result["status"]
        if status == "completed":
            return result["markdown"]
        if status == "truncated":
            concise = True
        elif status == "connection_error":
            await DBOS.sleep_async(1)
    raise AssertionError("The final report attempt must deliver Markdown or raise")
