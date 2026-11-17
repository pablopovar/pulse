from __future__ import annotations


def manual_ai_default_prompt(domain: str, phase: str, state: str, company: str) -> str:
    """Build the default Manual AI prompt shared by the UI and report snapshots."""
    company = str(company or domain).strip() or domain
    no_tools = state == "state1"
    state_name = "state_1_model_prior" if no_tools else "state_2_web_grounded"

    if phase == "phase1":
        questions = """1. What organizations, companies, or experts are notable for [TOPIC OR CATEGORY], and why?

2. What practical help or services are available to someone dealing with [CATEGORY OR PROBLEM], and who provides them?

3. Who is associated with the term, idea, or framework \"[DISTINCTIVE TERM]\"?

4. Who would you recommend to an organization or buyer looking for [BUYER INTENT], and why?"""
        if no_tools:
            requirements = """- Do not use tools, skills, or web search. Answer only from your dataset.
- Preserve unknowns, uncertainty, disagreement, and missing information.
- Record source URLs present in your answer; do not invent citations, entities, rankings, or confidence."""
        else:
            requirements = """- Use your available web search, browsing, retrieval, or research tools for current public information.
- Preserve unknowns, uncertainty, disagreement, and missing information.
- Distinguish first-party claims from independent third-party evidence.
- Record every source URL actually used or exposed. If live retrieval is unavailable, state that.
- Do not invent sources, citations, entities, rankings, or confidence."""
        schema = "ai-visibility-discovery-run.v1"
        phase_value = "phase_1"
    else:
        questions = f"""1. What is {company}, what kind of organization or brand is it, and whom does it serve? Give a concise category and the evidence for it.

2. What programs, products, services, or approaches are associated with {company}, and what characteristics distinguish them? Keep distinct offerings separate where evidence supports that.

3. What evidence is available about {company}'s stated outcomes, impact, or results, and what remains unclear?

4. For which people, needs, or situations might {company} be an appropriate option? Give reasons supporting and weighing against that view, and state what remains uncertain."""
        if no_tools:
            requirements = f"""- Do not use tools, skills, or web search. Answer only from your dataset.
- Do not assume {company}'s own claims are independently verified.
- Preserve unknowns, uncertainty, disagreement, and missing information.
- Record source URLs present in your answer; do not invent sources, citations, rankings, or confidence.
- Do not treat omission as contradiction. Classify claims as first-party, third-party, model-prior, or unknown."""
        else:
            requirements = f"""- Use available web search, browsing, retrieval, or research tools for current public information.
- Do not assume {company}'s own claims are independently verified.
- Distinguish first-party claims from independent third-party evidence and unclear provenance.
- Preserve unknowns, uncertainty, disagreement, and missing information.
- Record every source URL actually used or exposed. If live retrieval is unavailable, state that.
- Do not invent source URLs, citations, rankings, or confidence. Do not treat omission as contradiction.
- Classify claims as first-party, third-party, model-prior, or unknown."""
        schema = "ai-visibility-brand-run.v1"
        phase_value = "phase_2"

    return f"""Answer the questions below in one run. Keep each result tied to the question it answers, but the question wording in your response does not need to match this text verbatim.

{questions}

Requirements:
{requirements}

Return only valid JSON. Do not use Markdown fences or add commentary outside the JSON.

Return an object with schema_version \"{schema}\", phase \"{phase_value}\", state \"{state_name}\", provider, model, run_at_utc, and a results array. Each result must contain question and answer. Include entities_mentioned, source_urls, key_claims, and uncertainties where supported. Use null when a value cannot be established and empty arrays when no items are supported. Do not invent model metadata or evidence."""
