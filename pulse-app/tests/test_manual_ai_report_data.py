from db.migrate import migrate_up
from entities.ai_observations.report_data import manual_ai_source_for_report
from entities.interpretation.manual_ai_analysis import DEFAULT_ANALYSIS_SYSTEM_PROMPT


def test_manual_ai_report_source_loads_defaults_for_unconfigured_domain(tmp_path):
    db = tmp_path / "pulse.db"
    migrate_up(db)

    source = manual_ai_source_for_report(db, "skeenagoldsilver.com")

    assert source["phase1_state1_prompt_text"].startswith(
        "Answer the questions below in one run."
    )
    assert "skeena" in source["phase2_state2_prompt_text"].casefold()
    assert source["analysis_system_prompt"] == DEFAULT_ANALYSIS_SYSTEM_PROMPT
    assert source["evidence_state"] == "unavailable"
    assert source["provider_runs"] == 0
