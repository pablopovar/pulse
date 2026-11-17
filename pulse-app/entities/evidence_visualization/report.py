from __future__ import annotations

import json
import secrets
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from db.sqlite import connect_sqlite
from services.applicability_policy import load_page_type_overrides, load_policy
from entities.interpretation.history import build_finding_history, family_pulse_summary, pulse_summary
from entities.interpretation.recommendation_tracking import (
    _apply_recommendation_updates, _load_recommendation_tracking, _recommendation_updates,
    set_recommendation_tracking,
)
from entities.interpretation.report_intelligence import data_coverage
from entities.interpretation.report_view import (
    FAMILIES, METHODOLOGY_VERSION, SCORING_VERSION, _audit_family, _ai_family,
    _seo_family, _onsite_family, _normalize_manual_ai_snapshot,
    _recalculate_effective_audit_scores, prepare_report_view,
)

SNAPSHOT_VERSION = "report-snapshot-v4"


def _connect(path: Path):
    return connect_sqlite(path, readonly=False)




def _json_default(value: Any):
    if isinstance(value,datetime): return value.isoformat()
    if isinstance(value,Path): return str(value)
    if isinstance(value,set): return sorted(value)
    raise TypeError(type(value).__name__)

DEFAULT_QUICK_LINKS = [
    {"label": "AI Visibility", "href": "#ai-visibility"},
    {"label": "Identity & Authority", "href": "#identity-authority"},
    {"label": "Evidence & Trust", "href": "#evidence-trust"},
    {"label": "Content & Answer Readiness", "href": "#content-answer-readiness"},
    {"label": "SEO Audit", "href": "#seo-audit"},
]


def _load_client_config(con, domain: str) -> dict[str, Any]:
    row = con.execute("SELECT * FROM client_report_config WHERE domain=? COLLATE NOCASE", (domain,)).fetchone()
    if not row:
        return {"competitors": [], "priority_pages": [], "target_topics": [], "page_groups": [], "integrations": [], "monitored_ai_prompts": [], "brand_aliases": [], "quick_links": DEFAULT_QUICK_LINKS}
    def parsed(name):
        try:
            value=json.loads(row[name] or "[]")
            return value if isinstance(value,list) else []
        except Exception:
            return []
    quick_links = parsed("quick_links_json") if "quick_links_json" in row.keys() else []
    return {
        "competitors": parsed("competitors_json"),
        "priority_pages": parsed("priority_pages_json"),
        "target_topics": parsed("target_topics_json"),
        "page_groups": parsed("page_groups_json"),
        "integrations": parsed("integrations_json"),
        "monitored_ai_prompts": parsed("monitored_ai_prompts_json"),
        "brand_aliases": parsed("brand_aliases_json") if "brand_aliases_json" in row.keys() else [],
        "quick_links": quick_links or DEFAULT_QUICK_LINKS,
        "updated_at": row["updated_at"],
    }


def load_client_report_config(db_path: Path, domain: str) -> dict[str, Any]:
    """Return the operator-defined monitoring scope for a domain.

    The public report receives a snapshot of this configuration when a report
    session is created; this helper is for the authenticated setup interface.
    """
    with _connect(db_path) as con:
        return _load_client_config(con, domain)


def _table_exists(con, name: str) -> bool:
    return bool(con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone())


def _json_list(value: Any) -> list[Any]:
    try:
        parsed = json.loads(value or "[]")
        return parsed if isinstance(parsed, list) else []
    except (TypeError, ValueError):
        return []


