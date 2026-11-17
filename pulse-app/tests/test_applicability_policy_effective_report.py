import pytest

from db.migrate import migrate_up
from reports.pulse_history import build_finding_history
from reports.web_report import prepare_report_view
from services.applicability_policy import load_page_type_overrides, save_page_type_override


def test_applicability_changes_score_coverage_report_and_history_consistently():
    snapshot = {
        "domain": "example.com",
        "applicability_policy": {"enabled_checks": []},
        "page_type_overrides": {},
        "audit_summary": {"pages_audited": 1, "geo_score": 50, "aeo_score": 50, "combined_score": 50},
        "audit_pages": [{"path": "/", "url": "https://example.com/", "geo_score": 50, "aeo_score": 50, "combined_score": 50}],
        "audit_signals": [
            {"url": "https://example.com/", "path": "/", "family": "GEO", "category": "Answers", "title": "Common follow-up questions addressed", "observed_status": "FAIL", "severity": "MEDIUM", "weight": 2},
            {"url": "https://example.com/", "path": "/", "family": "GEO", "category": "Identity", "title": "Descriptive page title", "observed_status": "PASS", "severity": "LOW", "weight": 1},
        ],
    }
    report = prepare_report_view(snapshot)
    assert report["audit_summary"]["fail_count"] == 0
    assert report["audit_summary"]["not_applicable_count"] == 1
    assert report["audit_pages"][0]["geo_score"] == 100

    history = build_finding_history([{"id": "baseline", "created_at": "2026-10-01", "snapshot": snapshot}])
    faq = next(rows for key, rows in history.items() if "common follow-up questions addressed" in key)
    assert faq[0]["status"] == "NOT_APPLICABLE"


def test_page_type_override_is_normalized_and_domain_bound(tmp_path):
    db = tmp_path / "pulse.db"
    migrate_up(db)
    save_page_type_override(db, "example.com", "https://www.example.com/privacy/", "privacy_legal")
    assert load_page_type_overrides(db, "example.com") == {"https://example.com/privacy": "privacy_legal"}
    with pytest.raises(ValueError, match="this domain"):
        save_page_type_override(db, "example.com", "https://other.example/privacy/", "privacy_legal")
