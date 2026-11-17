from __future__ import annotations

from entities.crawler import page_capture
from entities.interpretation import geo_engine


class FakeResponse:
    def __init__(self, url: str, body: str, content_type: str = "text/html; charset=utf-8"):
        self.url = url
        self.text = body
        self.status_code = 200
        self.headers = {"content-type": content_type}
        self.history = []


def test_homepage_geo_aeo_report_builds_with_page_metadata(monkeypatch):
    html = """<!doctype html>
    <html lang="en"><head>
      <meta charset="utf-8">
      <meta name="description" content="A local service.">
      <meta name="date" content="2026-11-17">
      <meta name="viewport" content="width=device-width, initial-scale=1">
      <meta property="og:title" content="Local service">
      <meta property="og:description" content="A local service.">
      <meta name="twitter:card" content="summary">
      <title>Local service</title>
      <link rel="icon" href="/favicon.ico">
    </head><body><header><nav></nav></header><main>
      <h1>Local service</h1><h2>Our work</h2>
      <p>We provide a useful local service for people in our community every day.</p>
    </main></body></html>"""

    def fake_get(url, **_kwargs):
        if url.endswith("/robots.txt"):
            return FakeResponse(url, "User-agent: *\nAllow: /\n", "text/plain")
        if url.endswith("/sitemap.xml"):
            return FakeResponse(url, "<urlset></urlset>", "application/xml")
        return FakeResponse(url, html)

    monkeypatch.setattr(page_capture.safe_fetcher, "get", fake_get)

    report = geo_engine.build_report("https://example.test/")

    assert report["capture"]["page_type"] == "homepage"
    assert report["combined"]["total"] == 116
    assert len(report["findings"]) == 116
    findings = {item["title"]: item["status"] for item in report["findings"]}
    assert findings["Open Graph summary is complete"] == "PASS"
    assert findings["Social card metadata is declared"] == "PASS"
