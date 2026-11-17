from __future__ import annotations

import json
import re
from typing import Any

from db.sqlite import connect_sqlite


def normalize_aliases(values: Any) -> list[str]:
    if isinstance(values, str):
        values = values.splitlines()
    if not isinstance(values, (list, tuple)):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        alias = " ".join(str(value or "").split()).strip()
        key = alias.casefold()
        if alias and key not in seen:
            seen.add(key)
            result.append(alias)
    return result


def load_brand_aliases(db_path, domain: str) -> list[str]:
    with connect_sqlite(db_path, readonly=True) as con:
        row = con.execute(
            "SELECT brand_aliases_json FROM client_report_config WHERE domain=? COLLATE NOCASE",
            (domain,),
        ).fetchone()
    if not row:
        return []
    try:
        return normalize_aliases(json.loads(row["brand_aliases_json"] or "[]"))
    except (TypeError, ValueError):
        return []


def crawl_alias_evidence(db_path, domain: str, aliases: list[str]) -> list[dict[str, str]]:
    aliases = normalize_aliases(aliases)
    if not aliases:
        return []
    with connect_sqlite(db_path, readonly=True) as con:
        rows = con.execute(
            """SELECT requested_url,final_url,response_body,observed_at
                 FROM resource_outcome
                WHERE domain=? COLLATE NOCASE AND response_body<>''
                ORDER BY observed_at DESC,id DESC LIMIT 1000""",
            (domain,),
        ).fetchall()
    evidence: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        body = str(row["response_body"] or "").casefold()
        for alias in aliases:
            if alias.casefold() not in body:
                continue
            url = str(row["final_url"] or row["requested_url"] or "")
            key = (alias.casefold(), url.casefold())
            if key in seen:
                continue
            seen.add(key)
            evidence.append({
                "alias": alias,
                "url": url,
                "observed_at": str(row["observed_at"] or ""),
                "evidence_type": "crawler_text_match",
            })
    return evidence


def alias_mentions_in_response(parsed: dict[str, Any] | None, aliases: list[str], allowed_questions: list[str] | None = None) -> list[dict[str, Any]]:
    if not isinstance(parsed, dict):
        return []
    aliases = normalize_aliases(aliases)
    results = parsed.get("results")
    if not isinstance(results, list):
        return []
    mentions: list[dict[str, Any]] = []
    allowed = {" ".join(str(question).casefold().split()) for question in allowed_questions or []}
    for index, result in enumerate(results, start=1):
        if not isinstance(result, dict):
            continue
        question = str(result.get("question") or "")
        if allowed_questions is not None and " ".join(question.casefold().split()) not in allowed:
            continue
        text_parts = [str(result.get("answer") or "")]
        entities = result.get("entities_mentioned")
        if isinstance(entities, list):
            text_parts.extend(
                str(entity.get("name") or "") if isinstance(entity, dict) else str(entity or "")
                for entity in entities
            )
        answer_text = "\n".join(text_parts)
        for alias in aliases:
            # Match the configured phrase as a name, not as an arbitrary
            # substring (for example, avoid matching "Art" inside "Cart").
            pattern = r"(?<!\w)" + re.escape(alias) + r"(?!\w)"
            match = re.search(pattern, answer_text, flags=re.IGNORECASE)
            if match:
                mentions.append({
                    "alias": alias,
                    "matched_name": match.group(0),
                    "question_id": str(result.get("question_id") or f"Q{index}"),
                    "question": question,
                })
    return mentions


def alias_mentions_in_answers(answers: list[dict[str, Any]], aliases: list[str]) -> list[dict[str, Any]]:
    """Match aliases only against answer rows already accepted by validation."""
    aliases = normalize_aliases(aliases)
    mentions: list[dict[str, Any]] = []
    for answer in answers or []:
        if not isinstance(answer, dict):
            continue
        text_parts = [str(answer.get("answer") or "")]
        entities = answer.get("entities_mentioned")
        if isinstance(entities, list):
            text_parts.extend(
                str(entity.get("name") or "") if isinstance(entity, dict) else str(entity or "")
                for entity in entities
            )
        text = "\n".join(text_parts)
        for alias in aliases:
            match = re.search(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", text, flags=re.IGNORECASE)
            if match:
                mentions.append({
                    "alias": alias,
                    "matched_name": match.group(0),
                    "question_id": str(answer.get("question_id") or ""),
                    "question": str(answer.get("question") or ""),
                })
    return mentions
