"""Controlled providers for the real Manager and specialist SDK execution."""

import asyncio
import json
import time
from collections import Counter
from contextlib import asynccontextmanager
from types import SimpleNamespace

from agents import Model
from agents.items import ModelResponse
from agents.testing import assistant_message, function_call
from sdk_model_support import Reply, install_inference
from test_python_workflow import config, initial
from test_sdk_runtime import TOKENS, _tool

from open_deep_research.public_opinion_agents import (
    PUBLIC_OPINION_AGENT_ORDER as RESEARCH_ROLES,
)
from open_deep_research.runtime.compaction import RollingCompactOutput
from open_deep_research.runtime.sdk_context import SDKContextHarness
from open_deep_research.runtime.sdk_runtime import MeteredModel
from open_deep_research.state import ManagerResult, ResearchResult
from open_deep_research.workflow import manager
from open_deep_research.workflow.brief import BriefRevision, PlanDecision, PlanQuestion
from open_deep_research.workflow.execution import stage_context

CLARIFICATION_QUESTIONS = (
    PlanQuestion(id="brand", text="Which brand?", kind="text", options=[]),
    PlanQuestion(
        id="period",
        text="Which time range?",
        kind="single",
        options=["Last 7 days", "Last 30 days"],
    ),
    PlanQuestion(id="goal", text="Which decision?", kind="text", options=[]),
)
CLARIFICATION_ANSWERS = (
    {"brand": "Brand A"},
    {"period": "Last 7 days"},
    {"goal": "Decide whether to issue a statement"},
)



FINAL_REPORT = (
    "# FINAL brand recall report\n\n## Evidence\nSourced and reviewed."
    "\n\n## Response\nConfirm the recall timeline."
)


def report_call(call_id="draft", *, feedback=None):
    return function_call(
        "report_agent",
        {
            "review": {
                "research_complete": True,
                "confirmed_findings": ["Verified recall timing"],
                "unresolved_claims": [],
                "conflicts": [],
                "research_gaps": [],
            },
            "feedback": feedback,
        },
        call_id=call_id,
    )


def research_calls(roles, *, suffix="initial"):
    return [
        function_call(
            role, {"task": f"Check the recall evidence ({suffix})"}, call_id=f"{role}-{suffix}"
        )
        for role in roles
    ]


def manager_outputs(items):
    return {
        item["call_id"]: item["output"]
        for item in items if item.get("type") == "function_call_output"
    }


def manager_turn(prompt, items, tools):
    outputs = manager_outputs(items)
    if not outputs:
        return research_calls([tool.name for tool in tools if tool.name in RESEARCH_ROLES])
    if "draft" not in outputs:
        return [report_call()]
    report = json.loads(outputs["draft"])
    if "read-draft" not in outputs:
        return [function_call(
            "get_research_result", {"result_id": report["result_id"], "section": "markdown"},
            call_id="read-draft",
        )]
    result = ManagerResult(
        approved=True, report_id=report["result_id"], reason="The complete report is supported."
    )
    return [assistant_message(result.model_dump_json())]


def before_report_model(monkeypatch, callback):
    """Inject a fault in the native Report Agent's model path for retry tests."""
    original = MeteredModel.get_response

    async def call(self, *args, **kwargs):
        scope = stage_context.get()
        if scope is not None and scope.name == "report_agent":
            await callback()
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(MeteredModel, "get_response", call)


