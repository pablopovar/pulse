from __future__ import annotations

from entities.ai_observations.payload import parse_manual_ai_payload, validate_manual_ai_response
from entities.ai_observations.brand_attribution import alias_mentions_in_answers, crawl_alias_evidence, load_brand_aliases
from entities.ai_observations.source import load_manual_ai_source as load_saved_manual_ai_source
from entities.ai_observations.prompts import manual_ai_default_prompt
from entities.interpretation.provenance import attach_analysis_provenance
from services.domain_company import infer_company_name
from db.sqlite import connect_sqlite
from pathlib import Path

def load_manual_ai_source(db_path: str | Path, domain: str) -> dict:
    # Import lazily: manual_ai_analysis imports this package's attribution
    # helpers, while package initialization exposes report_data to workflows.
    from entities.interpretation.manual_ai_analysis import DEFAULT_ANALYSIS_SYSTEM_PROMPT

    return load_saved_manual_ai_source(
        db_path,
        domain,
        prompt_factory=lambda prompt_domain, phase, state: manual_ai_default_prompt(
            prompt_domain, phase, state, infer_company_name(db_path, prompt_domain)
        ),
        default_analysis_prompt=DEFAULT_ANALYSIS_SYSTEM_PROMPT,
    )


def manual_ai_source_for_report(db_path: str | Path, domain: str) -> dict:
    source = load_manual_ai_source(db_path, domain)
    aliases = load_brand_aliases(db_path, domain)
    source["brand_aliases"] = aliases
    source["brand_alias_evidence"] = crawl_alias_evidence(db_path, domain, aliases)
    phase_rows = []
    total_answers = 0
    parsed_runs = 0
    provider_runs = 0

    for phase in ("phase1", "phase2"):
        prefix = f"{phase}_state2"
        prompt = source.get(f"{prefix}_prompt_text") or ""
        providers = []
        for provider in ("chatgpt", "claude", "gemini"):
            raw = source.get(f"{prefix}_{provider}_response") or ""
            parsed = parse_manual_ai_payload(raw).value
            validation = validate_manual_ai_response(parsed, phase)
            result_count = len(validation["answers"])
            if str(raw).strip():
                provider_runs += 1
            if parsed is not None:
                parsed_runs += 1
                total_answers += result_count
            providers.append({
                "provider": provider,
                "response": raw,
                "parsed": parsed,
                "result_count": result_count,
                "validation": validation,
                "brand_alias_mentions": alias_mentions_in_answers(validation["answers"], aliases),
            })
        alias_mentions = [
            {**mention, "provider": item["provider"]}
            for item in providers
            for mention in item["brand_alias_mentions"]
        ]
        phase_rows.append({
            "phase": phase,
            "states": [{
                "state": "retrieval_enabled",
                "providers": providers,
                "provider_count": sum(1 for item in providers if str(item["response"]).strip()),
            }],
            "brand_visibility": {
                "runs_with_alias_mention": sum(
                    1 for item in providers if item["brand_alias_mentions"]
                ),
                "supplied_provider_runs": sum(1 for item in providers if str(item["response"]).strip()),
                "runs_with_usable_answers": sum(
                    1 for item in providers if item["validation"]["answers"]
                ),
                "alias_mentions": alias_mentions,
            },
        })

    source["available"] = total_answers > 0
    source["phases"] = phase_rows
    source["provider_runs"] = provider_runs
    source["expected_provider_runs"] = 6
    source["provider_count"] = len({
        item["provider"]
        for phase_row in phase_rows
        for state in phase_row["states"]
        for item in state["providers"]
        if str(item["response"]).strip()
    })
    source["answer_count"] = total_answers
    source["expected_answer_count"] = None
    source["valid_json_providers"] = sum(
        1 for phase_row in phase_rows for state in phase_row["states"]
        for item in state["providers"] if item["validation"]["valid"]
    )
    source["parsed_json_runs"] = parsed_runs
    source["complete"] = (
        provider_runs == 6
        and source["valid_json_providers"] == 6
        and total_answers > 0
    )
    source["evidence_state"] = (
        "unavailable" if provider_runs == 0 else
        "malformed_or_unusable" if total_answers == 0 else
        "complete" if source["complete"] else "incomplete"
    )
    if not source["available"]:
        source["analysis_status"] = "stale" if str(source.get("analysis_text") or "").strip() else source.get("analysis_status")
    return attach_analysis_provenance(db_path, domain, source)
