"""Report assembly must use the run IDs returned by its own refresh job."""

import sqlite3

import pytest

from services import report_data


class EmptyAdapter:
    def __init__(self, path):
        pass

    def report_core(self, site_id):
        return {}

    def enrich_report(self, data, site_id, domain):
        return data


def _evidence_db(tmp_path, monkeypatch):
    path = tmp_path / "research.db"
    with sqlite3.connect(path) as con:
        con.executescript("""
            CREATE TABLE audit_run (
                id INTEGER PRIMARY KEY, domain TEXT, execution_run_id TEXT, status TEXT
            );
            CREATE TABLE crawl_run (
                id INTEGER PRIMARY KEY, domain TEXT, execution_run_id TEXT, status TEXT
            );
            INSERT INTO audit_run VALUES (1, 'example.com', 'A', 'completed');
            INSERT INTO crawl_run VALUES (11, 'example.com', 'A', 'completed');
            INSERT INTO audit_run VALUES (2, 'example.com', 'B', 'completed');
            INSERT INTO crawl_run VALUES (22, 'example.com', 'B', 'completed');
        """)
    monkeypatch.setattr(report_data, "OpenGSCAdapter", EmptyAdapter)
    # Keep this fixture focused on run selection; ancillary source tables are
    # exercised in their own integration tests.
    monkeypatch.setattr(report_data, "_rows", lambda *args, **kwargs: [])
    return path


def _collect(path, **overrides):
    args = dict(
        domain="example.com", site_id=None, seo_db=path, research_db=path,
        execution_run_id="A", audit_run_id=1, crawl_run_id=11,
    )
    args.update(overrides)
    return report_data.collect_report_data(**args)


def test_overlapping_refresh_uses_its_own_evidence(tmp_path, monkeypatch):
    path = _evidence_db(tmp_path, monkeypatch)
    result = _collect(path)
    assert (result["audit"]["id"], result["crawl"]["id"]) == (1, 11)
    assert result["observation_provenance"]["execution_run_id"] == "A"
    assert result["observation_provenance"]["inputs_linked"] is True


@pytest.mark.parametrize("overrides", [
    {"audit_run_id": 2},
    {"crawl_run_id": 22},
    {"audit_run_id": 999},
    {"crawl_run_id": 999},
    {"domain": "other.com"},
    {"execution_run_id": "other-job"},
])
def test_mismatched_or_missing_evidence_refuses_assembly(tmp_path, monkeypatch, overrides):
    path = _evidence_db(tmp_path, monkeypatch)
    with pytest.raises(RuntimeError, match="Report evidence missing or inconsistent"):
        _collect(path, **overrides)


def test_incomplete_audit_refuses_assembly(tmp_path, monkeypatch):
    path = _evidence_db(tmp_path, monkeypatch)
    with sqlite3.connect(path) as con:
        con.execute("UPDATE audit_run SET status='partial' WHERE id=1")
    with pytest.raises(RuntimeError, match="Report evidence missing or inconsistent"):
        _collect(path)


def test_missing_research_db_refuses_assembly(tmp_path, monkeypatch):
    monkeypatch.setattr(report_data, "OpenGSCAdapter", EmptyAdapter)
    with pytest.raises(RuntimeError, match="Report evidence missing or inconsistent"):
        _collect(tmp_path / "absent.db")


def test_crawl_link_summary_limits_orphan_candidates_to_fetched_pages():
    pages = [
        {"url": "https://example.com/", "path": "/"},
        {"url": "https://example.com/about", "path": "/about"},
        {"url": "https://example.com/isolated", "path": "/isolated"},
    ]
    links = [
        {"source_url": pages[0]["url"], "target_url": pages[1]["url"], "internal": 1, "anchor_text": "About us"},
        {"source_url": pages[0]["url"], "target_url": "https://outside.test/", "internal": 0, "anchor_text": ""},
        {"source_url": pages[1]["url"], "target_url": pages[2]["url"], "internal": 1, "anchor_text": "Read more"},
    ]
    summary = report_data.summarize_crawl_links(pages, links)
    assert [page["observed_inbound_links"] for page in pages] == [0, 1, 1]
    assert summary["internal_edges"] == 2
    assert summary["external_edges"] == 1
    assert summary["unlabeled_edges"] == 1
    assert summary["vague_label_edges"] == 1
    assert summary["orphan_candidates"] == 1
    assert "not site-wide orphan proof" in summary["orphan_basis"]


def test_report_assembly_includes_crawl_pages_and_link_edges(tmp_path, monkeypatch):
    path = tmp_path / "research.db"
    with sqlite3.connect(path) as con:
        con.executescript("""
            CREATE TABLE audit_run (id INTEGER PRIMARY KEY, domain TEXT, execution_run_id TEXT, status TEXT);
            CREATE TABLE crawl_run (id INTEGER PRIMARY KEY, domain TEXT, execution_run_id TEXT, status TEXT, pages_discovered INTEGER, pages_crawled INTEGER, pages_failed INTEGER);
            CREATE TABLE crawl_issue (id INTEGER PRIMARY KEY, crawl_run_id INTEGER, severity TEXT, title TEXT, detail TEXT, page_url TEXT);
            CREATE TABLE crawl_page (crawl_run_id INTEGER, path TEXT, url TEXT, status_code INTEGER, title TEXT, description TEXT, canonical TEXT, word_count INTEGER, internal_links INTEGER, external_links INTEGER, image_count INTEGER, images_json TEXT, title_count INTEGER, images_missing_alt INTEGER, schema_types_json TEXT, indexable INTEGER, response_ms INTEGER, error TEXT, content_type TEXT, content_bytes INTEGER, resource_type TEXT, response_sha256 TEXT, audit_status TEXT, observed_at TEXT, page_type TEXT, page_type_confidence REAL);
            CREATE TABLE crawl_link (crawl_run_id INTEGER, source_url TEXT, target_url TEXT, internal INTEGER, rel TEXT, anchor_text TEXT);
            INSERT INTO audit_run VALUES (1, 'example.com', 'A', 'completed');
            INSERT INTO crawl_run VALUES (11, 'example.com', 'A', 'completed', 2, 2, 0);
            INSERT INTO crawl_page VALUES (11, '/', 'https://example.com/', 200, 'Home', '', '', 10, 1, 0, 0, '[{"src":"/hero.png","alt":"Hero","width":"600","height":"400"}]', 1, 0, '[]', 1, 25, NULL, 'text/html', 1000, 'html', '', 'audited', '', 'homepage', 1.0);
            INSERT INTO crawl_page VALUES (11, '/about', 'https://example.com/about', 200, 'About', '', '', 10, 0, 0, 0, '[]', 1, 0, '[]', 1, 30, NULL, 'text/html', 800, 'html', '', 'audited', '', 'about', 1.0);
            INSERT INTO crawl_link VALUES (11, 'https://example.com/', 'https://example.com/about', 1, '', 'About us');
        """)
    monkeypatch.setattr(report_data, "OpenGSCAdapter", EmptyAdapter)
    result = report_data.collect_report_data(
        domain="example.com", site_id=None, seo_db=path, research_db=path,
        execution_run_id="A", audit_run_id=1, crawl_run_id=11,
    )
    assert len(result["crawl_pages"]) == 2
    assert result["crawl_pages"][1]["observed_inbound_links"] == 1
    assert result["crawl_links"][0]["anchor_text"] == "About us"
    assert result["crawl_images"][0]["src"] == "/hero.png"
    assert result["crawl_pages"][0]["images_missing_declared_dimensions"] == 0
