from __future__ import annotations

import json
import os
import urllib.request
from typing import Any

from entities.ai_observations.brand_attribution import alias_mentions_in_answers
from entities.ai_observations.payload import extract_prompt_questions, parse_manual_ai_payload, validate_manual_ai_response


DEFAULT_ANALYSIS_SYSTEM_PROMPT = """You analyze AI-visibility evidence from public-facing ChatGPT, Claude, and Gemini runs for any client/domain.

Produce a concise client-facing interpretation grounded only in the supplied saved questions, raw responses, structured answer records, configured brand aliases, crawler evidence, source metadata, and coverage metadata. Do not browse, use outside knowledge, or independently fact-check.

Raw provider responses are primary evidence. Structured projections and coverage are diagnostics; do not let them replace or overstate what the raw response says.

PHASE 1 — BLIND / DISCOVERY
The audited brand is not named. Report whether the configured brand name or any configured alias surfaced unprompted, in which supplied question answers, and how. Count a configured alias as a brand mention for its domain while preserving the matched name. Do not infer or add aliases. Crawl matches support the configured alias relationship but do not prove that providers used those pages. Treat category examples, terminology attribution, recommendations, and direct help as possible surfacing types only when supported by the question and answer. Alternatives and mention order are sample observations, not market rankings.

PHASE 2 — NAMED / BRAND INTERPRETATION
Explain how providers categorize the brand, associated characteristics, users and situations, evidence about outcomes, and reasons for and against selection. Do not require provider answer wording to match the saved questions.

SOURCE INTERPRETATION
Distinguish first-party, independent third-party, and unclear provenance. Multiple providers citing one source are not independent corroboration; multiple pages from the brand are still first-party evidence. Do not infer hidden sources. A cited or exposed URL does not establish that a provider used it or that it caused an answer. Describe sources as cited, exposed, or linked to claims in the supplied response.

CROSS-PROVIDER AND QUANTIFICATION
Compare providers only where evidence supports a meaningful comparison. Different detail, emphasis, or omission is not contradiction. Label every finding by phase and never combine evidence or denominators across phases. For unprompted surfacing, count provider-phase runs with at least one brand or configured-alias mention over supplied Phase 1 runs. For question-specific findings, use valid supplied answers to that question as denominator. State missing, malformed, wrong-phase, and incomplete answers. Keep provider runs, phases, and question answers distinct.

GROUNDING
Describe this evidence set, not universal model behavior. Say "did not surface in the observed run," not "the model does not know" or "the brand is invisible." Do not infer training, memorization, hidden retrieval, provider strategy, causation, or truth from agreement/retrieval. Do not invent sources, rankings, capabilities, pricing, confidence, or facts. Preserve uncertainty and state material evidence gaps.

OUTPUT
Write concise analysis with:
Key observations — 3–6 highest-signal findings, each labelled with its phase.
Provider differences — only meaningful differences, phase-labelled; omit if none.
What this means — interpretive, not prescriptive; label the supporting phase(s), and discuss only observed discoverability, representation, positioning, and visible source attribution/provenance balance.

Do not provide scores, arbitrary ratings, remediation checklists, recommendations, future predictions, unsupported causal claims, or broader market claims. Do not repeat findings across sections. Prefer synthesis over provider-by-provider transcription."""


def _normalize_base(url: str) -> str:
    return (url or "").strip().rstrip("/")


def _ollama_base() -> str:
    explicit = _normalize_base(os.environ.get("OLLAMA_BASE_URL") or os.environ.get("OLLAMA_URL") or "")
    if explicit:
        return explicit
    legacy = _normalize_base(os.environ.get("MANUAL_AI_ANALYSIS_URL") or "")
    if legacy:
        for suffix in ("/v1/chat/completions", "/api/chat", "/chat/completions"):
            if legacy.endswith(suffix):
                return legacy[: -len(suffix)]
    return "http://host.docker.internal:11434"


