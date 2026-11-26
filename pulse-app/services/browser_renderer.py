"""Private, bounded Playwright renderer used only by the Pulse worker."""
from __future__ import annotations

import base64
import json
import os
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

from flask import Flask, jsonify, request

from entities.crawler.fetcher import SafeFetcher, SafeFetchError
from entities.crawler.browser_capture import looks_like_interstitial
from services.url_policy import audit_target_url, normalize_hostname, same_hostname

app = Flask(__name__)
_safe_fetcher = SafeFetcher(connect_timeout=5, read_timeout=10, max_redirects=5, max_response_bytes=1024 * 1024)
MAX_DOM_BYTES = 1024 * 1024
MAX_REQUESTS = 180
SETTLE_MS = 1000
MAX_CHALLENGE_WAIT_MS = 12_000


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_headers(headers):
    private = {"set-cookie", "set-cookie2", "authorization", "proxy-authorization", "proxy-authenticate"}
    return {str(key).lower(): str(value)[:2000] for key, value in headers.items() if str(key).lower() not in private}


def _request_summary(url, resource_type, method):
    parts = urlsplit(url)
    safe_url = f"{parts.scheme}://{parts.netloc}{parts.path}"
    return {"url": safe_url[:1000], "resource_type": resource_type, "method": method}


def _capture(url: str, timeout_ms: int) -> dict:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("Playwright is not installed in the renderer image.") from exc

    target = audit_target_url(url)
    target_host = normalize_hostname(urlsplit(target).hostname or "")
    timeout_ms = max(5_000, min(int(timeout_ms), 30_000))
    started = time.monotonic()
    requests_seen = []
    blocked = []
    page_errors = []
    main_response = {"status": None, "headers": {}, "url": target}

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=["--disable-dev-shm-usage"])
        context = browser.new_context(
            service_workers="block", accept_downloads=False,
            ignore_https_errors=False, java_script_enabled=True,
            viewport={"width": 1365, "height": 900},
        )
        page = context.new_page()
        page.set_default_navigation_timeout(timeout_ms)
        page.set_default_timeout(timeout_ms)

        def guard(route):
            req = route.request
            req_url = req.url
            request_info = _request_summary(req_url, req.resource_type, req.method)
            requests_seen.append(request_info)
            if len(requests_seen) > MAX_REQUESTS:
                blocked.append(request_info | {"reason": "request_budget_exceeded"})
                return route.abort("blockedbyclient")
            parts = urlsplit(req_url)
            if parts.scheme not in {"http", "https"} or not parts.hostname:
                blocked.append(request_info | {"reason": "unsupported_scheme"})
                return route.abort("blockedbyclient")
            # Browser navigations stay on the requested site. Public cross-origin
            # assets may load, but every destination is independently screened.
            if req.is_navigation_request() and not same_hostname(req_url, target_host):
                blocked.append(request_info | {"reason": "off_site_navigation"})
                return route.abort("blockedbyclient")
            try:
                _safe_fetcher.resolve_and_validate(req_url)
            except SafeFetchError as exc:
                blocked.append(request_info | {"reason": str(exc)[:240]})
                return route.abort("blockedbyclient")
            if req.resource_type in {"media", "websocket", "eventsource"}:
                blocked.append(request_info | {"reason": f"resource_type_{req.resource_type}_not_collected"})
                return route.abort("blockedbyclient")
            return route.continue_()

        page.route("**/*", guard)
        page.on("pageerror", lambda exc: page_errors.append(str(exc)[:300]))

        def stable_snapshot():
            last_error = None
            for _attempt in range(8):
                try:
                    return page.content(), page.title()
                except Exception as exc:
                    last_error = exc
                    page.wait_for_timeout(400)
            raise RuntimeError(f"The page kept navigating before a stable DOM snapshot was available: {last_error}")

        try:
            response = page.goto(target, wait_until="domcontentloaded", timeout=timeout_ms)
            if response:
                main_response = {
                    "status": response.status,
                    "headers": _safe_headers(response.headers),
                    "url": response.url,
                }
                redirects = []
                previous = response.request.redirected_from
                while previous is not None and len(redirects) < 5:
                    previous_response = previous.response()
                    redirects.append({
                        "source_url": previous.url,
                        "status_code": previous_response.status if previous_response else None,
                        "target_url": response.url,
                    })
                    previous = previous.redirected_from
                redirects.reverse()
            else:
                redirects = []
            # Allow client-side rendering and passive verification to settle,
            # but never wait on network-idle or an unbounded challenge.
            page.wait_for_timeout(SETTLE_MS)
            html, title = stable_snapshot()
            waited = 0
            while looks_like_interstitial(html, title) and waited < MAX_CHALLENGE_WAIT_MS:
                page.wait_for_timeout(1000)
                waited += 1000
                html, title = stable_snapshot()
            raw = html.encode("utf-8")
            if len(raw) > MAX_DOM_BYTES:
                raise RuntimeError(f"Rendered DOM exceeds {MAX_DOM_BYTES} byte evidence limit.")
            final_url = page.url
            try:
                visible_text = page.locator("body").inner_text(timeout=2500)[:100_000]
            except Exception:
                visible_text = ""
            return {
                "ok": True,
                "status": main_response["status"],
                "final_url": final_url,
                "content_type": main_response["headers"].get("content-type", "text/html; charset=utf-8"),
                "headers": main_response["headers"],
                "redirect_chain": redirects,
                "body_base64": base64.b64encode(raw).decode("ascii"),
                "capture_method": "browser_rendered",
                "observed_at": _now(),
                "elapsed_ms": int((time.monotonic() - started) * 1000),
                "title": title,
                "challenge_detected": looks_like_interstitial(html, title),
                "visible_text": visible_text,
                "browser": "Chromium / Playwright",
                "requests_seen": requests_seen[:MAX_REQUESTS],
                "blocked_requests": blocked[:100],
                "page_errors": page_errors[:30],
            }
        finally:
            context.close()
            browser.close()


@app.post("/capture")
def capture():
    payload = request.get_json(silent=True) or {}
    try:
        url = audit_target_url(str(payload.get("url") or ""))
        result = _capture(url, int(payload.get("timeout_ms") or 20_000))
        return jsonify(result)
    except Exception as exc:
        return jsonify({"ok": False, "error": f"{exc.__class__.__name__}: {exc}"}), 422


@app.get("/health")
def health():
    return jsonify({"ok": True, "renderer": "chromium"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "4020")), threaded=False)
