"""Measure bounded Plan and Report stages with synthetic inference.

Run with the root locked environment. This measures stage plumbing, NOT provider
latency, generated report quality, or production token savings. The native end-to-end contracts are in
tests/test_manager_agent.py.
"""

import argparse
import asyncio
import json
import socket
import statistics
import time
from pathlib import Path

import conftest
import pytest
from budget_support import observe_model_usage
from langchain_core.messages import HumanMessage
from sdk_model_support import install_inference, run_report_model
from test_research_brief import BRIEF
from test_role_reports_propagation import ARTIFACT, RAW, REF, RESEARCH, TOOL_REF

from open_deep_research.configuration import Configuration
from open_deep_research.state import ApprovedBrief
from open_deep_research.workflow import intake, reporting
from open_deep_research.workflow.brief import PlanDecision


def infer(request):
    if request.schema_name == "PlanDecision":
        return PlanDecision(action="ready", questions=[], brief_md=BRIEF)
    assert request.schema_name is None
    return "# FINAL brand recall report\nSourced in the [notice](https://example.test/notice).\n\n## Response\nVerify the recall timeline."


async def measure(kind):
    cfg = {
        "configurable": {
            "allow_clarification": True,
            "research_model": "openai:fixture-profile",
            "final_report_model": "openai:fixture-profile",
            "budget_enabled": True,
            "max_model_calls": 100,
        }
    }
    start = time.perf_counter()
    with observe_model_usage() as usage:
        if kind == "plan":
            await intake.plan_research(
                [
                    HumanMessage(
                        content="Investigate Brand recall, last 30 days; distinguish facts from allegations."
                    )
                ],
                cfg,
            )
        else:
            prompt, _, sources = reporting.report_input(
                ApprovedBrief(BRIEF, "profile"), RESEARCH, {REF: ARTIFACT}, {TOOL_REF: RAW["output"]},
                Configuration.from_runnable_config(cfg), "2000–4000",
            )
            report = await run_report_model(
                cfg["configurable"]["final_report_model"], prompt=prompt
            )
            reporting.mark_unverified_citations(report, sources)
    return dict(seconds=time.perf_counter() - start, usage=usage)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    assert conftest.os.environ["PYTHON_DOTENV_DISABLED"] == "1"
    if args.samples < 2:
        parser.error("Use at least two samples")

    result = {
        "inference": "identical synthetic 7 input / 3 output token replies, using synthetic inference",
        "stages": {},
    }
    original_connect = socket.socket.connect

    def local_connect(client, address):
        if isinstance(address, tuple) and address[0] not in {
            "127.0.0.1",
            "localhost",
            "::1",
        }:
            raise AssertionError("Stage profile attempted external network")
        return original_connect(client, address)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, "connect", local_connect)
        install_inference(patch, infer)
        for kind in ("plan", "report"):
            samples = [asyncio.run(measure(kind)) for _ in range(args.samples)]
            values = [sample["seconds"] for sample in samples]
            result["stages"][kind] = dict(
                n=len(samples),
                p50=statistics.median(values),
                p95=statistics.quantiles(values, n=20, method="inclusive")[18],
                samples=samples,
            )
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )


if __name__ == "__main__":
    main()
