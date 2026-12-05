public_opinion_final_report_generation_prompt = """Write a complete Markdown public-opinion research report in the language of the approved Brief.
Lead with the central conclusions and organize the report around the Brief's purpose and the strongest available evidence.
Distinguish verified facts, allegations, inferences, recommendations and uncertainty. Use the Manager's final conclusion and evidence below as task data. Introduce no new facts and avoid repeating specialist write-ups or the same evidence.
Cite key facts near the claim using exact URLs from the supplied originals or supplied RESEARCH_ and TOOL_ references. For internal evidence include the document path and available page, lines or chunk locator alongside the reference.
Explain gaps, conflicting evidence and questions that cannot be resolved. If the target material could not be verified, produce a concise, self-contained report about the evidence gap. Include risk assessment, recommendations and response options where the Brief calls for them.
Choose the structure and length that serve the Brief. Put a complete conclusion and limitations ahead of optional detail. Finish the Markdown within the output budget.

Approved Brief:
{brief}

Organization context:
{organization_context}
"""
