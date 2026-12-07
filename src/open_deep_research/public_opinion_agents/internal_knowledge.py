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
        "Check that the source matches the assigned entity, vehicle or product, event and policy "
        "version. Preserve citations and source locators. Report a search miss as a limit of the "
        "queries and evidence returned. Even repeated misses cannot establish what the entire "
        "knowledge base contains. Report policies as rules and documented execution as observations."
    ),
    tool_policy=(
        "Use rag_search for all internal company/product/playbook claims.",
        "Search for exact entities and material names first. Split distinct questions into focused queries.",
        "Do not use web_search or social platform collection tools; external evidence belongs to public_signal.",
        "Follow up only for a material gap with a focused change in search terms. Record unresolved gaps and stop when further searches add no relevant support.",
    ),
    report_policy=(
        "Keep citations and representative verbatim excerpts close to each key fact. Preserve page, line, and chunk locators.",
        "Separate durable internal facts from historical incident notes and temporary memory.",
        "Label stale or mismatched records and identify claims without retrieved support.",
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
