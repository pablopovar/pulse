from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from db.sqlite import connect_sqlite
from jobs.store import enqueue_job, set_job_stage
from entities.crawler.frontier import get_policy

RESEARCH_DB = Path(os.environ.get("RESEARCH_DB", "/data/audit/research.db"))

def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def result(status, **refs):
    return {"status": status, "result_ref": refs}

def _require_owned(ok: bool, *, stage: str):
    if not ok:
        raise RuntimeError(f"Durable job ownership lost during {stage}.")

def _research_db():
    return connect_sqlite(RESEARCH_DB)


def schedule_background_crawl(domain, policy, *, exclude_job_id="", available_at=None):
    if not policy["background_enabled"]:
        return None
    with connect_sqlite(RESEARCH_DB, readonly=True) as con:
        remaining = con.execute(
            """
            SELECT COUNT(*) AS n FROM crawl_url_inventory
            WHERE domain=? COLLATE NOCASE AND eligibility='eligible' AND last_crawled_at IS NULL
            """,
            (domain,),
        ).fetchone()["n"]
        active = con.execute(
            """
            SELECT 1 FROM durable_job
            WHERE domain=? COLLATE NOCASE AND job_type='background_crawl'
              AND status IN ('queued','running','paused') AND id<>?
            LIMIT 1
            """,
            (domain, exclude_job_id),
        ).fetchone()
    if not remaining or active:
        return None
    available = available_at or (
        datetime.now(timezone.utc)
        + timedelta(seconds=int(policy["batch_cooldown_seconds"]))
    ).isoformat(timespec="seconds")
    return enqueue_job(
        RESEARCH_DB,
        "background_crawl",
        domain=domain,
        payload={"domain": domain},
        max_attempts=3,
        available_at=available,
    )

def ensure_crawl(job):
    p = job["payload"]
    rid = job["id"]
    with connect_sqlite(RESEARCH_DB) as con:
        row = con.execute(
            "SELECT id,status FROM crawl_run WHERE execution_run_id=?", (rid,)
        ).fetchone()
        if row:
            return int(row["id"]), str(row["status"])
        urls = p.get("selected_urls") or []
        cur = con.execute(
            """
            INSERT INTO crawl_run(
                domain,base_url,status,page_cap,delay_ms,obey_robots,
                report_scope,selected_urls_json,execution_run_id,crawl_mode,configuration_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                p["domain"], p.get("base_url") or "https://" + p["domain"], "queued",
                int(p.get("page_cap") or len(urls) or 100), int(p.get("delay_ms") or 0),
                int(bool(p.get("obey_robots", True))), p.get("report_scope") or "",
                json.dumps(urls), rid, p.get("crawl_mode") or "initial", json.dumps(p),
            ),
        )
        con.commit()
        return int(cur.lastrowid), "queued"

def reset_crawl(run_id):
    with connect_sqlite(RESEARCH_DB) as con:
        con.execute("DELETE FROM crawl_issue WHERE crawl_run_id=?", (run_id,))
        con.execute("DELETE FROM crawl_link WHERE crawl_run_id=?", (run_id,))
        con.execute("DELETE FROM crawl_page WHERE crawl_run_id=?", (run_id,))
        con.execute(
            """
            UPDATE crawl_run
            SET status='queued',started_at=NULL,completed_at=NULL,error=NULL,
                pages_discovered=0,pages_crawled=0,pages_failed=0
            WHERE id=?
            """,
            (run_id,),
        )
        con.commit()

def resume_crawl(run_id, job_id, worker_id):
    from entities.crawler.seo import _require_crawl_owner

    with connect_sqlite(RESEARCH_DB) as con:
        con.execute("BEGIN IMMEDIATE")
        _require_crawl_owner(con, run_id, job_id, worker_id)
        con.execute(
            """
            UPDATE crawl_frontier
            SET state='queued',reason='resumed_after_interruption',updated_at=?
            WHERE crawl_run_id=? AND state='fetching'
            """,
            (now(), run_id),
        )
        con.execute(
            "UPDATE crawl_run SET status='queued',completed_at=NULL,error=NULL,current_url='' WHERE id=?",
            (run_id,),
        )
        con.commit()

def run_crawl(job, worker_id):
    from entities.crawler.seo import crawl_worker

    p = job["payload"]
    run_id, status = ensure_crawl(job)
    if status in {"completed", "partial"}:
        return result(status, crawl_run_id=run_id)
    _require_owned(
        set_job_stage(RESEARCH_DB, job["id"], worker_id=worker_id, stage="crawl"),
        stage="crawl",
    )
    if status in {"running", "paused", "failed"}:
        resume_crawl(run_id, job["id"], worker_id)
    urls = p.get("selected_urls") or None
    crawl_worker(
        run_id,
        p["domain"],
        p.get("base_url") or "https://" + p["domain"],
        int(p.get("page_cap") or len(urls or []) or 100),
        int(p.get("delay_ms") or 0),
        bool(p.get("obey_robots", True)),
        _research_db,
        urls,
        bool(p.get("follow_links", not bool(urls))),
        crawl_mode=p.get("crawl_mode") or "initial",
        execution_run_id=job["id"],
        worker_id=worker_id,
        priority_urls=p.get("priority_urls") or [],
        browser_captures=p.get("browser_captures") or {},
    )
    with connect_sqlite(RESEARCH_DB, readonly=True) as con:
        row = con.execute("SELECT status,error FROM crawl_run WHERE id=?", (run_id,)).fetchone()
    status = str(row["status"] or "failed")
    if status == "failed":
        raise RuntimeError(row["error"] or "crawl failed")
    return result(status, crawl_run_id=run_id)

def run_background_crawl(job, worker_id):
    p = job["payload"]
    domain = p["domain"]
    with connect_sqlite(RESEARCH_DB) as con:
        policy = get_policy(con, domain)
        con.commit()
    if not policy["background_enabled"]:
        return result("completed", background="disabled")
    outcome = run_crawl(
        {
            **job,
            "payload": {
                **p,
                "domain": domain,
                "base_url": p.get("base_url") or "https://" + domain,
                "page_cap": min(
                    int(p.get("page_cap") or policy["max_urls_per_batch"]),
                    int(policy["max_urls_per_batch"]),
                ),
                "delay_ms": int(p.get("delay_ms") or policy["delay_ms"]),
                "obey_robots": bool(policy["obey_robots"]),
                "report_scope": "background",
                "selected_urls": [],
                "follow_links": True,
                "crawl_mode": "background",
            },
        },
        worker_id,
    )
    with connect_sqlite(RESEARCH_DB, readonly=True) as con:
        run = con.execute(
            "SELECT cooldown_until FROM crawl_run WHERE id=?",
            (outcome.get("result_ref") or {}).get("crawl_run_id"),
        ).fetchone()
    schedule_background_crawl(
        domain,
        policy,
        exclude_job_id=job["id"],
        available_at=run["cooldown_until"] if run and run["cooldown_until"] else None,
    )
    return outcome
