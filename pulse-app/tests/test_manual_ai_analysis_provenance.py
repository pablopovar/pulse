import json

import pytest

from db.migrate import migrate_up
from db.sqlite import connect_sqlite
from reports.manual_ai_analysis import build_packet, run_analysis
from services.manual_ai_report import attach_analysis_provenance


def _source():
    return {
        "domain": "example.com",
        "question_set_version": 7,
        "brand_aliases": ["Example Collective"],
        "brand_alias_evidence": [{"alias": "Example Collective", "url": "https://example.com/about"}],
        "phase1_state2_prompt_text": "1. Where can workers get help?\nRequirements:\nReturn only JSON",
        "phase1_state2_chatgpt_response": "response one",
        "phase1_state2_claude_response": "",
        "phase1_state2_gemini_response": "",
        "phase2_state2_prompt_text": "1. What is Example?\nRequirements:\nReturn only JSON",
        "phase2_state2_chatgpt_response": "response two",
        "phase2_state2_claude_response": "",
        "phase2_state2_gemini_response": "",
        "available": True,
        "analysis_status": "success",
        "analysis_text": "Analysis tied to this evidence.",
    }


def test_analysis_is_current_only_for_exact_saved_evidence_revision(tmp_path):
    db = tmp_path / "pulse.db"
    migrate_up(db)
    source = _source()
    with connect_sqlite(db) as con:
        con.execute(
            "INSERT INTO manual_ai_analysis_run(run_id,domain,status,provider,model,parameters_json,source_snapshot_json,analysis_text,created_at,completed_at,updated_at) "
            "VALUES(?,?,'completed','ollama','test-model',?,?,?,'now','now','now')",
            ("analysis-1", "example.com", json.dumps({"provider": "ollama", "model": "test-model", "system_prompt": "prompt"}), json.dumps(source), source["analysis_text"]),
        )
        con.commit()

    current = attach_analysis_provenance(db, "example.com", source)
    assert current["analysis_current"] is True
    assert current["analysis_run_id"] == "analysis-1"

    changed = dict(source, phase1_state2_chatgpt_response="new response")
    stale = attach_analysis_provenance(db, "example.com", changed)
    assert stale["analysis_current"] is False
    assert stale["analysis_status"] == "stale"

    unavailable = attach_analysis_provenance(db, "example.com", dict(source, available=False))
    assert unavailable["analysis_current"] is False
    assert unavailable["analysis_status"] == "stale"


def test_empty_evidence_is_rejected_before_analysis_provider_call(monkeypatch):
    def unexpected_call(*_args, **_kwargs):
        raise AssertionError("provider endpoint must not be called")

    monkeypatch.setattr("reports.manual_ai_analysis._analysis_endpoint", unexpected_call)
    with pytest.raises(RuntimeError, match="No usable saved answers"):
        run_analysis({}, "test-model", "prompt")


@pytest.mark.parametrize(
    ("model", "expected_effort"),
    [("gpt-4.1-mini", False), ("gpt-5-mini", True), ("o3-mini", True)],
)
def test_openai_reasoning_effort_is_sent_only_to_supported_model_families(
    monkeypatch, model, expected_effort
):
    response = json.dumps({
        "schema_version": "ai-visibility-brand-run.v1",
        "phase": "phase_2",
        "results": [{"question": "What is Example?", "answer": "A supported answer."}],
    })
    source = {
        "phase2_state2_prompt_text": "1. What is Example?\nRequirements:\nReturn only JSON",
        "phase2_state2_chatgpt_response": response,
    }
    captured = {}

    monkeypatch.setattr(
        "reports.manual_ai_analysis._analysis_endpoint",
        lambda _provider: ("https://api.openai.com/v1/chat/completions", "test-key"),
    )

    def fake_http_json(_url, *, body, **_kwargs):
        captured.update(body)
        return {"choices": [{"message": {"content": "Analysis complete."}}]}

    monkeypatch.setattr("reports.manual_ai_analysis._http_json", fake_http_json)
    assert run_analysis(
        source, model, "system prompt", provider="openai", reasoning_effort="high"
    ) == "Analysis complete."
    assert ("reasoning_effort" in captured) is expected_effort


def test_analysis_packet_counts_configured_alias_as_phase_one_brand_visibility():
    response = json.dumps({
        "schema_version": "ai-visibility-discovery-run.v1",
        "phase": "phase_1",
        "results": [{"question": "Where can workers get help?", "answer": "Contact DELIVERISTAS UNIDOS."}],
    })
    packet = json.loads(build_packet({
        "question_set_version": 2,
        "brand_aliases": ["Deliveristas Unidos"],
        "phase1_state2_prompt_text": "1. Where can workers get help?\nRequirements:\nReturn only JSON",
        "phase1_state2_chatgpt_response": response,
    }))
    visibility = packet["phase_1"]["configured_brand_visibility"]
    assert visibility["provider_phase_runs_with_alias_mention"] == 1
    assert visibility["supplied_provider_phase_runs"] == 1
    assert visibility["matched_names_and_questions"][0]["matched_name"] == "DELIVERISTAS UNIDOS"
