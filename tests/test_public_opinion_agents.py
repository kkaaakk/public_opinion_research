# 验证精简舆情角色规范、私有记忆和完整报告的状态传播。
"""Tests for public-opinion business-agent encapsulation."""

from open_deep_research.configuration import Configuration
from open_deep_research.public_opinion_agents import (
    PUBLIC_OPINION_AGENT_ORDER,
    PUBLIC_OPINION_AGENT_SPECS,
    get_public_opinion_agent_spec,
)


# 验证注册表只包含当前精简角色。
def test_public_opinion_agent_registry_has_compact_roles() -> None:
    """Only the research roles have SDK Agent specs."""
    assert PUBLIC_OPINION_AGENT_ORDER == (
        "public_signal",
        "internal_knowledge",
    )
    assert set(PUBLIC_OPINION_AGENT_SPECS) == set(PUBLIC_OPINION_AGENT_ORDER)


# 验证历史角色配置映射到当前角色体系。
def test_legacy_public_opinion_roles_are_mapped_to_compact_roles() -> None:
    """Supported public evidence aliases resolve to a single specialist."""
    config = Configuration(
        business_scenario="public_opinion_risk",
        enabled_business_agents=[
            "news_intelligence",
            "social_sentiment",
            "internal_knowledge",
            "competitor_impact",
        ],
    )

    assert config.enabled_business_agents == [
        "public_signal",
        "internal_knowledge",
    ]


# 验证每个角色拥有独立提示词、契约及工具策略。
def test_each_public_opinion_agent_owns_prompt_contract_and_policy() -> None:
    """Each agent spec renders a dedicated prompt with contract and policy sections."""
    for role in PUBLIC_OPINION_AGENT_ORDER:
        spec = get_public_opinion_agent_spec(role)
        prompt = spec.format_system_prompt(
            retrieval_tool_prompt="Role-specific tool whitelist: test.",
            mcp_prompt="",
            date="June 3, 2026",
            organization_context="Test organization context.",
        )

        assert spec.role in prompt
        assert spec.display_name in prompt
        assert "<Private Agent Memory>" not in prompt
        assert "<Input Contract>" in prompt
        assert "<Tool Policy>" in prompt
        assert "<Report Policy>" in prompt
        assert "<Execution Strategy>" in prompt
        assert "<Output Schema>" in prompt
        assert spec.expected_output in prompt