def _build_monitoring_inventory_snapshot(con, domain: str, snapshot: dict[str, Any]) -> dict[str, Any]:
    """Capture the complete URL decision inventory with an immutable report.

    A URL that Pulse declines to fetch is still evidence about monitoring
    coverage.  Snapshot it with the report so a historical client view never
    silently changes when later crawls update the live frontier.
    """
    empty = {"crawl_run": {}, "urls": [], "summary": {}}
    if not (_table_exists(con, "crawl_url_inventory") and _table_exists(con, "crawl_run")):
        return empty

    crawl = dict(snapshot.get("crawl") or {})
    crawl_run_id = crawl.get("id")
    provenance = snapshot.get("observation_provenance") or {}
    if not crawl_run_id and not provenance:
        row = con.execute(
            "SELECT * FROM crawl_run WHERE domain=? COLLATE NOCASE ORDER BY id DESC LIMIT 1",
            (domain,),
        ).fetchone()
        crawl = dict(row) if row else {}
        crawl_run_id = crawl.get("id")

    frontier_by_inventory: dict[int, dict[str, Any]] = {}
    if crawl_run_id and _table_exists(con, "crawl_frontier"):
        for row in con.execute(
            "SELECT url_inventory_id,state,reason,attempts,queued_at,started_at,completed_at "
            "FROM crawl_frontier WHERE crawl_run_id=?", (crawl_run_id,)
        ).fetchall():
            frontier_by_inventory[int(row["url_inventory_id"])] = dict(row)

    page_by_url: dict[str, dict[str, Any]] = {}
    if crawl_run_id and _table_exists(con, "crawl_page"):
        for row in con.execute(
            "SELECT url,final_url,status_code,unchanged,duplicate_of_url,failure_kind,error,created_at "
            "FROM crawl_page WHERE crawl_run_id=?", (crawl_run_id,)
        ).fetchall():
            value = dict(row)
            page_by_url[str(value.get("url") or "")] = value
            if value.get("final_url"):
                page_by_url[str(value["final_url"])] = value

    urls: list[dict[str, Any]] = []
    for raw in con.execute(
        "SELECT * FROM crawl_url_inventory WHERE domain=? COLLATE NOCASE "
        "ORDER BY priority_score DESC,url", (domain,)
    ).fetchall():
        row = dict(raw)
        frontier = frontier_by_inventory.get(int(row["id"])) or {}
        page = page_by_url.get(str(row.get("url") or "")) or {}
        outcome = str(frontier.get("state") or "")
        if not outcome:
            if row.get("eligibility") == "duplicate":
                outcome = "duplicate"
            elif row.get("eligibility") == "excluded":
                outcome = "excluded"
            elif row.get("last_error"):
                outcome = "failed"
            elif row.get("last_crawled_at"):
                outcome = "crawled"
            else:
                outcome = "deferred"
        urls.append({
            "url": row.get("url") or "",
            "final_url": row.get("final_url") or "",
            "canonical_url": row.get("canonical_url") or "",
            "duplicate_of_url": row.get("duplicate_of_url") or page.get("duplicate_of_url") or "",
            "source": row.get("source") or "unknown",
            "source_sitemap": row.get("source_sitemap") or "",
            "classification": row.get("classification") or "unknown",
            "eligibility": row.get("eligibility") or "deferred",
            "decision_reason": row.get("decision_reason") or frontier.get("reason") or "",
            "priority_score": row.get("priority_score") or 0,
            "operator_selected": bool(row.get("operator_selected")),
            "http_status": page.get("status_code") or row.get("http_status"),
            "outcome": outcome,
            "unchanged": bool(page.get("unchanged")),
            "failure_kind": page.get("failure_kind") or "",
            "last_error": page.get("error") or row.get("last_error") or "",
            "discovered_at": row.get("discovered_at") or "",
            "last_crawled_at": row.get("last_crawled_at") or "",
            "frontier_completed_at": frontier.get("completed_at") or "",
        })

    counts = Counter()
    for row in urls:
        if row["eligibility"] == "duplicate" or row["outcome"] == "duplicate":
            counts["duplicate"] += 1
        elif row["eligibility"] == "excluded" or row["outcome"] == "excluded":
            counts["excluded"] += 1
        elif row["outcome"] == "failed":
            counts["failed"] += 1
        elif row["outcome"] == "unchanged" or row["unchanged"]:
            counts["unchanged"] += 1
        elif row["outcome"] in {"completed", "crawled"}:
            counts["crawled"] += 1
        else:
            counts["deferred"] += 1

    return {
        "crawl_run": crawl,
        "urls": urls,
        "summary": {
            "known_urls": len(urls),
            "eligible": sum(1 for row in urls if row["eligibility"] == "eligible"),
            "crawled": counts["crawled"],
            "unchanged": counts["unchanged"],
            "failed": counts["failed"],
            "excluded": counts["excluded"],
            "duplicate": counts["duplicate"],
            "deferred": counts["deferred"],
        },
    }


def _monitoring_change(current: dict[str, Any], previous: dict[str, Any] | None) -> str:
    if current.get("eligibility") == "duplicate" or current.get("outcome") == "duplicate":
        return "duplicate"
    if current.get("eligibility") == "excluded" or current.get("outcome") == "excluded":
        return "excluded"
    if current.get("outcome") == "failed":
        return "failed"
    if previous is None:
        return "new"
    fields = ("final_url", "canonical_url", "duplicate_of_url", "eligibility", "classification", "http_status", "outcome")
    if any(current.get(key) != previous.get(key) for key in fields):
        return "changed"
    return "unchanged"


