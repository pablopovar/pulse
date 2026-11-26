from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from db.sqlite import connect_sqlite
from typing import Any
from entities.evidence_visualization.data import collect_report_data
from entities.interpretation.prioritization import GLOSSARY, METHODOLOGY, build_high_signal_findings
from entities.evidence_visualization.localization import translate_text

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

PAGE_W, PAGE_H = A4
NAVY = colors.HexColor("#111827")
BLUE = colors.HexColor("#2563EB")
SLATE = colors.HexColor("#475569")
LIGHT = colors.HexColor("#F8FAFC")
BORDER = colors.HexColor("#CBD5E1")
GREEN = colors.HexColor("#15803D")
AMBER = colors.HexColor("#B45309")
RED = colors.HexColor("#B91C1C")
MUTED = colors.HexColor("#64748B")
_PDF_LOCALE: ContextVar[str] = ContextVar("pulse_pdf_locale", default="en")


def _score_with_coverage(data, value, family="all", path=None):
    rows = [row for row in data.get("audit_signals") or []
            if (family == "all" or row.get("family") == family)
            and (path is None or row.get("path") == path)]
    applicable = sum(row.get("observed_status") != "NOT_APPLICABLE" for row in rows)
    evaluated = sum(row.get("observed_status") in {"PASS", "PARTIAL", "FAIL"} for row in rows)
    coverage = round(100 * evaluated / applicable) if applicable else 0
    return f"{value} ({evaluated}/{applicable}; {coverage}% coverage)"


def _connect(path: Path, readonly=False):
    return connect_sqlite(path, readonly=readonly)



def _exists(con, name: str) -> bool:
    return bool(
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE name=? LIMIT 1", (name,)
        ).fetchone()
    )


def _rows(con, sql: str, params=()):
    return [dict(r) for r in con.execute(sql, params).fetchall()]


def _row(con, sql: str, params=()):
    r = con.execute(sql, params).fetchone()
    return dict(r) if r else None


def _safe_json(value, fallback):
    if not value:
        return fallback
    try:
        return json.loads(value)
    except Exception:
        return fallback


def _clean(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def _short(value: Any, limit: int = 220) -> str:
    text = _clean(value)
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _pct(num, den):
    try:
        return round((float(num) / float(den)) * 100, 1) if den else 0.0
    except Exception:
        return 0.0


def _styles():
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle(
            "ReportTitle", parent=base["Title"], fontName="Helvetica-Bold",
            fontSize=25, leading=29, textColor=NAVY, alignment=TA_LEFT,
            spaceAfter=8,
        ),
        "subtitle": ParagraphStyle(
            "Subtitle", parent=base["Normal"], fontSize=11, leading=16,
            textColor=SLATE, spaceAfter=16,
        ),
        "h1": ParagraphStyle(
            "H1", parent=base["Heading1"], fontName="Helvetica-Bold",
            fontSize=17, leading=21, textColor=NAVY, spaceBefore=8, spaceAfter=10,
        ),
        "h2": ParagraphStyle(
            "H2", parent=base["Heading2"], fontName="Helvetica-Bold",
            fontSize=12, leading=15, textColor=NAVY, spaceBefore=8, spaceAfter=6,
        ),
        "body": ParagraphStyle(
            "Body", parent=base["BodyText"], fontSize=8.6, leading=12,
            textColor=NAVY, spaceAfter=5,
        ),
        "small": ParagraphStyle(
            "Small", parent=base["BodyText"], fontSize=7.1, leading=9.4,
            textColor=SLATE, spaceAfter=2,
        ),
        "tiny": ParagraphStyle(
            "Tiny", parent=base["BodyText"], fontSize=6.2, leading=8,
            textColor=SLATE,
        ),
        "metric": ParagraphStyle(
            "Metric", parent=base["Normal"], fontName="Helvetica-Bold",
            fontSize=18, leading=20, textColor=NAVY, alignment=TA_CENTER,
        ),
        "metric_label": ParagraphStyle(
            "MetricLabel", parent=base["Normal"], fontSize=7, leading=9,
            textColor=MUTED, alignment=TA_CENTER,
        ),
    }


