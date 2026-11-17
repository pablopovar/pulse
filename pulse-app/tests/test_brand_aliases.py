from db.migrate import migrate_up
from db.sqlite import connect_sqlite
from reports.web_report import save_client_report_config
from services.brand_aliases import alias_mentions_in_response, crawl_alias_evidence, load_brand_aliases


def test_configured_alias_is_attributed_and_crawl_support_is_inspectable(tmp_path):
    db = tmp_path / "pulse.db"
    migrate_up(db)
    save_client_report_config(db, "workersjustice.org", {"brand_aliases": ["Deliveristas Unidos"]})
    with connect_sqlite(db) as con:
        con.execute(
            "INSERT INTO resource_outcome(domain,requested_url,final_url,response_body,observed_at,created_at) VALUES(?,?,?,?,?,?)",
            ("workersjustice.org", "https://www.workersjustice.org/en/ldu", "https://www.workersjustice.org/en/ldu", "Deliveristas Unidos is a Workers Justice Project program.", "2026-10-01T00:00:00Z", "2026-10-01T00:00:00Z"),
        )
        con.commit()
    aliases = load_brand_aliases(db, "workersjustice.org")
    assert aliases == ["Deliveristas Unidos"]
    evidence = crawl_alias_evidence(db, "workersjustice.org", aliases)
    assert evidence[0]["url"] == "https://www.workersjustice.org/en/ldu"

    response = {"results": [{"question": "Q1", "answer": "Contact Deliveristas Unidos."}]}
    mention = alias_mentions_in_response(response, aliases, ["Q1"])[0]
    assert mention["alias"] == "Deliveristas Unidos"
    assert mention["matched_name"] == "Deliveristas Unidos"
    assert alias_mentions_in_response(response, [], ["Q1"]) == []


def test_alias_matching_uses_name_boundaries_and_preserves_surface_form():
    response = {"results": [{"question": "Q1", "answer": "DELIVERISTAS UNIDOS can help."}]}
    assert alias_mentions_in_response(response, ["Deliveristas Unidos"], ["Q1"])[0]["matched_name"] == "DELIVERISTAS UNIDOS"
    assert alias_mentions_in_response(
        {"results": [{"question": "Q1", "answer": "Cart services are available."}]},
        ["Art"], ["Q1"],
    ) == []


def test_partial_monitoring_scope_save_preserves_other_configuration(tmp_path):
    db = tmp_path / "pulse.db"
    migrate_up(db)
    original = {
        "integrations": ["gsc", "manual_ai"],
        "quick_links": [{"label": "About", "href": "#about"}],
        "target_topics": ["worker rights"],
    }
    save_client_report_config(db, "example.com", original)
    saved = save_client_report_config(db, "example.com", {"brand_aliases": ["Example name"]})
    assert saved["integrations"] == original["integrations"]
    assert saved["quick_links"] == original["quick_links"]
    assert saved["target_topics"] == original["target_topics"]