def _attach_monitoring_history(records: list[dict[str, Any]]) -> None:
    previous_by_url: dict[str, dict[str, Any]] = {}
    for record in records:
        monitoring = record["snapshot"].get("monitoring_inventory") or {}
        rows = [dict(row) for row in monitoring.get("urls") or []]
        counts = Counter()
        for row in rows:
            change = _monitoring_change(row, previous_by_url.get(str(row.get("url") or "")))
            row["change"] = change
            counts[change] += 1
        monitoring["urls"] = rows
        monitoring["changes_since_previous"] = {
            key: int(counts.get(key) or 0)
            for key in ("changed", "new", "unchanged", "failed", "excluded", "duplicate")
        }
        record["snapshot"]["monitoring_inventory"] = monitoring
        previous_by_url = {str(row.get("url") or ""): row for row in rows}


def save_client_report_config(db_path:Path,domain:str,config:dict[str,Any])->dict[str,Any]:
    now=datetime.now(timezone.utc).isoformat(timespec="seconds")
    fields=("competitors","priority_pages","target_topics","page_groups","integrations","monitored_ai_prompts","quick_links","brand_aliases")
    with _connect(db_path) as con:
        current = _load_client_config(con, domain)
        values = {
            key: (config[key] if isinstance(config.get(key), list) else current.get(key, []))
            for key in fields
        }
        aliases_changed = values["brand_aliases"] != current.get("brand_aliases", [])
        con.execute("""INSERT INTO client_report_config(domain,competitors_json,priority_pages_json,target_topics_json,page_groups_json,integrations_json,monitored_ai_prompts_json,quick_links_json,updated_at)
                     VALUES (?,?,?,?,?,?,?,?,?)
                     ON CONFLICT(domain) DO UPDATE SET competitors_json=excluded.competitors_json,priority_pages_json=excluded.priority_pages_json,target_topics_json=excluded.target_topics_json,page_groups_json=excluded.page_groups_json,integrations_json=excluded.integrations_json,monitored_ai_prompts_json=excluded.monitored_ai_prompts_json,quick_links_json=excluded.quick_links_json,updated_at=excluded.updated_at""",
                    (domain,json.dumps(values["competitors"]),json.dumps(values["priority_pages"]),json.dumps(values["target_topics"]),json.dumps(values["page_groups"]),json.dumps(values["integrations"]),json.dumps(values["monitored_ai_prompts"]),json.dumps(values["quick_links"]),now))
        con.execute(
            "UPDATE client_report_config SET brand_aliases_json=? WHERE domain=? COLLATE NOCASE",
            (json.dumps(values["brand_aliases"]), domain),
        )
        if aliases_changed:
            con.execute(
                "UPDATE manual_ai_source SET analysis_text='',analysis_status='not_run',analysis_error='',analysis_updated_at='',updated_at=? WHERE domain=? COLLATE NOCASE",
                (now, domain),
            )
        con.commit()
        return _load_client_config(con,domain)



