from entities.crawler.browser_capture import looks_like_interstitial
from entities.interpretation import geo_engine
from db.migrate import migrate_up
from db.sqlite import connect_sqlite
from entities.crawler.resource_outcome import persist_resource_outcome, response_evidence
from entities.crawler import seo as crawler_seo
from jobs import workflows
import base64


def test_challenge_detector_targets_common_passive_interstitials():
    assert looks_like_interstitial("<html><title>One moment, please</title></html>")
    assert looks_like_interstitial("Please wait while your request is being verified")
    assert not looks_like_interstitial("<html><title>Arroba Soluciones IT</title><body>Soporte y redes</body></html>")


def test_geo_capture_audits_supplied_rendered_dom_without_refetch(monkeypatch):
    def fail_fetch(*_args, **_kwargs):
        raise AssertionError("The saved rendered page should be audited, not refetched.")

    from entities.crawler import page_capture
    monkeypatch.setattr(page_capture.safe_fetcher, "get", fail_fetch)
    monkeypatch.setattr(page_capture, "_supporting_file", lambda *_args: (404, ""))
    captured = {
        "requested_url": "https://example.test/",
        "final_url": "https://example.test/",
        "status_code": 200,
        "content_type": "text/html; charset=utf-8",
        "headers": {"content-type": "text/html; charset=utf-8"},
        "html": "<html lang='es'><head><title>Arroba</title><meta name='description' content='Servicios IT'></head><body><h1>Servicios IT</h1><p>Contenido real de la página renderizada.</p></body></html>",
        "capture_method": "browser_rendered",
        "fetched_at": "2026-11-18T12:00:00+00:00",
    }
    report = geo_engine.build_report("https://example.test/", captured=captured)
    assert report["capture"]["title"] == "Arroba"
    assert report["capture"]["h1s"] == ["Servicios IT"]
    assert report["capture"]["capture_method"] == "browser_rendered"


def test_report_audit_loads_crawl_capture_from_persisted_resource(tmp_path, monkeypatch):
    db = tmp_path / "research.db"
    migrate_up(db)
    monkeypatch.setattr(workflows, "RESEARCH_DB", db)
    html = b"<html><head><title>Captured once</title></head><body><h1>Stored evidence</h1></body></html>"
    with connect_sqlite(db) as con:
        run_id = con.execute(
            "INSERT INTO crawl_run(domain,base_url,status,page_cap,delay_ms,obey_robots) VALUES (?,?,?,?,?,?)",
            ("example.test", "https://example.test/", "completed", 1, 0, 1),
        ).lastrowid
        page_id = con.execute(
            "INSERT INTO site_page(domain,url,path,discovered_at,updated_at) VALUES (?,?,?,?,?)",
            ("example.test", "https://example.test/", "/", "now", "now"),
        ).lastrowid
        evidence = response_evidence(
            requested_url="https://example.test/", final_url="https://example.test/", status=200,
            headers={"content-type": "text/html; charset=utf-8"}, body=html,
        )
        evidence.update({"capture_method": "browser_rendered", "observed_at": "2026-11-18T12:00:00+00:00"})
        persist_resource_outcome(con, crawl_run_id=run_id, domain="example.test", outcome=evidence)
    pages = workflows.audit_pages("example.test", [page_id], run_id)
    assert pages[0]["_capture"]["capture_method"] == "browser_rendered"
    assert "Stored evidence" in pages[0]["_capture"]["html"]


def test_operator_browser_capture_is_persisted_through_normal_crawl(tmp_path, monkeypatch):
    db = tmp_path / "research.db"
    migrate_up(db)
    domain = "example.test"
    url = f"https://{domain}/"
    html = b"<html lang='es'><head><title>Observed in browser</title></head><body><h1>Visible page</h1></body></html>"
    with connect_sqlite(db) as con:
        run_id = con.execute(
            "INSERT INTO crawl_run(domain,base_url,status,page_cap,delay_ms,obey_robots) VALUES (?,?,?,?,?,?)",
            (domain, f"https://{domain}/", "queued", 1, 0, 1),
        ).lastrowid
        inventory_id = con.execute(
            "INSERT INTO crawl_url_inventory(domain,url,eligibility,discovered_at,updated_at) VALUES (?,?,?,?,?)",
            (domain, url, "eligible", "now", "now"),
        ).lastrowid
        con.execute(
            "INSERT INTO crawl_frontier(crawl_run_id,url_inventory_id,state,queued_at,updated_at) VALUES (?,?, 'queued','now','now')",
            (run_id, inventory_id),
        )
        con.commit()

    monkeypatch.setattr(crawler_seo, "RESEARCH_DB_PATH", db)
    monkeypatch.setattr(crawler_seo, "build_robot_parser", lambda *_: (None, "", ""))
    monkeypatch.setattr(crawler_seo, "inspect_agent_readiness_sources", lambda *_: [])
    monkeypatch.setattr(crawler_seo, "fetch", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must use supplied browser capture")))

    status = crawler_seo.crawl_worker(
        run_id, domain, f"https://{domain}/", 1, 0, True,
        lambda: connect_sqlite(db),
        browser_captures={url: {
            "status_code": 200,
            "final_url": url,
            "content_type": "text/html; charset=utf-8",
            "headers": {"content-type": "text/html; charset=utf-8"},
            "body_base64": base64.b64encode(html).decode("ascii"),
            "observed_at": "2026-11-18T16:00:00+00:00",
            "provenance_note": "Captured from the live site in an operator browser session.",
        }},
    )

    assert status == "completed"
    with connect_sqlite(db, readonly=True) as con:
        page = con.execute("SELECT title,h1_json,status_code FROM crawl_page WHERE crawl_run_id=?", (run_id,)).fetchone()
        evidence = con.execute("SELECT capture_method,crawl_state,audit_state,body_retained,response_sha256 FROM resource_outcome WHERE crawl_run_id=?", (run_id,)).fetchone()
    assert page["title"] == "Observed in browser"
    assert page["h1_json"] == '["Visible page"]'
    assert page["status_code"] == 200
    assert evidence["capture_method"] == "operator_browser"
    assert evidence["crawl_state"] == "fetched"
    assert evidence["audit_state"] == "audited"
    assert evidence["body_retained"] == 1
    assert evidence["response_sha256"]
