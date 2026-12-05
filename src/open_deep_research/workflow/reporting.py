"""Generate and validate the durable Markdown report from committed research."""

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
    TRUNCATED_MODEL_OUTPUT,
    ModelOutputError,
    generate_text,
)
from open_deep_research.prompts import public_opinion_final_report_generation_prompt
from open_deep_research.runtime.agent_memory import (
    load_memory,
    references_in,
    tool_result_reference,
)
from open_deep_research.state import ApprovedBrief, ResearchArtifact, ReviewedResearch
from open_deep_research.workflow.execution import ExecutionControlError

_REPORT_LENGTHS = ("2000–4000", "1200–2000", "600–1000")
_MAX_ORIGINALS = 4
_WEB_URL = re.compile(r"""https?://[^\s<>\[\]"“”]+""", re.IGNORECASE)
_FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})(.*)$")


def _urls(text: str) -> set[str]:
    return {match.group().rstrip(").,;，。；") for match in _WEB_URL.finditer(text)}


def validate_report(
    markdown: str, sources: set[str] | None = None, *, require_citation: bool = False
) -> None:
    """Check the Markdown body and the locators that can be matched mechanically."""
    lines = []
    fence = ""
    for line in markdown.strip().splitlines():
        marker = _FENCE.match(line)
        if marker:
            token, rest = marker.groups()
            if not fence:
                fence = token
                continue
            if token.startswith(fence) and not rest.strip():
                fence = ""
                continue
        if not fence:
            lines.append(line)
    body = "\n".join(lines).strip()
    if fence or not markdown.lstrip().startswith("# "):
        raise ModelOutputError("Final report needs a Markdown title and closed code fences")
    sections = re.split(r"(?m)^#{1,6}[ \t]+\S[^\n]*$", body)[1:]
    if sum(bool(section.strip()) for section in sections) < 2:
        raise ModelOutputError("Final report is missing substantive Markdown sections")

    if sources is not None:
        cited = _urls(body) | references_in(body)
        if cited - sources:
            raise ModelOutputError("Final report contains an unknown source reference")
        if require_citation and not cited:
            raise ModelOutputError("Final report is missing a source reference")


async def _load_research(run_id, research):
    review = ReviewedResearch.model_validate(research["review"])
    artifacts = []
    for ref in research["artifacts"]:
        saved = await load_memory(run_id, ref["role"], ref["id"])
        if saved is None or saved["id"] != ref["id"] or saved["role"] != ref["role"]:
            raise ExecutionControlError("Committed research artifact is unavailable")
        artifacts.append(ResearchArtifact.model_validate(saved))

    producers = {ref: item.role for item in artifacts for ref in item.tool_refs}
    cited = dict.fromkeys(
        ref for entry in review.conclusion.key_evidence
        for ref in sorted(references_in(entry))
        if ref in producers
    )
    extracts = {}
    for ref in list(cited)[:_MAX_ORIGINALS]:
        role = producers[ref]
        saved = await load_memory(run_id, role, ref)
        if saved is None or tool_result_reference(run_id, role, saved) != ref:
            raise ExecutionControlError("Committed evidence reference is unavailable")
        extracts[ref] = saved["output"]
    return review, artifacts, extracts


def report_input(
    brief: ApprovedBrief,
    review: ReviewedResearch,
    artifacts: list[ResearchArtifact],
    extracts: dict[str, str],
    cfg: Configuration,
    target_length: str,
) -> tuple[str, int, set[str], bool]:
    """Fit the Brief, final conclusion, distinct reports, and selected originals."""
    base = public_opinion_final_report_generation_prompt.format(
        brief=brief.markdown,
        organization_context=business_context(cfg),
        report_structure=cfg.report_structure,
        target_length=target_length,
    )
    base += "\nManager's final research conclusion:\n" + review.conclusion.model_dump_json()

    reports = {}
    for artifact in artifacts:
        content = artifact.result.report.strip()
        # Identical write-ups share a block and keep all their research IDs.
        reports.setdefault(content, []).append(artifact)

    evidence = [
        (
            ", ".join(f"{item.role} {item.id}" for item in group),
            content,
            any(item.evidence_collected for item in group),
        )
        for content, group in reports.items()
    ]
    evidence.extend((ref, content, True) for ref, content in extracts.items())
    evidence.sort(key=lambda entry: not entry[2])

    capacity = resolve_context_capacity(cfg.final_report_model, cfg.context_capacity_tokens)
    fixed = estimate_text_tokens(base) + 384
    output = min(cfg.final_report_model_max_tokens, capacity - fixed - 256 * len(evidence))
    if output < 256:
        raise ModelOutputError("The report assignment does not fit the model context window")
    remaining = capacity - fixed - output
    blocks = []
    for index, (label, content, _) in enumerate(evidence):
        header = f"### {label}\n"
        limit = min(2800, remaining // (len(evidence) - index) - estimate_text_tokens(header) - 24)
        if limit < 1:
            break
        excerpt, clipped = truncate_text_to_token_budget(content, limit)
        if clipped:
            excerpt += "\n[Evidence excerpt bounded for this request.]"
        block = header + excerpt
        remaining -= estimate_text_tokens(block) + 8
        blocks.append(block)

    prompt = base + "\n\nSupplied research and evidence:\n" + "\n\n".join(blocks)
    allowed_ids = {item.id for item in artifacts} | {ref for item in artifacts for ref in item.tool_refs}
    sources = _urls(prompt) | (references_in(prompt) & allowed_ids)
    # A successful search can still leave the target claim unverified.
    requires_citation = bool(
        sources and (review.conclusion.confirmed_findings or review.conclusion.key_evidence)
    )
    return prompt, output, sources, requires_citation


@DBOS.step(name="por.generate_report", preemptible=True)
async def _report_attempt(run_id, brief, research, config, length, last):
    cfg = Configuration.from_runnable_config(config)
    review, artifacts, extracts = await _load_research(run_id, research)
    prompt, output, sources, citations_required = report_input(
        brief, review, artifacts, extracts, cfg, length
    )
    try:
        markdown = (await generate_text(
            cfg.final_report_model,
            prompt,
            config=config,
            max_tokens=output,
            component="final_report",
        )).strip()
    except Exception as exc:
        if last:
            raise
        if isinstance(exc, ModelOutputError) and str(exc) == TRUNCATED_MODEL_OUTPUT:
            return {"status": "truncated"}
        if is_model_connection_error(exc):
            return {"status": "connection_error"}
        raise
    validate_report(markdown, sources, require_citation=citations_required)
    return {"status": "completed", "markdown": markdown}


async def generate_report(run_id, brief, research, config):
    """Replay prior receipts and shorten the next draft whenever output was cut off."""
    shortened = 0
    for attempt in range(len(_REPORT_LENGTHS)):
        result = await _report_attempt(
            run_id, brief, research, config, _REPORT_LENGTHS[shortened],
            attempt + 1 == len(_REPORT_LENGTHS),
        )
        if result["status"] == "completed":
            return result["markdown"]
        if result["status"] == "truncated":
            shortened += 1
        else:
            await DBOS.sleep_async(1)
    raise AssertionError("The final report attempt must return valid Markdown or raise")
