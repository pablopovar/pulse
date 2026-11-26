"""Client for Pulse's isolated browser renderer service."""
from __future__ import annotations

import base64
import os

import requests


class BrowserCaptureError(RuntimeError):
    pass


def capture_in_browser(url: str, *, timeout_seconds: float = 35.0) -> dict:
    endpoint = os.environ.get("PULSE_BROWSER_RENDERER_URL", "http://pulse-renderer:4020/capture")
    timeout = max(10.0, min(float(timeout_seconds), 60.0))
    try:
        session = requests.Session()
        session.trust_env = False
        response = session.post(endpoint, json={"url": url, "timeout_ms": int(timeout * 1000)}, timeout=timeout + 5)
        response.raise_for_status()
        result = response.json()
    except Exception as exc:
        raise BrowserCaptureError(f"Browser renderer unavailable: {exc}") from exc
    if not result.get("ok"):
        raise BrowserCaptureError(str(result.get("error") or "Browser capture failed."))
    try:
        body = base64.b64decode(result.pop("body_base64", ""), validate=True)
    except Exception as exc:
        raise BrowserCaptureError("Browser renderer returned invalid HTML evidence.") from exc
    result["body"] = body
    result["challenge_detected"] = looks_like_interstitial(
        body.decode("utf-8", errors="replace"), str(result.get("title") or "")
    )
    return result


def looks_like_interstitial(html: str, title: str = "") -> bool:
    sample = f"{title}\n{html[:100_000]}".lower()
    markers = (
        "one moment, please", "checking your browser", "verify you are human",
        "request validation", "just a moment", "enable javascript and cookies",
        "cf-challenge", "challenge-platform", "security check", "request is being verified",
    )
    return any(marker in sample for marker in markers)
