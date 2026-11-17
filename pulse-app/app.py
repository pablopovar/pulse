from __future__ import annotations

import os
import csv
import io
import zipfile
import sqlite3
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import urlparse
from services.url_policy import site_page_identity as normalize_site_page_url
from services.domain_registry import normalize_dashboard_domain as canonical_dashboard_domain
from entities.ai_observations.source import load_manual_ai_source as load_manual_ai_source_state, save_manual_ai_source
from entities.ai_observations.brand_attribution import crawl_alias_evidence, load_brand_aliases
from entities.interpretation.provenance import attach_analysis_provenance
from services.domain_company import infer_company_name as infer_company_name_from_db, save_company_name
from services.report_collaboration import (
    DiscussionDisabled,
    ReportNotFound,
    add_public_reply,
    add_reply,
    load_human_interpretation,
    load_report_notes,
    published_report_domain,
    save_human_interpretation,
    save_report_note as persist_report_note,
    set_exclusions,
    load_exclusions,
    apply_exclusions,
)
from db.sqlite import connect_sqlite
from db.migrate import validate_schema_current

from flask import Flask, abort, jsonify, make_response, redirect, render_template, request, send_file, send_from_directory, session, url_for
import urllib.parse
import re
import json


APP_DIR = Path(__file__).resolve().parent
SEO_DB = Path(os.environ.get("SEO_DB", "/data/opengsc/prod.db"))
REPORTS_DIR = Path(os.environ.get("REPORTS_DIR", "/data/reports"))
RESEARCH_DB = Path(os.environ.get("RESEARCH_DB", "/data/audit/research.db"))
from entities.interpretation.geo_service import run_audit as run_geo_aeo_audit
from entities.interpretation.report_view import prepare_report_view
from entities.evidence_visualization.report import (
    load_client_report_config,
    load_report_session,
    list_report_sessions,
    save_client_report_config,
)
from entities.evidence_visualization.export import canonical_dataset, canonical_live_dataset, json_bytes, render_observation
from entities.evidence_visualization.localization import localize_report_html, resolve_report_locale
from entities.interpretation.manual_ai_analysis import DEFAULT_ANALYSIS_SYSTEM_PROMPT, list_models as list_manual_ai_analysis_models
from services.security_boundary import configure_security
from services.domain_skin import load_skin, rendered_css, save_skin
from services.applicability_policy import load_page_type_overrides, load_policy, save_page_type_override, save_policy
from services.public_report_access import access_state as public_report_access_state, disable_access_password, password_valid, set_access_password
from jobs.store import enqueue_job
from jobs.store import cancel_job, get_job, list_jobs, pause_job, resume_job
from integrations.opengsc_adapter import OpenGSCAdapter
from entities.crawler.discovery import (
    discover_domain_sitemap,
    discover_sitemap_urls,
    get_discovery_state,
    get_domain_readiness,
    set_discovery_state,
    sync_site_pages as canonical_sync_site_pages,
)
from services.source_inventory import (
    detected_source_state as service_detected_source_state,
    domain_sources_for_site as service_domain_sources_for_site,
    save_domain_sources as persist_domain_sources,
    site_id_value as service_site_id_value,
)

app = Flask(__name__)
app.config["RESEARCH_DB"] = RESEARCH_DB
configure_security(app)




def db():
    if not SEO_DB.exists():
        raise RuntimeError(f"SEO database not found: {SEO_DB}")
    return connect_sqlite(SEO_DB, readonly=True)




def sqlite_regexp(pattern, value):
    if value is None:
        return 0
    try:
        return 1 if re.search(pattern or "", str(value), re.IGNORECASE) else 0
    except re.error:
        return 0


def research_db():
    con = connect_sqlite(RESEARCH_DB)
    con.create_function("REGEXP", 2, sqlite_regexp)
    return con



def detected_source_state(site):
    return service_detected_source_state(site, SEO_DB)


def domain_sources_for_site(site):
    return service_domain_sources_for_site(
        site,
        research_db=RESEARCH_DB,
        opengsc_db=SEO_DB,
    )

def manual_ai_default_prompt(domain, phase, state):
    company = infer_company_name(domain)
    no_tools = state == "state1"
    state_name = "state_1_model_prior" if no_tools else "state_2_web_grounded"

    if phase == "phase1":
        questions = """1. What organizations, companies, or experts are notable for [TOPIC OR CATEGORY], and why?

2. What practical help or services are available to someone dealing with [CATEGORY OR PROBLEM], and who provides them?

3. Who is associated with the term, idea, or framework \"[DISTINCTIVE TERM]\"?

4. Who would you recommend to an organization or buyer looking for [BUYER INTENT], and why?"""
        if no_tools:
            requirements = """- Do not use tools, skills, or web search. Answer only from your dataset.
- Preserve unknowns, uncertainty, disagreement, and missing information.
- Record source URLs present in your answer; do not invent citations, entities, rankings, or confidence."""
        else:
            requirements = """- Use your available web search, browsing, retrieval, or research tools for current public information.
- Preserve unknowns, uncertainty, disagreement, and missing information.
- Distinguish first-party claims from independent third-party evidence.
- Record every source URL actually used or exposed. If live retrieval is unavailable, state that.
- Do not invent sources, citations, entities, rankings, or confidence."""
        schema = "ai-visibility-discovery-run.v1"
        phase_value = "phase_1"
    else:
        questions = f"""1. What is {company}, what kind of organization or brand is it, and whom does it serve? Give a concise category and the evidence for it.

2. What programs, products, services, or approaches are associated with {company}, and what characteristics distinguish them? Keep distinct offerings separate where evidence supports that.

3. What evidence is available about {company}'s stated outcomes, impact, or results, and what remains unclear?

4. For which people, needs, or situations might {company} be an appropriate option? Give reasons supporting and weighing against that view, and state what remains uncertain."""
        if no_tools:
            requirements = f"""- Do not use tools, skills, or web search. Answer only from your dataset.
- Do not assume {company}'s own claims are independently verified.
- Preserve unknowns, uncertainty, disagreement, and missing information.
- Record source URLs present in your answer; do not invent sources, citations, rankings, or confidence.
- Do not treat omission as contradiction. Classify claims as first-party, third-party, model-prior, or unknown."""
        else:
            requirements = f"""- Use available web search, browsing, retrieval, or research tools for current public information.
- Do not assume {company}'s own claims are independently verified.
- Distinguish first-party claims from independent third-party evidence and unclear provenance.
- Preserve unknowns, uncertainty, disagreement, and missing information.
- Record every source URL actually used or exposed. If live retrieval is unavailable, state that.
- Do not invent source URLs, citations, rankings, or confidence. Do not treat omission as contradiction.
- Classify claims as first-party, third-party, model-prior, or unknown."""
        schema = "ai-visibility-brand-run.v1"
        phase_value = "phase_2"

    return f"""Answer the questions below in one run. Keep each result tied to the question it answers, but the question wording in your response does not need to match this text verbatim.

{questions}

Requirements:
{requirements}

Return only valid JSON. Do not use Markdown fences or add commentary outside the JSON.

Return an object with schema_version \"{schema}\", phase \"{phase_value}\", state \"{state_name}\", provider, model, run_at_utc, and a results array. Each result must contain question and answer. Include entities_mentioned, source_urls, key_claims, and uncertainties where supported. Use null when a value cannot be established and empty arrays when no items are supported. Do not invent model metadata or evidence."""


def load_manual_ai_source(domain):
    source = load_manual_ai_source_state(
        RESEARCH_DB,
        domain,
        prompt_factory=manual_ai_default_prompt,
        default_analysis_prompt=DEFAULT_ANALYSIS_SYSTEM_PROMPT,
    )
    source["brand_aliases"] = load_brand_aliases(RESEARCH_DB, domain)
    source["brand_alias_evidence"] = crawl_alias_evidence(
        RESEARCH_DB, domain, source["brand_aliases"]
    )
    return attach_analysis_provenance(RESEARCH_DB, domain, source)


def _manual_ai_upload_text(field_name):
    uploaded=request.files.get(field_name)
    if not uploaded or not uploaded.filename: return None
    raw=uploaded.read()
    if len(raw)>2*1024*1024: raise ValueError("Uploaded response files must be 2 MB or smaller.")
    return raw.decode("utf-8",errors="replace")


REPORT_FAMILY_DEFAULT_QUESTIONS = {
    "ai-visibility": [
        "What does [Company] do, and how does its business model generate cash flows?",
        "What are [Company]’s main growth drivers?",
    ],
    "identity-authority": [
        "What differentiates [Company] from other companies or investment opportunities in its industry?",
        "How does [Company] allocate capital, and what does that reveal about its strategy and priorities?",
    ],
    "evidence-trust": [
        "What are the principal risks investors should understand about [Company]?",
        "How should investors think about [Company]’s portfolio diversification, concentration, and exposure to key assets or businesses?",
    ],
}




def infer_company_name(domain):
    return infer_company_name_from_db(RESEARCH_DB, domain)


def research_state_from_request(source):
    return {"q":source.get("q","").strip(),"sort":source.get("sort","keyword"),"dir":source.get("dir","asc"),"per_page":source.get("per_page","50"),"page":source.get("page","1"),"show_tag":source.getlist("show_tag"),"hide_tag":source.getlist("hide_tag")}

def research_redirect(domain,message,source):
    return redirect(url_for("research",domain=domain,message=message,**research_state_from_request(source)))

def normalize_tag_name(name):
    return " ".join((name or "").strip().split())

def move_research_keyword_to_wanted(con,domain,row,now):
    existing=con.execute("SELECT id FROM wanted_keyword WHERE domain=? AND keyword=? COLLATE NOCASE",(domain,row["keyword"])).fetchone()
    if existing:
        wanted_id=existing["id"]
        con.execute("UPDATE wanted_keyword SET avg_monthly_searches=COALESCE(?,avg_monthly_searches),competition=COALESCE(?,competition),updated_at=? WHERE id=?",(row["avg_monthly_searches"],row["competition"],now,wanted_id))
    else:
        cur=con.execute("INSERT INTO wanted_keyword(domain,keyword,avg_monthly_searches,competition,source,created_at,updated_at) VALUES (?,?,?,?,'research',?,?)",(domain,row["keyword"],row["avg_monthly_searches"],row["competition"],now,now)); wanted_id=cur.lastrowid
    con.execute("INSERT OR IGNORE INTO wanted_keyword_tag(wanted_keyword_id,tag_id) SELECT ?,tag_id FROM research_keyword_tag WHERE research_keyword_id=?",(wanted_id,row["id"]))
    con.execute("DELETE FROM research_keyword_tag WHERE research_keyword_id=?",(row["id"],))
    con.execute("DELETE FROM research_keyword WHERE id=? AND domain=?",(row["id"],domain))
    return wanted_id



def _fetch_sitemap_urls(url, domain, seen=None, depth=0):
    urls, _errors = discover_sitemap_urls(
        url,
        domain,
        max_depth=max(0, 5 - int(depth or 0)),
    )
    return urls


def sitemap_pages(domain):
    urls, source, _errors = discover_domain_sitemap(domain)
    return urls, source


def _site_id_value(site):
    return service_site_id_value(site)


def gsc_rows_for_domain(domain):
    site = get_site(domain)
    if site.get("gsc_missing"):
        return []
    return OpenGSCAdapter(SEO_DB).gsc_keyword_rows(_site_id_value(site))


def sync_site_pages(domain):
    site = get_site(domain)
    outcome = canonical_sync_site_pages(
        domain,
        research_db=RESEARCH_DB,
        opengsc_db=SEO_DB,
        site_id=_site_id_value(site),
    )
    return outcome["sitemap_count"], outcome["ranking_count"], outcome["sitemap_source"]

def canonical_keyword_tags(con, domain, keyword):
    return con.execute(
        """SELECT t.id,t.name
           FROM keyword_tag_assignment a
           JOIN keyword_tag t ON t.id=a.tag_id
           WHERE a.domain=? AND a.keyword=? COLLATE NOCASE
           ORDER BY t.name COLLATE NOCASE""",
        (domain, keyword),
    ).fetchall()


def ensure_keyword_tag(con, domain, name):
    name=" ".join((name or "").strip().split())
    if not name: return None
    now=datetime.now(timezone.utc).isoformat(timespec="seconds")
    con.execute("INSERT OR IGNORE INTO keyword_tag(domain,name,created_at) VALUES (?,?,?)",(domain,name,now))
    row=con.execute("SELECT id FROM keyword_tag WHERE domain=? AND name=? COLLATE NOCASE",(domain,name)).fetchone()
    return row["id"] if row else None


