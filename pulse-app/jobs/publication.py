from __future__ import annotations

import json
from entities.interpretation.recommendation_tracking import _apply_recommendation_updates, _recommendation_updates
from entities.interpretation.report_view import prepare_report_view
from entities.evidence_visualization.dataset_movement import has_material_movement

from datetime import datetime, timezone
from pathlib import Path

from db.sqlite import connect_sqlite


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def publish_report_if_owned(
    db_path: str | Path,
    *,
    job_id: str,
    worker_id: str,
    domain: str,
    report_id: str,
) -> str | bool:
    """Publish one prepared report only while this worker still owns the job.

    The ownership check, current-report pointer update, and publication-state
    transition occur under the same SQLite write transaction. A stale worker
    may leave a staged report_session artifact, but it cannot advance the
    domain's current Pulse state.
    """
    now = _now()
    with connect_sqlite(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        owned = con.execute(
            """
            SELECT 1
            FROM durable_job
            WHERE id=?
              AND status='running'
              AND worker_id=?
              AND lease_expires_at IS NOT NULL
              AND lease_expires_at>=?
            """,
            (job_id, worker_id, now),
        ).fetchone()
        if owned is None:
            con.rollback()
            return False

        report = con.execute(
            """
            SELECT id,snapshot_json
            FROM report_session
            WHERE id=?
              AND domain=? COLLATE NOCASE
              AND execution_run_id=?
            """,
            (report_id, domain, job_id),
        ).fetchone()
        if report is None:
            con.rollback()
            raise RuntimeError(
                "Cannot publish report: report_session does not belong to the durable job."
            )

        snapshot = json.loads(report["snapshot_json"])
        quality = prepare_report_view(snapshot).get("report_quality") or {}
        if quality.get("blocking"):
            con.rollback()
            raise RuntimeError("Report quality blocked publication: " + "; ".join(quality.get("errors") or []))

        con.execute(
            """
            UPDATE durable_job
            SET stage='publish',publication_status='publishing',updated_at=?
            WHERE id=? AND status='running' AND worker_id=?
            """,
            (now, job_id, worker_id),
        )

        living = con.execute(
            "SELECT baseline_report_id,current_report_id FROM domain_report WHERE domain=? COLLATE NOCASE",
            (domain,),
        ).fetchone()
        if living and living["current_report_id"] == report_id:
            con.commit()
            return "movement"
        previous = None
        if living and living["current_report_id"]:
            previous_row = con.execute(
                "SELECT snapshot_json FROM report_session WHERE id=? AND domain=? COLLATE NOCASE",
                (living["current_report_id"], domain),
            ).fetchone()
            if previous_row:
                previous = json.loads(previous_row["snapshot_json"])

        # The first successful observation establishes a baseline. Later runs
        # retain only material evidence movement; timestamps and formatting do
        # not create a new snapshot or advance the live dataset.
        outcome = "movement" if previous is None or has_material_movement(previous, snapshot) else "no_movement"
        if outcome == "no_movement":
            con.execute("DELETE FROM report_session WHERE id=?", (report_id,))
            changed = con.execute(
                """
                UPDATE durable_job
                SET publication_status='no_movement',updated_at=?
                WHERE id=? AND status='running' AND worker_id=?
                  AND lease_expires_at IS NOT NULL AND lease_expires_at>=?
                """,
                (now, job_id, worker_id, now),
            ).rowcount
            if changed != 1:
                con.rollback()
                return False
            con.commit()
            return "no_movement"

        if living:
            con.execute(
                """
                UPDATE domain_report
                SET current_report_id=?,updated_at=?
                WHERE domain=? COLLATE NOCASE
                """,
                (report_id, now, domain),
            )
        else:
            con.execute(
                """
                INSERT INTO domain_report(
                    domain,baseline_report_id,current_report_id,created_at,updated_at
                ) VALUES (?,?,?,?,?)
                """,
                (domain, report_id, report_id, now, now),
            )

        changed = con.execute(
            """
            UPDATE durable_job
            SET publication_status='published',updated_at=?
            WHERE id=?
              AND status='running'
              AND worker_id=?
              AND lease_expires_at IS NOT NULL
              AND lease_expires_at>=?
            """,
            (now, job_id, worker_id, now),
        ).rowcount
        if changed != 1:
            con.rollback()
            return False

        updates=_recommendation_updates(con,domain,snapshot)
        if updates:
            tracking=dict(snapshot.get("recommendation_tracking") or {})
            for key,status in updates.items():
                if key in tracking:
                    tracking[key]={**tracking[key], "status":status, "updated_at":now}
            snapshot["recommendation_tracking"]=tracking
            con.execute(
                "UPDATE report_session SET snapshot_json=? WHERE id=?",
                (json.dumps(snapshot,separators=(",",":")),report_id),
            )
        _apply_recommendation_updates(con,domain,updates,now)
        con.commit()
        return outcome
