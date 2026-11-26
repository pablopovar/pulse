from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup, Tag
from entities.crawler.fetcher import SafeFetchError, safe_fetcher
from services.url_policy import URLPolicyError, audit_target_url, origin_url, safe_url_join, same_origin


def normalize_url(value: str) -> str:
    try:
        return audit_target_url(value)
    except URLPolicyError as exc:
        raise ValueError("Enter a valid HTTP or HTTPS URL.") from exc


def _text(tag: Any) -> str:
    return tag.get_text(" ", strip=True) if tag else ""


def _accessible_link_label(anchor: Tag) -> str:
    """Return an observed text/accessible-name candidate for a hyperlink."""
    aria_label = str(anchor.get("aria-label") or "").strip()
    if aria_label:
        return " ".join(aria_label.split())
    text = _text(anchor)
    if text:
        return " ".join(text.split())
    image_alts = [str(image.get("alt") or "").strip() for image in anchor.find_all("img")]
    image_alts = [value for value in image_alts if value]
    if image_alts:
        return " ".join(image_alts)
    title = str(anchor.get("title") or "").strip()
    if title:
        return " ".join(title.split())
    svg_titles = [svg_title.get_text(" ", strip=True) for svg_title in anchor.select("svg title")]
    return " ".join(" ".join(value for value in svg_titles if value).split())


def _meta(soup: BeautifulSoup, name: str) -> str:
    tag = soup.find("meta", attrs={"name": re.compile(rf"^{re.escape(name)}$", re.I)})
    return str(tag.get("content", "")).strip() if isinstance(tag, Tag) else ""


def _property(soup: BeautifulSoup, name: str) -> str:
    tag = soup.find("meta", attrs={"property": re.compile(rf"^{re.escape(name)}$", re.I)})
    return str(tag.get("content", "")).strip() if isinstance(tag, Tag) else ""


def _decode_response(response) -> str:
    return response.text


def _schema_objects(soup: BeautifulSoup) -> tuple[list[dict[str, Any]], list[str]]:
    objects: list[dict[str, Any]] = []
    errors: list[str] = []

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            objects.append(value)
            for child in value.values():
                if isinstance(child, (dict, list)):
                    collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    for index, script in enumerate(soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}), 1):
        raw = script.string or script.get_text()
        try:
            collect(json.loads(raw))
        except (json.JSONDecodeError, TypeError) as exc:
            errors.append(f"JSON-LD block {index}: {exc.msg if isinstance(exc, json.JSONDecodeError) else exc}")
    return objects, errors


def _schema_types(objects: list[dict[str, Any]]) -> set[str]:
    types: set[str] = set()
    for item in objects:
        value = item.get("@type")
        if isinstance(value, str):
            types.add(value)
        elif isinstance(value, list):
            types.update(str(part) for part in value)
    return types


def _page_type(selected: str, final_url: str, types: set[str], text: str) -> str:
    if selected != "auto":
        return selected
    path = urlparse(final_url).path.rstrip("/")
    if path == "":
        return "homepage"
    if types & {"Article", "BlogPosting", "NewsArticle"} or re.search(r"/(blog|news|articles?)/", path, re.I):
        return "article"
    if "Product" in types or re.search(r"/(products?|shop)/", path, re.I):
        return "product"
    if types & {"LocalBusiness", "Store", "Restaurant"} or re.search(r"/(locations?|stores?)/", path, re.I):
        return "local"
    if "AboutPage" in types or re.search(r"/(about|team|company)/", path, re.I):
        return "about"
    if "Service" in types or "our services" in text.lower():
        return "service"
    return "webpage"


def _supporting_file(url: str, user_agent: str) -> tuple[int | None, str]:
    try:
        response = safe_fetcher.get(
            url,
            headers={"User-Agent": user_agent},
            max_response_bytes=2 * 1024 * 1024,
            allowed_content_types={"text/plain", "text/html", "application/xml", "text/xml", "application/gzip", "application/x-gzip", "application/octet-stream"},
        )
        return response.status_code, _decode_response(response)
    except SafeFetchError:
        return None, ""


def _robots_blocks(robots_text: str, path: str) -> bool:
    applies = False
    for raw_line in robots_text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        if key.lower() == "user-agent":
            applies = value == "*"
        elif applies and key.lower() == "disallow" and value and path.startswith(value):
            return True
    return False


