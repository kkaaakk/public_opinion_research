# 配置内部知识角色：检索企业资料、处置预案和历史记忆，形成内部证据。
"""Internal knowledge agent specification."""

from open_deep_research.public_opinion_agents.base import PublicOpinionAgentSpec

AGENT = PublicOpinionAgentSpec(
    role="internal_knowledge",
    node_name="internal_knowledge_agent",
    display_name="Internal Knowledge Agent",
    responsibility=(
        "Collect cited internal knowledge. This agent owns local RAG evidence about "
        "company facts, product facts, prior incidents, policies, FAQs, PR playbooks, "
        "and memory. It does not infer external public sentiment."
    ),
    allowed_domains=frozenset({"core", "rag"}),
    expected_output=(
        "Internal RAG evidence about company facts, product facts, PR playbooks, "
        "FAQs, prior cases, and memory, with local citations."
    ),
    input_contract=(
        "Overall research brief for this public-opinion research phase.",
        "Organization context and this specialist's prior evidence if available.",
        "Only cite facts that are returned by rag_search or explicitly present in the user request.",
    ),
    output_schema=(
        "Assignment scope and evidence coverage.",
        "RAG queries used.",
        "Cited internal facts with source path, page/heading/field metadata when available.",
        "Relevant prior cases, approved PR principles, FAQs, product notes, and compliance rules.",
        "Unsupported internal fact gaps.",
        "Sources.",
    ),
    prompt=(
        "Use internal knowledge as the source of truth for company-side facts. Preserve "
        "citations and metadata. When searches return no relevant support, record that "
        "plainly. Do not manufacture product facts, policy exceptions, or approved response "
        "language."
    ),
    tool_policy=(
        "Use rag_search for all internal company/product/playbook claims.",
        "Search for exact entities and material names first. Split distinct questions into focused queries.",
        "Do not use web_search or social platform collection tools; external evidence belongs to public_signal.",
        "Follow up only for a material gap with different search terms. A miss describes this search's coverage, not whether a document exists.",
    ),
    report_policy=(
        "Keep citations and representative verbatim excerpts close to each key fact. Preserve page, line, and chunk locators.",
        "Separate durable internal facts from historical incident notes and temporary memory.",
        "Flag stale or missing internal knowledge instead of filling gaps from assumption.",
    ),
    execution_strategy=(
        "Identify internal evidence needs from the research brief and upstream public signals.",
        "Query RAG for product facts, policy rules, playbooks, historical incidents, and FAQs.",
        "Group findings by fact category and citation strength.",
        "Return gaps that affect risk judgments or response options.",
    ),
    handoff_policy=(
        "Give the Manager decision-relevant findings, citations, confidence and remaining evidence gaps.",
    ),
)