def create_report_session(db_path:Path,domain:str,snapshot:dict[str,Any],*,execution_run_id:str|None=None,publish:bool=True,config_snapshot:dict[str,Any]|None=None)->str:
    """Append an immutable observation snapshot and advance the domain's living report pointer."""
    report_id=secrets.token_urlsafe(12).replace("-","").replace("_","")[:16]
    if execution_run_id:
        with _connect(db_path) as lookup:
            row=lookup.execute("SELECT id FROM report_session WHERE execution_run_id=? LIMIT 1",(execution_run_id,)).fetchone()
            if row: return row["id"]
    now=datetime.now(timezone.utc).isoformat(timespec="seconds")
    immutable=dict(snapshot)
    immutable["manual_ai_snapshot"]=dict(
        immutable.get("manual_ai_snapshot")
        or immutable.get("manual_ai_source")
        or {}
    )
    with _connect(db_path) as con:
        oldest=con.execute("SELECT created_at FROM report_session WHERE domain=? COLLATE NOCASE ORDER BY created_at ASC LIMIT 1",(domain,)).fetchone()
        coverage=data_coverage(immutable)
        manual_ai=dict(immutable.get("manual_ai_snapshot") or {})
        source_used=[x.get("label") for x in coverage if x.get("state")=="connected"]
        source_missing=[x.get("label") for x in coverage if x.get("state") in {"missing","failed"}]
        audit=immutable.get("audit") or {}
        audit_summary=immutable.get("audit_summary") or {}
        config_snapshot = config_snapshot or {}
        immutable["client_config"]=(config_snapshot["client_config"] if "client_config" in config_snapshot else _load_client_config(con,domain))
        immutable["applicability_policy"]=(config_snapshot["applicability_policy"] if "applicability_policy" in config_snapshot else load_policy(db_path,domain))
        immutable["page_type_overrides"]=(config_snapshot["page_type_overrides"] if "page_type_overrides" in config_snapshot else load_page_type_overrides(db_path,domain))
        immutable["monitoring_inventory"]=_build_monitoring_inventory_snapshot(con,domain,immutable)
        immutable["recommendation_tracking"]=_load_recommendation_tracking(con,domain)
        immutable["snapshot_contract"]={
            "version":SNAPSHOT_VERSION,
            "immutable":True,
            "stored_at":now,
            "contains":["inputs","check_outputs","evidence","page_set","source_inventory","scoring_version","methodology_version","ai_prompt_and_question_versions"],
        }
        immutable["report_metadata"]={
            "report_mode":"living",
            "audit_date":audit.get("completed_at") or audit.get("started_at") or now,
            "baseline_date":oldest["created_at"] if oldest else now,
            "pulse_updated_at":now,
            "pages_crawled":audit_summary.get("pages_audited") or ((immutable.get("crawl") or {}).get("pages_crawled")) or 0,
            "data_sources_used":source_used,
            "missing_sources":source_missing,
            "methodology_version":METHODOLOGY_VERSION,
            "scoring_version":SCORING_VERSION,
            "question_set_version":manual_ai.get("question_set_version") or 1,
            "analysis_prompt_version":manual_ai.get("analysis_system_prompt_version") or 1,
            "snapshot_version":SNAPSHOT_VERSION,
            "observation_provenance":dict(immutable.get("observation_provenance") or {}),
            "gsc_period_start":(immutable.get("seo") or {}).get("period_start"),
            "gsc_period_end":(immutable.get("seo") or {}).get("period_end"),
            "source_observations":[{
                "key":row.get("key"),
                "label":row.get("label"),
                "state":row.get("state"),
                "observed_at":row.get("observed_at") or None,
            } for row in coverage],
        }
        if publish:
            updates=_recommendation_updates(con,domain,immutable)
            for key,status in updates.items():
                immutable["recommendation_tracking"][key]={
                    **immutable["recommendation_tracking"][key], "status":status, "updated_at":now,
                }
        con.execute("BEGIN IMMEDIATE")
        if publish:
            _apply_recommendation_updates(con,domain,updates,now)
        con.execute("INSERT INTO report_session(id,domain,created_at,snapshot_json,execution_run_id) VALUES (?,?,?,?,?)",(report_id,domain,now,json.dumps(immutable,default=_json_default,separators=(",",":")),execution_run_id))
        if publish:
            living=con.execute("SELECT baseline_report_id FROM domain_report WHERE domain=? COLLATE NOCASE",(domain,)).fetchone()
            if living: con.execute("UPDATE domain_report SET current_report_id=?,updated_at=? WHERE domain=? COLLATE NOCASE",(report_id,now,domain))
            else: con.execute("INSERT INTO domain_report(domain,baseline_report_id,current_report_id,created_at,updated_at) VALUES (?,?,?,?,?)",(domain,report_id,report_id,now,now))
        con.commit()
    return report_id


def _published_report_ids(con, domain):
    current=con.execute(
        "SELECT current_report_id FROM domain_report WHERE domain=? COLLATE NOCASE",
        (domain,),
    ).fetchone()
    if not current or not current["current_report_id"]:
        return set()
    current_id=current["current_report_id"]
    rows=con.execute(
        """SELECT rs.id
             FROM report_session rs
             LEFT JOIN durable_job job ON job.id=rs.execution_run_id
            WHERE rs.domain=? COLLATE NOCASE
              AND (
                rs.id=?
                OR job.publication_status='published'
                OR (
                  job.id IS NULL
                  AND rs.created_at<=(
                    SELECT created_at FROM report_session WHERE id=?
                  )
                )
              )""",
        (domain,current_id,current_id),
    ).fetchall()
    return {row["id"] for row in rows}