def capture_page(raw_url: str, selected_page_type: str = "auto", *, captured: dict[str, Any] | None = None) -> dict[str, Any]:
    url = normalize_url(raw_url)
    user_agent = "PersonalGeoAeoAuditor/1.0 (+local evidence-grounded audit)"
    if captured and captured.get("html") is not None:
        response = SimpleNamespace(
            status_code=int(captured.get("status_code") or 200),
            url=str(captured.get("final_url") or url),
            headers={str(k).lower(): str(v) for k, v in (captured.get("headers") or {}).items()},
            text=str(captured.get("html") or ""),
            history=list(captured.get("history") or []),
        )
    else:
        try:
            response = safe_fetcher.get(
                url,
                headers={"User-Agent": user_agent},
                max_response_bytes=5 * 1024 * 1024,
                allowed_content_types={"text/html", "application/xhtml+xml"},
            )
        except SafeFetchError as exc:
            raise ValueError(f"Unable to safely fetch the URL: {exc}") from exc

    content_type = response.headers.get("content-type", "")
    if "html" not in content_type.lower():
        raise ValueError(f"The URL did not return HTML ({content_type or 'unknown type'}).")

    html = _decode_response(response)
    soup = BeautifulSoup(html, "html.parser")
    final_url = response.url
    parsed_final = urlparse(final_url)
    origin = origin_url(final_url)

    title = _text(soup.title)
    description = _meta(soup, "description")
    canonical_tag = soup.find("link", rel=lambda value: value and "canonical" in value)
    canonical = ""
    if isinstance(canonical_tag, Tag):
        try:
            canonical = safe_url_join(final_url, str(canonical_tag.get("href", "")))
        except URLPolicyError:
            canonical = ""
    robots_meta = " ".join(filter(None, [_meta(soup, "robots"), response.headers.get("x-robots-tag", "")])).lower()

    schema_objects, schema_errors = _schema_objects(soup)
    schema_types = _schema_types(schema_objects)

    links: list[dict[str, str]] = []
    for anchor in soup.find_all("a", href=True):
        try:
            href = safe_url_join(final_url, str(anchor.get("href", "")).strip())
        except URLPolicyError:
            continue
        links.append({"url": href, "text": _accessible_link_label(anchor)})
    internal_links = [item for item in links if same_origin(item["url"], final_url)]
    external_links = [item for item in links if not same_origin(item["url"], final_url)]
    link_texts = [item["text"] for item in links]
    generic_links = [text for text in link_texts if text.lower().strip() in {"click here", "here", "read more", "learn more", "more"}]
    unlabeled_links = [item["url"] for item in links if not item["text"].strip()]

    images = soup.find_all("img")
    missing_alt = [image for image in images if image.get("alt") is None]
    empty_alt = [image for image in images if image.get("alt") == ""]
    lazy_images = [image for image in images if str(image.get("loading", "")).lower() == "lazy"]

    headings = [(int(tag.name[1]), _text(tag)) for tag in soup.find_all(re.compile(r"^h[1-6]$"))]
    heading_levels = [level for level, _ in headings]
    heading_jumps = sum(1 for before, after in zip(heading_levels, heading_levels[1:]) if after > before + 1)
    h1s = [text for level, text in headings if level == 1]
    h2s = [text for level, text in headings if level == 2]
    question_headings = [text for _, text in headings if text.rstrip().endswith("?")]

    visible = BeautifulSoup(html, "html.parser")
    for tag in visible(["script", "style", "noscript", "svg", "template"]):
        tag.decompose()
    visible_text = " ".join(visible.stripped_strings)
    text_lower = visible_text.lower()
    words = re.findall(r"\b[\w’'-]+\b", visible_text)
    sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+", visible_text) if part.strip()]
    paragraphs = [_text(tag) for tag in visible.find_all("p") if _text(tag)]
    paragraph_words = [len(re.findall(r"\b[\w’'-]+\b", part)) for part in paragraphs]
    first_substantive = next((part for part in paragraphs if len(part.split()) >= 8), "")

    form_controls = visible.find_all(["input", "select", "textarea"])
    unlabeled_controls = []
    for control in form_controls:
        control_id = str(control.get("id", ""))
        has_label = bool(control_id and visible.find("label", attrs={"for": control_id}))
        if not (has_label or control.get("aria-label") or control.get("aria-labelledby") or control.get("type") == "hidden"):
            unlabeled_controls.append(control)
    unnamed_buttons = [button for button in visible.find_all("button") if not (_text(button) or button.get("aria-label"))]

    html_tag = soup.find("html")
    lang = str(html_tag.get("lang", "")).strip() if isinstance(html_tag, Tag) else ""
    viewport = _meta(soup, "viewport")
    charset_tag = soup.find("meta", charset=True)
    charset = str(charset_tag.get("charset", "")).strip() if isinstance(charset_tag, Tag) else ""
    if not charset:
        content_meta = soup.find("meta", attrs={"http-equiv": re.compile(r"content-type", re.I)})
        charset = str(content_meta.get("content", "")) if isinstance(content_meta, Tag) else ""

    robots_url = safe_url_join(origin, "/robots.txt")
    robots_status, robots_text = _supporting_file(robots_url, user_agent)
    sitemap_candidates = re.findall(r"(?im)^sitemap:\s*(\S+)", robots_text)
    sitemap_url = sitemap_candidates[0] if sitemap_candidates else safe_url_join(origin, "/sitemap.xml")
    sitemap_status, sitemap_text = _supporting_file(sitemap_url, user_agent)

    page_type = _page_type(selected_page_type, final_url, schema_types, visible_text)
    schema_names = [str(item.get("name", "")).strip() for item in schema_objects if item.get("name")]
    schema_descriptions = [str(item.get("description", "")).strip() for item in schema_objects if item.get("description")]
    social_hosts = {"facebook.com", "instagram.com", "linkedin.com", "youtube.com", "x.com", "twitter.com", "tiktok.com", "pinterest.com"}
    social_links = [item for item in external_links if any(host in urlparse(item["url"]).netloc.lower() for host in social_hosts)]

    return {
        "requested_url": url,
        "final_url": final_url,
        "origin": origin,
        "status_code": response.status_code,
        "redirects": len(response.history),
        "content_type": content_type,
        "headers": {key.lower(): value for key, value in response.headers.items()},
        "html": html,
        "title": title,
        "description": description,
        "canonical": canonical,
        "robots_meta": robots_meta,
        "robots_status": robots_status,
        "robots_text": robots_text,
        "robots_blocks": _robots_blocks(robots_text, parsed_final.path or "/") if robots_status == 200 else None,
        "sitemap_url": sitemap_url,
        "sitemap_status": sitemap_status,
        "sitemap_looks_valid": "<urlset" in sitemap_text.lower() or "<sitemapindex" in sitemap_text.lower(),
        "schema_objects": schema_objects,
        "schema_types": schema_types,
        "schema_errors": schema_errors,
        "schema_names": schema_names,
        "schema_descriptions": schema_descriptions,
        "headings": headings,
        "h1s": h1s,
        "h2s": h2s,
        "heading_jumps": heading_jumps,
        "question_headings": question_headings,
        "visible_text": visible_text,
        "text_lower": text_lower,
        "word_count": len(words),
        "sentences": sentences,
        "paragraphs": paragraphs,
        "paragraph_words": paragraph_words,
        "first_substantive": first_substantive,
        "links": links,
        "internal_links": internal_links,
        "external_links": external_links,
        "generic_links": generic_links,
        "unlabeled_links": unlabeled_links,
        "images": images,
        "missing_alt": missing_alt,
        "empty_alt": empty_alt,
        "lazy_images": lazy_images,
        "lang": lang,
        "viewport": viewport,
        "charset": charset,
        "forms": visible.find_all("form"),
        "unlabeled_controls": unlabeled_controls,
        "unnamed_buttons": unnamed_buttons,
        "lists": visible.find_all(["ul", "ol"]),
        "tables": visible.find_all("table"),
        "videos": visible.find_all(["video", "iframe"]),
        "landmarks": {name: len(visible.find_all(name)) for name in ("main", "nav", "header", "footer", "article", "aside")},
        "page_type": page_type,
        "social_links": social_links,
        "fetched_at": (captured or {}).get("fetched_at") or datetime.now(timezone.utc).strftime("%B %d, %Y at %H:%M UTC"),
        "capture_method": (captured or {}).get("capture_method", "http"),
        "capture_metadata": (captured or {}).get("capture_metadata", {}),
    }