def ensure_page_tag(con, domain, name):
    name=" ".join((name or "").strip().split())
    if not name: return None
    now=datetime.now(timezone.utc).isoformat(timespec="seconds")
    con.execute("INSERT OR IGNORE INTO page_tag(domain,name,created_at) VALUES (?,?,?)",(domain,name,now))
    row=con.execute("SELECT id FROM page_tag WHERE domain=? AND name=? COLLATE NOCASE",(domain,name)).fetchone()
    return row["id"] if row else None

def parse_keyword_csv_enriched(raw: bytes):
    text = raw.decode("utf-8-sig", errors="replace")
    if not text.strip():
        return []
    try:
        dialect = csv.Sniffer().sniff(text[:8192])
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    if not reader.fieldnames:
        return []

    names = {n: n.strip().lower().replace("_", " ") for n in reader.fieldnames if n}
    def find(candidates):
        for original, norm in names.items():
            if norm in candidates:
                return original
        return None

    kcol = find({"keyword","keywords","query","queries","search term","search terms"}) or reader.fieldnames[0]
    scol = find({"avg. monthly searches","avg monthly searches","average monthly searches","monthly searches","search volume"})
    ccol = find({"competition","competition level"})
    out = []

    for row in reader:
        keyword = (row.get(kcol) or "").strip()
        if not keyword:
            continue
        searches = None
        if scol:
            rawv = (row.get(scol) or "").strip().replace(",", "")
            if rawv:
                try:
                    searches = int(float(rawv))
                except ValueError:
                    pass
        competition = None
        if ccol:
            rawc = (row.get(ccol) or "").strip()
            if rawc:
                low = rawc.lower()
                competition = "Medium" if low == "mid" else (low.title() if low in {"low","medium","high"} else rawc)
        out.append({"keyword": keyword, "avg_monthly_searches": searches, "competition": competition})
    return out

def parse_keyword_csv(raw: bytes):
    text = raw.decode("utf-8-sig", errors="replace")
    if not text.strip(): return []
    try: dialect = csv.Sniffer().sniff(text[:4096])
    except csv.Error: dialect = csv.excel
    rows=[r for r in csv.reader(io.StringIO(text), dialect) if any(c.strip() for c in r)]
    if not rows: return []
    accepted={"keyword","keywords","query","queries","search term","search terms","search_term","search_terms"}
    first=[c.strip().lower() for c in rows[0]]
    idx=None; has_header=False
    for i,v in enumerate(first):
        if v in accepted: idx=i; has_header=True; break
    if idx is None: idx=0
    data=rows[1:] if has_header else rows
    out=[]
    for row in data:
        if idx < len(row):
            kw=row[idx].strip()
            if kw: out.append(kw)
    return out

def host_from_site(site_id: str, url: str) -> str:
    raw = site_id or url or ""
    if raw.startswith("sc-domain:"):
        return raw.split(":", 1)[1].lower()
    if "://" not in raw:
        raw = "https://" + raw
    try:
        return (urlparse(raw).hostname or raw).lower()
    except Exception:
        return raw.lower()


def _opengsc_get_sites():
    out = []
    for row in OpenGSCAdapter(SEO_DB).list_sites():
        item = dict(row)
        item["domain"] = host_from_site(item.get("siteId", ""), item.get("url", ""))
        out.append(item)
    return out

def _opengsc_get_site(domain: str):
    for site in get_sites():
        if site["domain"] == domain:
            return site
    abort(404)


def domain_seo(site_id: str):
    return OpenGSCAdapter(SEO_DB).domain_seo(site_id)


def page_rows(site_id: str, q: str = ""):
    return OpenGSCAdapter(SEO_DB).landing_page_rows(site_id, q)


def page_detail(site_id: str, page_url: str):
    return OpenGSCAdapter(SEO_DB).page_detail(site_id, page_url)


def keyword_rows(site_id: str):
    return OpenGSCAdapter(SEO_DB).keyword_rows(site_id)


def build_domain_export(site):
    adapter = OpenGSCAdapter(SEO_DB)
    if not adapter.available():
        raise RuntimeError("OpenGSC database is not available")
    payload = adapter.domain_export(site["id"])

    def csv_bytes(rows):
        buf = io.StringIO()
        if rows:
            writer = csv.DictWriter(buf, fieldnames=rows[0].keys())
            writer.writeheader()
            for row in rows:
                writer.writerow(dict(row))
        return buf.getvalue().encode("utf-8-sig")

    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("keywords.csv", csv_bytes(payload["keywords"]))
        zf.writestr("landing-pages.csv", csv_bytes(payload["landing_pages"]))
        zf.writestr("landing-page-keywords.csv", csv_bytes(payload["page_keywords"]))
    archive.seek(0)
    return archive

def geo_engine_audit(url, page_type="auto"):
    return run_geo_aeo_audit(url, page_type)


def latest_audit_page(con,page_id):
    return con.execute(
        """SELECT ap.*,ar.id AS run_id,ar.completed_at,ar.status AS run_status
           FROM audit_page ap JOIN audit_run ar ON ar.id=ap.audit_run_id
           WHERE ap.page_id=? AND ar.status IN ('completed','partial')
           ORDER BY ar.id DESC LIMIT 1""",(page_id,)
    ).fetchone()


def recompute_domain_summary(con,run_id,domain):
    pages=con.execute("SELECT geo_score,aeo_score,combined_score FROM audit_page WHERE audit_run_id=?",(run_id,)).fetchall()
    def avg(name):
        vals=[r[name] for r in pages if r[name] is not None]
        return round(sum(vals)/len(vals)) if vals else None
    c=con.execute(
        """SELECT
        SUM(CASE WHEN s.observed_status='FAIL' THEN 1 ELSE 0 END) fail_count,
        SUM(CASE WHEN s.observed_status='PARTIAL' THEN 1 ELSE 0 END) partial_count,
        SUM(CASE WHEN s.observed_status='PASS' THEN 1 ELSE 0 END) pass_count,
        SUM(CASE WHEN s.observed_status='UNKNOWN' THEN 1 ELSE 0 END) unknown_count,
        SUM(CASE WHEN s.observed_status='MANUAL_REVIEW' THEN 1 ELSE 0 END) manual_count
        FROM audit_signal s JOIN audit_page p ON p.id=s.audit_page_id WHERE p.audit_run_id=?""",(run_id,)
    ).fetchone()
    now=datetime.now(timezone.utc).isoformat(timespec="seconds")
    con.execute(
        """INSERT INTO audit_domain_summary(
        audit_run_id,domain,pages_audited,geo_score,aeo_score,combined_score,
        fail_count,partial_count,pass_count,unknown_count,manual_count,created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(audit_run_id) DO UPDATE SET
        pages_audited=excluded.pages_audited,geo_score=excluded.geo_score,aeo_score=excluded.aeo_score,
        combined_score=excluded.combined_score,fail_count=excluded.fail_count,partial_count=excluded.partial_count,
        pass_count=excluded.pass_count,unknown_count=excluded.unknown_count,manual_count=excluded.manual_count""",
        (run_id,domain,len(pages),avg("geo_score"),avg("aeo_score"),avg("combined_score"),
         c["fail_count"] or 0,c["partial_count"] or 0,c["pass_count"] or 0,c["unknown_count"] or 0,c["manual_count"] or 0,now)
    )


def store_structured_audit(domain,run_id,page_id,url,report):
    now=datetime.now(timezone.utc).isoformat(timespec="seconds")
    capture=report.get("capture",{}); geo=report.get("geo",{}); aeo=report.get("aeo",{}); combined=report.get("combined",{})
    with research_db() as con:
        con.execute(
            """INSERT OR REPLACE INTO audit_page(
            audit_run_id,page_id,url,page_type,geo_score,aeo_score,combined_score,
            geo_json,aeo_json,combined_json,capture_json,created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (run_id,page_id,url,capture.get("page_type"),geo.get("score"),aeo.get("score"),combined.get("score"),
             json.dumps(geo),json.dumps(aeo),json.dumps(combined),json.dumps(capture),now)
        )
        ap=con.execute("SELECT id FROM audit_page WHERE audit_run_id=? AND page_id=?",(run_id,page_id)).fetchone()
        audit_page_id=ap["id"]
        con.execute("DELETE FROM audit_signal WHERE audit_page_id=?",(audit_page_id,))
        for item in report.get("findings",[]):
            con.execute(
                """INSERT INTO audit_signal(
                audit_page_id,family,signal_key,category,title,observed_status,severity,
                weight,evidence,recommendation,source_title,source_url)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (audit_page_id,item.get("family",""),item.get("id",""),item.get("category",""),item.get("title",""),
                 item.get("status",""),item.get("severity",""),item.get("weight",0) or 0,item.get("evidence",""),
                 item.get("recommendation",""),item.get("source_title",""),item.get("source_url",""))
            )
        recompute_domain_summary(con,run_id,domain)
        con.commit()


def audit_worker(domain,run_id,pages):
    errors=[]
    for page in pages:
        try:
            store_structured_audit(domain,run_id,page["id"],page["url"],geo_engine_audit(page["url"]))
        except Exception as exc:
            errors.append(f'{page["url"]}: {exc}')
    status="completed" if not errors else ("partial" if len(errors)<len(pages) else "failed")
    now=datetime.now(timezone.utc).isoformat(timespec="seconds")
    with research_db() as con:
        con.execute("UPDATE audit_run SET status=?,completed_at=?,error=? WHERE id=?",(status,now,"\n".join(errors),run_id))
        recompute_domain_summary(con,run_id,domain)
        con.commit()


def start_audit_run(domain,pages,scope):
    job=enqueue_job(RESEARCH_DB,"geo_aeo_audit",domain=domain,payload={"domain":domain,"scope":scope,"page_ids":[int(p["id"]) for p in pages if p["id"] is not None]},max_attempts=3)
    return job["id"]


def report_files(domain: str | None = None):
    if not REPORTS_DIR.exists():
        return []
    out = []
    for p in REPORTS_DIR.iterdir():
        if not p.is_file():
            continue
        if p.suffix.lower() not in {".pdf", ".md", ".json", ".html", ".txt"}:
            continue
        if domain and domain.lower() not in p.name.lower():
            # Keep generic GEO/AEO reports visible too; domain matching gets priority.
            score = 1
        else:
            score = 0
        out.append((score, p.stat().st_mtime, p.name))
    out.sort(key=lambda x: (x[0], -x[1], x[2].lower()))
    return [x[2] for x in out]



def normalize_dashboard_domain(value):
    return canonical_dashboard_domain(value)


def _site_value(site,key,default=None):
    try:
        return site[key]
    except Exception:
        pass
    try:
        return getattr(site,key)
    except Exception:
        return default


def _opengsc_site_domain(site):
    for key in ("domain","url","siteUrl","site_url","property"):
        value=_site_value(site,key)
        if not value:
            continue
        domain,_=normalize_dashboard_domain(str(value))
        if domain:
            return domain
    return None


def sync_dashboard_domains_from_opengsc():
    with research_db() as suppression_con:
        suppressed_domains = {
            row["domain"].lower()
            for row in suppression_con.execute(
                "SELECT domain FROM domain_suppression"
            ).fetchall()
        }

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        gsc_sites = _opengsc_get_sites()
    except Exception:
        gsc_sites = []

    with research_db() as con:
        for gsc in gsc_sites:
            domain = _opengsc_site_domain(gsc)
            gsc_id = _site_value(gsc, "id")
            if not domain or not gsc_id:
                continue
            if domain.lower() in suppressed_domains:
                continue
            con.execute(
                """INSERT INTO dashboard_domain(
                       domain,base_url,gsc_site_id,created_at,updated_at
                   ) VALUES (?,?,?,?,?)
                   ON CONFLICT(domain) DO UPDATE SET
                     gsc_site_id=excluded.gsc_site_id,
                     base_url=excluded.base_url,
                     updated_at=excluded.updated_at""",
                (domain, "https://" + domain, str(gsc_id), now, now),
            )
        con.commit()



def get_sites():
    sync_dashboard_domains_from_opengsc()
    with research_db() as con:
        rows=con.execute(
            "SELECT id,domain,base_url,gsc_site_id FROM dashboard_domain ORDER BY domain COLLATE NOCASE"
        ).fetchall()
    return [{
        "id":r["gsc_site_id"] or f"__GSC_MISSING__:{r['domain']}",
        "dashboard_domain_id":r["id"],
        "domain":r["domain"],
        "base_url":r["base_url"],
        "gsc_site_id":r["gsc_site_id"],
        "gsc_missing":not bool(r["gsc_site_id"]),
    } for r in rows]


