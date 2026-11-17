from db.migrate import migrate_up
from db.sqlite import connect_sqlite
from integrations.dataforseo import connector


def test_dataforseo_settings_use_migrated_schema_without_request_time_ddl(tmp_path):
    db = tmp_path / "pulse.db"
    migrate_up(db)
    assert not hasattr(connector, "ensure_schema")

    with connect_sqlite(db) as con:
        connector.save_project_settings(
            con,
            "example.com",
            enabled=True,
            max_items_per_run=25,
            max_calls_per_run=3,
        )
        row = con.execute(
            "SELECT * FROM extension_project WHERE domain=? AND extension_key='dataforseo'",
            ("example.com",),
        ).fetchone()
    assert row["enabled"] == 1
    assert row["max_items_per_run"] == 25
    assert row["max_calls_per_run"] == 3


def test_dataforseo_kill_switch_upserts_atomically(tmp_path):
    db = tmp_path / "pulse.db"
    migrate_up(db)
    with connect_sqlite(db) as con:
        connector.set_kill_switch(con, True)
        assert con.execute(
            "SELECT kill_switch FROM extension_global WHERE extension_key='dataforseo'"
        ).fetchone()["kill_switch"] == 1
        connector.set_kill_switch(con, False)
        assert con.execute(
            "SELECT kill_switch FROM extension_global WHERE extension_key='dataforseo'"
        ).fetchone()["kill_switch"] == 0


def test_enabled_dataforseo_pull_persists_bounded_report_payload(monkeypatch, tmp_path):
    import json
    from integrations.dataforseo import connector

    db = tmp_path / "pulse.db"
    migrate_up(db)
    monkeypatch.setenv("DATAFORSEO_LOGIN", "test-login")
    monkeypatch.setenv("DATAFORSEO_PASSWORD", "test-password")
    monkeypatch.delenv("DATAFORSEO_KILL_SWITCH", raising=False)
    responses = iter([
        {"status_code": 20000, "tasks": [{"status_code": 20000, "cost": 0.01, "result": [{"items": [{"total_count": 3}]}]}]},
        {"status_code": 20000, "tasks": [{"status_code": 20000, "cost": 0.01, "result": [{"items": [{"keyword_data": {"keyword": "worker center", "keyword_info": {"search_volume": 90}}}]}]}]},
    ])

    class Response:
        def __init__(self, payload): self.payload = payload
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self): return json.dumps(self.payload).encode()

    def fake_urlopen(request, timeout):
        assert timeout == 30
        return Response(next(responses))

    monkeypatch.setattr(connector.urllib.request, "urlopen", fake_urlopen)
    with connect_sqlite(db) as con:
        connector.save_project_settings(con, "example.com", enabled=True, max_items_per_run=4, max_calls_per_run=2)
        result = connector.minimal_conversation_starter(con, "example.com", report_run_id="report-run")
        row = con.execute("SELECT payload_json FROM dataforseo_snapshot WHERE report_run_id='report-run'").fetchone()
    assert "ranked_keywords" in result
    assert "domain_rank_overview" in result
    assert "ranked_keywords" in row["payload_json"]
