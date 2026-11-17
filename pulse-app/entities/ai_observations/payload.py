from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ManualAIPayload:
    """Tolerant interpretation of one stored provider response.

    Storage is deliberately untouched: callers retain the original raw response.
    This object only exposes a best-effort JSON object projection plus a stable
    classification for UI/report diagnostics.
    """

    value: dict[str, Any] | None
    kind: str
    error: str = ""


_FENCE_RE = re.compile(r"^\x60{3}(?:json)?\s*([\s\S]*?)\s*\x60{3}$", re.I)


def extract_prompt_questions(prompt: str) -> list[str]:
    pattern = re.compile(
        r"(?ms)^\s*\d+[.)]\s+(.+?)(?=^\s*\d+[.)]\s+|^\s*(?:Requirements:?|Return only|\*\*Return only)\b|\Z)",
        re.I,
    )
    return [" ".join(match.group(1).split()).strip() for match in pattern.finditer(str(prompt or "")) if match.group(1).strip()]


def parse_manual_ai_payload(raw: Any) -> ManualAIPayload:
    """Parse valid, fenced, or prose-embedded JSON without changing raw storage.

    Kinds:
    - empty: no response
    - json: a top-level JSON object
    - fenced_json: a JSON object inside one Markdown fence
    - embedded_json: the first decodable JSON object in surrounding prose
    - plain_text: non-JSON text
    - malformed_json: JSON-looking text that cannot be decoded
    - non_object_json: valid JSON whose top-level value is not an object
    """

    text = str(raw or "").strip()
    if not text:
        return ManualAIPayload(None, "empty")

    fenced = _FENCE_RE.match(text)
    candidates: list[tuple[str, str]] = []
    if fenced:
        candidates.append(("fenced_json", fenced.group(1).strip()))
    else:
        candidates.append(("json", text))

    last_error = ""
    for kind, candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError as exc:
            last_error = str(exc)
        else:
            if isinstance(value, dict):
                return ManualAIPayload(value, kind)
            return ManualAIPayload(
                None,
                "non_object_json",
                "Top-level JSON value must be an object.",
            )

    decoder = json.JSONDecoder()
    saw_object_start = False
    for index, character in enumerate(text):
        if character != "{":
            continue
        saw_object_start = True
        try:
            value, _end = decoder.raw_decode(text[index:])
        except json.JSONDecodeError as exc:
            last_error = str(exc)
            continue
        if isinstance(value, dict):
            return ManualAIPayload(value, "embedded_json")
        last_error = "Top-level JSON value must be an object."

    if fenced or saw_object_start:
        return ManualAIPayload(None, "malformed_json", last_error or "Malformed JSON object.")
    return ManualAIPayload(None, "plain_text", "Response does not contain a JSON object.")


def validate_manual_ai_response(
    payload: dict[str, Any] | None,
    expected_phase: str,
    expected_questions: list[str] | None = None,
) -> dict[str, Any]:
    """Validate usable answer records without requiring prompt-text matches.

    ``expected_questions`` remains accepted for call-site compatibility, but
    saved prompt wording is context rather than a response-acceptance rule.
    """
    expected_phase_value = "phase_1" if expected_phase == "phase1" else "phase_2"
    expected_schema = (
        "ai-visibility-discovery-run.v1"
        if expected_phase == "phase1"
        else "ai-visibility-brand-run.v1"
    )
    issues: list[str] = []
    if not isinstance(payload, dict):
        return {"valid": False, "issues": ["response is not a JSON object"], "answers": []}
    if payload.get("phase") != expected_phase_value:
        issues.append("phase does not match the response field")
    if payload.get("schema_version") != expected_schema:
        issues.append("schema_version does not match the expected phase schema")
    if issues:
        return {"valid": False, "issues": issues, "answers": []}
    results = payload.get("results")
    if not isinstance(results, list):
        return {"valid": False, "issues": ["results must be an array"], "answers": []}

    answers: list[dict[str, Any]] = []
    for index, item in enumerate(results, start=1):
        if not isinstance(item, dict):
            issues.append(f"result {index} is not an object")
            continue
        question = str(item.get("question") or "").strip()
        answer = str(item.get("answer") or "").strip()
        if not question:
            issues.append(f"result {index} has no question")
            continue
        if not answer:
            issues.append(f"result {index} has no answer")
            continue
        entities = item.get("entities_mentioned")
        answers.append({
            "question_id": str(item.get("question_id") or f"Q{index}"),
            "question": question,
            "answer": answer,
            "entities_mentioned": entities if isinstance(entities, list) else [],
        })
    if not answers:
        issues.append("no usable question-answer records")
    return {"valid": not issues, "issues": issues, "answers": answers}
