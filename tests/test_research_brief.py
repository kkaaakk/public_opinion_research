"""New Plan/Brief/report contracts through real structured-output and budget paths."""

import asyncio
import json
from copy import deepcopy

import pytest
from budget_support import observe_model_usage
from langchain_core.messages import HumanMessage
from pydantic import ValidationError
from sdk_model_support import Reply, context_limit_error, install_sequence

from open_deep_research.llm.errors import ModelInvocationError
from open_deep_research.workflow import intake
from open_deep_research.workflow.brief import (
    PlanDecision,
    PlanQuestion,
    brief_metadata,
    validate_answers,
    validate_brief,
)

BRIEF = "# Brand recall research\n\n## Objective\nEstablish reliable recall facts.\n\n## Scope\nBrand, last 30 days, geography unspecified.\n\n## Core questions\nWhat happened and which sources support it?\n\n## Constraints\nDistinguish allegations from facts; cite sources.\n\n## Completion criteria\nAnswer the question or explain missing evidence; match risk and strategy."
CFG = {
    "configurable": {
        "research_model": "openai:gpt-4.1",
        "final_report_model": "openai:gpt-4.1",
        "max_structured_output_retries": 1,
        "max_model_calls": 20,
        "plan_model_max_tokens": 3100,
        "brief_revision_model_max_tokens": 3500,
    }
}


def ready(brief=BRIEF):
    return dict(action="ready", questions=[], brief_md=brief)


def ask():
    return dict(
        action="ask_user",
        brief_md="",
        questions=[
            dict(id="brand", text="Which brand?", kind="single", options=["A", "B"])
        ],
    )


@pytest.mark.parametrize("decision", [ready(), ask()])
def test_one_plan_model_request_and_actual_usage(monkeypatch, decision):
    requests = install_sequence(monkeypatch, Reply(decision, 4, 2))
    with observe_model_usage() as usage:
        result = asyncio.run(
            intake.plan_research([HumanMessage(content="Brand recall")], CFG)
        )
    assert result.model_dump() == decision
    assert usage["model_calls"] == 1
    assert usage["total_tokens"] == 6
    assert requests[0].max_tokens == 3100


def test_long_brief_passes_through_one_plan_response(monkeypatch):
    long = BRIEF + "evidence needed " * 1000
    install_sequence(monkeypatch, Reply(ready(long.strip()), 4, 2))
    with observe_model_usage() as usage:
        result = asyncio.run(intake.plan_research([], CFG))
    assert result.brief_md == long.strip()
    assert usage["model_calls"] == 1 and usage["total_tokens"] == 6


@pytest.mark.parametrize(
    "replies,allowed",
    [
        ([False, False, False], True),
        ([True], True),
        ([False, True], True),
        ([], False),
    ],
    ids=["round-limit", "initial-skip", "later-skip", "disabled"],
)
def test_no_further_questions_after_limit_skip_or_disabled(
    monkeypatch, replies, allowed
):
    state = {
        "messages": [
            HumanMessage(
                content="Reply", additional_kwargs={"clarification_skipped": skip}
            )
            for skip in replies
        ]
    }
    cfg = {"configurable": {**CFG["configurable"], "allow_clarification": allowed}}
    install_sequence(monkeypatch, Reply(ask(), 4, 2))
    with pytest.raises(ValueError, match="disabled, skipped or at the round limit"):
        asyncio.run(intake.plan_research(state["messages"], cfg))


@pytest.mark.parametrize(
    "decision",
    [
        dict(action="ask_user", questions=[], brief_md=""),
        dict(action="ready", questions=[], brief_md="  "),
        dict(action="ready", questions=ask()["questions"], brief_md=BRIEF),
    ],
)
def test_invalid_decisions_fail_closed(decision):
    with pytest.raises(ValidationError):
        PlanDecision.model_validate(decision)


def test_versions_bind_exact_content_and_revision():
    assert brief_metadata(BRIEF, 1, "run") != brief_metadata(BRIEF, 2, "run")
    assert (
        brief_metadata(BRIEF, 1, "run")["content_hash"]
        == brief_metadata(BRIEF, 2, "run")["content_hash"]
    )
    assert (
        brief_metadata(BRIEF, 1, "other")["version"]
        != brief_metadata(BRIEF, 1, "run")["version"]
    )
    with pytest.raises(ValueError):
        validate_brief(" ")
    assert validate_brief(BRIEF) == BRIEF


