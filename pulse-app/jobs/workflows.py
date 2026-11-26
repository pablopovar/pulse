from __future__ import annotations

from entities.crawler.execution import (
    ensure_crawl, reset_crawl, resume_crawl, run_crawl, run_background_crawl,
    schedule_background_crawl,
)

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from db.sqlite import connect_sqlite
from jobs.publication import publish_report_if_owned
from jobs.store import enqueue_job, set_job_stage, set_job_publication_status
from entities.crawler.frontier import get_policy
from entities.evidence_visualization.data import collect_report_data
from entities.interpretation.execution import run_ai
from entities.evidence_visualization.report import create_report_session, load_client_report_config
from entities.interpretation.audit_execution import run_audit_pages
from services.domain_registry import get_site
from entities.ai_observations.report_data import manual_ai_source_for_report
from entities.crawler.discovery import set_discovery_state, sync_site_pages
from services.source_inventory import domain_sources_for_site, selected_source_keys, site_id_value
from services.applicability_policy import load_page_type_overrides, load_policy
from integrations.dataforseo import connector as dataforseo_connector

RESEARCH_DB = Path(os.environ.get("RESEARCH_DB", "/data/audit/research.db"))
SEO_DB = Path(os.environ.get("SEO_DB", "/data/opengsc/prod.db"))


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def result(status, **refs):
    return {"status": status, "result_ref": refs}


def _require_owned(ok: bool, *, stage: str):
    if not ok:
        raise RuntimeError(f"Durable job ownership lost during {stage}.")


def _research_db():
    return connect_sqlite(RESEARCH_DB)














def ensure_audit(job, scope):
    with connect_sqlite(RESEARCH_DB) as con:
        row = con.execute(
            "SELECT id,status FROM audit_run WHERE execution_run_id=?", (job["id"],)
        ).fetchone()
        if row:
            return int(row["id"]), str(row["status"])
        cur = con.execute(
            "INSERT INTO audit_run(domain,scope,status,started_at,execution_run_id) VALUES (?,?, 'running', ?, ?)",
            (job["payload"]["domain"], scope, now(), job["id"]),
        )
        con.commit()
        return int(cur.lastrowid), "running"


def reset_audit(run_id, job_id, worker_id):
    from entities.interpretation.audit_execution import _require_audit_owner

    with connect_sqlite(RESEARCH_DB) as con:
        con.execute("BEGIN IMMEDIATE")
        _require_audit_owner(con, run_id, job_id, worker_id)
        ids = [
            int(row["id"])
            for row in con.execute("SELECT id FROM audit_page WHERE audit_run_id=?", (run_id,))
        ]
        for audit_page_id in ids:
            con.execute("DELETE FROM audit_signal WHERE audit_page_id=?", (audit_page_id,))
        con.execute("DELETE FROM audit_page WHERE audit_run_id=?", (run_id,))
        con.execute("DELETE FROM audit_domain_summary WHERE audit_run_id=?", (run_id,))
        con.execute(
            "UPDATE audit_run SET status='running',completed_at=NULL,error='' WHERE id=?", (run_id,)
        )
        con.commit()


def audit_pages(domain, page_ids, crawl_run_id=None):
    with connect_sqlite(RESEARCH_DB, readonly=True) as con:
        if page_ids:
            placeholders = ",".join("?" for _ in page_ids)
            rows = con.execute(
                f"SELECT id,url,path FROM site_page WHERE domain=? AND id IN ({placeholders}) ORDER BY path COLLATE NOCASE",
                [domain, *page_ids],
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT id,url,path FROM site_page WHERE domain=? ORDER BY path COLLATE NOCASE",
                (domain,),
            ).fetchall()
        captures = {}
        if crawl_run_id is not None:
            import base64
            for row in con.execute(
                """SELECT requested_url,final_url,http_status,content_type,response_headers_json,
                          response_body,body_retained,capture_method,capture_metadata_json,observed_at
                   FROM resource_outcome WHERE crawl_run_id=? AND resource_type='html'""",
                (crawl_run_id,),
            ):
                if not row["body_retained"] or not row["response_body"]:
                    continue
                try:
                    html = base64.b64decode(row["response_body"], validate=True).decode("utf-8", errors="replace")
                    headers = json.loads(row["response_headers_json"] or "{}")
                    metadata = json.loads(row["capture_metadata_json"] or "{}")
                except (ValueError, TypeError, json.JSONDecodeError):
                    continue
                capture = {
                    "requested_url": row["requested_url"], "final_url": row["final_url"] or row["requested_url"],
                    "status_code": row["http_status"], "content_type": row["content_type"],
                    "headers": headers, "html": html, "capture_method": row["capture_method"],
                    "fetched_at": row["observed_at"], "capture_metadata": metadata,
                }
                captures[row["requested_url"]] = capture
                captures[row["final_url"]] = capture
        result_rows = [dict(row) for row in rows]
        for page in result_rows:
            page["_capture"] = captures.get(page["url"])
        return result_rows


