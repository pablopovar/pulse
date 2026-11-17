from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from db.sqlite import connect_sqlite
from entities.interpretation.report_view import prepare_report_view
from entities.interpretation.report_intelligence import (
    RECOMMENDATION_STATES, is_issue, normalize_status, root_cause_key,
        )
def _connect(path: Path):
    return connect_sqlite(path, readonly=False)


def _load_recommendation_tracking(con, domain: str) -> dict[str, dict[str, Any]]:
    rows=con.execute("SELECT finding_key,status,note,updated_at FROM recommendation_tracking WHERE domain=? COLLATE NOCASE",(domain,)).fetchall()
    return {r["finding_key"]:{"status":r["status"],"note":r["note"],"updated_at":r["updated_at"]} for r in rows}


def set_recommendation_tracking(db_path:Path,domain:str,finding_key:str,status:str,note:str="")->dict[str,Any]:
    status=str(status or "").strip().lower()
    if status not in RECOMMENDATION_STATES:
        raise ValueError(f"Invalid recommendation status: {status}")
    now=datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _connect(db_path) as con:
        con.execute("""INSERT INTO recommendation_tracking(domain,finding_key,status,note,updated_at) VALUES (?,?,?,?,?)
                     ON CONFLICT(domain,finding_key) DO UPDATE SET status=excluded.status,note=excluded.note,updated_at=excluded.updated_at""",
                    (domain,finding_key,status,note or "",now))
        con.commit()
    return {"finding_key":finding_key,"status":status,"note":note or "","updated_at":now}


def _recommendation_updates(con,domain:str,snapshot:dict[str,Any]):
    tracked=_load_recommendation_tracking(con,domain)
    if not tracked:
        return {}
    view=prepare_report_view(snapshot)
    root_statuses=defaultdict(list)
    for family in view.get("families") or []:
        if family.get("kind") not in {"audit","onsite"}:
            continue
        for category in family.get("categories_data") or []:
            for check in category.get("checks") or []:
                key,_=root_cause_key(str(check.get("title") or ""))
                root_statuses[key].append(normalize_status(check.get("status")))
    updates={}
    for key,state in tracked.items():
        statuses=root_statuses.get(key) or []
        if state.get("status")=="implemented" and statuses and all(s=="PASS" for s in statuses):
            updates[key]="verified"
        elif state.get("status")=="verified" and any(is_issue(s) for s in statuses):
            updates[key]="reopened"
    return updates


def _apply_recommendation_updates(con,domain:str,updates:dict[str,str],now:str):
    for key,status in updates.items():
        con.execute(
            "UPDATE recommendation_tracking SET status=?,updated_at=? WHERE domain=? COLLATE NOCASE AND finding_key=?",
            (status,now,domain,key),
        )