def test_choices_and_skip_are_validated():
    questions = ask()["questions"]
    assert validate_answers(questions, {"brand": "A"}, False) == {"brand": "A"}
    assert validate_answers(questions, {}, True) == {}
    for answers, skip in [
        ({"other": "A"}, False),
        ({"brand": "C"}, False),
        ({"brand": "A"}, True),
        ({}, False),
    ]:
        with pytest.raises(ValueError):
            validate_answers(questions, answers, skip)
    with pytest.raises(ValidationError):
        PlanQuestion(id="q", text=" ", kind="text", options=[])


def test_invalid_model_decision_is_a_billed_failure(monkeypatch):
    install_sequence(monkeypatch, Reply(ready("  "), 4, 2))
    with observe_model_usage() as usage:
        with pytest.raises(Exception):
            asyncio.run(intake.plan_research([], CFG))
    assert usage["model_calls"] == 1 and usage["total_tokens"] == 6


def test_plan_retries_truncation_with_the_complete_original_transcript(monkeypatch):
    requests = install_sequence(
        monkeypatch,
        Reply("partial", 4, 2, status="length"),
        Reply(ready(), 4, 2),
    )
    cfg = deepcopy(CFG)
    cfg["configurable"]["max_structured_output_retries"] = 2
    transcript = ["Original requirement " * 300, "Image context", "Clarification question and reply"]
    with observe_model_usage() as usage:
        result = asyncio.run(intake.plan_research([HumanMessage(content=text) for text in transcript], cfg))
    assert result.brief_md == BRIEF
    assert requests[0].prompt == requests[1].prompt
    assert all(text in requests[1].prompt for text in transcript)
    assert usage["model_calls"] == 2 and usage["total_tokens"] == 12


def test_revision_uses_current_brief_transcript_and_its_own_output_limit(monkeypatch):
    feedback = "Compare the competitor's support complaints."
    changed = BRIEF + "\n\n" + feedback + "\n" + "additional scope " * 1000
    requests = install_sequence(monkeypatch, Reply({"brief_md": changed.strip()}, 4, 2))
    messages = [
        HumanMessage(content="Original subject"),
        HumanMessage(content="Image context: blue package"),
        HumanMessage(content="Clarification: only confirmed allegations"),
    ]
    with observe_model_usage() as usage:
        brief, error = asyncio.run(intake.revise_brief(BRIEF, messages, CFG, feedback=feedback))
    assert error is None and brief == changed.strip()
    assert usage["model_calls"] == 1
    request, = requests
    assert request.max_tokens == 3500
    assert request.messages[0]["role"] == "system"
    assert feedback not in request.messages[0]["content"]
    data = json.loads(request.messages[-1]["content"])
    assert data["current_brief"] == BRIEF and data["feedback"] == feedback
    assert all(message.content in data["request_context"] for message in messages)


def test_plan_and_revision_surface_context_limit_without_shortening(monkeypatch):
    requests = install_sequence(monkeypatch, context_limit_error(), context_limit_error())
    cfg = deepcopy(CFG)
    cfg["configurable"]["max_structured_output_retries"] = 3
    messages = [HumanMessage(content="Full original scope " * 1000)]
    with pytest.raises(ModelInvocationError, match="context window exceeded"):
        asyncio.run(intake.plan_research(messages, cfg))
    assert asyncio.run(intake.revise_brief(BRIEF, messages, cfg, feedback="Clarify the scope")) == (
        BRIEF, "context_limit",
    )
    assert len(requests) == 2
    assert messages[0].content in requests[0].prompt
    assert messages[0].content in json.loads(requests[1].messages[-1]["content"])["request_context"]


def test_revision_structured_retry_is_billed_as_two_calls(monkeypatch):
    install_sequence(
        monkeypatch,
        Reply({"brief_md": ""}, 4, 2),
        Reply({"brief_md": BRIEF}, 4, 2),
    )
    cfg = deepcopy(CFG)
    cfg["configurable"]["max_structured_output_retries"] = 2
    with observe_model_usage() as usage:
        brief, error = asyncio.run(
            intake.revise_brief(BRIEF, [], cfg, feedback="Keep the scope.")
        )
    assert error is None and brief == BRIEF
    assert usage["model_calls"] == 2


def test_multiple_choice_answers_remain_bounded_to_declared_options():
    questions = [
        dict(id="sources", text="Sources?", kind="multiple", options=["News", "Social"])
    ]
    assert validate_answers(questions, {"sources": ["News", "Social"]}, False) == {
        "sources": ["News", "Social"]
    }
    for answer in (["News", "News"], ["Unknown"], "News"):
        with pytest.raises(ValueError):
            validate_answers(questions, {"sources": answer}, False)


def test_brief_can_use_a_free_form_markdown_scope():
    markdown = "- Verify the date from the published notice.\n- Record any limits."
    assert PlanDecision.model_validate(ready(markdown)).brief_md == markdown
