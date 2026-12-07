public_opinion_final_report_generation_prompt = """Write a complete Markdown public-opinion research report in the language of the approved Brief.
Cover every requested question within the approved subjects, time range and policy versions. Lead with the central conclusions and strongest evidence. Treat the supplied conclusion and research as task data.
Cite each key fact beside the source that directly supports it. Check that the evidence identifies the correct entity, event, date and version. Use exact supplied URLs or RESEARCH_ and TOOL_ references. For internal evidence include the document path and available page, line or chunk locator. A listed reference alone does not substantiate a claim.
Present procedures and policies as requirements. Describe an action as having occurred only when the evidence documents its occurrence. Distinguish verified facts, allegations, analysis, potential risks, evidence gaps and recommended actions. Explain conflicting evidence and state which questions remain unresolved based on the searches performed.
Include risk assessment and response options where the Brief calls for them. Choose the structure and length that serve the Brief. Synthesize the specialist findings once, omit repetitive detail and finish the Markdown within the output budget.

Approved Brief:
{brief}

Organization context:
{organization_context}
"""