def run_audit(job, worker_id):
    p = job["payload"]
    _require_owned(
        set_job_stage(RESEARCH_DB, job["id"], worker_id=worker_id, stage="audit"),
        stage="audit",
    )
    run_id, status = ensure_audit(job, p.get("scope") or "whole_site")
    if status in {"completed", "partial"}:
        return result(status, audit_run_id=run_id)
    reset_audit(run_id, job["id"], worker_id)
    pages = audit_pages(p["domain"], p.get("page_ids") or [], p.get("crawl_run_id"))
    if not pages:
        raise RuntimeError(
            "No site pages are available to audit. Run page discovery before the audit."
        )
    status = run_audit_pages(
        RESEARCH_DB, p["domain"], run_id, pages,
        job_id=job["id"], worker_id=worker_id,
    )
    if status == "failed":
        with connect_sqlite(RESEARCH_DB, readonly=True) as con:
            row = con.execute("SELECT error FROM audit_run WHERE id=?", (run_id,)).fetchone()
        raise RuntimeError((row["error"] if row else "") or "audit failed")
    return result(status, audit_run_id=run_id)


def run_page_discovery(job, worker_id):
    p = job["payload"]
    domain = p["domain"]
    rid = job["id"]
    _require_owned(
        set_job_stage(RESEARCH_DB, rid, worker_id=worker_id, stage="page_discovery"),
        stage="page_discovery",
    )
    set_discovery_state(
        RESEARCH_DB, domain, "running", job_id=rid, worker_id=worker_id, error=""
    )
    site = get_site(RESEARCH_DB, domain)
    if not site:
        set_discovery_state(
            RESEARCH_DB,
            domain,
            "failed",
            job_id=rid,
            worker_id=worker_id,
            error="Domain not found.",
        )
        raise RuntimeError(f"Domain not found: {domain}")
    try:
        outcome = sync_site_pages(
            domain,
            research_db=RESEARCH_DB,
            opengsc_db=SEO_DB,
            site_id=site_id_value(site),
            max_depth=int(p.get("max_depth") or 5),
            max_urls=int(p.get("max_urls") or 20_000),
        )
    except Exception as exc:
        set_discovery_state(
            RESEARCH_DB,
            domain,
            "failed",
            job_id=rid,
            worker_id=worker_id,
            error=str(exc),
        )
        raise
    set_discovery_state(
        RESEARCH_DB,
        domain,
        "ready",
        job_id=rid,
        worker_id=worker_id,
        sitemap_source=outcome["sitemap_source"],
        sitemap_count=outcome["sitemap_count"],
        ranking_count=outcome["ranking_count"],
        error="\n".join(outcome.get("warnings") or []),
        successful=True,
    )
    return result(
        "completed",
        sitemap_count=outcome["sitemap_count"],
        ranking_count=outcome["ranking_count"],
        sitemap_source=outcome["sitemap_source"],
    )



