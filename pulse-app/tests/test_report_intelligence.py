import unittest

from reports.prioritization import value_to_fix_components
from reports.report_intelligence import (
    compare_snapshots,
    data_coverage,
    is_issue,
    normalize_status,
    rollup_status,
    status_counts,
)


class StatusSemanticsTests(unittest.TestCase):
    def test_distinct_statuses(self):
        self.assertEqual(normalize_status("PASS"), "PASS")
        self.assertEqual(normalize_status("FAIL"), "FAIL")
        self.assertEqual(normalize_status("PARTIAL"), "PARTIAL")
        self.assertEqual(normalize_status("MANUAL_REVIEW"), "MANUAL_REVIEW")
        self.assertEqual(normalize_status("NOT_APPLICABLE"), "NOT_APPLICABLE")
        self.assertEqual(normalize_status("DATA_UNAVAILABLE"), "DATA_UNAVAILABLE")
        self.assertEqual(normalize_status("UNKNOWN"), "DATA_UNAVAILABLE")

    def test_only_fail_partial_are_issues(self):
        self.assertTrue(is_issue("FAIL"))
        self.assertTrue(is_issue("PARTIAL"))
        for status in ("PASS", "MANUAL_REVIEW", "NOT_APPLICABLE", "DATA_UNAVAILABLE"):
            self.assertFalse(is_issue(status), status)

    def test_counts_exclude_review_and_na(self):
        checks = [
            {"status": "FAIL"},
            {"status": "PARTIAL"},
            {"status": "MANUAL_REVIEW"},
            {"status": "NOT_APPLICABLE"},
            {"status": "DATA_UNAVAILABLE"},
            {"status": "PASS"},
        ]
        counts = status_counts(checks)
        self.assertEqual(counts["confirmed_issues"], 2)
        self.assertEqual(counts["review_required"], 1)
        self.assertEqual(counts["not_applicable"], 1)
        self.assertEqual(counts["data_unavailable"], 1)

    def test_rollup_does_not_make_review_a_failure(self):
        self.assertEqual(rollup_status(["PASS", "MANUAL_REVIEW"]), "MANUAL_REVIEW")
        self.assertEqual(rollup_status(["PASS", "DATA_UNAVAILABLE"]), "DATA_UNAVAILABLE")
        self.assertEqual(rollup_status(["PASS", "NOT_APPLICABLE"]), "PASS")


class ScoringTests(unittest.TestCase):
    def test_manual_review_has_no_defect_score(self):
        result = value_to_fix_components(
            {"status": "MANUAL_REVIEW", "severity": "CRITICAL", "pages_affected": 10, "pages_tested": 10, "details": []},
            {},
        )
        self.assertEqual(result["score"], 0.0)

    def test_missing_traffic_is_explicit(self):
        result = value_to_fix_components(
            {"status": "FAIL", "severity": "HIGH", "pages_affected": 5, "pages_tested": 10, "details": []},
            {},
        )
        self.assertTrue(result["partial_inputs"])
        self.assertFalse(result["traffic_available"])


class ComparisonTests(unittest.TestCase):
    def _snapshot(self, status):
        return {
            "audit_signals": [
                {
                    "title": "One clear H1",
                    "path": "/",
                    "observed_status": status,
                    "severity": "HIGH",
                }
            ]
        }

    def test_resolved(self):
        result = compare_snapshots(self._snapshot("PASS"), self._snapshot("FAIL"))
        self.assertEqual(result["page_changes"][0]["change"], "resolved")

    def test_worsened(self):
        result = compare_snapshots(self._snapshot("FAIL"), self._snapshot("PASS"))
        self.assertEqual(result["page_changes"][0]["change"], "worsened")

    def test_unavailable_is_evidence_unavailable(self):
        result = compare_snapshots(self._snapshot("DATA_UNAVAILABLE"), self._snapshot("FAIL"))
        self.assertEqual(result["page_changes"][0]["change"], "evidence_unavailable")

    def test_manual_review_requires_human_determination(self):
        result = compare_snapshots(self._snapshot("MANUAL_REVIEW"), self._snapshot("PASS"))
        self.assertEqual(result["page_changes"][0]["change"], "requires_review")

    def test_no_longer_applicable(self):
        result = compare_snapshots(self._snapshot("NOT_APPLICABLE"), self._snapshot("FAIL"))
        self.assertEqual(result["page_changes"][0]["change"], "no_longer_applicable")


class SourceCoverageTests(unittest.TestCase):
    def test_clarity_does_not_make_ga4_connected(self):
        rows = data_coverage({
            "clarity": {"createdAt": "2026-10-01T10:00:00Z"},
            "source_inventory": [
                {"key": "ga4", "selected": True, "status": "Selected"},
                {"key": "clarity", "selected": True, "status": "Connected"},
            ],
        })
        states = {row["key"]: row["state"] for row in rows}
        self.assertEqual(states["ga4"], "missing")
        self.assertEqual(states["clarity"], "connected")

    def test_failed_sitemap_attempts_are_not_reported_as_connected(self):
        rows = data_coverage({
            "sitemap": [
                {"requested_url": "https://example.com/sitemap.xml", "parse_status": "failed", "parse_error": "received HTML"},
                {"requested_url": "https://example.com/sitemap_index.xml", "parse_status": "failed", "parse_error": "received HTML"},
            ],
            "source_inventory": [{"key": "sitemap", "selected": False, "status": "Not selected"}],
        })
        sitemap = next(row for row in rows if row["key"] == "sitemap")
        self.assertEqual(sitemap["state"], "failed")
        self.assertIn("none returned a usable inventory", sitemap["detail"])

    def test_successfully_parsed_sitemap_source_is_connected(self):
        rows = data_coverage({
            "sitemap": [{"parse_status": "parsed", "observed_at": "2026-11-18T00:00:00Z"}],
            "sitemap_urls": [],
        })
        self.assertEqual(next(row for row in rows if row["key"] == "sitemap")["state"], "connected")


if __name__ == "__main__":
    unittest.main()
