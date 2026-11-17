from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from db.sqlite import connect_sqlite
from jobs.store import set_job_stage
from entities.interpretation.manual_ai_analysis import run_analysis as run_manual_ai_analysis

RESEARCH_DB = Path(os.environ.get("RESEARCH_DB", "/data/audit/research.db"))


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def result(status, **refs):
    return {"status": status, "result_ref": refs}


def _require_owned(ok: bool, *, stage: str):
    if not ok:
        raise RuntimeError(f"Durable job ownership lost during {stage}.")


def run_ai(job, worker_id):
    p = job["payload"]
    rid = job["id"]
    src = p["source_snapshot"]
    prm = p["parameters"]
    ts = now()
    with connect_sqlite(RESEARCH_DB) as con:
        row = con.execute(
            "SELECT status FROM manual_ai_analysis_run WHERE run_id=?", (rid,)
        ).fetchone()
        if row and row["status"] == "completed":
            return result("completed", manual_ai_analysis_run_id=rid)
        con.execute(
            """
            INSERT INTO manual_ai_analysis_run(
                run_id,domain,status,provider,model,parameters_json,source_snapshot_json,
                started_at,created_at,updated_at
            ) VALUES (?,?, 'running', ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id) DO UPDATE SET
                status='running',error_json='{}',started_at=excluded.started_at,
                completed_at=NULL,updated_at=excluded.updated_at
            """,
            (
                rid, p["domain"], prm.get("provider") or "", prm.get("model") or "",
                json.dumps(prm), json.dumps(src), ts, ts, ts,
            ),
        )
        con.commit()
    _require_owned(
        set_job_stage(RESEARCH_DB, rid, worker_id=worker_id, stage="ai_analysis"),
        stage="ai_analysis",
    )
    try:
        analysis = run_manual_ai_analysis(
            src,
            prm.get("model") or "",
            prm.get("system_prompt") or "",
            provider=prm.get("provider") or "ollama",
            reasoning_effort=prm.get("reasoning_effort") or "high",
            temperature=float(prm.get("temperature", .1)),
            top_p=float(prm.get("top_p", .9)),
            max_output_tokens=int(prm.get("max_output_tokens", 8000)),
        )
    except Exception as exc:
        err = {"kind": exc.__class__.__name__, "message": str(exc), "stage": "provider_execution", "at": now()}
        with connect_sqlite(RESEARCH_DB) as con:
            con.execute(
                "UPDATE manual_ai_analysis_run SET status='failed',error_json=?,completed_at=?,updated_at=? WHERE run_id=?",
                (json.dumps(err), now(), now(), rid),
            )
            con.commit()
        raise

    ts = now()
    with connect_sqlite(RESEARCH_DB) as con:
        con.execute("BEGIN IMMEDIATE")
        owned = con.execute(
            """
            SELECT 1 FROM durable_job
            WHERE id=? AND status='running' AND worker_id=?
              AND lease_expires_at IS NOT NULL AND lease_expires_at>=?
            """,
            (rid, worker_id, ts),
        ).fetchone()
        if owned is None:
            con.rollback()
            raise RuntimeError("Durable job ownership lost before AI current-state publication.")
        current = con.execute(
            "SELECT question_set_version FROM manual_ai_source WHERE domain=? COLLATE NOCASE",
            (p["domain"],),
        ).fetchone()
        newest_analysis = con.execute(
            "SELECT id FROM durable_job WHERE domain=? COLLATE NOCASE AND job_type='manual_ai_analysis' ORDER BY created_at DESC,id DESC LIMIT 1",
            (p["domain"],),
        ).fetchone()
        rows = con.execute(
            "SELECT * FROM manual_ai_state_source WHERE domain=? COLLATE NOCASE",
            (p["domain"],),
        ).fetchall()
        config_row = con.execute(
            "SELECT brand_aliases_json FROM client_report_config WHERE domain=? COLLATE NOCASE",
            (p["domain"],),
        ).fetchone()
        same_revision = bool(
            current
            and int(current["question_set_version"]) == int(src.get("question_set_version") or 1)
            and newest_analysis
            and newest_analysis["id"] == rid
        )
        for row in rows:
            prefix = f"{row['phase']}_{row['state']}"
            same_revision &= str(row["prompt_text"] or "") == str(src.get(f"{prefix}_prompt_text") or "")
            for provider_name in ("chatgpt", "claude", "gemini"):
                key = f"{provider_name}_response"
                same_revision &= str(row[key] or "") == str(src.get(f"{prefix}_{key}") or "")
        try:
            current_aliases = json.loads(config_row["brand_aliases_json"] or "[]") if config_row else []
        except (TypeError, ValueError):
            current_aliases = []
        same_revision &= current_aliases == (src.get("brand_aliases") or [])
        con.execute(
            "UPDATE manual_ai_analysis_run SET status='completed',analysis_text=?,error_json='{}',completed_at=?,updated_at=? WHERE run_id=?",
            (analysis, ts, ts, rid),
        )
        if not same_revision:
            con.commit()
            return result("completed", manual_ai_analysis_run_id=rid, current_state="superseded")
        con.execute(
            """
            UPDATE manual_ai_source
            SET analysis_provider=?,analysis_model=?,analysis_reasoning_effort=?,
                analysis_temperature=?,analysis_top_p=?,analysis_max_output_tokens=?,
                analysis_system_prompt_version=?,analysis_parameters_json=?,analysis_system_prompt=?,
                analysis_text=?,analysis_status='success',analysis_error='',analysis_updated_at=?,updated_at=?
            WHERE domain=? COLLATE NOCASE
            """,
            (
                prm.get("provider") or "ollama", prm.get("model") or "",
                prm.get("reasoning_effort") or "high", float(prm.get("temperature", .1)),
                float(prm.get("top_p", .9)), int(prm.get("max_output_tokens", 8000)),
                int(prm.get("system_prompt_version", 1)), json.dumps(prm),
                prm.get("system_prompt") or "", analysis, ts, ts, p["domain"],
            ),
        )
        con.commit()
    return result("completed", manual_ai_analysis_run_id=rid)