def _P(text, style):
    text = translate_text(_clean(text), _PDF_LOCALE.get())
    text = (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    return Paragraph(text or "—", style)


def _table(rows, col_widths=None, header=True, font_size=7.1):
    t = Table(rows, colWidths=col_widths, repeatRows=1 if header else 0, hAlign="LEFT")
    style = [
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("GRID", (0, 0), (-1, -1), 0.35, BORDER),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("FONTNAME", (0, 0), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 0), (-1, -1), font_size),
    ]
    if header:
        style += [
            ("BACKGROUND", (0, 0), (-1, 0), NAVY),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ]
    for i in range(1 if header else 0, len(rows)):
        if i % 2 == 0:
            style.append(("BACKGROUND", (0, i), (-1, i), LIGHT))
    t.setStyle(TableStyle(style))
    return t


def _metric_cards(items, S):
    cells = []
    for label, value in items:
        cells.append([_P(str(value), S["metric"]), _P(label, S["metric_label"])])
    t = Table([cells], colWidths=[(PAGE_W - 36 * mm) / len(cells)] * len(cells))
    t.setStyle(TableStyle([
        ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
        ("BOX", (0,0), (-1,-1), 0.5, BORDER),
        ("INNERGRID", (0,0), (-1,-1), 0.5, BORDER),
        ("BACKGROUND", (0,0), (-1,-1), colors.white),
        ("TOPPADDING", (0,0), (-1,-1), 7),
        ("BOTTOMPADDING", (0,0), (-1,-1), 7),
    ]))
    return t


def _header_footer(canvas, doc):
    canvas.saveState()
    canvas.setStrokeColor(BORDER)
    canvas.setLineWidth(0.4)
    canvas.line(18*mm, 15*mm, PAGE_W-18*mm, 15*mm)
    canvas.setFont("Helvetica", 7)
    canvas.setFillColor(MUTED)
    locale = _PDF_LOCALE.get()
    canvas.drawString(18*mm, 9*mm, translate_text("SEO / GEO / AEO Domain Audit", locale))
    canvas.drawRightString(PAGE_W-18*mm, 9*mm, translate_text(f"Page {doc.page}", locale))
    canvas.restoreState()


def build_full_report_pdf(data: dict[str, Any], output_path: Path, *, locale: str = "en") -> Path:
    token = _PDF_LOCALE.set(locale)
    try:
        return _build_full_report_pdf(data, output_path)
    finally:
        _PDF_LOCALE.reset(token)


