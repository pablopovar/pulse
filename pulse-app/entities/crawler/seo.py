from __future__ import annotations

import gzip
import base64
import hashlib
import io
import json
import hashlib
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Iterable
from entities.crawler.fetcher import SafeFetchError, safe_fetcher
from entities.crawler.discovery import discover_domain_sitemap, discover_sitemap_urls, inspect_agent_readiness_sources
from entities.crawler.discovery import discover_domain_sitemap_inventory
from services.page_types import classify_page_type
from entities.crawler.resource_outcome import normalize_resource_type, persist_resource_outcome, response_evidence
from entities.crawler.browser_capture import BrowserCaptureError, capture_in_browser, looks_like_interstitial
from entities.crawler.frontier import (
    frontier_counts,
    get_policy,
    normalize_candidate_url,
    queue_frontier,
    reconcile_inventory_policy,
    remaining_background_inventory,
    schedule_next_crawl,
    select_initial_inventory,
    upsert_inventory_url,
    update_policy,
)
from services.url_policy import (
    crawl_url_identity as normalize_url,
    path_with_query as path_for_url,
    safe_url_join,
    same_hostname,
)
from jobs.store import cancel_job, enqueue_job, get_job, job_control_state, pause_job, resume_job


USER_AGENT = "PB-SEO-Crawler/0.1 (+website audit; single-domain; polite)"
ROBOTS_USER_AGENT = "PB-SEO-Crawler"
DEFAULT_PAGE_CAP = 100
DEFAULT_DELAY_MS = 250
MAX_BYTES = 5 * 1024 * 1024
TIMEOUT = 15
RESEARCH_DB_PATH = Path(os.environ.get("RESEARCH_DB", "/data/audit/research.db"))


def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def same_site(url: str, domain: str) -> bool:
    return same_hostname(url, domain)


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title_parts = []
        self.in_title = False
        self.title_count = 0
        self.text_parts = []
        self.in_script = False
        self.in_style = False
        self.meta = {}
        self.links = []
        self._active_anchor = None
        self.images = []
        self.h1 = []
        self.h2 = []
        self._heading = None
        self._heading_parts = []
        self.canonical = None
        self.hreflang = []
        self.lang = None
        self.schema_types = set()
        self.jsonld_parts = []
        self.in_jsonld = False
        self._suppressed_depth = 0
        self._suppression_tags = []

    def handle_starttag(self, tag, attrs):
        attrs = {str(k).lower(): (v or "") for k, v in attrs}
        tag = tag.lower()

        suppresses_text = tag in {"head", "nav", "footer", "aside", "form", "template", "noscript"} or (
            "hidden" in attrs or attrs.get("aria-hidden", "").lower() == "true"
        )
        if suppresses_text:
            self._suppressed_depth += 1
            self._suppression_tags.append(tag)

        if tag == "html":
            self.lang = attrs.get("lang") or self.lang
        elif tag == "title":
            self.in_title = True
            self.title_count += 1
        elif tag == "script":
            self.in_script = True
            if "ld+json" in attrs.get("type", "").lower():
                self.in_jsonld = True
                self.jsonld_parts = []
        elif tag == "style":
            self.in_style = True
        elif tag in ("h1", "h2"):
            self._heading = tag
            self._heading_parts = []
        elif tag == "meta":
            name = (attrs.get("name") or attrs.get("property") or "").strip().lower()
            if name:
                self.meta.setdefault(name, attrs.get("content", "").strip())
        elif tag == "a":
            href = attrs.get("href", "").strip()
            if href:
                self._active_anchor = {"href": href, "rel": attrs.get("rel", ""), "label_parts": []}
                self.links.append(self._active_anchor)
        elif tag == "img":
            self.images.append({
                "src": attrs.get("src", "").strip(),
                "alt": attrs.get("alt", None),
                "width": attrs.get("width", "").strip(),
                "height": attrs.get("height", "").strip(),
                "srcset": attrs.get("srcset", "").strip(),
                "loading": attrs.get("loading", "").strip().lower(),
            })
            if self._active_anchor and attrs.get("alt"):
                self._active_anchor["label_parts"].append(attrs["alt"])
        elif tag == "link":
            rel = attrs.get("rel", "").lower()
            href = attrs.get("href", "").strip()
            if "canonical" in rel and href:
                self.canonical = href
            if "alternate" in rel and attrs.get("hreflang") and href:
                self.hreflang.append({
                    "lang": attrs.get("hreflang"),
                    "href": href,
                })

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "a":
            if self._active_anchor:
                self._active_anchor["label"] = " ".join(" ".join(self._active_anchor.pop("label_parts", [])).split())
                self._active_anchor = None
        elif tag == "title":
            self.in_title = False
        elif tag == "script":
            if self.in_jsonld:
                raw = "".join(self.jsonld_parts).strip()
                if raw:
                    self._extract_schema(raw)
            self.in_jsonld = False
            self.in_script = False
        elif tag == "style":
            self.in_style = False
        elif tag in ("h1", "h2") and self._heading == tag:
            text = " ".join("".join(self._heading_parts).split())
            if text:
                (self.h1 if tag == "h1" else self.h2).append(text)
            self._heading = None
            self._heading_parts = []
        if self._suppression_tags and self._suppression_tags[-1] == tag:
            self._suppression_tags.pop()
            self._suppressed_depth = max(0, self._suppressed_depth - 1)

    def handle_data(self, data):
        if self.in_title:
            self.title_parts.append(data)
        if self.in_jsonld:
            self.jsonld_parts.append(data)
        if self._active_anchor and not self.in_script and not self.in_style:
            self._active_anchor["label_parts"].append(data)
        if self._heading:
            self._heading_parts.append(data)
        if not self.in_script and not self.in_style and not self._suppressed_depth:
            self.text_parts.append(data)

    def _extract_schema(self, raw):
        try:
            value = json.loads(raw)
        except Exception:
            return

        def walk(obj):
            if isinstance(obj, dict):
                t = obj.get("@type")
                if isinstance(t, str):
                    self.schema_types.add(t)
                elif isinstance(t, list):
                    self.schema_types.update(str(x) for x in t if x)
                for v in obj.values():
                    walk(v)
            elif isinstance(obj, list):
                for v in obj:
                    walk(v)

        walk(value)

    def result(self):
        text = " ".join(" ".join(self.text_parts).split())
        words = re.findall(r"\b[\w'-]+\b", text, flags=re.UNICODE)
        return {
            "title": " ".join("".join(self.title_parts).split()),
            "title_count": self.title_count,
            "description": self.meta.get("description", ""),
            "robots_meta": self.meta.get("robots", ""),
            "viewport": self.meta.get("viewport", ""),
            "og_title": self.meta.get("og:title", ""),
            "og_description": self.meta.get("og:description", ""),
            "og_image": self.meta.get("og:image", ""),
            "canonical": self.canonical,
            "lang": self.lang,
            "h1": self.h1,
            "h2": self.h2,
            "word_count": len(words),
            "links": self.links,
            "images": self.images,
            "hreflang": self.hreflang,
            "schema_types": sorted(self.schema_types),
            "visible_text": text,
        }


