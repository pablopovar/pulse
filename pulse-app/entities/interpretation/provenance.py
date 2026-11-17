from __future__ import annotations

import hashlib
import json
from pathlib import Path

from db.sqlite import connect_sqlite
from entities.ai_observations.payload import parse_manual_ai_payload, validate_manual_ai_response

def _analysis_evidence_revision(source: dict) -> str:
    """Stable identity for the exact saved evidence an analysis can interpret."""
    keys = ["question_set_version", "brand_aliases", "brand_alias_evidence"]
    for phase in ("phase1", "phase2"):
        prefix = f"{phase}_state2"
        keys.append(f"{prefix}_prompt_text")
        keys.extend(f"{prefix}_{provider}_response" for provider in ("chatgpt", "claude", "gemini"))
    evidence = {key: source.get(key) or ( [] if key.endswith("aliases") or key.endswith("evidence") else "") for key in keys}
    encoded = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

def attach_analysis_provenance(db_path: str | Path, domain: str, source: dict) -> dict:
    """Expose stored analysis only when a completed run matches current evidence."""
    source = dict(source)
    if "available" not in source:
        usable = 0
        for phase in ("phase1", "phase2"):
            prefix = f"{phase}_state2"
            for provider in ("chatgpt", "claude", "gemini"):
                parsed = parse_manual_ai_payload(source.get(f"{prefix}_{provider}_response") or "").value
                usable += len(validate_manual_ai_response(parsed, phase)["answers"])
        source["available"] = usable > 0
    current_revision = _analysis_evidence_revision(source)
    source["analysis_source_revision"] = current_revision
    source["analysis_current"] = False
    source["analysis_run_id"] = ""

    # Empty/unusable input must never make an old interpretation look current.
    if not source.get("available") or not str(source.get("analysis_text") or "").strip():
        source["analysis_status"] = "stale" if str(source.get("analysis_text") or "").strip() else source.get("analysis_status")
        return source

    with connect_sqlite(db_path, readonly=True) as con:
        rows = con.execute(
            """SELECT run_id,source_snapshot_json,parameters_json,analysis_text,completed_at
                 FROM manual_ai_analysis_run
                WHERE domain=? COLLATE NOCASE AND status='completed' AND analysis_text<>''
                ORDER BY completed_at DESC,created_at DESC LIMIT 50""",
            (domain,),
        ).fetchall()
    for row in rows:
        try:
            run_source = json.loads(row["source_snapshot_json"] or "{}")
            parameters = json.loads(row["parameters_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if (
            _analysis_evidence_revision(run_source) == current_revision
            and str(row["analysis_text"] or "") == str(source.get("analysis_text") or "")
        ):
            source["analysis_current"] = True
            source["analysis_run_id"] = row["run_id"]
            source["analysis_updated_at"] = row["completed_at"] or source.get("analysis_updated_at") or ""
            # Render provenance from the run that produced this exact text.
            source["analysis_parameters"] = parameters
            source["analysis_system_prompt"] = parameters.get("system_prompt") or source.get("analysis_system_prompt") or ""
            source["analysis_provider"] = parameters.get("provider") or source.get("analysis_provider") or ""
            source["analysis_model"] = parameters.get("model") or source.get("analysis_model") or ""
            for field in ("reasoning_effort", "temperature", "top_p", "max_output_tokens", "system_prompt_version"):
                source[f"analysis_{field}"] = parameters.get(field, source.get(f"analysis_{field}"))
            return source
    if str(source.get("analysis_text") or "").strip():
        source["analysis_status"] = "stale"
    return source