def _build_full_report_pdf(data: dict[str, Any], output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    S = _styles()
    story = []

    domain = data["domain"]
    seo = data.get("seo") or {}
    gsc_available = bool(seo.get("period_start") and seo.get("period_end"))
    locale = _PDF_LOCALE.get()
    generated_value = data.get("generated_at")
    if hasattr(generated_value, "strftime"):
        generated = generated_value.strftime("%Y-%m-%d %H:%M UTC")
    else:
        generated = str(generated_value or "")

    story.append(Spacer(1, 28*mm))
    story.append(_P("SEO / GEO / AEO", S["subtitle"]))
    story.append(_P("Domain Audit Report", S["title"]))
    story.append(_P(domain, ParagraphStyle(
        "Domain", parent=S["subtitle"], fontSize=17, leading=21, textColor=BLUE
    )))
    story.append(Spacer(1, 8*mm))
    if locale.startswith("es"):
        cover_scope = (
            "Informe de evaluación del sitio con evidencia técnica y hallazgos GEO/AEO. "
            "La visibilidad de búsqueda de Google no está disponible en esta observación."
            if not gsc_available else
            "Informe de evaluación del sitio que combina visibilidad observada en Google Search Console, "
            "evidencia técnica y hallazgos GEO/AEO."
        )
    else:
        cover_scope = (
            "Client-facing site assessment with technical evidence and structured GEO/AEO findings. "
            "Google search-visibility data is unavailable in this observation."
            if not gsc_available else
            "Client-facing audit combining observed Google Search Console visibility, "
            "technical crawl evidence, and structured GEO/AEO findings."
        )
    story.append(_P(cover_scope, S["subtitle"]))
    story.append(Spacer(1, 55*mm))
    story.append(_P(f"Generated {generated}", S["small"]))
    if data.get("audit"):
        a = data["audit"]
        story.append(_P(
            f"Latest GEO/AEO audit run #{a['id']} · status: {a['status']} · "
            f"{a.get('completed_at') or a.get('started_at') or ''}",
            S["small"],
        ))
    story.append(PageBreak())

    story.append(_P("Executive Summary", S["h1"]))
    high_signal = data.get("high_signal_findings") or build_high_signal_findings(data, [], limit=5)
    if high_signal:
        story.append(_P("High-signal findings", S["h2"]))
        for item in high_signal:
            story.append(_P(item["title"], S["body"]))
            story.append(_P(item["message"], S["small"]))
    top_actions = data.get("top_actions") or []
    if top_actions:
        story.append(_P("Top actions", S["h2"]))
        for action in top_actions[:5]:
            recommendation = action.get("recommendation_object") or {}
            story.append(_P(action.get("title") or "Action", S["body"]))
            story.append(_P(
                recommendation.get("recommended_action")
                or action.get("recommendation")
                or "",
                S["small"],
            ))
    story.append(_P("Methodology & scope", S["h2"]))
    story.append(_P(METHODOLOGY, S["body"]))
    provenance = data.get("collection_provenance") or {}
    if provenance:
        story.append(_P("Evidence collection and coverage", S["h2"]))
        locale = _PDF_LOCALE.get()
        summary = provenance.get("summary_es" if locale.startswith("es") else "summary_en") or provenance.get("summary_es") or provenance.get("summary_en") or ""
        if summary:
            story.append(_P(summary, S["body"]))
        detail_key = "details_es" if locale.startswith("es") else "details_en"
        details = provenance.get(detail_key) or provenance.get("details_es") or provenance.get("details_en") or []
        for detail in details:
            story.append(_P("• " + str(detail), S["small"]))

    manual_ai = data.get("manual_ai_snapshot") or data.get("manual_ai_source") or {}
    if manual_ai:
        story.append(_P("AI visibility evidence", S["h2"]))
        locale = _PDF_LOCALE.get()
        observed_runs = int(manual_ai.get("provider_runs") or 0)
        expected_runs = int(manual_ai.get("expected_provider_runs") or 6)
        valid_runs = int(manual_ai.get("valid_json_providers") or 0)
        answers = int(manual_ai.get("answer_count") or 0)
        if locale.startswith("es"):
            coverage_text = (
                f"Descubrimiento a ciegas (fase 1): se recibieron respuestas de {observed_runs} de los "
                f"{expected_runs} bloques proveedor-fase previstos; {valid_runs} respuestas pasaron la "
                f"validación estructural y aportaron {answers} respuestas utilizables. La fase 2, con la "
                "marca nombrada, no está incluida en esta observación."
            )
        else:
            coverage_text = (
                f"Blind discovery (Phase 1): {observed_runs} of {expected_runs} provider-phase "
                f"responses supplied; {valid_runs} structurally valid responses and {answers} usable "
                "question answers. Named-brand interpretation (Phase 2) is not included in this observation."
            )
        story.append(_P(coverage_text, S["small"]))
        review_note = provenance.get("ai_review_es" if locale.startswith("es") else "ai_review_en") or provenance.get("ai_review_es") or provenance.get("ai_review_en") or ""
        if review_note:
            review_heading = "Revisión del texto original" if locale.startswith("es") else "Review of original response text"
            story.append(_P(review_heading, S["small"]))
            story.append(_P(review_note, S["small"]))
        analysis_text = str(manual_ai.get("analysis_text") or "").strip()
        if manual_ai.get("analysis_current") and manual_ai.get("analysis_status") == "success" and analysis_text:
            try:
                parsed_analysis = json.loads(analysis_text)
            except (TypeError, ValueError):
                parsed_analysis = {}
            if isinstance(parsed_analysis, dict):
                analysis_body = parsed_analysis.get("análisis") or parsed_analysis.get("analysis") or parsed_analysis
                if not isinstance(analysis_body, dict):
                    analysis_body = {}
                if locale.startswith("es"):
                    sections = (
                        ("Observaciones clave · fase 1", "observaciones_clave_fase_1", "key_observations"),
                        ("Diferencias entre proveedores", "diferencias_entre_proveedores_fase_1", "provider_differences"),
                        ("Qué significa", "qué_significa", "what_this_means"),
                    )
                else:
                    sections = (
                        ("Key observations · Phase 1", "key_observations", "observaciones_clave_fase_1"),
                        ("Provider differences", "provider_differences", "diferencias_entre_proveedores_fase_1"),
                        ("What this means", "what_this_means", "qué_significa"),
                    )
                for heading, key, alternate_key in sections:
                    points = analysis_body.get(key) or analysis_body.get(alternate_key) or []
                    if points:
                        story.append(_P(heading, S["small"]))
                        if isinstance(points, dict):
                            rendered_points = [
                                f"{label}: {value}" for label, value in points.items()
                                if isinstance(value, str) and value.strip()
                            ]
                        elif isinstance(points, list):
                            rendered_points = points
                        else:
                            rendered_points = [points]
                        for point in rendered_points[:4]:
                            if isinstance(point, str) and point.strip():
                                story.append(_P("• " + point.strip(), S["small"]))
            elif locale.startswith("es"):
                story.append(_P("La interpretación detallada de las respuestas de IA está disponible en el informe en línea.", S["small"]))
            else:
                story.append(_P("The detailed interpretation of the AI responses is available in the online report.", S["small"]))
        elif locale.startswith("es"):
            story.append(_P("Las respuestas originales se conservaron como evidencia; no hay una interpretación de modelo vigente asociada a esta observación.", S["small"]))
        else:
            story.append(_P("Original provider responses are retained as evidence; no current model interpretation is attached to this observation.", S["small"]))
    story.append(_P("GEO / AEO / AIO glossary", S["h2"]))
    for term, definition in GLOSSARY:
        story.append(_P(f"{term}: {definition}", S["small"]))
    story.append(_P("The PDF is intentionally concise. Detailed page-level checks, SEO tables, technical evidence, filters, and historical drill-down remain in the online HTML report.", S["small"]))
    gsc_unavailable = "Google Search Console no conectado" if locale.startswith("es") else "Google Search Console not connected"
    aud = data.get("audit_summary") or {}
    crawl = data.get("crawl") or {}

    story.append(_metric_cards([
        (f"Queries in {seo.get('keyword_window_days')}-day summary" if seo.get("keyword_window_days") else "Observed keywords", seo.get("keywords") if gsc_available else gsc_unavailable),
        ("Ranking pages", seo.get("pages") if gsc_available else gsc_unavailable),
        ("GEO score", _score_with_coverage(data, aud.get("geo_score", "—"), "GEO")),
        ("AEO score", _score_with_coverage(data, aud.get("aeo_score", "—"), "AEO")),
        ("Combined", _score_with_coverage(data, aud.get("combined_score", "—"))),
    ], S))
    story.append(Spacer(1, 5*mm))

    bullets = []
    if gsc_available:
        query_window = (f"{seo.get('keywords',0)} queries in a separate {seo.get('keyword_window_days')}-day query/page summary, and "
                        if seo.get("keyword_window_days") else f"{seo.get('keywords',0)} observed queries and ")
        bullets.append(
            f"Organic visibility: {query_window}{seo.get('pages',0)} ranking pages, "
            f"{seo.get('impressions',0)} impressions and {seo.get('clicks',0)} clicks "
            f"in the {seo.get('window_days',0)}-day daily-performance period."
        )
    if crawl:
        bullets.append(
            f"Technical crawl: {crawl.get('pages_crawled',0)} pages crawled, "
            f"{crawl.get('pages_failed',0)} failed, latest crawl status {crawl.get('status','unknown')}."
        )
    if aud:
        bullets.append(
            f"GEO/AEO readiness: GEO {_score_with_coverage(data,aud.get('geo_score','—'),'GEO')}, AEO {_score_with_coverage(data,aud.get('aeo_score','—'),'AEO')}, "
            f"combined {_score_with_coverage(data,aud.get('combined_score','—'))} across {aud.get('pages_audited',0)} audited pages."
        )
    for b in bullets:
        story.append(_P("• " + b, S["body"]))

    story.append(_P("Priority Findings", S["h2"]))
    severity_order = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
    signals = [
        x for x in data.get("audit_signals", [])
        if x.get("observed_status") in {"FAIL", "PARTIAL"}
    ]
    unevaluated_signals = [x for x in data.get("audit_signals", [])
                           if x.get("observed_status") in {"UNKNOWN", "MANUAL_REVIEW", "DATA_UNAVAILABLE"}]
    signals.sort(key=lambda x: (
        severity_order.get(str(x.get("severity","")).upper(), 9),
        str(x.get("path","")),
        str(x.get("title","")),
    ))
    issue_rows = []
    for s in signals[:20]:
        issue_rows.append([
            _P(s.get("severity",""), S["tiny"]),
            _P(s.get("family",""), S["tiny"]),
            _P(s.get("path",""), S["tiny"]),
            _P(s.get("title",""), S["tiny"]),
            _P(s.get("observed_status",""), S["tiny"]),
            _P(_short(translate_text(str(s.get("recommendation") or ""), _PDF_LOCALE.get()), 150), S["tiny"]),
        ])
    if issue_rows:
        story.append(_table(
            [[_P(x, S["tiny"]) for x in ["Severity","Family","Page","Finding","Status","Recommendation"]]] + issue_rows,
            col_widths=[14*mm,11*mm,28*mm,38*mm,17*mm,64*mm],
            font_size=6.2,
        ))
    else:
        story.append(_P("No stored GEO/AEO priority findings are available.", S["body"]))

    if unevaluated_signals:
        story.append(_P("Unevaluated signals", S["h2"]))
        review_rows = [[_P(x, S["tiny"]) for x in ["Family", "Page", "Signal", "Status"]]]
        for signal in unevaluated_signals[:20]:
            review_rows.append([_P(str(signal.get(key) or ""), S["tiny"])
                                for key in ("family", "path", "title", "observed_status")])
        story.append(_table(review_rows, [20*mm, 42*mm, 90*mm, 24*mm], font_size=6.2))

    crawl_issues = data.get("crawl_issues", [])
    if crawl_issues:
        story.append(Spacer(1, 4*mm))
        story.append(_P("Technical Issues", S["h2"]))
        counts = Counter(i.get("severity","unknown") for i in crawl_issues)
        story.append(_P(
            ", ".join(f"{k}: {v}" for k,v in sorted(counts.items())),
            S["body"],
        ))
        rows = [[_P(x,S["tiny"]) for x in ["Severity","Issue","Page","Detail"]]]
        for i in crawl_issues[:25]:
            rows.append([
                _P(i.get("severity",""), S["tiny"]),
                _P(i.get("title",""), S["tiny"]),
                _P(_short(i.get("page_url",""), 80), S["tiny"]),
                _P(_short(i.get("detail",""), 130), S["tiny"]),
            ])
        story.append(_table(rows, [18*mm,48*mm,55*mm,55*mm], font_size=6.2))

    story.append(PageBreak())
    story.append(_P("Organic Search Visibility", S["h1"]))
    if gsc_available:
        period = ""
        if seo.get("first_date") or seo.get("last_date"):
            period = f"{seo.get('first_date','?')} to {seo.get('last_date','?')}"
        period_label = f"Observed GSC daily-performance period: {period or 'stored observation history'}. "
        if seo.get("keyword_window_days"):
            period_label += f"Query/page positions and totals are a separate {seo.get('keyword_window_days')}-day aggregate as of {seo.get('keyword_period_end')}; they are not daily positions. "
        story.append(_P(
            period_label + f"CTR: {_pct(seo.get('clicks'), seo.get('impressions'))}%. "
            f"Observed position range: {seo.get('best_position','—')}–{seo.get('worst_position','—')}.",
            S["body"],
        ))
        headers = ["Query","Landing page","Impressions","Clicks","Average position · 90-day summary"] if seo.get("keyword_position_kind") == "average_90_day" else ["Query","Landing page","Impressions","Clicks","Best","Latest","Status"]
        rows = [[_P(x,S["tiny"]) for x in headers]]
        for k in data.get("keywords", [])[:60]:
            row = [
                _P(_short(k.get("query",""), 75), S["tiny"]),
                _P(_short(k.get("page",""), 80), S["tiny"]),
                _P(k.get("impressions",0), S["tiny"]),
                _P(k.get("clicks",0), S["tiny"]),
            ]
            row.append(_P(k.get("avg_position", ""), S["tiny"]) if seo.get("keyword_position_kind") == "average_90_day" else _P(k.get("best_position",""), S["tiny"]))
            if seo.get("keyword_position_kind") != "average_90_day":
                row.extend([_P(k.get("latest_position",""), S["tiny"]), _P(k.get("status",""), S["tiny"])])
            rows.append(row)
        if len(rows) > 1:
            widths = [48*mm,60*mm,18*mm,14*mm,40*mm] if seo.get("keyword_position_kind") == "average_90_day" else [45*mm,55*mm,18*mm,14*mm,14*mm,14*mm,20*mm]
            story.append(_table(rows, widths, font_size=6.0))
    else:
        story.append(_P(gsc_unavailable, S["body"]))

    if data.get("wanted"):
        story.append(Spacer(1, 4*mm))
        story.append(_P("Wanted / Intended Keyword Targets", S["h2"]))
        rows = [[_P(x,S["tiny"]) for x in ["Keyword","Target page","Monthly searches","Competition","Source"]]]
        for w in data["wanted"][:80]:
            rows.append([
                _P(w.get("keyword",""), S["tiny"]),
                _P(w.get("target_path") or "Unassigned", S["tiny"]),
                _P(w.get("avg_monthly_searches") if w.get("avg_monthly_searches") is not None else "—", S["tiny"]),
                _P(w.get("competition") or "—", S["tiny"]),
                _P(w.get("source") or "", S["tiny"]),
            ])
        story.append(_table(rows, [65*mm,48*mm,22*mm,22*mm,22*mm], font_size=6.2))

    story.append(PageBreak())
    story.append(_P("Technical SEO Crawl", S["h1"]))
    if crawl:
        story.append(_metric_cards([
            ("Discovered", crawl.get("pages_discovered","—")),
            ("Crawled", crawl.get("pages_crawled","—")),
            ("Failed", crawl.get("pages_failed","—")),
            ("Status", crawl.get("status","—")),
        ], S))
        story.append(Spacer(1, 5*mm))

        rows = [[_P(x,S["tiny"]) for x in ["Page","HTTP","Capture source","Indexable","Words","Internal links","Schema","Fetch ms"]]]
        for p in data.get("crawl_pages", [])[:100]:
            schema = ", ".join(_safe_json(p.get("schema_types_json"), [])) or "—"
            capture_method = str(p.get("capture_method") or "http")
            capture_label = "Operator browser" if capture_method == "operator_browser" else ("Browser renderer" if capture_method == "browser_rendered" else "HTTP")
            rows.append([
                _P(_short(p.get("path") or p.get("url"), 65), S["tiny"]),
                _P("Not observed" if capture_method == "operator_browser" else p.get("status_code", ""), S["tiny"]),
                _P(capture_label, S["tiny"]),
                _P("Not observed" if capture_method == "operator_browser" else ("yes" if p.get("indexable") else "no"), S["tiny"]),
                _P(p.get("word_count",0), S["tiny"]),
                _P(p.get("internal_links",0), S["tiny"]),
                _P(_short(schema, 45), S["tiny"]),
                _P("Not observed" if capture_method == "operator_browser" else p.get("response_ms",""), S["tiny"]),
            ])
        if len(rows) > 1:
            story.append(_table(rows, [55*mm,11*mm,23*mm,15*mm,13*mm,17*mm,32*mm,13*mm], font_size=5.8))
        story.append(_P("Operator browser captures use the rendered page DOM. The origin HTTP status and response headers are not inferred when the browser session does not expose them. Fetch duration is not browser load time or Core Web Vitals.", S["tiny"]))
        link_summary = data.get("crawl_link_summary") or {}
        if link_summary:
            story.append(Spacer(1, 4*mm))
            story.append(_P("Observed Link Relationships", S["h2"]))
            story.append(_P(
                f"Internal links: {link_summary.get('internal_edges', 0)} · External links: {link_summary.get('external_edges', 0)} · "
                f"Unlabeled links: {link_summary.get('unlabeled_edges', 0)} · Exact generic labels: {link_summary.get('vague_label_edges', 0)} · "
                f"Pages with no observed inbound link: {link_summary.get('orphan_candidates', 0)}",
                S["body"],
            ))
            story.append(_P(link_summary.get("orphan_basis", ""), S["tiny"]))
            edge_rows = [[_P(x, S["tiny"]) for x in ["From", "To", "Observed label"]]]
            for edge in (data.get("crawl_links") or [])[:60]:
                edge_rows.append([
                    _P(_short(edge.get("source_url") or "", 55), S["tiny"]),
                    _P(_short(edge.get("target_url") or "", 55), S["tiny"]),
                    _P(_short(edge.get("anchor_text") or "No text or image-alt label observed", 50), S["tiny"]),
                ])
            if len(edge_rows) > 1:
                story.append(_table(edge_rows, [57*mm, 57*mm, 60*mm], font_size=5.8))
        image_rows = [[_P(x, S["tiny"]) for x in ["Page", "Image URL", "Alt", "Declared dimensions"]]]
        for image in (data.get("crawl_images") or [])[:40]:
            image_rows.append([
                _P(_short(image.get("page_url") or "", 38), S["tiny"]),
                _P(_short(image.get("src") or "—", 48), S["tiny"]),
                _P(_short(image.get("alt") if image.get("alt") is not None else "No alt attribute", 36), S["tiny"]),
                _P(f"{image.get('width') or '—'} × {image.get('height') or '—'}", S["tiny"]),
            ])
        if len(image_rows) > 1:
            story.append(Spacer(1, 4*mm))
            story.append(_P("Image Markup Observed in Fetched HTML", S["h2"]))
            story.append(_P("Declared dimensions are authored markup only; rendered dimensions and image-file sizes were not measured.", S["tiny"]))
            story.append(_table(image_rows, [43*mm, 60*mm, 50*mm, 21*mm], font_size=5.8))
    else:
        story.append(_P("No technical crawl has been stored for this domain.", S["body"]))

    story.append(PageBreak())
    story.append(_P("GEO / AEO Readiness", S["h1"]))
    if aud:
        story.append(_metric_cards([
            ("GEO", _score_with_coverage(data, aud.get("geo_score","—"), "GEO")),
            ("AEO", _score_with_coverage(data, aud.get("aeo_score","—"), "AEO")),
            ("Combined", _score_with_coverage(data, aud.get("combined_score","—"))),
            ("Pages", aud.get("pages_audited","—")),
            ("Fails", aud.get("fail_count","—")),
        ], S))
        story.append(Spacer(1, 5*mm))
        story.append(_P(
            f"Pass: {aud.get('pass_count',0)} · Partial: {aud.get('partial_count',0)} · "
            f"Fail: {aud.get('fail_count',0)} · Manual review: {aud.get('manual_count',0)}.",
            S["body"],
        ))
        rows = [[_P(x,S["tiny"]) for x in ["Page","GEO","AEO","Combined"]]]
        for p in data.get("audit_pages", []):
            rows.append([
                _P(p.get("path",""), S["tiny"]),
                _P(_score_with_coverage(data, p.get("geo_score",""), "GEO", p.get("path")), S["tiny"]),
                _P(_score_with_coverage(data, p.get("aeo_score",""), "AEO", p.get("path")), S["tiny"]),
                _P(_score_with_coverage(data, p.get("combined_score",""), path=p.get("path")), S["tiny"]),
            ])
        if len(rows) > 1:
            story.append(_table(rows, [120*mm,20*mm,20*mm,20*mm], font_size=6.4))
    else:
        story.append(_P("No completed GEO/AEO audit is currently stored.", S["body"]))

    if data.get("audit_pages"):
        story.append(PageBreak())
        story.append(_P("GEO / AEO Findings Appendix", S["h1"]))
        by_page = defaultdict(list)
        for s in data.get("audit_signals", []):
            by_page[s.get("path","")].append(s)

        for idx, page in enumerate(data["audit_pages"]):
            path = page.get("path","")
            story.append(_P(path or "/", S["h2"]))
            story.append(_P(
                f"GEO {_score_with_coverage(data,page.get('geo_score','—'),'GEO',path)} · AEO {_score_with_coverage(data,page.get('aeo_score','—'),'AEO',path)} · "
                f"Combined {_score_with_coverage(data,page.get('combined_score','—'),path=path)}",
                S["small"],
            ))
            rows = [[_P(x,S["tiny"]) for x in ["Family","Finding","Status","Severity","Evidence / Recommendation"]]]
            for s in by_page.get(path, []):
                combined = _short(s.get("evidence",""), 180)
                rec = _short(translate_text(str(s.get("recommendation") or ""), _PDF_LOCALE.get()), 180)
                if rec:
                    label = translate_text("Recommendation", _PDF_LOCALE.get())
                    combined = f"{combined}  {label}: {rec}".strip()
                rows.append([
                    _P(s.get("family",""), S["tiny"]),
                    _P(s.get("title",""), S["tiny"]),
                    _P(s.get("observed_status",""), S["tiny"]),
                    _P(s.get("severity",""), S["tiny"]),
                    _P(combined, S["tiny"]),
                ])
            if len(rows) > 1:
                story.append(_table(rows, [13*mm,44*mm,20*mm,18*mm,85*mm], font_size=5.8))
            story.append(Spacer(1, 5*mm))
            if idx and idx % 3 == 0:
                story.append(PageBreak())

    story.append(PageBreak())
    story.append(_P("Scope, Methodology and Limitations", S["h1"]))
    story.append(_P(
        "This report is generated from evidence currently stored by the audit application. "
        "It combines Google Search Console keyword/page observations, the latest technical crawl, "
        "and the latest structured GEO/AEO audit. Scores are evidence-based outputs of the current "
        "rule set and should be interpreted alongside the underlying findings.",
        S["body"],
    ))
    story.append(_P(
        "Not yet measured in this report: inbound backlink authority, cross-platform entity consistency, "
        "live AI citations/mentions, AI Overview visibility, LLM share of voice, and the future AIO scoring "
        "layer. These are intentionally shown as out of scope rather than inferred.",
        S["body"],
    ))
    if data.get("audit") and data["audit"].get("status") == "partial":
        story.append(_P(
            "The latest GEO/AEO run is partial. Reported page scores include successfully audited pages; "
            "the stored audit error is: " + _short(data["audit"].get("error",""), 500),
            S["body"],
        ))

    doc = SimpleDocTemplate(
        str(output_path),
        pagesize=A4,
        leftMargin=18*mm,
        rightMargin=18*mm,
        topMargin=18*mm,
        bottomMargin=20*mm,
        title=f"{translate_text('Domain Audit Report', _PDF_LOCALE.get())} - {domain}",
        author="SEO / GEO / AEO Audit App",
        subject=f"{translate_text('Domain Audit Report', _PDF_LOCALE.get())}: {domain}",
    )
    doc.build(story, onFirstPage=_header_footer, onLaterPages=_header_footer)
    return output_path