def install_sdk(
    monkeypatch,
    tmp_path,
    mode="normal",
    *,
    local_tool=None,
    on_plan=None,
    on_revision=None,
):
    runtimes, models, windows = [], [], []
    calls = Counter()
    blocked = asyncio.Event()
    original_state = initial()

    async def respond(request):
        schema = request.schema_name
        if request.model_ref == "openai:fixture-review-attempt":
            return Reply("controlled attempt", 2, 0)
        if schema is None:
            return "# FINAL brand recall report\n\n## Evidence\nSourced and reviewed.\n\n## Response\nConfirm the recall timeline."
        if schema == "RollingCompactOutput":
            return RollingCompactOutput(
                rolling_summary="Older verified research history summarized."
            )
        if schema == "BriefRevision":
            assert request.messages[0]["role"] == "system"
            assert request.messages[-1]["role"] == "user"
            data = json.loads(request.messages[-1]["content"])
            parsed = await on_revision(data) if on_revision is not None else None
            return (
                parsed
                if parsed is not None
                else BriefRevision(
                    brief_md=data["current_brief"] + "\n\n" + data["feedback"]
                )
            )
        if schema == "PlanDecision":
            prompt = request.prompt
            if on_plan is not None:
                on_plan(prompt)
            completed = prompt.count("\nUser response: ")
            target = {"clarify": 1, "clarify-2": 2, "clarify-3": 3}.get(mode, 0)
            if "browser-clarify" in prompt:
                target = 2 if "browser-clarify-multi" in prompt else 1
            if mode == "clarify-over-limit" or (
                completed < target and "Clarification allowed: True." in prompt
            ):
                return PlanDecision(
                    action="ask_user",
                    questions=[
                        CLARIFICATION_QUESTIONS[
                            min(completed, len(CLARIFICATION_QUESTIONS) - 1)
                        ]
                    ],
                    brief_md="",
                )
            return PlanDecision(
                action="ready",
                questions=[],
                brief_md="# Brand recall research\n\n## Objective\nEstablish reliable recall facts.\n\n## Scope\nBrand, last 30 days, geography unspecified.\n\n## Core questions\nWhat happened and which sources support it?\n\n## Constraints\nDistinguish allegations from facts; cite sources.\n\n## Completion criteria\nAnswer the question or explain missing evidence; match risk and strategy.",
            )
        return None

    class ControlledModel(Model):
        async def get_response(self, *, system_instructions, input, tools, **kwargs):
            prompt = system_instructions or ""
            if prompt.startswith(manager.MANAGER_PROMPT):
                items = manager_turn(prompt, input, tools)
            elif prompt.startswith("Write the complete Markdown report"):
                items = [assistant_message(FINAL_REPORT)]
            else:
                role = prompt.split("<Role>\n", 1)[1].split("\n</Role>", 1)[0]
                scope = stage_context.get()
                if mode == "admission":
                    started = time.monotonic()
                    await asyncio.sleep(0.2)
                    windows.append((role, started, time.monotonic()))
                outputs = [
                    item for item in input if item.get("type") == "function_call_output"
                ]
                if not outputs:
                    tool_name = tools[0].name
                    items = [
                        function_call(
                            tool_name, {"query": role}, call_id=f"lookup-{role}-{scope.stage_id[-16:]}" if scope else f"lookup-{role}"
                        )
                    ]
                    if mode == "tool_budget_multi":
                        items.append(
                            function_call(
                                tool_name,
                                {"query": role + "-second"},
                                call_id=f"lookup-{role}-2-{scope.stage_id[-16:]}" if scope else f"lookup-{role}-2",
                            )
                        )
                else:
                    if role == "public_signal":
                        if mode == "model_error":
                            raise RuntimeError("failed after successful side effect")
                        if mode in {"timeout", "cancel"}:
                            blocked.set()
                            await asyncio.Event().wait()
                    items = [
                        assistant_message(ResearchResult(
                            report=f"{role} producer report from cited evidence",
                            findings=["Verified recall context"], evidence_gaps=[],
                        ).model_dump_json())
                    ]
                if scope is not None and not outputs:
                    models.append(self)
            return ModelResponse(output=items, usage=TOKENS, response_id=None)

        def stream_response(self, **kwargs):
            raise AssertionError("Expected the bounded non-streaming Manager path")

    @asynccontextmanager
    async def model_context(*args, **kwargs):
        yield ControlledModel()

    async def tools(config, role, spec):
        async def search(query, limit=3):
            calls[role] += 1
            return f"Official brand recall evidence for {query} [https://example.test/{role}]"

        if role == "internal_knowledge" and local_tool is not None:
            return [local_tool]
        return [_tool(role, coroutine=search, effect="read")]

    original_invocation = SDKContextHarness.invocation

    @asynccontextmanager
    async def observe_invocation(harness):
        if harness.role in RESEARCH_ROLES:
            runtimes.append(
                SimpleNamespace(
                    role=harness.role, harness=harness, model_windows=windows
                )
            )
        async with original_invocation(harness):
            yield

    monkeypatch.setattr(SDKContextHarness, "invocation", observe_invocation)
    monkeypatch.setattr(manager, "sdk_model", model_context)
    monkeypatch.setattr(manager, "discover_role_tools", tools)
    install_inference(monkeypatch, respond)
    cfg = config(
        memory={"recent_model_turns": 1},
        allow_clarification=True,
        research_model="openai:fixture-review",
        max_structured_output_retries=1,
        budget_enabled=True,
        max_model_calls=100,
    )
    if mode == "timeout":
        cfg["configurable"]["workflow_step_timeout_seconds"] = 1.5
    if mode == "rolling":
        cfg["configurable"].update(
            context_capacity_tokens=22_000,
            memory={"recent_model_turns": 1},
            max_model_calls=500,
            manager_max_turns=40,
            specialist_max_turns=40,
        )
    return original_state, cfg, runtimes, models, calls, blocked