def _session_with_history(con, row, *, published_only=False):
    if not row:
        return None
    published_ids = _published_report_ids(con, row["domain"]) if published_only else None
    if published_ids is not None and row["id"] not in published_ids:
        return None
    snapshot=json.loads(row["snapshot_json"])
    history_rows=con.execute(
        "SELECT id,domain,created_at,snapshot_json FROM report_session WHERE domain=? COLLATE NOCASE AND created_at<=? ORDER BY created_at ASC LIMIT 250",
        (row["domain"],row["created_at"]),
    ).fetchall()
    records=[{"id":r["id"],"domain":r["domain"],"created_at":r["created_at"],"snapshot":json.loads(r["snapshot_json"])} for r in history_rows if published_ids is None or r["id"] in published_ids]
    _attach_monitoring_history(records)
    history=build_finding_history(records)
    snapshot["finding_history"]=history
    snapshot["pulse_summary"]=pulse_summary(history)
    snapshot["family_pulse_summary"]=family_pulse_summary(history, FAMILIES)
    snapshot.setdefault("report_metadata",{})["report_mode"]="living"
    snapshot["report_metadata"]["pulse_updated_at"]=row["created_at"]
    # Load the current record from the enriched history list so the view gets
    # URL changes calculated against the preceding immutable observation.
    current = next((record for record in records if record["id"] == row["id"]), None)
    if current:
        snapshot["monitoring_inventory"] = current["snapshot"].get("monitoring_inventory") or {}
    snapshot["comparison_runs"] = [
        {"id": record["id"], "created_at": record["created_at"]}
        for record in reversed(records)
    ]
    # The report itself remains a point-in-time snapshot, but its navigation
    # must expose the complete observation timeline. This lets a client open
    # an older observation and then move in either direction without changing
    # what that older report contains.
    available_rows = con.execute(
        "SELECT id,created_at FROM report_session WHERE domain=? COLLATE NOCASE "
        "ORDER BY created_at DESC LIMIT 250",
        (row["domain"],),
    ).fetchall()
    observations = []
    for item in available_rows:
        if published_ids is not None and item["id"] not in published_ids:
            continue
        observation = dict(item)
        try:
            observed_at = datetime.fromisoformat(str(observation["created_at"]).replace("Z", "+00:00"))
            if observed_at.tzinfo is not None:
                observed_at = observed_at.astimezone(timezone.utc)
            observation["display"] = observed_at.strftime("%B ") + str(observed_at.day) + observed_at.strftime(", %Y · %H:%M UTC")
        except (TypeError, ValueError):
            observation["display"] = str(observation["created_at"])
        observations.append(observation)
    snapshot["available_observations"] = observations
    return {"id":row["id"],"domain":row["domain"],"created_at":row["created_at"],"snapshot":snapshot}


def load_report_session(db_path:Path,domain:str,report_id:str,*,published_only=False):
    with _connect(db_path) as con:
        row=con.execute("SELECT id,domain,created_at,snapshot_json FROM report_session WHERE id=? AND domain=? COLLATE NOCASE",(report_id,domain)).fetchone()
        return _session_with_history(con,row,published_only=published_only)


def load_current_report_session(db_path:Path,domain:str):
    with _connect(db_path) as con:
        living=con.execute("SELECT current_report_id FROM domain_report WHERE domain=? COLLATE NOCASE",(domain,)).fetchone()
        if living:
            row=con.execute("SELECT id,domain,created_at,snapshot_json FROM report_session WHERE id=?",(living["current_report_id"],)).fetchone()
        else:
            row=con.execute("SELECT id,domain,created_at,snapshot_json FROM report_session WHERE domain=? COLLATE NOCASE ORDER BY created_at DESC LIMIT 1",(domain,)).fetchone()
        return _session_with_history(con,row)


def list_report_sessions(db_path:Path,domain:str,limit:int=12):
    """List published observations, with the living pointer first.

    Staged sessions can be retained for recovery, but must not appear as the
    current report or as a client-facing historical observation.
    """
    with _connect(db_path) as con:
        current=con.execute(
            "SELECT current_report_id FROM domain_report WHERE domain=? COLLATE NOCASE",
            (domain,),
        ).fetchone()
        if not current or not current["current_report_id"]:
            return []
        current_id=current["current_report_id"]
        rows=con.execute(
            """
            SELECT rs.id,rs.domain,rs.created_at
            FROM report_session rs
            LEFT JOIN durable_job job ON job.id=rs.execution_run_id
            WHERE rs.domain=? COLLATE NOCASE
              AND (
                rs.id=?
                OR job.publication_status='published'
                OR (
                  job.id IS NULL
                  AND rs.created_at<=(
                    SELECT created_at FROM report_session WHERE id=?
                  )
                )
              )
            ORDER BY CASE WHEN rs.id=? THEN 0 ELSE 1 END,rs.created_at DESC
            LIMIT ?
            """,
            (domain,current_id,current_id,current_id,limit),
        ).fetchall()
    return [dict(r) for r in rows]
