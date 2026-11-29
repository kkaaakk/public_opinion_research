"""Regression tests for complete public-opinion role-report propagation."""

import asyncio

from sdk_model_support import install_sequence

from open_deep_research.state import ResearchReview, agents_reducer
from open_deep_research.workflow import reporting, research


# 构造报告传播测试使用的舆情配置。
def _public_opinion_config(*roles: str) -> dict:
    return {
        "configurable": {
            "thread_id": "role-report-fixture",
            "enabled_business_agents": list(roles),
        }
    }


# 验证精简压缩不会替代正式完整报告。
# 验证并行角色报告按角色合并。
def test_parallel_role_reports_merge_by_role() -> None:
    merged = agents_reducer(
        {"public_signal": {"report": "PUBLIC"}},
        {"internal_knowledge": {"report": "INTERNAL"}},
    )
    assert merged["public_signal"]["report"] == "PUBLIC"
    assert merged["internal_knowledge"]["report"] == "INTERNAL"


# 验证风险角色收到完整上游报告。
def test_risk_assessment_uses_full_upstream_reports_and_review(monkeypatch) -> None:
    public_report = "P" * 13_000 + "\nPUBLIC_TAIL"
    data = research.analysis_context(
        {
            "workflow": {"brief": "APPROVED_BRIEF", "review": ResearchReview(
                research_complete=False, unresolved_claims=["REVIEW_GAP"]
            )},
            "agents": {
                "public_signal": {"report": public_report},
                "internal_knowledge": {"report": "INTERNAL_FACTS"},
            },
        },
        {},
        upstream_roles=("public_signal", "internal_knowledge"),
    )
    assert all(text in data for text in (public_report, "INTERNAL_FACTS", "APPROVED_BRIEF", "REVIEW_GAP"))


# 验证策略角色收到完整风险报告。
def test_response_strategy_uses_full_risk_report(monkeypatch) -> None:
    risk_report = "R" * 13_000 + "\nRISK_TAIL"
    data = research.analysis_context(
        {
            "workflow": {"brief": "APPROVED_BRIEF"},
            "agents": {
                "public_signal": {"report": "PUBLIC_EVIDENCE"},
                "internal_knowledge": {"report": "INTERNAL_PLAYBOOK"},
                "risk_assessment": {"report": risk_report},
            },
        },
        {},
        upstream_roles=("public_signal", "internal_knowledge", "risk_assessment"),
    )
    assert all(text in data for text in (risk_report, "PUBLIC_EVIDENCE", "INTERNAL_PLAYBOOK", "APPROVED_BRIEF"))


# 验证综合报告使用上下文容量内的完整角色报告。
def test_final_report_reads_formal_role_reports(monkeypatch) -> None:
    full_report = "F" * 6_000 + "\nREPORT_TAIL"
    report = "# Report\n\n## Evidence\nEvidence.\n\n## Response\nConfirm facts."
    requests = install_sequence(monkeypatch, report)
    result = asyncio.run(
        reporting.generate_final_report(
            {
                "messages": [],
                "workflow": {"brief": "brand risk"},
                "agents": {"public_signal": {"report": full_report}},
                "report": {},
                "runtime": {"budget": {}},
            },
            {"configurable": {"final_report_model": "openai:fixture-model"}},
        )
    )
    assert "REPORT_TAIL" in requests[0].prompt
    assert result["report"]["final"] == report