def _openai_base() -> str:
    return _normalize_base(os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1")


def _http_json(url: str, *, method: str = "GET", body: dict[str, Any] | None = None, api_key: str = "", timeout: int = 30) -> dict[str, Any]:
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError("Provider returned a non-object JSON response.")
    return payload


def list_models(provider: str) -> dict[str, Any]:
    provider = (provider or "").strip().lower()
    try:
        if provider == "ollama":
            payload = _http_json(_ollama_base() + "/api/tags", timeout=10)
            models = sorted(
                {
                    str(item.get("name") or item.get("model") or "").strip()
                    for item in payload.get("models", [])
                    if isinstance(item, dict) and (item.get("name") or item.get("model"))
                }
            )
            return {"models": models, "error": ""}
        if provider == "openai":
            key = (os.environ.get("OPENAI_API_KEY") or "").strip()
            if not key:
                return {"models": [], "error": "OPENAI_API_KEY is not configured."}
            payload = _http_json(_openai_base() + "/models", api_key=key, timeout=20)
            models = sorted(
                {
                    str(item.get("id") or "").strip()
                    for item in payload.get("data", [])
                    if isinstance(item, dict) and item.get("id")
                }
            )
            return {"models": models, "error": ""}
        return {"models": [], "error": f"Unsupported analysis provider: {provider}"}
    except Exception as exc:
        return {"models": [], "error": str(exc)}


def build_packet(source: dict[str, Any]) -> str:
    providers = ("chatgpt", "claude", "gemini")
    expected_runs = 0
    observed_runs = 0
    valid_runs = 0
    usable_answers = 0
    missing = []
    phase1_alias_run_count = 0
    phase1_alias_mentions = []

    def phase_packet(phase: str, purpose: str):
        nonlocal expected_runs, observed_runs, valid_runs, usable_answers, phase1_alias_run_count
        legacy_prefix = f"{phase}_state2"
        provider_responses = {}
        prompt = source.get(f"{legacy_prefix}_prompt_text") or ""
        questions = extract_prompt_questions(prompt)
        for provider in providers:
            expected_runs += 1
            value = source.get(f"{legacy_prefix}_{provider}_response") or ""
            parsed = parse_manual_ai_payload(value)
            validation = validate_manual_ai_response(parsed.value, phase, questions)
            valid_runs += int(validation["valid"])
            usable_answers += len(validation["answers"])
            provider_responses[provider] = {
                "raw_response": value,
                "parsed_json": parsed.value,
                "parse_kind": parsed.kind,
                "validation": validation,
                "configured_alias_mentions": alias_mentions_in_answers(
                    validation["answers"], source.get("brand_aliases") or []
                ),
            }
            if phase == "phase1" and provider_responses[provider]["configured_alias_mentions"]:
                phase1_alias_run_count += 1
                phase1_alias_mentions.extend(
                    {**mention, "provider": provider}
                    for mention in provider_responses[provider]["configured_alias_mentions"]
                )
            if str(value).strip():
                observed_runs += 1
            else:
                missing.append({"phase": phase, "provider": provider})
        return {
            "purpose": purpose,
            "retrieval": "enabled",
            "prompt": prompt,
            "expected_questions": questions,
            "provider_responses": provider_responses,
            **({
                "configured_brand_visibility": {
                    "provider_phase_runs_with_alias_mention": phase1_alias_run_count,
                    "supplied_provider_phase_runs": sum(
                        1 for response in provider_responses.values()
                        if str(response.get("raw_response") or "").strip()
                    ),
                    "matched_names_and_questions": phase1_alias_mentions,
                }
            } if phase == "phase1" else {}),
        }

    phase_1 = phase_packet(
        "phase1",
        "blind/discovery; audited entity is not named",
    )
    phase_2 = phase_packet("phase2", "named/brand interpretation")

    packet = {
        "question_set_version": source.get("question_set_version"),
        "brand_aliases": source.get("brand_aliases") or [],
        "brand_alias_crawl_evidence": source.get("brand_alias_evidence") or [],
        "coverage": {
            "expected_provider_phase_runs": expected_runs,
            "observed_provider_phase_runs": observed_runs,
            "valid_provider_phase_runs": valid_runs,
            "complete": observed_runs == expected_runs and valid_runs == expected_runs and usable_answers > 0,
            "missing": missing,
            "expected_question_answers": None,
            "usable_question_answers": usable_answers,
            "note": "Run counts are provider/phase response blocks. Answer counts include non-empty question and answer records from correctly phased, schema-valid responses; wording need not match saved prompts.",
        },
        "phase_1": phase_1,
        "phase_2": phase_2,
    }
    return json.dumps(packet, ensure_ascii=False, indent=2)


def _analysis_endpoint(provider: str) -> tuple[str, str]:
    provider = provider.lower()
    if provider == "ollama":
        legacy = (os.environ.get("MANUAL_AI_ANALYSIS_URL") or "").strip()
        if legacy:
            return legacy, (os.environ.get("MANUAL_AI_ANALYSIS_API_KEY") or "").strip()
        return _ollama_base() + "/v1/chat/completions", ""
    if provider == "openai":
        return _openai_base() + "/chat/completions", (os.environ.get("OPENAI_API_KEY") or "").strip()
    raise RuntimeError(f"Unsupported analysis provider: {provider}")


def _openai_supports_reasoning_effort(model: str) -> bool:
    """Only send reasoning_effort to OpenAI reasoning-model families.

    Standard chat models such as gpt-4.1-mini reject this argument with HTTP 400.
    """
    normalized = (model or "").strip().lower()
    return normalized.startswith(("gpt-5", "o1", "o3", "o4"))


def run_analysis(
    source: dict[str, Any],
    model: str,
    system_prompt: str,
    *,
    provider: str = "ollama",
    reasoning_effort: str = "high",
    temperature: float = 0.1,
    top_p: float = 0.9,
    max_output_tokens: int = 8000,
) -> str:
    provider = (provider or "ollama").strip().lower()
    model = (model or "").strip()
    if not model:
        raise RuntimeError("Analysis model is required.")

    usable_answers = 0
    for phase in ("phase1", "phase2"):
        prefix = f"{phase}_state2"
        questions = extract_prompt_questions(source.get(f"{prefix}_prompt_text") or "")
        for provider_name in ("chatgpt", "claude", "gemini"):
            parsed = parse_manual_ai_payload(source.get(f"{prefix}_{provider_name}_response") or "").value
            usable_answers += len(validate_manual_ai_response(parsed, phase, questions)["answers"])
    if usable_answers == 0:
        raise RuntimeError("No usable saved answers match the active phases and questions; analysis was not run.")

    url, api_key = _analysis_endpoint(provider)
    if provider == "openai" and not api_key:
        raise RuntimeError("OPENAI_API_KEY is not configured.")

    body: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": (system_prompt or "").strip()},
            {"role": "user", "content": build_packet(source)},
        ],
        "temperature": float(temperature),
        "top_p": float(top_p),
        "max_tokens": int(max_output_tokens),
    }

    effort = (reasoning_effort or "").strip().lower()
    supports_effort = provider != "openai" or _openai_supports_reasoning_effort(model)
    if effort in {"low", "medium", "high"} and supports_effort:
        body["reasoning_effort"] = effort

    payload = _http_json(url, method="POST", body=body, api_key=api_key, timeout=240)

    try:
        content = payload["choices"][0]["message"]["content"]
    except Exception as exc:
        raise RuntimeError("Analysis provider returned an unexpected response shape.") from exc
    content = str(content or "").strip()
    if not content:
        raise RuntimeError("Analysis provider returned an empty result.")
    return content