def get_site(domain):
    wanted,_=normalize_dashboard_domain(domain)
    if not wanted:
        abort(404)
    sync_dashboard_domains_from_opengsc()
    with research_db() as con:
        r=con.execute(
            "SELECT id,domain,base_url,gsc_site_id FROM dashboard_domain WHERE domain=? COLLATE NOCASE",
            (wanted,)
        ).fetchone()
    if not r:
        abort(404)
    return {
        "id":r["gsc_site_id"] or f"__GSC_MISSING__:{r['domain']}",
        "dashboard_domain_id":r["id"],
        "domain":r["domain"],
        "base_url":r["base_url"],
        "gsc_site_id":r["gsc_site_id"],
        "gsc_missing":not bool(r["gsc_site_id"]),
    }


def create_dashboard_domain(value):
    domain,base_url=normalize_dashboard_domain(value)
    if not domain:
        raise ValueError("Enter a valid domain, for example example.com.")
    now=datetime.now(timezone.utc).isoformat(timespec="seconds")
    sync_dashboard_domains_from_opengsc()
    with research_db() as con:
        existing=con.execute(
            "SELECT id FROM dashboard_domain WHERE domain=? COLLATE NOCASE",(domain,)
        ).fetchone()
        if existing:
            return domain,False
        con.execute(
            "INSERT INTO dashboard_domain(domain,base_url,gsc_site_id,created_at,updated_at) VALUES (?,?,NULL,?,?)",
            (domain,base_url,now,now)
        )
        con.commit()
    sync_dashboard_domains_from_opengsc()
    return domain,True


@app.route("/")
def index():
    sites = get_sites()
    if not sites:
        return render_template("empty.html")
    return redirect(url_for("overview", domain=sites[0]["domain"]))



@app.route("/domains/new",methods=["GET","POST"])
def domain_new():
    message=request.args.get("message","").strip()

    if request.method=="POST":
        raw=request.form.get("domain","").strip()
        try:
            domain,created=create_dashboard_domain(raw)
        except ValueError as exc:
            return render_template("domain_new.html",sites=get_sites(),site=None,message=str(exc))

        if created:
            job=enqueue_job(
                RESEARCH_DB,
                "page_discovery",
                domain=domain,
                payload={"domain":domain},
                max_attempts=3,
            )
            set_discovery_state(RESEARCH_DB,domain,"queued",job_id=job["id"],error="")
            message=f"Domain added. Page discovery queued · job {job['id']}."
        else:
            message="Domain already exists."

        return redirect(url_for("domain_sources",domain=domain,message=message))

    return render_template("domain_new.html",sites=get_sites(),site=None,message=message)

@app.route("/d/<domain>/sources", methods=["GET", "POST"])
def domain_sources(domain):
    site = get_site(domain)
    readiness = get_domain_readiness(RESEARCH_DB, domain)
    message = request.args.get("message", "").strip()
    if request.method == "POST":
        persist_domain_sources(
            site,
            research_db=RESEARCH_DB,
            opengsc_db=SEO_DB,
            selected=set(request.form.getlist("selected")),
            custom_name=request.form.get("custom_name", ""),
            custom_detail=request.form.get("custom_detail", ""),
        )
        return redirect(
            url_for(
                "domain_sources",
                domain=domain,
                message="Sources saved. Domain is ready to run reports.",
            )
        )
    return render_template(
        "sources.html",
        sites=get_sites(),
        site=site,
        sources=domain_sources_for_site(site),
        readiness=readiness,
        message=message,
        company_name=infer_company_name(domain),
        client_config=load_client_report_config(RESEARCH_DB, domain),
        public_report_access=public_report_access_state(RESEARCH_DB, domain),
        domain_skin=load_skin(RESEARCH_DB, site["domain"]),
        applicability_policy=load_policy(RESEARCH_DB, domain),
        page_type_overrides=load_page_type_overrides(RESEARCH_DB, domain),
    )



@app.post("/d/<domain>/sources/company-name")
def save_source_company_name(domain):
    get_site(domain)
    save_company_name(RESEARCH_DB, domain, request.form.get("company_name", ""))
    return redirect(url_for("domain_sources", domain=domain, message="Domain settings saved."))


@app.post("/d/<domain>/sources/skin")
def save_domain_skin(domain):
    site = get_site(domain)
    try:
        save_skin(
            RESEARCH_DB,
            site["domain"],
            request.form.get("skin_mode", "basic"),
            request.form.get("skin_light_css", ""),
            request.form.get("skin_dark_css", ""),
        )
    except ValueError as exc:
        message = str(exc)
    else:
        message = "Report skin saved. Open a report to see the new styling."
    return redirect(url_for("domain_sources", domain=site["domain"], message=message) + "#report-appearance")


@app.post("/d/<domain>/sources/report-scope")
def save_report_scope(domain):
    site = get_site(domain)
    def lines(name):
        return [line.strip() for line in request.form.get(name, "").splitlines() if line.strip()]
    raw_priority = lines("priority_pages")
    priority_pages = []
    invalid_priority = []
    for value in raw_priority:
        parsed = urlparse(value)
        normalized = normalize_site_page_url(value, site["domain"])
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or not normalized:
            invalid_priority.append(value)
        elif normalized not in priority_pages:
            priority_pages.append(normalized)
    config = save_client_report_config(
        RESEARCH_DB,
        domain,
        {
            "priority_pages": priority_pages,
            "target_topics": lines("target_topics"),
            "page_groups": lines("page_groups"),
            "monitored_ai_prompts": lines("monitored_ai_prompts"),
            "brand_aliases": lines("brand_aliases"),
        },
    )
    return redirect(url_for(
        "domain_sources", domain=domain,
        message=("Monitoring scope saved: "
                 f"{len(config['priority_pages'])} valid priority page(s), "
                 f"{len(config['target_topics'])} topic(s)."
                 + (" Rejected invalid or off-domain URLs: " + ", ".join(invalid_priority) if invalid_priority else "")),
    ))


@app.post("/d/<domain>/sources/applicability")
def save_domain_applicability(domain):
    site = get_site(domain)
    policy = save_policy(RESEARCH_DB, site["domain"], request.form.getlist("enabled_checks"))
    return redirect(url_for(
        "domain_sources", domain=site["domain"],
        message=f"Applicability saved: {len(policy['enabled_checks'])} optional check group(s) enabled for future observations.",
    ) + "#applicability")


@app.post("/d/<domain>/sources/page-type")
def save_domain_page_type(domain):
    site = get_site(domain)
    url = request.form.get("url", "").strip()
    page_type = request.form.get("page_type", "").strip()
    if not url:
        return redirect(url_for("domain_sources", domain=site["domain"], message="Enter a page URL before saving a page-type override.") + "#applicability")
    try:
        save_page_type_override(RESEARCH_DB, site["domain"], url, page_type)
    except ValueError as exc:
        return redirect(url_for("domain_sources", domain=site["domain"], message=str(exc)) + "#applicability")
    return redirect(url_for("domain_sources", domain=site["domain"], message="Page-type override saved for future observations.") + "#applicability")

@app.post("/d/<domain>/report-quick-links")
def save_report_quick_links(domain):
    get_site(domain)
    links = []
    for raw in request.form.get("quick_links", "").splitlines():
        if "|" not in raw:
            continue
        label, href = (part.strip() for part in raw.split("|", 1))
        if label and href.startswith("#") and len(label) <= 80:
            links.append({"label": label, "href": href})
    current = load_client_report_config(RESEARCH_DB, domain)
    current["quick_links"] = links
    save_client_report_config(RESEARCH_DB, domain, current)
    return redirect(url_for("report_session_view", domain=domain, report_id=request.form.get("report_id")))


@app.post("/d/<domain>/sources/client-report-access")
def save_client_report_access(domain):
    get_site(domain)
    action = request.form.get("action", "set").strip().lower()
    if action == "disable":
        disable_access_password(RESEARCH_DB, domain)
        message = "Password protection disabled for this domain's client reports."
    else:
        password = request.form.get("password", "")
        confirmation = request.form.get("password_confirmation", "")
        if password != confirmation:
            return redirect(url_for("domain_sources", domain=domain, message="Client report passwords did not match."))
        try:
            set_access_password(RESEARCH_DB, domain, password)
        except ValueError as exc:
            return redirect(url_for("domain_sources", domain=domain, message=str(exc)))
        message = "Password protection enabled for this domain's client reports."
    return redirect(url_for("domain_sources", domain=domain, message=message))


@app.get("/d/<domain>/settings")
def domain_settings(domain):
    get_site(domain)
    return redirect(url_for("domain_sources", domain=domain))

@app.route("/d/<domain>/sources/manual-ai", methods=["GET", "POST"])
def manual_ai_source(domain):
    site = get_site(domain)
    message = request.args.get("message", "").strip()
    if request.method == "POST":
        current = load_manual_ai_source(domain)
        prompts = {}
        responses = {}
        for phase in ("phase1", "phase2"):
            for state in ("state1", "state2"):
                prefix = f"{phase}_{state}"
                prompts[prefix] = request.form.get(
                    f"{prefix}_prompt_text", current.get(f"{prefix}_prompt_text", "")
                )
                for provider in ("chatgpt", "claude", "gemini"):
                    key = f"{prefix}_{provider}"
                    uploaded = _manual_ai_upload_text(f"{key}_upload")
                    pasted = request.form.get(f"{key}_response", "")
                    responses[key] = (
                        uploaded if uploaded is not None else
                        request.form.get(f"{key}_response", current.get(f"{key}_response", ""))
                    )
        version = save_manual_ai_source(
            RESEARCH_DB,
            domain,
            prompts=prompts,
            responses=responses,
            current=current,
            default_analysis_prompt=DEFAULT_ANALYSIS_SYSTEM_PROMPT,
        )
        return redirect(
            url_for(
                "manual_ai_source",
                domain=domain,
                message=f"Saved question-set v{version}: 2 phases × 2 states.",
            )
        )
    return render_template(
        "manual_ai_responses.html",
        sites=get_sites(),
        site=site,
        state=load_manual_ai_source(domain),
        analysis_runs=_manual_ai_analysis_history(domain),
        message=message,
    )