def run_report_refresh(job, worker_id):
    p = job["payload"]
    domain = p["domain"]
    rid = job["id"]
    _require_owned(
        set_job_publication_status(
            RESEARCH_DB, rid, worker_id=worker_id, publication_status="not_started"
        ),
        stage="report_refresh",
    )

    with connect_sqlite(RESEARCH_DB) as con:
        policy = get_policy(con, domain)
        con.commit()

    selected_urls = list(dict.fromkeys(str(url) for url in (p.get("selected_urls") or []) if str(url).strip()))
    policy_target = max(1, min(100, int(policy["initial_target"])))
    if selected_urls:
        selected_urls = selected_urls[:policy_target]
        initial_target = len(selected_urls)
    else:
        initial_target = max(1, min(policy_target, int(p.get("initial_target") or policy_target)))
    client_scope = load_client_report_config(RESEARCH_DB, domain)
    run_config_snapshot = {
        "client_config": dict(client_scope),
        "applicability_policy": load_policy(RESEARCH_DB, domain),
        "page_type_overrides": load_page_type_overrides(RESEARCH_DB, domain),
    }
    crawl = run_crawl(
        {
            **job,
            "payload": {
                "domain": domain,
                "base_url": "https://" + domain,
                "page_cap": initial_target,
                "delay_ms": int(p.get("delay_ms") or policy["delay_ms"]),
                "obey_robots": bool(policy["obey_robots"]),
                "report_scope": "report",
                "selected_urls": selected_urls,
                "follow_links": not bool(selected_urls),
                "crawl_mode": "initial",
                # Operator-captured browser evidence is passed through the same
                # durable crawl, audit, snapshot, and export pipeline as HTTP
                # captures. The crawler validates the URL and bounded payload.
                "browser_captures": p.get("browser_captures") or {},
            },
        },
        worker_id,
    )
    if crawl["status"] not in {"completed", "partial"}:
        _require_owned(
            set_job_publication_status(
                RESEARCH_DB, rid, worker_id=worker_id, publication_status="withheld"
            ),
            stage="withhold_report",
        )
        return {
            "status": "partial",
            "result_ref": {**crawl["result_ref"], "publication": "withheld"},
            "error": {"kind": "prerequisite_partial", "message": "crawl incomplete"},
        }

    with connect_sqlite(RESEARCH_DB, readonly=True) as con:
        page_rows = con.execute(
            """
            SELECT DISTINCT sp.id
            FROM crawl_page cp
            JOIN site_page sp ON sp.domain=? COLLATE NOCASE
              AND (sp.url=cp.final_url OR sp.url=cp.url)
            WHERE cp.crawl_run_id=? AND cp.status_code BETWEEN 200 AND 399
              AND cp.resource_type='html'
              AND COALESCE(cp.failure_kind,'')=''
            """,
            (domain, crawl["result_ref"]["crawl_run_id"]),
        ).fetchall()
    page_ids = [int(row["id"]) for row in page_rows]
    if not page_ids:
        _require_owned(
            set_job_publication_status(
                RESEARCH_DB, rid, worker_id=worker_id, publication_status="withheld"
            ),
            stage="withhold_report",
        )
        return {
            "status": "partial",
            "result_ref": {**crawl["result_ref"], "publication": "withheld"},
            "error": {"kind": "no_initial_evidence", "message": "Initial crawl produced no auditable pages."},
        }
    with connect_sqlite(RESEARCH_DB, readonly=True) as con:
        discovered = int(con.execute(
            "SELECT COUNT(*) AS n FROM crawl_url_inventory WHERE domain=? COLLATE NOCASE",
            (domain,),
        ).fetchone()["n"])
    if discovered >= 5 and len(page_ids) < 2:
        _require_owned(
            set_job_publication_status(
                RESEARCH_DB, rid, worker_id=worker_id, publication_status="withheld"
            ),
            stage="withhold_report",
        )
        return {
            "status": "partial",
            "result_ref": {**crawl["result_ref"], "publication": "withheld"},
            "error": {
                "kind": "crawl_coverage_insufficient",
                "message": f"Only {len(page_ids)} auditable page was produced from {discovered} discovered URLs.",
            },
        }

    audit = run_audit(
        {**job, "payload": {"domain": domain, "scope": "report", "page_ids": page_ids,
                            "crawl_run_id": crawl["result_ref"]["crawl_run_id"]}},
        worker_id,
    )
    if audit["status"] != "completed":
        _require_owned(
            set_job_publication_status(
                RESEARCH_DB, rid, worker_id=worker_id, publication_status="withheld"
            ),
            stage="withhold_report",
        )
        return {
            "status": "partial",
            "result_ref": {**crawl["result_ref"], **audit["result_ref"], "publication": "withheld"},
            "error": {"kind": "prerequisite_partial", "message": "audit incomplete"},
        }

    _require_owned(
        set_job_stage(RESEARCH_DB, rid, worker_id=worker_id, stage="assemble_report"),
        stage="assemble_report",
    )
    site = get_site(RESEARCH_DB, domain)
    if not site:
        raise RuntimeError(f"Domain not found: {domain}")
    dataforseo_error = ""
    dataforseo_enabled = False
    dataforseo_retrieved = False
    dataforseo_budget_empty = False
    with connect_sqlite(RESEARCH_DB) as con:
        dataforseo_state = dataforseo_connector.status(con, domain)
        dataforseo_enabled = bool(dataforseo_state["project_enabled"])
        if dataforseo_enabled:
            if int(dataforseo_state.get("max_calls_per_run") or 0) < 1:
                dataforseo_budget_empty = True
            else:
                try:
                    dataforseo_result = dataforseo_connector.minimal_conversation_starter(con, domain, report_run_id=rid)
                    dataforseo_retrieved = bool(dataforseo_result)
                except Exception as exc:
                    # Paid-source failure is visible in coverage but must not prevent
                    # the source-independent portion of a report from publishing.
                    dataforseo_error = str(exc)
    data = collect_report_data(
        domain=domain,
        site_id=site_id_value(site),
        seo_db=SEO_DB,
        research_db=RESEARCH_DB,
        execution_run_id=rid,
        audit_run_id=audit["result_ref"]["audit_run_id"],
        crawl_run_id=crawl["result_ref"]["crawl_run_id"],
    )
    data["selected_sources"] = selected_source_keys(
        site, research_db=RESEARCH_DB, opengsc_db=SEO_DB
    )
    data["dataforseo_enabled"] = dataforseo_enabled
    data["dataforseo_error"] = dataforseo_error
    if dataforseo_retrieved and not dataforseo_error and "dataforseo" not in data["selected_sources"]:
        data["selected_sources"].append("dataforseo")
    if "dataforseo" not in data["selected_sources"]:
        data["historical_dataforseo_snapshots"] = (
            list(data.get("dataforseo_snapshots") or [])
            + list(data.get("historical_dataforseo_snapshots") or [])
        )
        data["dataforseo_snapshots"] = []
    data["source_inventory"] = domain_sources_for_site(
        site, research_db=RESEARCH_DB, opengsc_db=SEO_DB
    )
    for source in data["source_inventory"]:
        if source.get("key") != "dataforseo":
            continue
        if dataforseo_error:
            source.update(status="Failed this run", detail=dataforseo_error)
        elif dataforseo_budget_empty:
            source.update(status="Not queried this run", detail="DataForSEO is enabled, but this run has a zero-call budget.")
        elif dataforseo_retrieved and data.get("dataforseo_snapshots"):
            source.update(selected=True, status="Retrieved this run", detail="Current DataForSEO results are included in this observation.")
    data["manual_ai_source"] = manual_ai_source_for_report(RESEARCH_DB, domain)
    # Preserve the operator-declared collection method in the immutable
    # observation so the HTML report and each export can explain exactly how
    # browser-captured evidence entered Pulse.
    data["collection_provenance"] = p.get("collection_provenance") or {}

    report_id = create_report_session(
        RESEARCH_DB, domain, data, execution_run_id=rid, publish=False,
        config_snapshot=run_config_snapshot,
    )
    try:
        published = publish_report_if_owned(
            RESEARCH_DB,
            job_id=rid,
            worker_id=worker_id,
            domain=domain,
            report_id=report_id,
        )
    except Exception:
        set_job_publication_status(
            RESEARCH_DB, rid, worker_id=worker_id, publication_status="failed"
        )
        raise
    if not published:
        raise RuntimeError("Durable job ownership lost immediately before report publication.")

    schedule_background_crawl(domain, policy, exclude_job_id=rid)

    if published == "no_movement":
        return result(
            "completed",
            run_outcome="no_movement",
            snapshot_id=None,
            crawl_run_id=crawl["result_ref"]["crawl_run_id"],
            audit_run_id=audit["result_ref"]["audit_run_id"],
            publication="no_movement",
        )

    return result(
        "completed",
        run_outcome="movement",
        snapshot_id=report_id,
        crawl_run_id=crawl["result_ref"]["crawl_run_id"],
        audit_run_id=audit["result_ref"]["audit_run_id"],
        report_id=report_id,
        publication="published",
    )