def fetch(url: str, method="GET", conditional_headers=None):
    started = time.perf_counter()
    try:
        response = safe_fetcher.fetch(
            url,
            method=method,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml,text/xml,text/plain;q=0.9,*/*;q=0.1",
                "Accept-Encoding": "gzip",
                **(conditional_headers or {}),
            },
            max_response_bytes=MAX_BYTES,
            allowed_content_types={
                "text/html", "application/xhtml+xml", "application/xml", "text/xml",
                "text/plain", "application/gzip", "application/x-gzip", "application/octet-stream",
            },
        )
        body = response.content
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        if response.headers.get("content-encoding", "").lower() == "gzip" and body.startswith(b"\x1f\x8b"):
            try:
                with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
                    body = stream.read(MAX_BYTES + 1)
                if len(body) > MAX_BYTES:
                    raise ValueError("decoded response exceeds size limit")
            except Exception as exc:
                raise SafeFetchError(f"gzip decoding failed: {exc}") from exc
        return {
            "ok": 200 <= response.status_code < 400,
            "status": response.status_code,
            "final_url": response.url,
            "content_type": response.headers.get("content-type", ""),
            "content_length": len(body),
            "elapsed_ms": elapsed_ms,
            "headers": dict(response.headers),
            "redirect_chain": [
                {"source_url": hop.source_url, "status_code": hop.status_code, "target_url": hop.target_url}
                for hop in response.history
            ],
            "body": body,
            "error": None if 200 <= response.status_code < 400 else f"HTTP {response.status_code}",
        }
    except SafeFetchError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return {
            "ok": False, "status": None, "final_url": url, "content_type": "",
            "content_length": 0, "elapsed_ms": elapsed_ms, "headers": {},
            "redirect_chain": [], "body": b"", "error": str(exc),
        }


def decode_body(body: bytes, content_type: str):
    charset = "utf-8"
    m = re.search(r"charset=([^\s;]+)", content_type or "", flags=re.I)
    if m:
        charset = m.group(1).strip("\"'")
    try:
        return body.decode(charset, errors="replace")
    except Exception:
        return body.decode("utf-8", errors="replace")


def parse_sitemap(url: str, domain: str, seen=None, depth=0):
    # Compatibility wrapper. Sitemap traversal lives in entities.crawler.discovery.
    urls, _errors = discover_sitemap_urls(
        url,
        domain,
        max_depth=max(0, 5 - int(depth or 0)),
    )
    return sorted(urls)

UTILITY_SEGMENTS = {
    "privacy","privacy-policy","terms","terms-of-service","login","signin","sign-in",
    "register","account","cart","checkout","wp-admin","feed","search","sitemap",
    "404","cookie-policy","cookies"
}

def _candidate_reason(url, base_url, homepage_links, sitemap_urls):
    if normalize_url(url).rstrip("/") == normalize_url(base_url).rstrip("/"):
        return "Homepage"
    p = urllib.parse.urlsplit(url)
    segments = [x for x in p.path.split("/") if x]
    if url in homepage_links:
        return "Linked from homepage"
    if len(segments) == 1:
        return "Top-level page"
    if url in sitemap_urls:
        return "Sitemap page"
    return "Discovered page"

def _candidate_score(url, base_url, homepage_links, sitemap_urls):
    normalized = normalize_url(url)
    if normalized.rstrip("/") == normalize_url(base_url).rstrip("/"):
        return 10000
    p = urllib.parse.urlsplit(normalized)
    segments = [x.lower() for x in p.path.split("/") if x]
    if any(seg in UTILITY_SEGMENTS for seg in segments):
        return -10000
    score = 0
    if normalized in homepage_links:
        score += 1000
    if normalized in sitemap_urls:
        score += 300
    score += max(0, 220 - len(segments) * 45)
    important = {
        "about","services","service","products","product","contact","faq","pricing",
        "locations","location","team","company","solutions","industries","portfolio",
        "projects","resources"
    }
    if any(seg in important for seg in segments):
        score += 180
    if any(re.fullmatch(r"20\d{2}", seg) for seg in segments):
        score -= 80
    if len(segments) >= 4:
        score -= 100
    return score

def report_page_candidates(
    base_url: str,
    domain: str,
    limit_candidates=60,
    *,
    selected_count=10,
    priority_urls=None,
    excluded_patterns=None,
):
    # The report audit analyzes rendered web pages, not downloadable documents
    # or machine-readable inventory files. Keep these out of the picker even
    # when a sitemap or homepage links to them.
    non_page_suffixes = (
        ".txt", ".pdf", ".zip", ".gz", ".xml", ".json", ".csv",
        ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    )

    def candidate_identity(value):
        normalized = normalize_candidate_url(value, domain)
        if not normalized:
            return None
        parsed = urllib.parse.urlsplit(normalized)
        path = parsed.path or "/"
        if path.lower().endswith(non_page_suffixes):
            return None
        if path != "/":
            path = path.rstrip("/") or "/"
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, ""))

    base_url = normalize_url(base_url.rstrip("/") + "/")
    sitemap_set = {
        identity for identity in
        (candidate_identity(x) for x in discover_seed_urls(base_url, domain)) if identity
    }

    homepage_links = set()
    result = fetch(base_url)
    ctype = result.get("content_type","").lower()
    if result.get("body") and ("text/html" in ctype or "application/xhtml+xml" in ctype or not ctype):
        parser = PageParser()
        try:
            parser.feed(decode_body(result["body"], result["content_type"]))
            for link in parser.result().get("links", []):
                href = link.get("href", "") if isinstance(link, dict) else link[0]
                try:
                    target = safe_url_join(base_url, href)
                except Exception:
                    continue
                if same_site(target, domain):
                    identity = candidate_identity(target)
                    if identity:
                        homepage_links.add(identity)
        except Exception:
            pass

    pool = {candidate_identity(base_url)}
    pool.update(homepage_links)
    pool.update(sitemap_set)

    priority_set = {
        identity for identity in
        (candidate_identity(value) for value in (priority_urls or [])) if identity
    }
    # Keep the configured Monitoring Scope spelling for a priority URL while
    # still ranking and deduplicating on the canonical candidate identity.
    priority_display = {}
    for value in priority_urls or []:
        identity = candidate_identity(value)
        display = normalize_candidate_url(value, domain)
        if identity and display:
            priority_display.setdefault(identity, display)
    pool.update(priority_set)

    ranked = []
    for url in pool:
        parsed_candidate = urllib.parse.urlsplit(url)
        alternate_path = parsed_candidate.path
        if alternate_path != "/":
            alternate_path = alternate_path.rstrip("/") + "/"
        pattern_targets = {
            url,
            urllib.parse.urlunsplit((parsed_candidate.scheme, parsed_candidate.netloc, alternate_path, parsed_candidate.query, "")),
        }
        excluded = False
        for pattern in excluded_patterns or []:
            if not pattern:
                continue
            try:
                excluded = any(re.search(pattern, candidate) for candidate in pattern_targets)
            except re.error:
                excluded = any(str(pattern) in candidate for candidate in pattern_targets)
            if excluded:
                break
        if excluded:
            continue
        score = _candidate_score(url, base_url, homepage_links, sitemap_set)
        if url in priority_set:
            score += 25_000
        if score > -1000:
            ranked.append((score, url))
    ranked.sort(key=lambda x: (-x[0], x[1]))

    rows = []
    for idx, (score, url) in enumerate(ranked[:limit_candidates]):
        display_url = priority_display.get(url, url)
        rows.append({
            "url": display_url,
            "path": path_for_url(display_url),
            "score": score,
            "reason": _candidate_reason(url, base_url, homepage_links, sitemap_set),
            "selected": idx < max(1, int(selected_count)),
        })
    return rows

def discover_seed_urls(base_url: str, domain: str):
    try:
        urls, _source, _warnings = discover_domain_sitemap(domain)
        out = [normalize_url(url) for url in sorted(urls)]
    except Exception:
        out = [normalize_url(base_url.rstrip("/") + "/")]
    seen = set()
    unique = []
    for url in out:
        if url not in seen:
            seen.add(url)
            unique.append(url)
    return unique

def build_robot_parser(base_url: str):
    # Fetch robots.txt with the same HTTP client/user-agent used for page crawling.
    #
    # RobotFileParser.read() performs its own urllib request. If a CDN/WAF
    # returns 401/403 to that different request, RobotFileParser interprets it
    # as "disallow all", creating false site-wide robots blocks.
    #
    # Only a successfully retrieved 2xx robots.txt is parsed. A failed or
    # ambiguous robots fetch is unavailable evidence, never a block.
    p = urllib.parse.urlsplit(base_url)
    robots_url = urllib.parse.urlunsplit((p.scheme, p.netloc, "/robots.txt", "", ""))

    result = fetch(robots_url)
    status = result.get("status")

    if not result.get("ok") or not status or not (200 <= status < 300):
        detail = result.get("error") or (f"HTTP {status}" if status else "robots.txt unavailable")
        return None, robots_url, detail

    try:
        body = decode_body(result.get("body") or b"", result.get("content_type") or "")
        rp = urllib.robotparser.RobotFileParser()
        rp.set_url(robots_url)
        rp.parse(body.splitlines())
        return rp, robots_url, None
    except Exception as exc:
        return None, robots_url, f"robots.txt parse failed: {exc}"


def _content_fingerprints(parsed):
    text = re.sub(r"\s+", " ", str(parsed.get("visible_text") or "")).strip().lower()
    if not text:
        return "", ""
    exact = hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()
    tokens = re.findall(r"[a-z0-9]+", text)
    vector = [0] * 64
    for token in tokens:
        value = int.from_bytes(hashlib.blake2b(token.encode(), digest_size=8).digest(), "big")
        for bit in range(64):
            vector[bit] += 1 if value & (1 << bit) else -1
    simhash = sum((1 << bit) for bit, weight in enumerate(vector) if weight >= 0)
    return exact, f"{simhash:016x}"


def _content_is_substantial(parsed, *, minimum_words=100, minimum_distinct_words=40):
    """Return whether body text is strong enough to prove content identity.

    Thin responses and shared template chrome can have identical fingerprints on
    otherwise distinct URLs.  Fingerprints remain useful for change detection,
    but they must not remove a URL from the crawl frontier unless the fetched
    document contains a meaningful amount of varied text.
    """

    text = re.sub(r"\s+", " ", str(parsed.get("visible_text") or "")).strip().lower()
    words = re.findall(r"[a-z0-9]+", text)
    return len(words) >= minimum_words and len(set(words)) >= minimum_distinct_words


def _hamming(left: str, right: str) -> int:
    try:
        return (int(left, 16) ^ int(right, 16)).bit_count()
    except Exception:
        return 64


def _failure_kind(result) -> str:
    status = result.get("status")
    error = str(result.get("error") or "").lower()
    if status == 429:
        return "rate_limited"
    if status and status >= 500:
        return "server_failure"
    if "timed out" in error or "timeout" in error:
        return "timed_out"
    if "refused" in error:
        return "connection_refused"
    if "robots" in error:
        return "blocked"
    if status and status >= 400:
        return "http_error"
    return "fetch_failure" if error else ""


def _revalidate_legacy_duplicates(con, domain):
    """Reopen only legacy ambiguous content duplicates; preserve true canonicals."""
    legacy_duplicates = con.execute(
        """
        SELECT id,url,final_url,canonical_url
        FROM crawl_url_inventory
        WHERE domain=? COLLATE NOCASE
          AND eligibility='duplicate'
          AND decision_reason='canonical_or_content_duplicate'
        """,
        (domain,),
    ).fetchall()
    for row in legacy_duplicates:
        own_url = normalize_candidate_url(row["final_url"] or row["url"], domain)
        canonical_url = normalize_candidate_url(row["canonical_url"], domain)
        if canonical_url and own_url and canonical_url != own_url:
            con.execute(
                "UPDATE crawl_url_inventory SET duplicate_of_url=?,decision_reason='canonical_duplicate',updated_at=? WHERE id=?",
                (canonical_url, utcnow(), row["id"]),
            )
        else:
            con.execute(
                """
                UPDATE crawl_url_inventory
                SET eligibility='eligible',decision_reason='legacy_duplicate_revalidation',
                    duplicate_of_url='',content_fingerprint='',content_simhash='',updated_at=?
                WHERE id=?
                """,
                (utcnow(), row["id"]),
            )
    return len(legacy_duplicates)


def _reclassify_redirect_aliases(con, domain):
    """Repair old false content duplicates caused by following a redirect.

    A fetched redirect alias has the destination HTML as its response body. It
    is therefore an alias of that resource, never independent duplicate
    content. Keeping this distinction also prevents reciprocal A -> B / B -> A
    duplicate records when both slash variants were discovered.
    """
    rows = con.execute(
        """
        SELECT id,url,final_url,decision_reason FROM crawl_url_inventory
        WHERE domain=? COLLATE NOCASE AND final_url<>''
        """,
        (domain,),
    ).fetchall()
    changed = 0
    for row in rows:
        requested = normalize_candidate_url(row["url"], domain)
        final = normalize_candidate_url(row["final_url"], domain)
        if not requested or not final or requested == final:
            continue
        if row["decision_reason"] in {"exact_content_duplicate", "canonical_or_content_duplicate", "redirect_alias"}:
            con.execute(
                """
                UPDATE crawl_url_inventory
                SET eligibility='duplicate',decision_reason='redirect_alias',
                    duplicate_of_url=?,content_fingerprint='',content_simhash='',updated_at=?
                WHERE id=?
                """,
                (final, utcnow(), row["id"]),
            )
            changed += 1
    # Older runs could process the alias first and then mark the final URL as
    # the duplicate. Reverse that pair: the redirecting request is the alias,
    # while the final resource remains eligible for ordinary crawling.
    rows = con.execute(
        """
        SELECT id,url,final_url,eligibility,decision_reason,duplicate_of_url,noindex
        FROM crawl_url_inventory WHERE domain=? COLLATE NOCASE
        """,
        (domain,),
    ).fetchall()
    by_url = {normalize_candidate_url(row["url"], domain): row for row in rows}
    for row in rows:
        if row["decision_reason"] != "exact_content_duplicate" or not row["duplicate_of_url"]:
            continue
        representative = by_url.get(normalize_candidate_url(row["duplicate_of_url"], domain))
        current = normalize_candidate_url(row["url"], domain)
        rep_final = normalize_candidate_url(representative["final_url"], domain) if representative else None
        if not representative or not current or rep_final != current:
            continue
        con.execute(
            """
            UPDATE crawl_url_inventory
            SET eligibility='duplicate',decision_reason='redirect_alias',duplicate_of_url=?,
                content_fingerprint='',content_simhash='',updated_at=? WHERE id=?
            """,
            (current, utcnow(), representative["id"]),
        )
        con.execute(
            """
            UPDATE crawl_url_inventory
            SET eligibility=?,decision_reason=?,duplicate_of_url='',updated_at=?
            WHERE id=?
            """,
            ("excluded" if row["noindex"] else "eligible", "noindex" if row["noindex"] else "redirect_final_resource", utcnow(), row["id"]),
        )
        changed += 2
    return changed


def _sync_url_inventory(con, domain, base_url, selected_urls=None, priority_urls=None, max_depth=5, crawl_run_id=None, discovery=None):
    # The worker prepares discovery before its write transaction. Keep the
    # direct helper path available for callers that use it independently.
    if discovery is None:
        source_evidence = []
        try:
            entries, sitemap_source, warnings = discover_domain_sitemap_inventory(
                domain, max_depth=max_depth, source_evidence=source_evidence
            )
        except Exception as exc:
            entries, sitemap_source, warnings = [], "", [str(exc)]
    else:
        entries, sitemap_source, warnings, source_evidence = discovery

    policy = get_policy(con, domain)
    try:
        included_sitemaps = json.loads(policy["included_sitemaps_json"] or "[]")
    except Exception:
        included_sitemaps = []
    upsert_inventory_url(con, domain, base_url, source="homepage", crawl_depth=0)
    for entry in entries:
        if included_sitemaps:
            try:
                included = any(re.search(pattern, entry.source_sitemap) for pattern in included_sitemaps if pattern)
            except re.error:
                included = any(pattern in entry.source_sitemap for pattern in included_sitemaps if pattern)
            if not included:
                continue
        upsert_inventory_url(
            con,
            domain,
            entry.url,
            source="sitemap",
            source_sitemap=entry.source_sitemap,
            sitemap_lastmod=entry.lastmod,
            sitemap_priority=entry.priority,
        )
    for url in selected_urls or []:
        upsert_inventory_url(
            con, domain, url, source="operator", operator_selected=True
        )
    priority_identities = {
        normalized for normalized in
        (normalize_candidate_url(url, domain) for url in (priority_urls or [])) if normalized
    }
    for url in priority_identities:
        upsert_inventory_url(
            con, domain, url, source="monitoring_scope_priority", operator_selected=True
        )
    # Priority URLs removed from Monitoring Scope stop receiving crawl priority;
    # separately operator-selected URLs remain selected.
    rows = con.execute(
        "SELECT id,url,source FROM crawl_url_inventory WHERE domain=? COLLATE NOCASE",
        (domain,),
    ).fetchall()
    for row in rows:
        sources = [part for part in str(row["source"] or "").split("+") if part]
        if "monitoring_scope_priority" not in sources or row["url"] in priority_identities:
            continue
        sources.remove("monitoring_scope_priority")
        operator_selected = int("operator" in sources)
        con.execute(
            "UPDATE crawl_url_inventory SET source=?,operator_selected=?,updated_at=? WHERE id=?",
            ("+".join(sources) or "discovered", operator_selected, utcnow(), row["id"]),
        )
    reconcile_inventory_policy(con, domain)

    _revalidate_legacy_duplicates(con, domain)
    _reclassify_redirect_aliases(con, domain)
    # Discovery has already fetched these sources.  Persist their provenance so
    # a successful sibling and a failed optional filename are never conflated.
    if crawl_run_id is not None:
        for evidence in source_evidence:
            con.execute(
                """INSERT INTO sitemap_source_evidence(crawl_run_id,domain,requested_url,source_type,discovery_origin,parent_sitemap,http_status,content_type,response_size,response_sha256,observed_at,parse_status,parse_error,child_sitemaps_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(crawl_run_id,requested_url) DO UPDATE SET source_type=excluded.source_type,parent_sitemap=excluded.parent_sitemap,http_status=excluded.http_status,content_type=excluded.content_type,response_size=excluded.response_size,response_sha256=excluded.response_sha256,parse_status=excluded.parse_status,parse_error=excluded.parse_error,child_sitemaps_json=excluded.child_sitemaps_json,observed_at=excluded.observed_at""",
                (crawl_run_id, domain, evidence["requested_url"], evidence["source_type"], "conventional_filename", evidence.get("parent_sitemap", ""), evidence.get("http_status"), evidence.get("content_type", ""), int(evidence.get("response_size") or 0), evidence.get("response_sha256", ""), evidence.get("observed_at", utcnow()), evidence.get("parse_status", "unavailable"), evidence.get("parse_error", ""), json.dumps(evidence.get("child_sitemaps") or [])),
            )
        for warning in warnings:
            source = warning.split(":", 1)[0] if warning.startswith("http") else ""
            if source:
                con.execute(
                    """INSERT INTO sitemap_source_evidence(crawl_run_id,domain,requested_url,source_type,discovery_origin,observed_at,parse_status,parse_error)
                       VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(crawl_run_id,requested_url) DO UPDATE SET parse_status=excluded.parse_status,parse_error=excluded.parse_error,observed_at=excluded.observed_at""",
                    (crawl_run_id, domain, source, "unknown", "conventional_filename", utcnow(), "failed", warning),
                )
    return len(entries), sitemap_source, warnings



def add_issue(con, run_id, page_url, key, severity, title, detail=""):
    con.execute(
        """INSERT OR IGNORE INTO crawl_issue
           (crawl_run_id,page_url,issue_key,severity,title,detail)
           VALUES (?,?,?,?,?,?)""",
        (run_id, page_url, key, severity, title, detail),
    )


def add_duplicate_metadata_issues(con, run_id):
    rows = con.execute(
        "SELECT url,final_url,title,description FROM crawl_page WHERE crawl_run_id=? AND resource_type='html' AND status_code BETWEEN 200 AND 299",
        (run_id,),
    ).fetchall()
    for field, issue_key, issue_title in (
        ("title", "duplicate_page_title", "Duplicate page title"),
        ("description", "duplicate_meta_description", "Duplicate meta description"),
    ):
        groups = {}
        for page in rows:
            value = " ".join(str(page[field] or "").split()).casefold()
            if value:
                identity = str(page["final_url"] or page["url"])
                group = groups.setdefault(value, {})
                if identity not in group or str(page["url"]) == identity:
                    group[identity] = page["url"]
        for pages in groups.values():
            if len(pages) < 2:
                continue
            urls = sorted(set(pages.values()))
            detail = "Matching values observed on: " + ", ".join(urls[:8])
            for page_url in urls:
                add_issue(con, run_id, page_url, issue_key, "low", issue_title, detail)


def best_effort_site_page(con, domain, url):
    try:
        cols = {r["name"] for r in con.execute("PRAGMA table_info(site_page)").fetchall()}
    except Exception:
        return
    if not {"domain", "url", "path"}.issubset(cols):
        return
    exists = con.execute(
        "SELECT id FROM site_page WHERE domain=? AND url=? LIMIT 1",
        (domain, url),
    ).fetchone()
    if not exists:
        timestamp = utcnow()
        con.execute(
            """
            INSERT INTO site_page(domain,path,url,source,discovered_at,updated_at)
            VALUES (?,?,?,?,?,?)
            """,
            (domain, path_for_url(url), url, "crawl", timestamp, timestamp),
        )


def persist_page(con, run_id, domain, requested_url, robots_allowed, result, parsed, inventory_id=None, llm_sources=None):
    status = result["status"]
    final_url = result["final_url"] or requested_url
    robots_meta = (parsed.get("robots_meta") or "").lower()
    content_type = (result.get("content_type") or "").split(";", 1)[0].strip().lower()
    resource_type = normalize_resource_type(content_type, url=final_url)
    response_sha256 = hashlib.sha256(result.get("body") or b"").hexdigest() if result.get("body") else ""
    page_type, page_type_confidence = classify_page_type(final_url)
    fingerprint, simhash = _content_fingerprints(parsed)
    prior = None
    if inventory_id is not None:
        prior = con.execute(
            "SELECT * FROM crawl_url_inventory WHERE id=?", (inventory_id,)
        ).fetchone()
    if status == 304 and prior:
        fingerprint = prior["content_fingerprint"]
        simhash = prior["content_simhash"]
    unchanged = bool(status == 304 or (fingerprint and prior and prior["content_fingerprint"] == fingerprint))
    canonical_url = prior["canonical_url"] if status == 304 and prior else ""
    if parsed.get("canonical"):
        try:
            canonical_url = normalize_candidate_url(
                safe_url_join(final_url, parsed["canonical"]), domain
            ) or ""
        except Exception:
            canonical_url = ""
    duplicate_of = ""
    duplicate_reason = ""
    requested_identity = normalize_candidate_url(requested_url, domain)
    final_identity = normalize_candidate_url(final_url, domain) or requested_identity
    if requested_identity and final_identity and requested_identity != final_identity and result.get("redirect_chain"):
        # Preserve the request observation in crawl_page, but model its
        # inventory entry as a redirect alias. Ensure the final resource is
        # eligible for a future (or already queued) crawl.
        upsert_inventory_url(con, domain, final_identity, source="redirect")
        duplicate_of = final_identity
        duplicate_reason = "redirect_alias"
    elif canonical_url and canonical_url != final_identity:
        duplicate_of = canonical_url
        duplicate_reason = "canonical_duplicate"
    elif fingerprint and _content_is_substantial(parsed):
        exact = con.execute(
            """
            SELECT u.url FROM crawl_url_inventory u
            WHERE u.domain=? COLLATE NOCASE
              AND u.id<>?
              AND u.content_fingerprint=?
              AND COALESCE(NULLIF(u.final_url,''),u.url)<>?
              AND EXISTS (
                  SELECT 1
                  FROM crawl_page cp
                  JOIN crawl_run cr ON cr.id=cp.crawl_run_id
                  WHERE cr.domain=u.domain COLLATE NOCASE
                    AND (cp.final_url=u.url OR cp.url=u.url)
                    AND cp.content_fingerprint=u.content_fingerprint
                    AND cp.word_count>=100
              )
            ORDER BY u.priority_score DESC,u.id LIMIT 1
            """,
            (domain, int(inventory_id or 0), fingerprint, final_identity or ""),
        ).fetchone()
        if exact:
            duplicate_of = exact["url"]
            duplicate_reason = "exact_content_duplicate"
    indexable = int(
        bool(not _failure_kind(result) and ((status == 304 and prior and not prior["noindex"]) or (status and 200 <= status < 300)))
        and robots_allowed
        and "noindex" not in robots_meta
    )

    links = []
    internal_count = 0
    external_count = 0
    for link in parsed.get("links", []):
        href = link.get("href", "") if isinstance(link, dict) else link[0]
        rel = link.get("rel", "") if isinstance(link, dict) else link[1]
        label = link.get("label", "") if isinstance(link, dict) else (link[2] if len(link) > 2 else "")
        try:
            target = normalize_url(safe_url_join(final_url, href))
        except Exception:
            continue
        scheme = urllib.parse.urlsplit(target).scheme
        if scheme not in ("http", "https"):
            continue
        internal = int(same_site(target, domain))
        internal_count += internal
        external_count += 1 - internal
        links.append((target, internal, rel, label))

    images = parsed.get("images", [])
    missing_alt = sum(1 for x in images if x.get("alt") is None or not str(x.get("alt")).strip())

    con.execute(
        """INSERT OR REPLACE INTO crawl_page(
            crawl_run_id,url,final_url,path,status_code,content_type,content_bytes,response_ms,
            title,description,canonical,robots_meta,lang,viewport,h1_json,h2_json,word_count,
            internal_links,external_links,image_count,images_missing_alt,schema_types_json,
            hreflang_json,og_title,og_description,og_image,indexable,robots_allowed,error,created_at,
            response_etag,response_last_modified,content_fingerprint,content_simhash,unchanged,
            duplicate_of_url,failure_kind,redirect_chain_json,resource_type,response_sha256,audit_status,observed_at,page_type,page_type_confidence,images_json,title_count
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            run_id, requested_url, final_url, path_for_url(final_url), status,
            result["content_type"], result["content_length"], result["elapsed_ms"],
            parsed.get("title",""), parsed.get("description",""), parsed.get("canonical"),
            parsed.get("robots_meta",""), parsed.get("lang"), parsed.get("viewport",""),
            json.dumps(parsed.get("h1",[]), ensure_ascii=False),
            json.dumps(parsed.get("h2",[]), ensure_ascii=False),
            parsed.get("word_count",0), internal_count, external_count,
            len(images), missing_alt,
            json.dumps(parsed.get("schema_types",[]), ensure_ascii=False),
            json.dumps(parsed.get("hreflang",[]), ensure_ascii=False),
            parsed.get("og_title",""), parsed.get("og_description",""), parsed.get("og_image",""),
            indexable, int(bool(robots_allowed)), result.get("error"), utcnow(),
            result.get("headers", {}).get("etag", ""),
            result.get("headers", {}).get("last-modified", ""),
            fingerprint, simhash, int(unchanged), duplicate_of, _failure_kind(result),
            json.dumps(result.get("redirect_chain") or [], separators=(",", ":")),
            resource_type, response_sha256,
            "audited" if resource_type == "html" and not _failure_kind(result) else ("collected_not_audited" if not _failure_kind(result) else "failed"),
            utcnow(), page_type, page_type_confidence,
            json.dumps(images, ensure_ascii=False, separators=(",", ":")),
            parsed.get("title_count", 1 if parsed.get("title") else 0),
        ),
    )

    for target, internal, rel, label in links:
        con.execute(
            """INSERT INTO crawl_link(crawl_run_id,source_url,target_url,internal,rel,anchor_text)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(crawl_run_id,source_url,target_url,rel) DO UPDATE SET
                 anchor_text=CASE
                   WHEN excluded.anchor_text='' THEN crawl_link.anchor_text
                   WHEN crawl_link.anchor_text='' THEN excluded.anchor_text
                   WHEN instr('|'||crawl_link.anchor_text||'|','|'||excluded.anchor_text||'|')>0 THEN crawl_link.anchor_text
                   ELSE crawl_link.anchor_text||' | '||excluded.anchor_text
                 END""",
            (run_id, requested_url, target, internal, rel or "", label or ""),
        )

    # Core crawl-derived SEO issues.
    title = parsed.get("title","").strip()
    desc = parsed.get("description","").strip()
    h1s = parsed.get("h1",[])
    canonical = parsed.get("canonical")

    if status == 304:
        pass
    elif not status or status >= 400:
        add_issue(con, run_id, requested_url, "http_error", "high", "Page returned an HTTP error", str(status or result.get("error") or "fetch failed"))
    if status and status != 304 and 300 <= status < 400:
        add_issue(con, run_id, requested_url, "redirect", "medium", "Page redirects", final_url)
    if result.get("capture_method") == "browser_failed":
        add_issue(con, run_id, requested_url, "browser_capture_failed", "high", "Page could not be rendered in the browser", str(result.get("error") or "Browser rendering failed."))
    if resource_type == "html" and status and 200 <= status < 300 and not _failure_kind(result):
        if not title:
            add_issue(con, run_id, requested_url, "missing_title", "high", "Missing title tag")
        else:
            if parsed.get("title_count", 1) > 1:
                add_issue(con, run_id, requested_url, "multiple_title_elements", "medium", "Multiple title elements", f"Observed {parsed['title_count']} <title> elements.")
            if len(title) < 20:
                add_issue(con, run_id, requested_url, "short_title", "low", "Very short title tag", f"{len(title)} characters")
            elif len(title) > 70:
                add_issue(con, run_id, requested_url, "long_title", "low", "Long title tag", f"{len(title)} characters")
        if not desc:
            add_issue(con, run_id, requested_url, "missing_description", "medium", "Missing meta description")
        if not h1s:
            add_issue(con, run_id, requested_url, "missing_h1", "medium", "Missing H1")
        elif len(h1s) > 1:
            add_issue(con, run_id, requested_url, "multiple_h1", "low", "Multiple H1 headings", str(len(h1s)))
        if not canonical:
            add_issue(con, run_id, requested_url, "missing_canonical", "medium", "Missing canonical URL")
        if not parsed.get("viewport"):
            add_issue(con, run_id, requested_url, "missing_viewport", "medium", "Missing viewport meta tag")
        if missing_alt:
            add_issue(con, run_id, requested_url, "missing_alt", "low", "Images missing alt text", f"{missing_alt} of {len(images)}")
        if not parsed.get("schema_types"):
            add_issue(con, run_id, requested_url, "no_schema", "low", "No JSON-LD schema detected")
        if parsed.get("word_count", 0) < 150:
            add_issue(con, run_id, requested_url, "thin_content", "low", "Low visible word count", str(parsed.get("word_count",0)))
        if "noindex" in robots_meta:
            add_issue(con, run_id, requested_url, "noindex", "medium", "Page has noindex directive")
        if not robots_allowed:
            add_issue(con, run_id, requested_url, "robots_blocked", "medium", "Blocked by robots.txt")

    best_effort_site_page(con, domain, final_url)
    evidence = response_evidence(
        requested_url=requested_url, final_url=final_url, status=status,
        headers=result.get("headers") or {}, body=result.get("body") or b"",
        observed_at=utcnow(),
    )
    failure = _failure_kind(result)
    evidence.update({
        "crawl_state": "fetch_failed" if failure else "fetched",
        "audit_state": "fetch_failed" if failure else ("duplicate" if duplicate_of else ("audited" if resource_type == "html" else "collected_not_audited")),
        "failure_kind": failure,
        "reason": result.get("error") or duplicate_reason or evidence.get("reason", ""),
        "duplicate_or_canonical_target": duplicate_of,
        "redirect_chain": result.get("redirect_chain") or [],
        "capture_method": result.get("capture_method", "http"),
        "capture_metadata": result.get("capture_metadata") or {},
    })
    persist_resource_outcome(con, crawl_run_id=run_id, domain=domain, outcome=evidence)
    if inventory_id is not None:
        if failure:
            con.execute(
                """
                UPDATE crawl_url_inventory
                SET final_url=?,http_status=?,retry_count=retry_count+1,
                    consecutive_failures=consecutive_failures+1,last_error=?,updated_at=?
                WHERE id=?
                """,
                (final_url, status, result.get("error") or failure, utcnow(), inventory_id),
            )
        else:
            eligibility = "duplicate" if duplicate_of else ("excluded" if "noindex" in robots_meta else "eligible")
            reason = duplicate_reason if duplicate_of else ("noindex" if "noindex" in robots_meta else "crawled")
            con.execute(
                """
                UPDATE crawl_url_inventory
                SET final_url=?,canonical_url=?,duplicate_of_url=?,http_status=?,noindex=?,
                    etag=?,last_modified=?,content_fingerprint=?,content_simhash=?,
                    last_crawled_at=?,retry_count=0,consecutive_failures=0,last_error='',
                    eligibility=?,decision_reason=?,updated_at=?
                WHERE id=?
                """,
                (
                    final_url, canonical_url, duplicate_of, status, int("noindex" in robots_meta),
                    result.get("headers", {}).get("etag", "") or (prior["etag"] if prior else ""),
                    result.get("headers", {}).get("last-modified", "") or (prior["last_modified"] if prior else ""), fingerprint, simhash,
                    utcnow(), eligibility, reason, utcnow(), inventory_id,
                ),
            )
            # llms files are recorded as optional agent-readiness evidence.
            # They never create crawl candidates or influence URL priority.
            llm_sources = llm_sources or []
            con.execute(
                """
                INSERT INTO crawl_event(crawl_run_id,domain,event_type,detail_json,created_at)
                VALUES (?,?,?,?,?)
                """,
                (run_id, domain, "agent_readiness_sources", json.dumps(llm_sources, separators=(",", ":")), utcnow()),
            )
            for source in llm_sources:
                con.execute(
                    """INSERT INTO llm_source_evidence(
                         crawl_run_id,domain,source_key,url,availability,http_status,content_type,
                         headers_json,response_size,response_sha256,observed_at,raw_content,body_retained,
                         parse_json,parse_error,reason
                       ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(crawl_run_id,source_key) DO UPDATE SET
                         availability=excluded.availability,http_status=excluded.http_status,
                         content_type=excluded.content_type,headers_json=excluded.headers_json,
                         response_size=excluded.response_size,response_sha256=excluded.response_sha256,
                         observed_at=excluded.observed_at,raw_content=excluded.raw_content,
                         body_retained=excluded.body_retained,parse_json=excluded.parse_json,
                         parse_error=excluded.parse_error,reason=excluded.reason""",
                    (run_id, domain, source.get("name", ""), source.get("url", ""), source.get("status", "fetch_failed"),
                     source.get("http_status"), source.get("content_type", ""), json.dumps(source.get("headers") or {}),
                     int(source.get("bytes") or 0), source.get("sha256", ""), source.get("observed_at", utcnow()),
                     source.get("content", "") if int(source.get("bytes") or 0) <= 1024 * 1024 else "",
                     int(bool(source.get("content")) and int(source.get("bytes") or 0) <= 1024 * 1024),
                     json.dumps({key: source.get(key) for key in ("parse_status", "headings", "links", "section_count", "duplicate_links", "off_domain_links")}),
                     source.get("error", ""), source.get("error", "")),
                )
            if not duplicate_of:
                classification = prior["classification"] if prior else "unknown"
                schedule_next_crawl(con, inventory_id, classification, changed=not unchanged)
    return {
        "links": [target for target, internal, _rel, _label in links if internal],
        "unchanged": unchanged,
        "duplicate_of": duplicate_of,
        "failure_kind": _failure_kind(result),
    }


class CrawlOwnershipLost(RuntimeError):
    """The worker no longer owns the durable job for this crawl."""


def _require_crawl_owner(con, run_id, execution_run_id, worker_id):
    # A direct bounded crawl has no durable job. Worker-driven crawls must
    # supply both identifiers and remain owned throughout their writes.
    if execution_run_id is None and worker_id is None:
        return
    if not execution_run_id or not worker_id:
        raise CrawlOwnershipLost(f"Crawl run {run_id} has no complete job ownership identity.")
    owned = con.execute(
        """
        SELECT 1 FROM durable_job job
        JOIN crawl_run crawl ON crawl.execution_run_id=job.id
        WHERE crawl.id=? AND job.id=? AND job.status='running'
          AND job.worker_id=? AND job.lease_expires_at IS NOT NULL
          AND job.lease_expires_at>=?
        """,
        (run_id, execution_run_id, worker_id, utcnow()),
    ).fetchone()
    if owned is None:
        raise CrawlOwnershipLost(f"Crawl run {run_id} is no longer owned by {worker_id}.")


def crawl_worker(
    run_id,
    domain,
    base_url,
    page_cap,
    delay_ms,
    obey_robots,
    db_factory,
    selected_urls=None,
    follow_links=True,
    *,
    crawl_mode="initial",
    execution_run_id=None,
    worker_id=None,
    priority_urls=None,
    browser_captures=None,
):
    """Run one bounded crawl batch from the persistent classified frontier."""

    rp, robots_url, robots_error = build_robot_parser(base_url)
    discovery = None
    with db_factory() as read_con:
        existing_frontier = read_con.execute(
            "SELECT 1 FROM crawl_frontier WHERE crawl_run_id=? LIMIT 1", (run_id,)
        ).fetchone()
        inventory_count = read_con.execute(
            "SELECT COUNT(*) FROM crawl_url_inventory WHERE domain=? COLLATE NOCASE",
            (domain,),
        ).fetchone()[0]
        discovery_depth = int(get_policy(read_con, domain)["max_crawl_depth"])
    if not existing_frontier and (crawl_mode != "background" or not inventory_count):
        source_evidence = []
        try:
            entries, sitemap_source, warnings = discover_domain_sitemap_inventory(
                domain, max_depth=discovery_depth, source_evidence=source_evidence
            )
        except Exception as exc:
            entries, sitemap_source, warnings = [], "", [str(exc)]
        discovery = (entries, sitemap_source, warnings, source_evidence)
    with db_factory() as con:
        con.execute("BEGIN IMMEDIATE")
        _require_crawl_owner(con, run_id, execution_run_id, worker_id)
        policy = get_policy(con, domain)
        _revalidate_legacy_duplicates(con, domain)
        _reclassify_redirect_aliases(con, domain)
        existing = con.execute(
            "SELECT COUNT(*) AS n FROM crawl_frontier WHERE crawl_run_id=?", (run_id,)
        ).fetchone()["n"]
        if not existing:
            inventory_count = con.execute(
                "SELECT COUNT(*) AS n FROM crawl_url_inventory WHERE domain=? COLLATE NOCASE",
                (domain,),
            ).fetchone()["n"]
            if crawl_mode == "background" and inventory_count:
                sitemap_count, sitemap_source, warnings = inventory_count, "stored_inventory", []
            else:
                sitemap_count, sitemap_source, warnings = _sync_url_inventory(
                    con,
                    domain,
                    base_url,
                    selected_urls=list(selected_urls or []),
                    priority_urls=list(priority_urls or []),
                    max_depth=int(policy["max_crawl_depth"]), crawl_run_id=run_id,
                    discovery=discovery,
                )
            if crawl_mode == "background":
                rows = remaining_background_inventory(con, domain, page_cap)
                reason = "background_priority_batch"
            elif selected_urls:
                normalized = list(dict.fromkeys(
                    url for url in (normalize_candidate_url(value, domain) for value in selected_urls) if url
                ))
                marks = ",".join("?" for _ in normalized)
                rows = con.execute(
                    f"SELECT * FROM crawl_url_inventory WHERE domain=? AND url IN ({marks}) ORDER BY operator_selected DESC,priority_score DESC",
                    [domain, *normalized],
                ).fetchall() if normalized else []
                reason = "operator_selected"
            else:
                rows = select_initial_inventory(con, domain, page_cap)
                reason = "bounded_initial_priority"
            queue_frontier(con, run_id, rows, reason)
            con.execute(
                """
                INSERT INTO crawl_event(crawl_run_id,domain,event_type,detail_json,created_at)
                VALUES (?,?,?,?,?)
                """,
                (
                    run_id,
                    domain,
                    "frontier_initialized",
                    json.dumps({
                        "mode": crawl_mode,
                        "sitemap_count": sitemap_count,
                        "sitemap_source": sitemap_source,
                        "warnings": warnings,
                        "selected": len(rows),
                    }, separators=(",", ":")),
                    utcnow(),
                ),
            )
        counts = frontier_counts(con, run_id)
        eligible = con.execute(
            "SELECT COUNT(*) AS n FROM crawl_url_inventory WHERE domain=? AND eligibility='eligible'",
            (domain,),
        ).fetchone()["n"]
        remaining = con.execute(
            """
            SELECT COUNT(*) AS n FROM crawl_url_inventory
            WHERE domain=? AND eligibility='eligible' AND last_crawled_at IS NULL
            """,
            (domain,),
        ).fetchone()["n"]
        con.execute(
            """
            UPDATE crawl_run
            SET status='running',started_at=COALESCE(started_at,?),robots_url=?,
                crawl_mode=?,pages_eligible=?,pages_remaining=?,status_reason=?,error=NULL
            WHERE id=?
            """,
            (
                utcnow(), robots_url, crawl_mode, eligible,
                remaining, robots_error or "", run_id,
            ),
        )
        con.commit()

    processed = 0
    browser_captures = browser_captures if isinstance(browser_captures, dict) else {}
    consecutive_failures = 0
    circuit_open = False
    max_failures = int(policy["max_consecutive_failures"])
    # Network collection happens before any per-page write transaction.
    llm_sources = inspect_agent_readiness_sources(domain)

    try:
        while processed < page_cap:
            control = job_control_state(RESEARCH_DB_PATH, execution_run_id) if execution_run_id else "running"
            if control in {"cancelled", "paused"}:
                return control

            with db_factory() as con:
                con.execute("BEGIN IMMEDIATE")
                _require_crawl_owner(con, run_id, execution_run_id, worker_id)
                item = con.execute(
                    """
                    SELECT f.*,u.url,u.classification,u.etag,u.last_modified,u.crawl_depth
                    FROM crawl_frontier f
                    JOIN crawl_url_inventory u ON u.id=f.url_inventory_id
                    WHERE f.crawl_run_id=? AND f.state='queued'
                    ORDER BY f.priority_score DESC,f.queued_at,u.url
                    LIMIT 1
                    """,
                    (run_id,),
                ).fetchone()
                if not item:
                    break
                url = item["url"]
                con.execute(
                    """
                    UPDATE crawl_frontier
                    SET state='fetching',attempts=attempts+1,started_at=COALESCE(started_at,?),updated_at=?
                    WHERE crawl_run_id=? AND url_inventory_id=? AND state='queued'
                    """,
                    (utcnow(), utcnow(), run_id, item["url_inventory_id"]),
                )
                con.execute("UPDATE crawl_run SET current_url=? WHERE id=?", (url, run_id))
                con.commit()

            allowed = True
            if obey_robots and rp is not None:
                try:
                    allowed = rp.can_fetch(ROBOTS_USER_AGENT, url)
                except Exception:
                    allowed = True

            if not allowed:
                result = {
                    "ok": False, "status": None, "final_url": url, "content_type": "",
                    "content_length": 0, "elapsed_ms": 0, "headers": {}, "body": b"",
                    "error": "Blocked by robots.txt",
                }
                parsed = {}
            else:
                supplied_capture = browser_captures.get(url)
                if supplied_capture:
                    try:
                        capture_body = base64.b64decode(
                            str(supplied_capture.get("body_base64") or ""), validate=True
                        )
                        capture_status = int(supplied_capture.get("status_code") or 0)
                        capture_type = str(supplied_capture.get("content_type") or "").lower()
                        capture_final_url = str(supplied_capture.get("final_url") or url)
                        if len(capture_body) > 1024 * 1024:
                            raise ValueError("operator browser capture exceeds the 1 MiB retention limit")
                        if not (200 <= capture_status < 300) or "html" not in capture_type:
                            raise ValueError("operator browser capture must be a successful HTML response")
                        if not same_site(capture_final_url, domain):
                            raise ValueError("operator browser capture final URL is outside the configured domain")
                        result = {
                            "ok": True,
                            "status": capture_status,
                            "final_url": capture_final_url,
                            "content_type": str(supplied_capture.get("content_type") or "text/html"),
                            "content_length": len(capture_body),
                            "elapsed_ms": 0,
                            "headers": {
                                str(k).lower(): str(v)
                                for k, v in (supplied_capture.get("headers") or {}).items()
                            },
                            "body": capture_body,
                            "error": None,
                            "redirect_chain": list(supplied_capture.get("redirect_chain") or []),
                            "capture_method": "operator_browser",
                            "capture_metadata": {
                                "source": "operator_browser_session",
                                "observed_at": str(supplied_capture.get("observed_at") or ""),
                                "origin_http_status_observed": bool(supplied_capture.get("origin_http_status_observed", False)),
                                "status_basis": str(supplied_capture.get("status_basis") or "Browser-rendered page; origin HTTP status not captured."),
                                "provenance_note": str(supplied_capture.get("provenance_note") or ""),
                            },
                        }
                        content_type = result["content_type"].lower()
                    except (ValueError, TypeError) as exc:
                        result = {
                            "ok": False, "status": None, "final_url": url,
                            "content_type": "text/html", "content_length": 0,
                            "elapsed_ms": 0, "headers": {}, "body": b"",
                            "error": f"Invalid operator browser capture: {exc}",
                            "capture_method": "operator_browser_invalid",
                        }
                        content_type = "text/html"
                else:
                    result = None
                if result is None:
                    conditional = {}
                    if item["etag"] and str(policy.get("render_mode") or "http") != "browser":
                        conditional["If-None-Match"] = item["etag"]
                    if item["last_modified"] and str(policy.get("render_mode") or "http") != "browser":
                        conditional["If-Modified-Since"] = item["last_modified"]
                    result = fetch(url, conditional_headers=conditional)
                    content_type = result.get("content_type", "").lower()
                    is_html = "html" in content_type or "xhtml" in content_type
                    mode = str(policy.get("render_mode") or "auto")
                    direct_body = result.get("body") or b""
                    direct_text = decode_body(direct_body, result.get("content_type", "")) if direct_body else ""
                    should_render = bool(
                        is_html and (
                            mode == "browser"
                            or (mode == "auto" and looks_like_interstitial(direct_text))
                        )
                    )
                    if should_render:
                        direct_evidence = {
                            "status": result.get("status"),
                            "final_url": result.get("final_url"),
                            "content_type": result.get("content_type", ""),
                            "headers": {
                                key: value for key, value in (result.get("headers") or {}).items()
                                if str(key).lower() not in {"set-cookie", "set-cookie2", "authorization", "proxy-authorization"}
                            },
                            "response_size": len(direct_body),
                            "sha256": hashlib.sha256(direct_body).hexdigest() if direct_body else "",
                            "interstitial_detected": looks_like_interstitial(direct_text),
                        }
                        rendered = {}
                        try:
                            rendered = capture_in_browser(url)
                            rendered_type = (rendered.get("content_type") or "").lower()
                            rendered_body = rendered.get("body") or b""
                            if not rendered_body or "html" not in rendered_type:
                                raise BrowserCaptureError("Browser navigation did not produce an HTML document.")
                            rendered_text = decode_body(rendered_body, rendered_type)
                            if looks_like_interstitial(rendered_text, rendered.get("title", "")):
                                raise BrowserCaptureError("The verification/interstitial page remained after normal browser rendering.")
                            result = {
                                **result,
                                **rendered,
                                "body": rendered_body,
                                "capture_method": "browser_rendered",
                                "capture_metadata": {
                                    "direct_response": direct_evidence,
                                    "browser": rendered.get("browser", ""),
                                    "rendered_at": rendered.get("observed_at", ""),
                                    "requests_seen": rendered.get("requests_seen", []),
                                    "blocked_requests": rendered.get("blocked_requests", []),
                                    "page_errors": rendered.get("page_errors", []),
                                    "visible_text": rendered.get("visible_text", ""),
                                },
                                "error": None,
                            }
                            content_type = rendered_type
                        except BrowserCaptureError as exc:
                            result["error"] = f"Browser rendering failed: {exc}"
                            result["capture_method"] = "browser_failed"
                            attempt = rendered or {}
                            attempt_body = attempt.get("body") or b""
                            result["capture_metadata"] = {
                                "direct_response": direct_evidence,
                                "browser_attempt": {
                                    "status": attempt.get("status"),
                                    "final_url": attempt.get("final_url"),
                                    "content_type": attempt.get("content_type", ""),
                                    "title": attempt.get("title", ""),
                                    "observed_at": attempt.get("observed_at", ""),
                                    "response_size": len(attempt_body),
                                    "sha256": hashlib.sha256(attempt_body).hexdigest() if attempt_body else "",
                                    "challenge_detected": attempt.get("challenge_detected", False),
                                    "blocked_requests": attempt.get("blocked_requests", []),
                                },
                            }
                parsed = {}
                if result["body"] and (
                    "text/html" in content_type
                    or "application/xhtml+xml" in content_type
                    or not content_type
                ):
                    parser = PageParser()
                    try:
                        parser.feed(decode_body(result["body"], result["content_type"]))
                        parsed = parser.result()
                    except Exception as exc:
                        result["error"] = (
                            (result.get("error") + "; " if result.get("error") else "")
                            + f"HTML parse: {exc}"
                        )

            with db_factory() as con:
                con.execute("BEGIN IMMEDIATE")
                _require_crawl_owner(con, run_id, execution_run_id, worker_id)
                persisted = persist_page(
                    con,
                    run_id,
                    domain,
                    url,
                    allowed,
                    result,
                    parsed,
                    item["url_inventory_id"],
                    llm_sources,
                )
                failure_kind = persisted["failure_kind"]
                if failure_kind:
                    state = "skipped" if failure_kind == "blocked" else "failed"
                    consecutive_failures += int(failure_kind in {
                        "rate_limited", "connection_refused", "timed_out", "server_failure", "fetch_failure"
                    })
                else:
                    state = "unchanged" if persisted["unchanged"] else "completed"
                    consecutive_failures = 0

                con.execute(
                    """
                    UPDATE crawl_frontier SET state=?,reason=?,completed_at=?,updated_at=?
                    WHERE crawl_run_id=? AND url_inventory_id=?
                    """,
                    (
                        state,
                        failure_kind or ("duplicate" if persisted["duplicate_of"] else "fetched"),
                        utcnow(), utcnow(), run_id, item["url_inventory_id"],
                    ),
                )

                if follow_links:
                    current_frontier = con.execute(
                        "SELECT COUNT(*) AS n FROM crawl_frontier WHERE crawl_run_id=?", (run_id,)
                    ).fetchone()["n"]
                    for target in persisted["links"]:
                        inventory_id = upsert_inventory_url(
                            con,
                            domain,
                            target,
                            source="primary_navigation" if url.rstrip("/") == base_url.rstrip("/") else "internal_link",
                            crawl_depth=int(item["crawl_depth"]) + 1,
                        )
                        if (
                            crawl_mode == "initial"
                            and inventory_id
                            and int(item["crawl_depth"]) < int(policy["max_crawl_depth"])
                            and current_frontier < page_cap
                        ):
                            candidate = con.execute(
                                "SELECT * FROM crawl_url_inventory WHERE id=? AND eligibility='eligible'",
                                (inventory_id,),
                            ).fetchone()
                            if candidate:
                                current_frontier += queue_frontier(
                                    con, run_id, [candidate], "high_value_internal_link"
                                )

                counts = frontier_counts(con, run_id)
                discovered = con.execute(
                    "SELECT COUNT(*) AS n FROM crawl_url_inventory WHERE domain=?", (domain,)
                ).fetchone()["n"]
                remaining = con.execute(
                    """
                    SELECT COUNT(*) AS n FROM crawl_url_inventory
                    WHERE domain=? AND eligibility='eligible' AND last_crawled_at IS NULL
                    """,
                    (domain,),
                ).fetchone()["n"]
                con.execute(
                    """
                    UPDATE crawl_run
                    SET pages_discovered=?,pages_crawled=?,pages_failed=?,pages_skipped=?,
                        pages_unchanged=?,pages_remaining=?,current_url=''
                    WHERE id=?
                    """,
                    (
                        discovered,
                        counts["completed"] + counts["unchanged"],
                        counts["failed"],
                        counts["skipped"],
                        counts["unchanged"],
                        remaining,
                        run_id,
                    ),
                )
                con.commit()

            processed += 1
            if failure_kind in {"rate_limited", "connection_refused"} or consecutive_failures >= max_failures:
                circuit_open = True
                break
            if delay_ms and processed < page_cap:
                time.sleep(delay_ms / 1000.0)

        with db_factory() as con:
            con.execute("BEGIN IMMEDIATE")
            _require_crawl_owner(con, run_id, execution_run_id, worker_id)
            add_duplicate_metadata_issues(con, run_id)
            broken = con.execute(
                """
                SELECT DISTINCT l.source_url,l.target_url,p.status_code
                FROM crawl_link l
                LEFT JOIN crawl_page p
                  ON p.crawl_run_id=l.crawl_run_id AND p.url=l.target_url
                WHERE l.crawl_run_id=? AND l.internal=1 AND p.status_code >= 400
                """,
                (run_id,),
            ).fetchall()
            for row in broken:
                add_issue(
                    con, run_id, row["source_url"], "broken_internal_link", "high",
                    "Broken internal link", f"{row['target_url']} → HTTP {row['status_code']}"
                )
            counts = frontier_counts(con, run_id)
            failed = counts["failed"]
            remaining = con.execute(
                """
                SELECT COUNT(*) AS n FROM crawl_url_inventory
                WHERE domain=? AND eligibility='eligible' AND last_crawled_at IS NULL
                """,
                (domain,),
            ).fetchone()["n"]
            status = "partial" if failed or circuit_open else "completed"
            reason = "Host circuit breaker opened after repeated failures." if circuit_open else "Batch finished."
            cooldown_until = None
            if circuit_open:
                retry_after = 0
                try:
                    retry_after = int((result.get("headers") or {}).get("retry-after", "0"))
                except (TypeError, ValueError):
                    retry_after = 0
                cooldown_until = (
                    datetime.now(timezone.utc)
                    + timedelta(seconds=max(int(policy["batch_cooldown_seconds"]), retry_after))
                ).isoformat(timespec="seconds")
            con.execute(
                """
                UPDATE crawl_run
                SET status=?,completed_at=?,pages_crawled=?,pages_failed=?,pages_skipped=?,
                    pages_unchanged=?,pages_remaining=?,current_url='',status_reason=?,cooldown_until=?
                WHERE id=?
                """,
                (
                    status, utcnow(), counts["completed"] + counts["unchanged"], failed,
                    counts["skipped"], counts["unchanged"], remaining, reason,
                    cooldown_until, run_id,
                ),
            )
            con.commit()
        return status
    except CrawlOwnershipLost:
        raise
    except Exception as exc:
        with db_factory() as con:
            con.execute("BEGIN IMMEDIATE")
            _require_crawl_owner(con, run_id, execution_run_id, worker_id)
            con.execute(
                "UPDATE crawl_run SET status='failed',completed_at=?,current_url='',error=?,status_reason=? WHERE id=?",
                (utcnow(), str(exc), "Crawler exception.", run_id),
            )
            con.commit()
        raise


def register_crawler(app, research_db: Callable, get_site: Callable):
    from flask import abort, jsonify, redirect, render_template, request, url_for

    @app.route("/d/<domain>/crawl")
    def seo_crawl(domain):
        site = get_site(domain)
        with research_db() as con:
            policy = get_policy(con, site["domain"])
            runs = con.execute(
                """SELECT * FROM crawl_run WHERE domain=? ORDER BY id DESC LIMIT 20""",
                (site["domain"],),
            ).fetchall()
            latest = runs[0] if runs else None
            pages = []
            issues = []
            failure_counts = []
            if latest:
                pages = con.execute(
                    """SELECT * FROM crawl_page WHERE crawl_run_id=?
                       ORDER BY CASE WHEN status_code IS NULL THEN 1 ELSE 0 END,status_code DESC,url
                       LIMIT 500""",
                    (latest["id"],),
                ).fetchall()
                failure_counts = con.execute(
                    """
                    SELECT failure_kind,COUNT(*) AS n FROM crawl_page
                    WHERE crawl_run_id=? AND failure_kind<>''
                    GROUP BY failure_kind ORDER BY n DESC,failure_kind
                    """,
                    (latest["id"],),
                ).fetchall()
                issues = con.execute(
                    """SELECT severity,title,COUNT(*) AS count
                       FROM crawl_issue WHERE crawl_run_id=?
                       GROUP BY severity,title
                       ORDER BY CASE severity WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END,count DESC""",
                    (latest["id"],),
                ).fetchall()
            inventory_counts = {
                row["eligibility"]: int(row["n"])
                for row in con.execute(
                    """
                    SELECT eligibility,COUNT(*) AS n FROM crawl_url_inventory
                    WHERE domain=? GROUP BY eligibility
                    """,
                    (site["domain"],),
                )
            }
            exclusion_counts = con.execute(
                """
                SELECT decision_reason,COUNT(*) AS n FROM crawl_url_inventory
                WHERE domain=? AND eligibility IN ('excluded','deferred','duplicate')
                GROUP BY decision_reason ORDER BY n DESC,decision_reason
                """,
                (site["domain"],),
            ).fetchall()
            source_counts = con.execute(
                """
                SELECT source,COUNT(*) AS n FROM crawl_url_inventory
                WHERE domain=? GROUP BY source ORDER BY n DESC,source
                """,
                (site["domain"],),
            ).fetchall()
            con.commit()
        return render_template(
            "crawl.html",
            sites=get_sites_for_template(get_site, site),
            site=site,
            runs=runs,
            latest=latest,
            pages=pages,
            issues=issues,
            policy=policy,
            inventory_counts=inventory_counts,
            exclusion_counts=exclusion_counts,
            source_counts=source_counts,
            failure_counts=failure_counts,
            policy_allowed_patterns="\n".join(json.loads(policy["allowed_patterns_json"] or "[]")),
            policy_excluded_patterns="\n".join(json.loads(policy["excluded_patterns_json"] or "[]")),
            policy_included_sitemaps="\n".join(json.loads(policy["included_sitemaps_json"] or "[]")),
        )

    # The dashboard's templates normally expect a sites collection. Since the
    # crawler is registered from app.py, we attach a callable there below.
    def get_sites_for_template(_get_site, _site):
        try:
            # Flask app config receives the dashboard's real get_sites callable.
            fn = app.config.get("PB_GET_SITES")
            return fn() if fn else [_site]
        except Exception:
            return [_site]


    @app.get("/d/<domain>/crawl/report-pages")
    def report_page_select(domain):
        site = get_site(domain)
        base_url = "https://" + site["domain"]
        with research_db() as con:
            policy = get_policy(con, site["domain"])
            con.commit()
        page_target = max(1, min(100, int(policy["initial_target"])))
        try:
            excluded_patterns = json.loads(policy.get("excluded_patterns_json") or "[]")
        except (TypeError, ValueError):
            excluded_patterns = []
        candidates = report_page_candidates(
            base_url,
            site["domain"],
            selected_count=page_target,
            excluded_patterns=excluded_patterns,
        )
        return render_template(
            "ten_page_select.html",
            sites=get_sites_for_template(get_site, site),
            site=site,
            candidates=candidates,
            page_target=page_target,
        )

    @app.post("/d/<domain>/crawl/report-pages/run")
    def report_page_run(domain):
        site = get_site(domain)
        urls = []
        seen = set()
        for raw in request.form.getlist("urls"):
            try:
                url = normalize_url(raw)
            except Exception:
                continue
            if same_site(url, site["domain"]) and url not in seen:
                seen.add(url)
                urls.append(url)

        with research_db() as con:
            policy = get_policy(con, site["domain"])
            con.commit()
        page_target = max(1, min(100, int(policy["initial_target"])))
        urls = urls[:page_target]
        if not urls:
            return redirect(url_for("report_page_select", domain=site["domain"]))

        job = enqueue_job(
            RESEARCH_DB_PATH,
            "report_refresh",
            domain=site["domain"],
            payload={
                "domain": site["domain"],
                "selected_urls": urls,
            },
            max_attempts=3,
        )
        return redirect(url_for("reports", domain=site["domain"], message=f"Report run queued · job {job['id']}"))

    @app.post("/d/<domain>/crawl/policy")
    def seo_crawl_policy(domain):
        site = get_site(domain)
        values = {
            "initial_target": request.form.get("initial_target", 15),
            "max_urls_per_batch": request.form.get("max_urls_per_batch", 10),
            "delay_ms": request.form.get("delay_ms", 2000),
            "batch_cooldown_seconds": request.form.get("batch_cooldown_seconds", 21600),
            "daily_page_budget": request.form.get("daily_page_budget", 40),
            "weekly_page_budget": request.form.get("weekly_page_budget", 200),
            "max_consecutive_failures": request.form.get("max_consecutive_failures", 3),
            "max_retry_count": request.form.get("max_retry_count", 3),
            "max_crawl_depth": request.form.get("max_crawl_depth", 5),
            "render_mode": request.form.get("render_mode", "auto"),
            "background_enabled": request.form.get("background_enabled") == "1",
            "obey_robots": request.form.get("obey_robots") == "1",
            "allowed_patterns_json": request.form.get("allowed_patterns", ""),
            "excluded_patterns_json": request.form.get("excluded_patterns", ""),
            "included_sitemaps_json": request.form.get("included_sitemaps", ""),
        }
        with research_db() as con:
            update_policy(con, site["domain"], values)
            con.commit()
        return redirect(url_for("seo_crawl", domain=site["domain"], message="Crawl policy saved."))

    def _domain_job(domain, job_id):
        site = get_site(domain)
        job = get_job(RESEARCH_DB_PATH, job_id)
        if not job or job["domain"].lower() != site["domain"].lower():
            abort(404)
        return site, job

    @app.post("/d/<domain>/crawl/jobs/<job_id>/pause")
    def seo_crawl_pause(domain, job_id):
        site, _job = _domain_job(domain, job_id)
        pause_job(RESEARCH_DB_PATH, job_id)
        return redirect(url_for("seo_crawl", domain=site["domain"]))

    @app.post("/d/<domain>/crawl/jobs/<job_id>/resume")
    def seo_crawl_resume(domain, job_id):
        site, _job = _domain_job(domain, job_id)
        resume_job(RESEARCH_DB_PATH, job_id)
        return redirect(url_for("seo_crawl", domain=site["domain"]))

    @app.post("/d/<domain>/crawl/jobs/<job_id>/cancel")
    def seo_crawl_cancel(domain, job_id):
        site, _job = _domain_job(domain, job_id)
        cancel_job(RESEARCH_DB_PATH, job_id)
        return redirect(url_for("seo_crawl", domain=site["domain"]))

    @app.get("/d/<domain>/crawl/<int:run_id>.json")
    def seo_crawl_status(domain, run_id):
        site = get_site(domain)
        with research_db() as con:
            run = con.execute(
                "SELECT * FROM crawl_run WHERE id=? AND domain=?",
                (run_id, site["domain"]),
            ).fetchone()
            if not run:
                abort(404)
            counts = con.execute(
                """SELECT severity,COUNT(*) AS count
                   FROM crawl_issue WHERE crawl_run_id=?
                   GROUP BY severity""",
                (run_id,),
            ).fetchall()
        payload = dict(run)
        payload["issues"] = {r["severity"]: r["count"] for r in counts}
        return jsonify(payload)
