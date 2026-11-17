"""Semantic comparison for deciding whether a monitoring run moves the live dataset."""
from __future__ import annotations

import hashlib
import json
from typing import Any


_VOLATILE_KEYS = {
    "created_at", "updated_at", "generated_at", "observed_at", "started_at",
    "completed_at", "queued_at", "fetched_at", "last_crawled_at", "last_seen_at",
    "stored_at", "pulse_updated_at", "audit_date", "baseline_date", "run_id",
    "run_at_utc", "analysis_updated_at", "report_run_id", "execution_run_id",
    "crawl_run_id", "audit_run_id", "audit_page_id", "page_id", "site_id",
    "report_id", "observation_id", "request_id", "trace_id", "id",
}

# These are reportable observations. Scope/configuration and transport metadata are
# retained in snapshots but do not, by themselves, move the live evidence dataset.
_REPORTABLE_KEYS = (
    "audit_summary", "audit_pages", "audit_signals", "seo", "dataforseo",
    "dataforseo_snapshots", "historical_dataforseo_snapshots", "sitemap",
    "sitemap_inventory", "sitemap_reconciliation", "crawl_pages", "crawl_issues",
    "resource_outcomes", "llm_sources", "source_inventory", "source_observations",
    "monitoring_inventory", "manual_ai_snapshot", "manual_ai_source",
)


def _stable(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(key): _stable(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            if str(key).lower() not in _VOLATILE_KEYS
        }
    if isinstance(value, (list, tuple)):
        # Collection order is an implementation detail; preserve duplicates but
        # compare rows by their normalized content.
        rows = [_stable(item) for item in value]
        return sorted(rows, key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
    if isinstance(value, str):
        return " ".join(value.split())
    return value


def _without_analysis_state(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _without_analysis_state(item)
            for key, item in value.items()
            if not str(key).startswith("analysis_")
            and str(key) not in {"analysis_text", "analysis_status", "analysis_error"}
        }
    if isinstance(value, list):
        return [_without_analysis_state(item) for item in value]
    return value


def reportable_evidence(snapshot: dict[str, Any]) -> dict[str, Any]:
    selected = {key: snapshot.get(key) for key in _REPORTABLE_KEYS if key in snapshot}
    # Applicability and page-type overrides alter the effective measured result,
    # so compare the normalized statuses rather than raw scores from the engine.
    if "audit_signals" in selected and ("applicability_policy" in snapshot or "page_type_overrides" in snapshot):
        from services.applicability_policy import apply_policy
        selected["audit_signals"] = apply_policy(
            list(snapshot.get("audit_signals") or []),
            policy=snapshot.get("applicability_policy") or {},
            overrides=snapshot.get("page_type_overrides") or {},
            domain=str(snapshot.get("domain") or ""),
        )
    if "audit_pages" in selected:
        selected["audit_pages"] = [
            {key: page.get(key) for key in ("url", "path", "page_type") if key in page}
            for page in (snapshot.get("audit_pages") or [])
        ]
    for key in ("manual_ai_snapshot", "manual_ai_source"):
        if key in selected:
            selected[key] = _without_analysis_state(selected[key])
    return _stable(selected)


def evidence_fingerprint(snapshot: dict[str, Any]) -> str:
    encoded = json.dumps(reportable_evidence(snapshot), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def has_material_movement(previous: dict[str, Any], current: dict[str, Any]) -> bool:
    return evidence_fingerprint(previous) != evidence_fingerprint(current)
