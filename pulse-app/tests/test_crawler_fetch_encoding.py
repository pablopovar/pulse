import gzip
from types import SimpleNamespace

from crawlers import seo


def _response(body, *, encoding="gzip"):
    return SimpleNamespace(
        content=body,
        status_code=200,
        url="https://example.com/",
        headers={
            "content-type": "text/html; charset=utf-8",
            "content-encoding": encoding,
        },
        history=[],
    )


def test_fetch_preserves_plain_html_when_server_mislabels_it_as_gzip(monkeypatch):
    html = b"<!doctype html><html><body>Readable page</body></html>"
    monkeypatch.setattr(seo.safe_fetcher, "fetch", lambda *args, **kwargs: _response(html))

    result = seo.fetch("https://example.com/")

    assert result["status"] == 200
    assert result["body"] == html
    assert result["error"] is None


def test_fetch_decompresses_a_real_gzip_response(monkeypatch):
    html = b"<!doctype html><html><body>Compressed page</body></html>"
    monkeypatch.setattr(
        seo.safe_fetcher,
        "fetch",
        lambda *args, **kwargs: _response(gzip.compress(html)),
    )

    result = seo.fetch("https://example.com/")

    assert result["status"] == 200
    assert result["body"] == html
    assert result["error"] is None
