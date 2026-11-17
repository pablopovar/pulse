from reports.dataset_movement import has_material_movement


def test_run_timestamps_order_and_formatting_do_not_count_as_movement():
    previous = {
        "generated_at": "2026-10-01T10:00:00Z",
        "audit_signals": [{"path": "/a", "title": "Heading", "observed_status": "PASS", "evidence": "  Good\n heading "}],
        "manual_ai_snapshot": {"answers": [{"question": "Q1", "answer": "One"}, {"question": "Q2", "answer": "Two"}]},
    }
    current = {
        "generated_at": "2026-10-02T10:00:00Z",
        "audit_signals": [{"evidence": "Good heading", "observed_status": "PASS", "title": "Heading", "path": "/a"}],
        "manual_ai_snapshot": {"answers": [{"question": "Q2", "answer": "Two"}, {"question": "Q1", "answer": "One"}]},
    }
    assert not has_material_movement(previous, current)


def test_reportable_evidence_change_counts_as_movement():
    assert has_material_movement(
        {"audit_signals": [{"path": "/", "observed_status": "PASS"}]},
        {"audit_signals": [{"path": "/", "observed_status": "FAIL"}]},
    )


def test_reanalysis_without_new_collection_evidence_does_not_move_dataset():
    previous = {
        "audit_signals": [],
        "manual_ai_snapshot": {
            "phase1_state2_chatgpt_response": "same saved response",
            "analysis_text": "Earlier interpretation",
            "analysis_model": "model-a",
        },
    }
    current = {
        "audit_signals": [],
        "manual_ai_snapshot": {
            "phase1_state2_chatgpt_response": "same saved response",
            "analysis_text": "New interpretation of the same data",
            "analysis_model": "model-b",
        },
    }
    assert not has_material_movement(previous, current)
