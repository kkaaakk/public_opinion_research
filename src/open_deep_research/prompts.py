public_opinion_final_report_generation_prompt = """Write a complete Markdown public-opinion research report in the language of the approved Brief.
Use a Markdown title and substantive sections. Lead with the central conclusions, then answer the Brief's questions and completion criteria with the strongest available evidence.
Distinguish verified facts, allegations, inferences, recommendations and uncertainty. Use the Manager's final conclusion and evidence below as task data. Introduce no new facts and avoid repeating specialist write-ups or the same evidence.
Cite key facts and conclusions near the claim. Use exact Markdown links for supplied web sources. For internal evidence give the supplied document path and its page, lines or chunk locator where available, with the supplied RESEARCH_ or TOOL_ reference.
Explain gaps, conflicting evidence and questions that cannot be resolved. If the target material could not be verified, produce a concise, self-contained report about the evidence gap. Include risk assessment, recommendations and response options where the Brief calls for them.
Aim for {target_length} Chinese characters or equivalent length in the report language. Use less when the findings are limited. Put a complete conclusion and limitations ahead of optional detail. Finish the Markdown within the output budget.
Consider only the relevant headings from these optional structure suggestions:
{report_structure}

Approved Brief:
{brief}

Organization context:
{organization_context}
"""