def _manual_ai_analysis_history(domain):
    with connect_sqlite(RESEARCH_DB, readonly=True) as con:
        rows = con.execute(
            "SELECT run_id,status,provider,model,parameters_json,source_snapshot_json,analysis_text,error_json,created_at,started_at,completed_at "
            "FROM manual_ai_analysis_run WHERE domain=? COLLATE NOCASE ORDER BY created_at DESC LIMIT 20",
            (domain,),
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        for field in ("parameters_json", "source_snapshot_json", "error_json"):
            try:
                item[field.removesuffix("_json")] = json.loads(item.pop(field) or "{}")
            except (TypeError, ValueError):
                item[field.removesuffix("_json")] = {}
        result.append(item)
    return result


@app.get("/d/<domain>/sources/manual-ai/models")
def manual_ai_analysis_models(domain):
    get_site(domain)
    provider=request.args.get("provider","ollama").strip().lower()
    if provider not in {"ollama","openai"}:
        return {"provider":provider,"models":[],"error":"Unsupported provider."},400
    result=list_manual_ai_analysis_models(provider)
    return {"provider":provider,**result}


@app.post("/d/<domain>/sources/manual-ai/analyze")
def manual_ai_source_analyze(domain):
    get_site(domain); source=load_manual_ai_source(domain)
    provider=request.form.get("analysis_provider","ollama").strip().lower()
    if provider not in {"ollama","openai"}: provider="ollama"
    effort=request.form.get("analysis_reasoning_effort","high").strip().lower()
    if effort not in {"low","medium","high","none"}: effort="high"
    def f(name,default,lo,hi):
        try: v=float(request.form.get(name,str(default)))
        except Exception: v=default
        return max(lo,min(hi,v))
    try: max_tokens=int(request.form.get("analysis_max_output_tokens","8000"))
    except Exception: max_tokens=8000
    try: prompt_version=int(request.form.get("analysis_system_prompt_version","3"))
    except Exception: prompt_version=3
    prm={"provider":provider,"model":request.form.get("analysis_model","").strip(),"reasoning_effort":effort,
         "temperature":f("analysis_temperature",.1,0,2),"top_p":f("analysis_top_p",.9,0,1),
         "max_output_tokens":max(256,min(128000,max_tokens)),"system_prompt_version":max(1,prompt_version),
         "question_set_version":int(source.get("question_set_version") or 1),
         "system_prompt":request.form.get("analysis_system_prompt","").strip()}
    job=enqueue_job(RESEARCH_DB,"manual_ai_analysis",domain=domain,payload={"domain":domain,"source_snapshot":source,"parameters":prm},max_attempts=3)
    return redirect(url_for("manual_ai_source",domain=domain,message=f"AI analysis queued · job {job['id']}"))



@app.route("/d/<domain>/tools")
def tools(domain):
    site=get_site(domain)
    return render_template("tools.html",sites=get_sites(),site=site)





@app.route("/d/<domain>/")
def overview(domain):
    site = get_site(domain)
    summary, recent = domain_seo(site["id"])
    return render_template("overview.html",sites=get_sites(),site=site,summary=summary,recent=recent,reports=report_files(domain)[:5],readiness=get_domain_readiness(RESEARCH_DB, domain),sources=domain_sources_for_site(site))


@app.route("/d/<domain>/pages")
def pages(domain):
    site = get_site(domain)
    q = request.args.get("q", "").strip()
    message = request.args.get("message", "").strip()

    discovery = get_discovery_state(RESEARCH_DB, domain)

    ranking_counts = {}
    for row in gsc_rows_for_domain(domain):
        normalized = normalize_site_page_url(row["page"], domain)
        if normalized:
            ranking_counts[normalized] = ranking_counts.get(normalized, 0) + 1

    with research_db() as con:
        wanted_counts = {row["page_id"]: row["n"] for row in con.execute(
            "SELECT page_id,COUNT(*) AS n FROM wanted_keyword WHERE page_id IS NOT NULL GROUP BY page_id"
        ).fetchall()}
        note_ids = {row["page_id"] for row in con.execute(
            "SELECT page_id FROM page_note WHERE TRIM(content)<>''"
        ).fetchall()}
        where = "WHERE domain=?"
        params = [domain]
        if q:
            where += " AND (path REGEXP ? OR url REGEXP ?)"
            params += [re.escape(q), re.escape(q)]
        page_rows = con.execute(f"SELECT id,url,path,source FROM site_page {where} ORDER BY path COLLATE NOCASE", params).fetchall()
        total = con.execute("SELECT COUNT(*) AS n FROM site_page WHERE domain=?", (domain,)).fetchone()["n"]

    rows = [{
        "id": r["id"], "url": r["url"], "path": r["path"], "source": r["source"],
        "ranking_count": ranking_counts.get(r["url"], 0),
        "wanted_count": wanted_counts.get(r["id"], 0),
        "has_note": r["id"] in note_ids,
    } for r in page_rows]

    return render_template("pages.html", sites=get_sites(), site=site, rows=rows, total=total, q=q, message=message, discovery=discovery)



@app.route("/d/<domain>/page")
def page(domain):
    site = get_site(domain)
    page_url = request.args.get("url", "").strip()
    if not page_url:
        abort(400)
    keywords, summary = page_detail(site["id"], page_url)
    return render_template(
        "page.html",
        sites=get_sites(),
        site=site,
        page_url=page_url,
        keywords=keywords,
        summary=summary,
    )



@app.route("/d/<domain>/keywords-dashboard")
def keywords_dashboard(domain):
    site = get_site(domain)
    return render_template("keywords_dashboard.html", sites=get_sites(), site=site)



@app.route("/d/<domain>/keywords")
def keywords(domain):
    site = get_site(domain)
    return render_template(
        "keywords.html",
        sites=get_sites(),
        site=site,
        rows=keyword_rows(site["id"]),
    )


@app.route("/d/<domain>/export")
def export_domain(domain):
    site = get_site(domain)

    try:
        archive = build_domain_export(site)
    except RuntimeError as exc:
        return str(exc), 409

    return send_file(
        archive,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"{domain}-seo-export.zip",
    )




@app.route("/d/<domain>/wanted")
def wanted(domain):
    site = get_site(domain)
    q = request.args.get("q", "").strip()
    sort = request.args.get("sort", "keyword")
    direction = request.args.get("dir", "asc").lower()
    show_tags = request.args.getlist("show_tag")
    hide_tags = request.args.getlist("hide_tag")

    try:
        per_page = int(request.args.get("per_page", "50"))
    except ValueError:
        per_page = 50
    if per_page not in {25, 50, 100, 250, 1000}:
        per_page = 50

    try:
        page = max(1, int(request.args.get("page", "1")))
    except ValueError:
        page = 1

    if sort not in {"keyword", "searches", "competition"}:
        sort = "keyword"
    if direction not in {"asc", "desc"}:
        direction = "asc"

    order_map = {
        "keyword": "w.keyword COLLATE NOCASE",
        "searches": "w.avg_monthly_searches",
        "competition": "CASE LOWER(COALESCE(w.competition,'')) WHEN 'low' THEN 1 WHEN 'medium' THEN 2 WHEN 'mid' THEN 2 WHEN 'high' THEN 3 ELSE 4 END",
    }

    conditions = ["w.domain = ?"]
    params = [domain]

    if q:
        conditions.append("w.keyword REGEXP ?")
        params.append(q)

    show_real = [x for x in show_tags if x != "__untagged__" and x.isdigit()]
    hide_real = [x for x in hide_tags if x != "__untagged__" and x.isdigit()]
    show_untagged = "__untagged__" in show_tags
    hide_untagged = "__untagged__" in hide_tags

    if show_real or show_untagged:
        parts = []
        if show_real:
            ph = ",".join("?" for _ in show_real)
            parts.append(
                f"EXISTS (SELECT 1 FROM wanted_keyword_tag wt WHERE wt.wanted_keyword_id=w.id AND wt.tag_id IN ({ph}))"
            )
            params.extend(int(x) for x in show_real)
        if show_untagged:
            parts.append(
                "NOT EXISTS (SELECT 1 FROM wanted_keyword_tag wt WHERE wt.wanted_keyword_id=w.id)"
            )
        conditions.append("(" + " OR ".join(parts) + ")")

    if hide_real:
        ph = ",".join("?" for _ in hide_real)
        conditions.append(
            f"NOT EXISTS (SELECT 1 FROM wanted_keyword_tag wt WHERE wt.wanted_keyword_id=w.id AND wt.tag_id IN ({ph}))"
        )
        params.extend(int(x) for x in hide_real)

    if hide_untagged:
        conditions.append(
            "EXISTS (SELECT 1 FROM wanted_keyword_tag wt WHERE wt.wanted_keyword_id=w.id)"
        )

    where = "WHERE " + " AND ".join(conditions)
    order = order_map[sort]
    direction_sql = "ASC" if direction == "asc" else "DESC"

    tags_expr = "(SELECT GROUP_CONCAT(tag_name,'||') FROM (SELECT t.name AS tag_name FROM wanted_keyword_tag wt JOIN keyword_tag t ON t.id=wt.tag_id WHERE wt.wanted_keyword_id=w.id ORDER BY t.name COLLATE NOCASE))"

    with research_db() as con:
        tags = con.execute(
            "SELECT id,name FROM keyword_tag WHERE domain=? ORDER BY name COLLATE NOCASE",
            (domain,),
        ).fetchall()

        page_options = con.execute(
            "SELECT id,path,url FROM site_page WHERE domain=? ORDER BY path COLLATE NOCASE",
            (domain,),
        ).fetchall()

        total = con.execute(
            "SELECT COUNT(*) AS n FROM wanted_keyword WHERE domain=?",
            (domain,),
        ).fetchone()["n"]

        filtered = con.execute(
            f"SELECT COUNT(*) AS n FROM wanted_keyword w {where}",
            params,
        ).fetchone()["n"]

        pages = max(1, (filtered + per_page - 1) // per_page)
        page = min(page, pages)
        offset = (page - 1) * per_page

        rows = con.execute(
            f"SELECT w.id,w.keyword,w.avg_monthly_searches,w.competition,w.source,w.page_id,w.created_at,w.updated_at,{tags_expr} AS tags FROM wanted_keyword w {where} ORDER BY {order} {direction_sql},w.keyword COLLATE NOCASE ASC LIMIT ? OFFSET ?",
            [*params, per_page, offset],
        ).fetchall()

    return render_template(
        "wanted.html",
        sites=get_sites(),
        site=site,
        rows=rows,
        page_options=page_options,
        tags=tags,
        show_tags=show_tags,
        hide_tags=hide_tags,
        total=total,
        filtered_total=filtered,
        q=q,
        sort=sort,
        direction=direction,
        page=page,
        pages=pages,
        per_page=per_page,
        start_index=(offset + 1 if filtered else 0),
        message=request.args.get("message", "").strip(),
    )



@app.post("/d/<domain>/wanted/add")
def wanted_add(domain):
    get_site(domain); keyword=request.form.get("keyword","").strip()
    if not keyword: return redirect(url_for("wanted",domain=domain,message="Keyword cannot be empty."))
    now=datetime.now(timezone.utc).isoformat(timespec="seconds")
    with research_db() as con:
        try:
            con.execute("INSERT INTO wanted_keyword(domain,keyword,source,created_at,updated_at) VALUES (?,?,'manual',?,?)",(domain,keyword,now,now)); con.commit(); msg="Wanted keyword added."
        except sqlite3.IntegrityError: msg="That keyword is already in Wanted."
    return redirect(url_for("wanted",domain=domain,message=msg))

@app.post("/d/<domain>/wanted/<int:keyword_id>/delete")
def wanted_delete(domain, keyword_id):
    get_site(domain)
    with research_db() as con:
        con.execute("DELETE FROM wanted_keyword WHERE id=? AND domain=?",(keyword_id,domain)); con.commit()
    return redirect(url_for("wanted",domain=domain,message="Wanted keyword deleted."))

@app.post("/d/<domain>/research/<int:keyword_id>/save")
def research_save(domain,keyword_id):
    get_site(domain); now=datetime.now(timezone.utc).isoformat(timespec="seconds")
    with research_db() as con:
        row=con.execute("SELECT id,keyword,avg_monthly_searches,competition FROM research_keyword WHERE id=? AND domain=?",(keyword_id,domain)).fetchone()
        if not row: return research_redirect(domain,"Research keyword not found.",request.form)
        move_research_keyword_to_wanted(con,domain,row,now); con.commit()
    return research_redirect(domain,f'Moved "{row["keyword"]}" to Wanted. Tags preserved.',request.form)


@app.route("/d/<domain>/research")
def research(domain):
    site=get_site(domain); q=request.args.get("q","").strip(); sort=request.args.get("sort","keyword"); direction=request.args.get("dir","asc").lower(); show_tags=request.args.getlist("show_tag"); hide_tags=request.args.getlist("hide_tag")
    try: per_page=int(request.args.get("per_page","50"))
    except ValueError: per_page=50
    if per_page not in {25,50,100,250,1000}: per_page=50
    try: page=max(1,int(request.args.get("page","1")))
    except ValueError: page=1
    if sort not in {"keyword","searches","competition","tag"}: sort="keyword"
    if direction not in {"asc","desc"}: direction="asc"
    conditions=["k.domain=?"]; params=[domain]
    if q: conditions.append("k.keyword REGEXP ?"); params.append(q)
    show_real=[x for x in show_tags if x!="__untagged__" and x.isdigit()]; hide_real=[x for x in hide_tags if x!="__untagged__" and x.isdigit()]
    if show_real or "__untagged__" in show_tags:
        parts=[]
        if show_real:
            ph=','.join('?' for _ in show_real); parts.append(f"EXISTS (SELECT 1 FROM research_keyword_tag rt WHERE rt.research_keyword_id=k.id AND rt.tag_id IN ({ph}))"); params.extend(int(x) for x in show_real)
        if "__untagged__" in show_tags: parts.append("NOT EXISTS (SELECT 1 FROM research_keyword_tag rt WHERE rt.research_keyword_id=k.id)")
        conditions.append('('+ ' OR '.join(parts) +')')
    if hide_real:
        ph=','.join('?' for _ in hide_real); conditions.append(f"NOT EXISTS (SELECT 1 FROM research_keyword_tag rt WHERE rt.research_keyword_id=k.id AND rt.tag_id IN ({ph}))"); params.extend(int(x) for x in hide_real)
    if "__untagged__" in hide_tags: conditions.append("EXISTS (SELECT 1 FROM research_keyword_tag rt WHERE rt.research_keyword_id=k.id)")
    where='WHERE '+' AND '.join(conditions)
    competition="CASE LOWER(COALESCE(k.competition,'')) WHEN 'low' THEN 1 WHEN 'medium' THEN 2 WHEN 'mid' THEN 2 WHEN 'high' THEN 3 ELSE 4 END"
    first_tag="COALESCE((SELECT MIN(t.name) FROM research_keyword_tag rt JOIN keyword_tag t ON t.id=rt.tag_id WHERE rt.research_keyword_id=k.id),'')"
    order={"keyword":"k.keyword COLLATE NOCASE","searches":"k.avg_monthly_searches","competition":competition,"tag":first_tag+" COLLATE NOCASE"}[sort]; direction_sql='ASC' if direction=='asc' else 'DESC'
    tags_expr="(SELECT GROUP_CONCAT(tag_name,'||') FROM (SELECT t.name AS tag_name FROM research_keyword_tag rt JOIN keyword_tag t ON t.id=rt.tag_id WHERE rt.research_keyword_id=k.id ORDER BY t.name COLLATE NOCASE))"
    with research_db() as con:
        tags=con.execute("SELECT id,name FROM keyword_tag WHERE domain=? ORDER BY name COLLATE NOCASE",(domain,)).fetchall(); total=con.execute("SELECT COUNT(*) n FROM research_keyword WHERE domain=?",(domain,)).fetchone()["n"]; filtered=con.execute(f"SELECT COUNT(*) n FROM research_keyword k {where}",params).fetchone()["n"]
        pages=max(1,(filtered+per_page-1)//per_page); page=min(page,pages); offset=(page-1)*per_page
        rows=con.execute(f"SELECT k.id,k.keyword,k.avg_monthly_searches,k.competition,k.created_at,k.updated_at,{tags_expr} AS tags FROM research_keyword k {where} ORDER BY {order} {direction_sql},k.keyword COLLATE NOCASE ASC,k.id ASC LIMIT ? OFFSET ?",[*params,per_page,offset]).fetchall()
    return render_template("research.html",sites=get_sites(),site=site,rows=rows,tags=tags,total=total,filtered_total=filtered,q=q,sort=sort,direction=direction,show_tags=show_tags,hide_tags=hide_tags,page=page,pages=pages,per_page=per_page,start_index=(offset+1 if filtered else 0),end_index=min(offset+len(rows),filtered),message=request.args.get("message","").strip(),next_keyword_dir=("desc" if sort=="keyword" and direction=="asc" else "asc"),next_searches_dir=("desc" if sort=="searches" and direction=="asc" else "asc"),next_competition_dir=("desc" if sort=="competition" and direction=="asc" else "asc"),next_tag_dir=("desc" if sort=="tag" and direction=="asc" else "asc"))


@app.post("/d/<domain>/research/bulk-save")
def research_bulk_save(domain):
    get_site(domain); scope=request.form.get("scope","selected")
    with research_db() as con:
        if scope=="all": rows=con.execute("SELECT id,keyword,avg_monthly_searches,competition FROM research_keyword WHERE domain=? ORDER BY id",(domain,)).fetchall()
        else:
            ids=[]
            for value in request.form.getlist("keyword_ids"):
                try: ids.append(int(value))
                except (TypeError,ValueError): pass
            if not ids: return research_redirect(domain,"No keywords were selected.",request.form)
            ph=','.join('?' for _ in ids); rows=con.execute(f"SELECT id,keyword,avg_monthly_searches,competition FROM research_keyword WHERE domain=? AND id IN ({ph}) ORDER BY id",[domain,*ids]).fetchall()
        now=datetime.now(timezone.utc).isoformat(timespec="seconds")
        for row in rows: move_research_keyword_to_wanted(con,domain,row,now)
        con.commit()
    return research_redirect(domain,f"Moved {len(rows)} keyword(s) to Wanted. Tags preserved.",request.form)


@app.post("/d/<domain>/research/bulk-tag")
def research_bulk_tag(domain):
    get_site(domain); scope=request.form.get("scope","selected"); action=request.form.get("tag_action","add"); tag_id_raw=request.form.get("tag_id","").strip(); new_tag=normalize_tag_name(request.form.get("new_tag",""))
    with research_db() as con:
        if scope=="all": ids=[r["id"] for r in con.execute("SELECT id FROM research_keyword WHERE domain=?",(domain,)).fetchall()]
        else:
            ids=[]
            for value in request.form.getlist("keyword_ids"):
                try: ids.append(int(value))
                except (TypeError,ValueError): pass
        if ids:
            ph=','.join('?' for _ in ids)
            ids=[r["id"] for r in con.execute(f"SELECT id FROM research_keyword WHERE domain=? AND id IN ({ph})",[domain,*ids])]
        if not ids: return research_redirect(domain,"No keywords were selected.",request.form)
        tag_id=None
        if action=="add" and new_tag:
            now=datetime.now(timezone.utc).isoformat(timespec="seconds"); con.execute("INSERT OR IGNORE INTO keyword_tag(domain,name,created_at) VALUES (?,?,?)",(domain,new_tag,now)); tag_id=con.execute("SELECT id FROM keyword_tag WHERE domain=? AND name=? COLLATE NOCASE",(domain,new_tag)).fetchone()["id"]
        elif tag_id_raw.isdigit():
            row=con.execute("SELECT id FROM keyword_tag WHERE id=? AND domain=?",(int(tag_id_raw),domain)).fetchone(); tag_id=row["id"] if row else None
        if tag_id is None: return research_redirect(domain,"Choose an existing tag or enter a new tag.",request.form)
        if action=="add": con.executemany("INSERT OR IGNORE INTO research_keyword_tag(research_keyword_id,tag_id) VALUES (?,?)",[(i,tag_id) for i in ids]); verb='Added'
        else: con.executemany("DELETE FROM research_keyword_tag WHERE research_keyword_id=? AND tag_id=?",[(i,tag_id) for i in ids]); verb='Removed'
        name=con.execute("SELECT name FROM keyword_tag WHERE id=?",(tag_id,)).fetchone()["name"]; con.commit()
    return research_redirect(domain,f'{verb} tag "{name}" for {len(ids)} keyword(s).',request.form)

@app.post("/d/<domain>/research/bulk-delete")
def research_bulk_delete(domain):
    get_site(domain); scope=request.form.get("scope","selected")
    with research_db() as con:
        if scope=="all": ids=[r["id"] for r in con.execute("SELECT id FROM research_keyword WHERE domain=?",(domain,)).fetchall()]
        else:
            ids=[]
            for value in request.form.getlist("keyword_ids"):
                try: ids.append(int(value))
                except (TypeError,ValueError): pass
        if ids:
            ph=','.join('?' for _ in ids)
            ids=[r["id"] for r in con.execute(f"SELECT id FROM research_keyword WHERE domain=? AND id IN ({ph})",[domain,*ids])]
        if not ids: return research_redirect(domain,"No keywords were selected.",request.form)
        ph=','.join('?' for _ in ids); con.execute(f"DELETE FROM research_keyword_tag WHERE research_keyword_id IN ({ph})",ids); con.execute(f"DELETE FROM research_keyword WHERE domain=? AND id IN ({ph})",[domain,*ids]); con.commit()
    return research_redirect(domain,f"Deleted {len(ids)} research keyword(s).",request.form)


@app.post("/d/<domain>/research/upload")
def research_upload(domain):
    get_site(domain)
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return redirect(url_for("research", domain=domain, message="Choose a CSV file first."))

    records = parse_keyword_csv_enriched(upload.read())
    if not records:
        return redirect(url_for("research", domain=domain, message="No keywords were found in that CSV."))

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    added = updated = 0
    with research_db() as con:
        for record in records:
            existing = con.execute(
                "SELECT id FROM research_keyword WHERE domain=? AND keyword=? COLLATE NOCASE",
                (domain, record["keyword"]),
            ).fetchone()
            if existing:
                con.execute(
                    """UPDATE research_keyword
                       SET avg_monthly_searches=COALESCE(?,avg_monthly_searches),
                           competition=COALESCE(?,competition),
                           updated_at=?
                       WHERE id=?""",
                    (record["avg_monthly_searches"], record["competition"], now, existing["id"]),
                )
                updated += 1
            else:
                con.execute(
                    """INSERT INTO research_keyword
                       (domain,keyword,avg_monthly_searches,competition,created_at,updated_at)
                       VALUES (?,?,?,?,?,?)""",
                    (domain, record["keyword"], record["avg_monthly_searches"], record["competition"], now, now),
                )
                added += 1
        con.commit()

    return redirect(url_for("research", domain=domain, message=f"Imported {added} new keyword(s). Updated {updated} existing keyword(s)."))


@app.post("/d/<domain>/research/<int:keyword_id>/edit")
def research_edit(domain,keyword_id):
    get_site(domain); keyword=request.form.get("keyword","").strip()
    if not keyword: return redirect(url_for("research",domain=domain,message="Keyword cannot be empty."))
    now=datetime.now(timezone.utc).isoformat(timespec="seconds")
    with research_db() as con:
        try:
            cur=con.execute("UPDATE research_keyword SET keyword = ?, updated_at = ? WHERE id = ? AND domain = ?",(keyword,now,keyword_id,domain)); con.commit(); msg="Keyword updated." if cur.rowcount else "Keyword not found."
        except sqlite3.IntegrityError: msg="That keyword already exists."
    return redirect(url_for("research",domain=domain,message=msg))

@app.post("/d/<domain>/research/<int:keyword_id>/delete")
def research_delete(domain,keyword_id):
    get_site(domain)
    with research_db() as con:
        con.execute("DELETE FROM research_keyword_tag WHERE research_keyword_id=? AND EXISTS (SELECT 1 FROM research_keyword WHERE id=? AND domain=?)",(keyword_id,keyword_id,domain)); con.execute("DELETE FROM research_keyword WHERE id=? AND domain=?",(keyword_id,domain)); con.commit()
    return research_redirect(domain,"Research keyword deleted.",request.form)


@app.post("/d/<domain>/pages/sync")
def pages_sync(domain):
    get_site(domain)
    job=enqueue_job(
        RESEARCH_DB,
        "page_discovery",
        domain=domain,
        payload={"domain":domain},
        max_attempts=3,
    )
    set_discovery_state(RESEARCH_DB,domain,"queued",job_id=job["id"],error="")
    return redirect(url_for("pages",domain=domain,message=f"Page discovery queued · job {job['id']}"))

@app.route("/d/<domain>/pages/<int:page_id>")
def page_workspace(domain, page_id):
    site = get_site(domain)
    with research_db() as con:
        page = con.execute("SELECT id,domain,url,path FROM site_page WHERE id=? AND domain=?", (page_id, domain)).fetchone()
        if not page:
            abort(404)
        wanted_rows = con.execute("""
            SELECT w.id,w.keyword,w.avg_monthly_searches,w.competition,
              (SELECT GROUP_CONCAT(tag_name,'||') FROM (
                 SELECT t.name AS tag_name
                 FROM wanted_keyword_tag wt JOIN keyword_tag t ON t.id=wt.tag_id
                 WHERE wt.wanted_keyword_id=w.id ORDER BY t.name COLLATE NOCASE
              )) AS tags
            FROM wanted_keyword w
            WHERE w.domain=? AND w.page_id=?
            ORDER BY w.keyword COLLATE NOCASE
        """, (domain, page_id)).fetchall()
        note_row = con.execute("SELECT content FROM page_note WHERE page_id=?", (page_id,)).fetchone()

    ranking_rows = []
    for row in gsc_rows_for_domain(domain):
        if normalize_site_page_url(row["page"], domain) == page["url"]:
            ranking_rows.append({
                "keyword": row["keyword"],
                "latest_position": row["latest_position"],
                "impressions": row["impressions"] or 0,
                "clicks": row["clicks"] or 0,
            })
    ranking_rows.sort(key=lambda r: (r["latest_position"] is None, r["latest_position"] if r["latest_position"] is not None else 999999, r["keyword"].lower()))
    return render_template("page_workspace.html", sites=get_sites(), site=site, page=page, ranking_rows=ranking_rows, wanted_rows=wanted_rows, note=note_row["content"] if note_row else "", message=request.args.get("message", "").strip())


@app.post("/d/<domain>/pages/<int:page_id>/wanted/add")
def page_wanted_add(domain, page_id):
    get_site(domain)
    keyword = request.form.get("keyword", "").strip()

    if not keyword:
        return redirect(url_for(
            "page_workspace",
            domain=domain,
            page_id=page_id,
            message="Keyword cannot be empty.",
        ))

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    with research_db() as con:
        page_row = con.execute(
            "SELECT id FROM site_page WHERE id=? AND domain=?",
            (page_id, domain),
        ).fetchone()

        if not page_row:
            abort(404)

        existing = con.execute(
            "SELECT id FROM wanted_keyword WHERE domain=? AND keyword=? COLLATE NOCASE",
            (domain, keyword),
        ).fetchone()

        if existing:
            con.execute(
                "UPDATE wanted_keyword SET page_id=?,updated_at=? WHERE id=?",
                (page_id, now, existing["id"]),
            )
            message = "Existing Wanted keyword assigned to this page."
        else:
            con.execute(
                "INSERT INTO wanted_keyword(domain,keyword,page_id,source,created_at,updated_at) VALUES (?,?,?,'manual-page',?,?)",
                (domain, keyword, page_id, now, now),
            )
            message = "Wanted keyword added to this page."

        con.commit()

    return redirect(url_for(
        "page_workspace",
        domain=domain,
        page_id=page_id,
        message=message,
    ))


@app.post("/d/<domain>/pages/<int:page_id>/note")
def page_note_save(domain, page_id):
    get_site(domain)
    content = request.form.get("content", "")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with research_db() as con:
        if not con.execute("SELECT id FROM site_page WHERE id=? AND domain=?", (page_id, domain)).fetchone():
            abort(404)
        con.execute("""
            INSERT INTO page_note(page_id,content,updated_at) VALUES (?,?,?)
            ON CONFLICT(page_id) DO UPDATE SET content=excluded.content,updated_at=excluded.updated_at
        """, (page_id, content, now))
        con.commit()
    return redirect(url_for("page_workspace", domain=domain, page_id=page_id, message="Note saved."))


@app.post("/d/<domain>/wanted/<int:keyword_id>/page")
def wanted_assign_page(domain, keyword_id):
    get_site(domain)
    raw = request.form.get("page_id", "").strip()
    page_id = int(raw) if raw.isdigit() else None
    with research_db() as con:
        if page_id is not None and not con.execute("SELECT id FROM site_page WHERE id=? AND domain=?", (page_id, domain)).fetchone():
            page_id = None
        con.execute("UPDATE wanted_keyword SET page_id=?,updated_at=? WHERE id=? AND domain=?", (page_id, datetime.now(timezone.utc).isoformat(timespec="seconds"), keyword_id, domain))
        con.commit()
    return redirect(url_for("wanted", domain=domain, q=request.form.get("q", ""), sort=request.form.get("sort", "keyword"), dir=request.form.get("dir", "asc"), per_page=request.form.get("per_page", "50"), page=request.form.get("page", "1"), message="Page assignment updated."))


@app.get("/d/<domain>/keyword-note")
def keyword_note_get(domain):
    get_site(domain)
    keyword = request.args.get("keyword", "").strip()
    if not keyword:
        return {"content": ""}

    with research_db() as con:
        row = con.execute(
            "SELECT content FROM keyword_note WHERE domain=? AND keyword=? COLLATE NOCASE",
            (domain, keyword),
        ).fetchone()

    return {"content": row["content"] if row else ""}


@app.post("/d/<domain>/keyword-note")
def keyword_note_save(domain):
    get_site(domain)
    keyword = request.form.get("keyword", "").strip()
    content = request.form.get("content", "")
    if not keyword:
        abort(400)

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    with research_db() as con:
        con.execute(
            """
            INSERT INTO keyword_note(domain,keyword,content,updated_at)
            VALUES (?,?,?,?)
            ON CONFLICT(domain,keyword) DO UPDATE SET
              content=excluded.content,
              updated_at=excluded.updated_at
            """,
            (domain, keyword, content, now),
        )
        con.commit()

    return {"ok": True}



@app.post("/d/<domain>/taxonomy/lookup")
def taxonomy_lookup(domain):
    get_site(domain)
    kind=request.form.get("kind","keyword")
    values=[v for v in request.form.getlist("values") if v]
    out={}
    with research_db() as con:
        if kind=="page":
            tags=con.execute("SELECT id,name FROM page_tag WHERE domain=? ORDER BY name COLLATE NOCASE",(domain,)).fetchall()
            for v in values:
                if not v.isdigit(): continue
                rows=con.execute("""SELECT t.id,t.name FROM site_page_tag pt JOIN page_tag t ON t.id=pt.tag_id JOIN site_page p ON p.id=pt.page_id WHERE pt.page_id=? AND p.domain=? ORDER BY t.name COLLATE NOCASE""",(int(v),domain)).fetchall()
                out[v]=[dict(r) for r in rows]
        else:
            tags=con.execute("SELECT id,name FROM keyword_tag WHERE domain=? ORDER BY name COLLATE NOCASE",(domain,)).fetchall()
            for kw in values:
                out[kw]=[dict(r) for r in canonical_keyword_tags(con,domain,kw)]
    return {"tags":[dict(t) for t in tags],"assignments":out}


@app.post("/d/<domain>/taxonomy/apply")
def taxonomy_apply(domain):
    get_site(domain)
    kind=request.form.get("kind","keyword")
    action=request.form.get("action","add")
    values=[v for v in request.form.getlist("values") if v]
    tag_id_raw=request.form.get("tag_id","").strip()
    new_tag=request.form.get("new_tag","").strip()
    if action not in {"add","remove"} or not values: abort(400)

    with research_db() as con:
        if kind=="page":
            tag_id=ensure_page_tag(con,domain,new_tag) if new_tag and action=="add" else None
            if tag_id is None and tag_id_raw.isdigit():
                row=con.execute("SELECT id FROM page_tag WHERE id=? AND domain=?",(int(tag_id_raw),domain)).fetchone()
                tag_id=row["id"] if row else None
            if tag_id is None: abort(400)
            submitted=[int(v) for v in values if v.isdigit()]
            ids=[]
            if submitted:
                ph=','.join('?' for _ in submitted)
                ids=[r["id"] for r in con.execute(f"SELECT id FROM site_page WHERE domain=? AND id IN ({ph})",[domain,*submitted])]
            if action=="add":
                con.executemany("INSERT OR IGNORE INTO site_page_tag(page_id,tag_id) VALUES (?,?)",[(i,tag_id) for i in ids])
            else:
                con.executemany("DELETE FROM site_page_tag WHERE page_id=? AND tag_id=?",[(i,tag_id) for i in ids])
        else:
            tag_id=ensure_keyword_tag(con,domain,new_tag) if new_tag and action=="add" else None
            if tag_id is None and tag_id_raw.isdigit():
                row=con.execute("SELECT id FROM keyword_tag WHERE id=? AND domain=?",(int(tag_id_raw),domain)).fetchone()
                tag_id=row["id"] if row else None
            if tag_id is None: abort(400)
            if action=="add":
                con.executemany("INSERT OR IGNORE INTO keyword_tag_assignment(domain,keyword,tag_id) VALUES (?,?,?)",[(domain,v,tag_id) for v in values])
            else:
                con.executemany("DELETE FROM keyword_tag_assignment WHERE domain=? AND keyword=? COLLATE NOCASE AND tag_id=?",[(domain,v,tag_id) for v in values])
        con.commit()
    return {"ok":True}


@app.route("/d/<domain>/keyword")
def keyword_workspace(domain):
    site=get_site(domain)
    keyword=request.args.get("keyword","").strip()
    if not keyword: abort(400)
    raw=[r for r in gsc_rows_for_domain(domain) if (r["keyword"] or "").casefold()==keyword.casefold()]
    with research_db() as con:
        pages=con.execute("SELECT id,path,url FROM site_page WHERE domain=? ORDER BY path COLLATE NOCASE",(domain,)).fetchall()
        by_url={p["url"]:p for p in pages}
        rankings=[]
        for r in raw:
            n=normalize_site_page_url(r["page"],domain)
            p=by_url.get(n)
            rankings.append({"page":r["page"],"page_id":p["id"] if p else None,"path":p["path"] if p else r["page"],"latest_position":r["latest_position"],"impressions":r["impressions"] or 0,"clicks":r["clicks"] or 0})
        wanted=con.execute("""SELECT w.id,w.page_id,p.path AS page_path FROM wanted_keyword w LEFT JOIN site_page p ON p.id=w.page_id WHERE w.domain=? AND w.keyword=? COLLATE NOCASE""",(domain,keyword)).fetchone()
        tags=canonical_keyword_tags(con,domain,keyword)
        all_keyword_tags=con.execute("SELECT id,name FROM keyword_tag WHERE domain=? ORDER BY name COLLATE NOCASE",(domain,)).fetchall()
        note_row=con.execute("SELECT content FROM keyword_note WHERE domain=? AND keyword=? COLLATE NOCASE",(domain,keyword)).fetchone()
    rankings.sort(key=lambda r:(r["latest_position"] is None,r["latest_position"] if r["latest_position"] is not None else 999999))
    return render_template("keyword_workspace.html",sites=get_sites(),site=site,keyword=keyword,rankings=rankings,pages=pages,wanted=wanted,tags=tags,all_keyword_tags=all_keyword_tags,note=note_row["content"] if note_row else "",message=request.args.get("message","").strip())


@app.post("/d/<domain>/keyword/wanted")
def keyword_wanted_set(domain):
    get_site(domain)
    keyword=request.form.get("keyword","").strip()
    raw=request.form.get("page_id","").strip()
    page_id=int(raw) if raw.isdigit() else None
    if not keyword: abort(400)
    now=datetime.now(timezone.utc).isoformat(timespec="seconds")
    with research_db() as con:
        if page_id is not None and not con.execute("SELECT 1 FROM site_page WHERE id=? AND domain=?",(page_id,domain)).fetchone(): abort(400)
        existing=con.execute("SELECT id FROM wanted_keyword WHERE domain=? AND keyword=? COLLATE NOCASE",(domain,keyword)).fetchone()
        if existing:
            con.execute("UPDATE wanted_keyword SET page_id=?,updated_at=? WHERE id=?",(page_id,now,existing["id"]))
        else:
            con.execute("INSERT INTO wanted_keyword(domain,keyword,page_id,source,created_at,updated_at) VALUES (?,?,?,'keyword-workspace',?,?)",(domain,keyword,page_id,now,now))
        con.commit()
    return redirect(url_for("keyword_workspace",domain=domain,keyword=keyword,message="Wanted target updated."))


@app.post("/d/<domain>/keyword/tag")
def keyword_tag_change(domain):
    get_site(domain)
    keyword=request.form.get("keyword","").strip()
    action=request.form.get("action","add")
    tag_id_raw=request.form.get("tag_id","").strip()
    new_tag=request.form.get("new_tag","").strip()
    with research_db() as con:
        tag_id=ensure_keyword_tag(con,domain,new_tag) if new_tag and action=="add" else None
        if tag_id is None and tag_id_raw.isdigit():
            row=con.execute("SELECT id FROM keyword_tag WHERE id=? AND domain=?",(int(tag_id_raw),domain)).fetchone()
            tag_id=row["id"] if row else None
        if tag_id is None:
            return redirect(url_for("keyword_workspace",domain=domain,keyword=keyword,message="Choose a tag."))
        if action=="add":
            con.execute("INSERT OR IGNORE INTO keyword_tag_assignment(domain,keyword,tag_id) VALUES (?,?,?)",(domain,keyword,tag_id))
        else:
            con.execute("DELETE FROM keyword_tag_assignment WHERE domain=? AND keyword=? COLLATE NOCASE AND tag_id=?",(domain,keyword,tag_id))
        con.commit()
    return redirect(url_for("keyword_workspace",domain=domain,keyword=keyword,message="Keyword tags updated."))


@app.post("/d/<domain>/keyword/note")
def keyword_note_page_save(domain):
    get_site(domain)
    keyword=request.form.get("keyword","").strip()
    content=request.form.get("content","")
    now=datetime.now(timezone.utc).isoformat(timespec="seconds")
    with research_db() as con:
        con.execute("""INSERT INTO keyword_note(domain,keyword,content,updated_at) VALUES (?,?,?,?) ON CONFLICT(domain,keyword) DO UPDATE SET content=excluded.content,updated_at=excluded.updated_at""",(domain,keyword,content,now))
        con.commit()
    return redirect(url_for("keyword_workspace",domain=domain,keyword=keyword,message="Note saved."))

def audit_score_coverage(con, run_id):
    rows = con.execute(
        """SELECT ap.page_id,s.family,s.observed_status FROM audit_signal s
           JOIN audit_page ap ON ap.id=s.audit_page_id WHERE ap.audit_run_id=?""",
        (run_id,),
    ).fetchall()
    groups = {}
    for row in rows:
        for key in ("all", row["family"], f"page:{row['page_id']}:all", f"page:{row['page_id']}:{row['family']}"):
            item = groups.setdefault(key, {"evaluated": 0, "applicable": 0})
            status = row["observed_status"]
            item["applicable"] += int(status != "NOT_APPLICABLE")
            item["evaluated"] += int(status in {"PASS", "PARTIAL", "FAIL"})
    for item in groups.values():
        item["coverage"] = round(100 * item["evaluated"] / item["applicable"]) if item["applicable"] else 0
    return groups


@app.route("/d/<domain>/geo-aeo")
def geo_aeo_integrated(domain):
    site=get_site(domain)
    with research_db() as con:
        latest_run=con.execute("SELECT * FROM audit_run WHERE domain=? ORDER BY id DESC LIMIT 1",(domain,)).fetchone()
        summary={}; page_rows=[]; priority_signals=[]; score_coverage={}
        if latest_run:
            score_coverage = audit_score_coverage(con, latest_run["id"])
            summary=con.execute("SELECT * FROM audit_domain_summary WHERE audit_run_id=?",(latest_run["id"],)).fetchone() or {}
            page_rows=con.execute(
                """SELECT ap.page_id,p.path,ap.geo_score,ap.aeo_score,ap.combined_score,
                SUM(CASE WHEN s.observed_status='FAIL' THEN 1 ELSE 0 END) fail_count,
                SUM(CASE WHEN s.observed_status='PARTIAL' THEN 1 ELSE 0 END) partial_count
                FROM audit_page ap JOIN site_page p ON p.id=ap.page_id
                LEFT JOIN audit_signal s ON s.audit_page_id=ap.id
                WHERE ap.audit_run_id=? GROUP BY ap.id ORDER BY p.path COLLATE NOCASE""",(latest_run["id"],)
            ).fetchall()
            priority_signals=con.execute(
                """SELECT p.path,s.family,s.signal_key,s.category,s.title,s.observed_status,s.severity,
                COALESCE(st.workflow_status,'open') workflow_status,COALESCE(st.priority,'') priority,
                COALESCE(st.user_note,'') user_note
                FROM audit_signal s JOIN audit_page ap ON ap.id=s.audit_page_id JOIN site_page p ON p.id=ap.page_id
                LEFT JOIN audit_signal_state st ON st.domain=? AND st.page_id=ap.page_id AND st.family=s.family AND st.signal_key=s.signal_key
                WHERE ap.audit_run_id=? AND s.observed_status IN ('FAIL','PARTIAL','UNKNOWN','MANUAL_REVIEW')
                ORDER BY CASE s.severity WHEN 'CRITICAL' THEN 1 WHEN 'HIGH' THEN 2 WHEN 'MEDIUM' THEN 3 ELSE 4 END,p.path LIMIT 100""",
                (domain,latest_run["id"])
            ).fetchall()
    return render_template("geo_aeo_integrated.html",sites=get_sites(),site=site,latest_run=latest_run,summary=summary,score_coverage=score_coverage,
                           page_rows=page_rows,priority_signals=priority_signals,message=request.args.get("message","").strip())


@app.post("/d/<domain>/geo-aeo/run")
def geo_aeo_run_domain(domain):
    get_site(domain)
    with research_db() as con:
        pages=con.execute("SELECT id,url,path FROM site_page WHERE domain=? ORDER BY path COLLATE NOCASE",(domain,)).fetchall()
    if not pages:
        return redirect(url_for("geo_aeo_integrated",domain=domain,message="No site pages are available to audit."))
    run_id=start_audit_run(domain,pages,"whole_site")
    return redirect(url_for("geo_aeo_integrated",domain=domain,message=f"Audit run #{run_id} started."))


@app.post("/d/<domain>/pages/<int:page_id>/geo-aeo/run")
def geo_aeo_run_page(domain,page_id):
    get_site(domain)
    with research_db() as con:
        page=con.execute("SELECT id,url,path FROM site_page WHERE id=? AND domain=?",(page_id,domain)).fetchone()
    if not page: abort(404)
    return {"ok":True,"run_id":start_audit_run(domain,[page],"single_page")}


@app.get("/d/<domain>/pages/<int:page_id>/geo-aeo.json")
def geo_aeo_page_json(domain,page_id):
    get_site(domain)
    with research_db() as con:
        if not con.execute("SELECT 1 FROM site_page WHERE id=? AND domain=?",(page_id,domain)).fetchone(): abort(404)
        audit=latest_audit_page(con,page_id)
        if not audit: return {"audit":None,"signals":[]}
        score_coverage = audit_score_coverage(con, audit["run_id"])
        coverage = score_coverage.get(f"page:{page_id}:all", {})
        rows=con.execute(
            """SELECT s.family,s.signal_key,s.category,s.title,s.observed_status,s.severity,s.evidence,s.recommendation,
            s.source_title,s.source_url,COALESCE(st.workflow_status,'open') workflow_status,
            COALESCE(st.priority,'') priority,COALESCE(st.user_note,'') user_note,COALESCE(st.override_status,'') override_status
            FROM audit_signal s LEFT JOIN audit_signal_state st
            ON st.domain=? AND st.page_id=? AND st.family=s.family AND st.signal_key=s.signal_key
            WHERE s.audit_page_id=? ORDER BY s.family,s.category,s.signal_key""",(domain,page_id,audit["id"])
        ).fetchall()
    return {"audit":{"run_id":audit["run_id"],"geo_score":audit["geo_score"],"aeo_score":audit["aeo_score"],
                     "combined_score":audit["combined_score"],"evaluated_count":coverage.get("evaluated",0),
                     "applicable_count":coverage.get("applicable",0),"coverage":coverage.get("coverage",0),
                     "score_coverage":{family:score_coverage.get(f"page:{page_id}:{family}",{}) for family in ("GEO","AEO","all")},
                     "page_type":audit["page_type"],"completed_at":audit["completed_at"]},
            "signals":[dict(x) for x in rows]}


@app.post("/d/<domain>/pages/<int:page_id>/geo-aeo/state")
def geo_aeo_signal_state(domain,page_id):
    get_site(domain)
    family=request.form.get("family","").strip(); signal_key=request.form.get("signal_key","").strip()
    workflow_status=request.form.get("workflow_status","open").strip(); priority=request.form.get("priority","").strip()
    user_note=request.form.get("user_note",""); override_status=request.form.get("override_status","").strip()
    if workflow_status not in {"open","accepted","fixed","ignore"}: workflow_status="open"
    if priority not in {"","low","medium","high","critical"}: priority=""
    now=datetime.now(timezone.utc).isoformat(timespec="seconds")
    with research_db() as con:
        if not con.execute("SELECT 1 FROM site_page WHERE id=? AND domain=?",(page_id,domain)).fetchone(): abort(404)
        con.execute(
            """INSERT INTO audit_signal_state(domain,page_id,family,signal_key,workflow_status,priority,user_note,override_status,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(domain,page_id,family,signal_key) DO UPDATE SET
            workflow_status=excluded.workflow_status,priority=excluded.priority,user_note=excluded.user_note,
            override_status=excluded.override_status,updated_at=excluded.updated_at""",
            (domain,page_id,family,signal_key,workflow_status,priority,user_note,override_status,now)
        )
        con.commit()
    return {"ok":True}


@app.route("/d/<domain>/geo-aeo/report/<int:run_id>")
def geo_aeo_report(domain,run_id):
    site=get_site(domain)
    with research_db() as con:
        run=con.execute("SELECT * FROM audit_run WHERE id=? AND domain=?",(run_id,domain)).fetchone()
        if not run: abort(404)
        score_coverage = audit_score_coverage(con, run_id)
        summary=con.execute("SELECT * FROM audit_domain_summary WHERE audit_run_id=?",(run_id,)).fetchone() or {}
        page_rows=con.execute("SELECT ap.*,p.path FROM audit_page ap JOIN site_page p ON p.id=ap.page_id WHERE ap.audit_run_id=? ORDER BY p.path COLLATE NOCASE",(run_id,)).fetchall()
        pages=[]
        for p in page_rows:
            sig=con.execute(
                """SELECT s.*,COALESCE(st.workflow_status,'open') workflow_status,COALESCE(st.priority,'') priority,
                COALESCE(st.user_note,'') user_note FROM audit_signal s LEFT JOIN audit_signal_state st
                ON st.domain=? AND st.page_id=? AND st.family=s.family AND st.signal_key=s.signal_key
                WHERE s.audit_page_id=? ORDER BY s.family,s.category,s.signal_key""",(domain,p["page_id"],p["id"])
            ).fetchall()
            item=dict(p); item["signals"]=[dict(x) for x in sig]; pages.append(item)
    return render_template("geo_aeo_report.html",site=site,run=run,summary=summary,pages=pages,score_coverage=score_coverage)

@app.route("/d/<domain>/reports")
def reports(domain):
    site = get_site(domain)
    jobs = list_jobs(RESEARCH_DB, domain=domain, limit=20)
    monitoring_runs = [job for job in list_jobs(RESEARCH_DB, domain=domain, limit=250) if job.get("job_type") == "report_refresh"]
    with connect_sqlite(RESEARCH_DB, readonly=True) as con:
        pulse_row = con.execute("SELECT baseline_report_id FROM domain_report WHERE domain=? COLLATE NOCASE", (domain,)).fetchone()
    return render_template(
        "reports.html",
        sites=get_sites(),
        site=site,
        reports=report_files(domain),
        report_sessions=list_report_sessions(RESEARCH_DB, domain),
        jobs=jobs,
        active_jobs=[job for job in jobs if job["status"] in {"queued", "running", "paused"}],
        monitoring_runs=monitoring_runs,
        baseline_report_id=pulse_row["baseline_report_id"] if pulse_row else "",
    )


@app.get("/d/<domain>/reports/live-dataset.json")
def admin_live_dataset_export(domain):
    """Download the protected, full-fidelity live evidence dataset."""
    site = get_site(domain)
    return _send_live_dataset_export(site["domain"])


@app.post("/d/<domain>/reports/full")
def generate_full_web_report(domain):
    get_site(domain)
    return redirect(url_for("report_page_select", domain=domain))



@app.get("/reports/_static/<path:filename>")
def public_report_static(filename):
    return send_from_directory(APP_DIR / "static", filename)


@app.get("/d/<domain>/skin.css")
def domain_skin(domain):
    site = get_site(domain)
    variant = request.args.get("variant")
    if variant not in {None, "light", "dark"}:
        abort(404)
    default_css = (APP_DIR / "static" / "skins" / "default.css").read_text(encoding="utf-8")
    response = app.response_class(
        rendered_css(RESEARCH_DB, site["domain"], default_css if variant is None else "", variant), mimetype="text/css"
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route("/reports/<report_id>/access", methods=["GET", "POST"])
def public_report_access(report_id):
    domain = published_report_domain(RESEARCH_DB, report_id)
    if not domain:
        abort(404)
    state = public_report_access_state(RESEARCH_DB, domain)
    if not state["enabled"]:
        return redirect(url_for("public_report", report_id=report_id))
    error = ""
    if request.method == "POST":
        if password_valid(RESEARCH_DB, domain, request.form.get("password", "")):
            authorised = dict(session.get("_pulse_client_report_ids") or {})
            authorised[report_id] = state["policy_version"]
            session["_pulse_client_report_ids"] = dict(list(authorised.items())[-50:])
            session.modified = True
            return redirect(url_for("public_report", report_id=report_id))
        error = "That password was not accepted."
    return render_template(
        "public_report_access.html", report_id=report_id, domain=domain, error=error
    )



@app.post("/reports/<report_id>/reply")
def public_report_note_reply(report_id):
    payload = request.get_json(silent=True) or {}
    key = str(payload.get("key") or "").strip()
    content = str(payload.get("content") or "").strip()
    if not key or not content:
        return {"ok": False, "error": "missing note key or reply"}, 400
    try:
        reply = add_public_reply(RESEARCH_DB, report_id, key, content)
    except ReportNotFound as exc:
        return {"ok": False, "error": str(exc)}, 404
    except DiscussionDisabled as exc:
        return {"ok": False, "error": str(exc)}, 403
    return {"ok": True, **reply}


@app.get("/reports/<report_id>")
def public_report(report_id):
    domain = published_report_domain(RESEARCH_DB, report_id)
    if not domain:
        abort(404)
    return report_session_view(domain, report_id, published_only=True)


@app.get("/reports/<report_id>/export.<fmt>")
def public_report_export(report_id, fmt):
    """Client-safe download of the immutable observation dataset.

    Security middleware gives this route exactly the same public-report
    capability and optional password handling as the HTML report.
    """
    domain = published_report_domain(RESEARCH_DB, report_id)
    if not domain:
        abort(404)
    return _send_observation_export(domain, report_id, fmt, published_only=True)


@app.get("/reports/<report_id>/pdf")
def public_report_pdf(report_id):
    domain = published_report_domain(RESEARCH_DB, report_id)
    if not domain:
        abort(404)
    return _send_observation_export(domain, report_id, "pdf", published_only=True)


@app.post("/d/<domain>/report-workflow/exclusion")
def report_workflow_exclusion(domain):
    get_site(domain)
    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action") or "exclude").strip().lower()
    scope = str(payload.get("scope") or "").strip()
    key = str(payload.get("key") or "").strip()
    keys = [str(item).strip() for item in (payload.get("keys") or []) if str(item).strip()]
    try:
        page_id = int(payload.get("page_id") or -1)
    except Exception:
        page_id = -1

    if scope not in {"check", "category", "page_check", "checks", "family"}:
        return {"ok": False, "error": "invalid scope"}, 400
    if scope == "checks":
        targets = [("check", item, -1) for item in keys]
    elif key:
        targets = [(scope, key, page_id if scope == "page_check" else -1)]
    else:
        return {"ok": False, "error": "missing key"}, 400

    count = set_exclusions(RESEARCH_DB, domain, action=action, targets=targets)
    return {"ok": True, "action": action, "count": count}


@app.post("/d/<domain>/reports/<report_id>/human-interpretation")
def save_report_human_interpretation(domain, report_id):
    get_site(domain)
    if not load_report_session(RESEARCH_DB, domain, report_id):
        abort(404)
    payload = request.get_json(silent=True) or {}
    updated_at = save_human_interpretation(
        RESEARCH_DB, domain, report_id, str(payload.get("content") or "")
    )
    return {"ok": True, "updated_at": updated_at}


@app.post("/d/<domain>/report-notes")
def save_report_note(domain):
    get_site(domain)
    payload = request.get_json(silent=True) or {}
    key = str(payload.get("key") or "").strip()
    if not key:
        return {"ok": False, "error": "missing note key"}, 400
    saved = persist_report_note(
        RESEARCH_DB,
        domain,
        key,
        str(payload.get("content") or ""),
        bool(payload.get("discussion_enabled")),
    )
    return {"ok": True, **saved}


@app.post("/d/<domain>/report-notes/reply")
def save_report_note_reply(domain):
    get_site(domain)
    payload = request.get_json(silent=True) or {}
    key = str(payload.get("key") or "").strip()
    content = str(payload.get("content") or "").strip()
    if not key or not content:
        return {"ok": False, "error": "missing note key or reply"}, 400
    try:
        reply = add_reply(
            RESEARCH_DB,
            domain,
            key,
            content,
            author_role=str(payload.get("author_role") or "client").strip().lower(),
        )
    except DiscussionDisabled as exc:
        return {"ok": False, "error": str(exc)}, 403
    return {"ok": True, **reply}


@app.get("/d/<domain>/report-notes.json")
def report_notes_json(domain):
    get_site(domain)
    return {"ok": True, "notes": load_report_notes(RESEARCH_DB, domain)}


@app.get("/d/<domain>/reports/<report_id>")
def report_session_view(domain, report_id, published_only=False):
    site = get_site(domain)
    session = load_report_session(RESEARCH_DB, domain, report_id, published_only=published_only)
    if not session:
        abort(404)

    # Exclusions are a current presentation overlay; the stored observation
    # and its historical evidence remain immutable.
    historical_snapshot = json.loads(json.dumps(session["snapshot"]))
    report = prepare_report_view(apply_exclusions(historical_snapshot, load_exclusions(RESEARCH_DB, domain)))
    human_interpretation = load_human_interpretation(RESEARCH_DB, domain, report_id)
    report_notes = load_report_notes(RESEARCH_DB, domain)

    locale = resolve_report_locale(
        request.args.get("lang"), request.cookies.get("pulse-report-language"),
        request.headers.get("Accept-Language"),
    )
    rendered = render_template(
        "full_report.html",
        sites=get_sites(),
        site=site,
        report_session=session,
        report=report,
        human_interpretation=human_interpretation,
        report_notes=report_notes,
        report_locale=locale,
    )
    response = make_response(localize_report_html(rendered, locale))
    response.set_cookie(
        "pulse-report-language", locale, max_age=31536000, samesite="Lax",
        secure=request.is_secure,
    )
    return response


@app.get("/d/<domain>/reports/<report_id>/export.<fmt>")
def report_session_export(domain, report_id, fmt):
    site = get_site(domain)
    return _send_observation_export(site["domain"], report_id, fmt)


def _send_observation_export(domain, report_id, fmt, published_only=False):
    session = load_report_session(RESEARCH_DB, domain, report_id, published_only=published_only)
    if not session:
        abort(404)
    original = json.loads(json.dumps(session["snapshot"]))
    projected = apply_exclusions(original, load_exclusions(RESEARCH_DB, domain))
    dataset = canonical_dataset(projected, domain=domain, observation_id=report_id)
    dataset["presentation_locale"] = resolve_report_locale(
        request.args.get("lang"), request.cookies.get("pulse-report-language"),
        request.headers.get("Accept-Language"),
    )
    try:
        body, renderer = render_observation(dataset, fmt)
    except KeyError:
        abort(404)
    return send_file(
        io.BytesIO(body), mimetype=renderer.mimetype, as_attachment=True,
        download_name=f"{domain}-observation-{report_id}.{renderer.extension}",
    )


def _send_live_dataset_export(domain):
    with connect_sqlite(RESEARCH_DB, readonly=True) as con:
        current_row = con.execute(
            "SELECT current_report_id,baseline_report_id FROM domain_report WHERE domain=? COLLATE NOCASE",
            (domain,),
        ).fetchone()
        if not current_row or not current_row["current_report_id"]:
            abort(404)
        snapshots = con.execute(
            """SELECT rs.id,rs.created_at,rs.snapshot_json,job.publication_status
               FROM report_session rs LEFT JOIN durable_job job ON job.id=rs.execution_run_id
               WHERE rs.domain=? COLLATE NOCASE
                 AND (rs.id=? OR job.publication_status='published'
                      OR (job.id IS NULL AND rs.created_at <= (SELECT created_at FROM report_session WHERE id=?)))
               ORDER BY rs.created_at ASC""",
            (domain, current_row["current_report_id"], current_row["current_report_id"]),
        ).fetchall()
        run_rows = con.execute(
            "SELECT id,status,stage,publication_status,queued_at,started_at,completed_at,result_ref_json,error_json "
            "FROM durable_job WHERE domain=? COLLATE NOCASE AND job_type='report_refresh' ORDER BY created_at ASC",
            (domain,),
        ).fetchall()
    by_id = {row["id"]: row for row in snapshots}
    current = by_id.get(current_row["current_report_id"])
    if not current:
        abort(404)
    movement_history = []
    for row in snapshots:
        snapshot = json.loads(row["snapshot_json"] or "{}")
        movement_history.append({
            "outcome": "baseline" if row["id"] == current_row["baseline_report_id"] else "movement",
            "observation_id": row["id"],
            "observed_at": row["created_at"],
            "dataset": canonical_dataset(snapshot, domain=domain, observation_id=row["id"]),
        })
    run_history = []
    for row in run_rows:
        result_ref = json.loads(row["result_ref_json"] or "{}")
        error = json.loads(row["error_json"] or "{}")
        outcome = result_ref.get("run_outcome") or (
            "no_movement" if row["publication_status"] == "no_movement" else
            "incomplete" if row["status"] == "partial" else
            "failed" if row["status"] in {"failed", "cancelled"} else
            "movement" if row["publication_status"] == "published" else "incomplete"
        )
        run_history.append({
            "run_id": row["id"], "outcome": outcome, "status": row["status"],
            "publication_status": row["publication_status"], "stage": row["stage"],
            "queued_at": row["queued_at"], "started_at": row["started_at"],
            "completed_at": row["completed_at"],
            "snapshot_id": result_ref.get("snapshot_id") or result_ref.get("report_id"),
            "error": error or None,
        })
    dataset = canonical_live_dataset(
        json.loads(current["snapshot_json"] or "{}"), domain=domain,
        current_observation_id=current["id"], movement_history=movement_history,
        run_history=run_history,
    )
    response = make_response(json_bytes(dataset))
    response.headers["Content-Type"] = "application/json; charset=utf-8"
    response.headers["Content-Disposition"] = f'attachment; filename="{domain}-pulse-live-dataset.json"'
    response.headers["Cache-Control"] = "no-store"
    return response



@app.get("/d/<domain>/reports/<report_id>/pdf")
def report_session_pdf(domain, report_id):
    site = get_site(domain)
    return _send_observation_export(site["domain"], report_id, "pdf")


@app.post("/d/<domain>/audit")
def run_audit(domain):
    return geo_aeo_run_domain(domain)



@app.route("/reports/<path:filename>")
def download_report(filename):
    if ".." in filename or filename.startswith("/"):
        abort(400)
    return send_from_directory(REPORTS_DIR, filename, as_attachment=False)


@app.context_processor
def helpers():
    def pct(clicks, impressions):
        try:
            return round((float(clicks) / float(impressions)) * 100, 2) if impressions else 0
        except Exception:
            return 0
    return {"pct": pct}



# PB SEO crawler
from entities.crawler.seo import register_crawler
app.config["PB_GET_SITES"] = get_sites
register_crawler(app, research_db, get_site)


# PB delete-domain feature
from services.domains import register_delete_domain
register_delete_domain(app, research_db, get_site, get_sites, RESEARCH_DB)


# PB extension: DataForSEO
from integrations.dataforseo.extension import register_dataforseo_extension
register_dataforseo_extension(app, research_db, get_site, get_sites)


@app.get("/api/jobs/<job_id>")
def durable_job_status(job_id):
    job = get_job(RESEARCH_DB, job_id)
    if not job:
        abort(404)
    return jsonify(job)


@app.get("/api/jobs")
def durable_jobs_index():
    domain = request.args.get("domain")
    status = request.args.get("status")
    try:
        limit = int(request.args.get("limit", "50"))
        jobs = list_jobs(RESEARCH_DB, domain=domain, status=status, limit=limit)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"jobs": jobs})


@app.post("/api/jobs/<job_id>/cancel")
def durable_job_cancel(job_id):
    job = get_job(RESEARCH_DB, job_id)
    if not job:
        abort(404)
    if job["status"] not in {"queued", "running", "paused"}:
        return jsonify({
            "error": "Only queued, running, or paused jobs can be cancelled.",
            "status": job["status"],
        }), 409
    cancel_job(RESEARCH_DB, job_id)
    return jsonify(get_job(RESEARCH_DB, job_id))


@app.post("/api/jobs/<job_id>/pause")
def durable_job_pause(job_id):
    job = get_job(RESEARCH_DB, job_id)
    if not job:
        abort(404)
    if not pause_job(RESEARCH_DB, job_id):
        return jsonify({"error": "Only queued or running jobs can be paused.", "status": job["status"]}), 409
    return jsonify(get_job(RESEARCH_DB, job_id))


@app.post("/api/jobs/<job_id>/resume")
def durable_job_resume(job_id):
    job = get_job(RESEARCH_DB, job_id)
    if not job:
        abort(404)
    if not resume_job(RESEARCH_DB, job_id):
        return jsonify({"error": "Only paused jobs can be resumed.", "status": job["status"]}), 409
    return jsonify(get_job(RESEARCH_DB, job_id))


def _domain_job_or_404(domain, job_id):
    site = get_site(domain)
    job = get_job(RESEARCH_DB, job_id)
    if not job or job["domain"].lower() != site["domain"].lower():
        abort(404)
    return site, job


@app.post("/d/<domain>/jobs/<job_id>/cancel")
def domain_job_cancel(domain, job_id):
    site, _job = _domain_job_or_404(domain, job_id)
    cancel_job(RESEARCH_DB, job_id)
    return redirect(url_for("reports", domain=site["domain"]))


@app.post("/d/<domain>/jobs/<job_id>/pause")
def domain_job_pause(domain, job_id):
    site, _job = _domain_job_or_404(domain, job_id)
    pause_job(RESEARCH_DB, job_id)
    return redirect(url_for("reports", domain=site["domain"]))


@app.post("/d/<domain>/jobs/<job_id>/resume")
def domain_job_resume(domain, job_id):
    site, _job = _domain_job_or_404(domain, job_id)
    resume_job(RESEARCH_DB, job_id)
    return redirect(url_for("reports", domain=site["domain"]))

if __name__ == "__main__":
    validate_schema_current(RESEARCH_DB)
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "4018")), debug=False)
