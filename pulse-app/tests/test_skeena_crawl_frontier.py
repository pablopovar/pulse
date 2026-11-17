from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

from db.migrate import migrate_up
from db.sqlite import connect_sqlite
from crawlers.seo import PageParser, best_effort_site_page
from services.crawl_frontier import (
    normalize_candidate_url,
    select_initial_inventory,
    update_policy,
    upsert_inventory_url,
)
from services.page_discovery import discover_sitemap_inventory
from services.page_discovery import SitemapEntry


FIXTURE = Path(__file__).parent / "fixtures" / "skeena"
DOMAIN = "skeenagoldsilver.com"


def test_crawled_url_is_added_to_auditable_site_page_inventory(tmp_path):
    db = tmp_path / "research.db"
    migrate_up(db)
    with connect_sqlite(db) as con:
        best_effort_site_page(con, "example.com", "https://example.com/about")
        con.commit()
        row = con.execute(
            "SELECT domain,path,url,source,discovered_at,updated_at FROM site_page WHERE domain=? AND url=?",
            ("example.com", "https://example.com/about"),
        ).fetchone()
    assert row is not None
    assert row["path"] == "/about"
    assert row["source"] == "crawl"
    assert row["discovered_at"]
    assert row["updated_at"]


def test_inventory_preserves_combined_discovery_provenance(tmp_path):
    db = tmp_path / "research.db"
    migrate_up(db)
    with connect_sqlite(db) as con:
        upsert_inventory_url(con, "example.com", "https://example.com/", source="sitemap")
        upsert_inventory_url(con, "example.com", "https://example.com/", source="internal_link")
        row = con.execute("SELECT source FROM crawl_url_inventory WHERE domain='example.com'").fetchone()
    assert row["source"] == "sitemap+internal_link"


def _parsed_page(text, *, canonical=""):
    words = text.split()
    return {
        "title": "Distinct evidence page",
        "title_count": 1,
        "description": "",
        "canonical": canonical,
        "robots_meta": "",
        "lang": "en",
        "viewport": "width=device-width",
        "h1": ["Distinct evidence"],
        "h2": [],
        "word_count": len(words),
        "links": [],
        "images": [],
        "schema_types": [],
        "hreflang": [],
        "visible_text": text,
    }


def _fetch_result(url):
    return {
        "ok": True,
        "status": 200,
        "final_url": url,
        "content_type": "text/html",
        "content_length": 1000,
        "elapsed_ms": 1,
        "headers": {},
        "body": b"",
        "error": None,
    }


def test_redirect_alias_is_not_reported_as_exact_content_duplicate(tmp_path):
    from crawlers import seo

    db = tmp_path / "research.db"
    migrate_up(db)
    domain = "example.com"
    alias = f"https://{domain}/about"
    final = f"https://{domain}/about/"
    with connect_sqlite(db) as con:
        run_id = con.execute(
            "INSERT INTO crawl_run(domain,base_url,status,page_cap,delay_ms,obey_robots,crawl_mode) VALUES (?,?, 'running',2,0,1,'initial')",
            (domain, f"https://{domain}"),
        ).lastrowid
        alias_id = upsert_inventory_url(con, domain, alias, source="sitemap")
        final_id = upsert_inventory_url(con, domain, final, source="sitemap")
        result = _fetch_result(final)
        result["redirect_chain"] = [{"source_url": alias, "status_code": 301, "target_url": final}]
        seo.persist_page(con, run_id, domain, alias, True, result, _parsed_page("word " * 150), alias_id)
        seo.persist_page(con, run_id, domain, final, True, _fetch_result(final), _parsed_page("word " * 150), final_id)
        rows = con.execute("SELECT url,eligibility,decision_reason,duplicate_of_url FROM crawl_url_inventory WHERE domain=? ORDER BY url", (domain,)).fetchall()

    by_url = {row["url"]: row for row in rows}
    assert by_url[alias]["decision_reason"] == "redirect_alias"
    assert by_url[alias]["duplicate_of_url"] == final
    assert by_url[final]["eligibility"] == "eligible"
    assert by_url[final]["decision_reason"] == "crawled"


def test_persist_page_stores_link_labels_and_image_markup(tmp_path):
    from crawlers import seo

    db = tmp_path / "research.db"
    migrate_up(db)
    domain = "example.com"
    url = f"https://{domain}/"
    parsed = _parsed_page("visible page text")
    parsed["title_count"] = 2
    parsed["links"] = [
        {"href": "/about", "rel": "", "label": "About"},
        {"href": "/about", "rel": "", "label": "About our work"},
        {"href": "/empty", "rel": "", "label": ""},
    ]
    parsed["images"] = [{"src": "/hero.jpg", "alt": "Hero", "width": "600", "height": "400", "srcset": "", "loading": "lazy"}]
    with connect_sqlite(db) as con:
        run_id = con.execute(
            "INSERT INTO crawl_run(domain,base_url,status,page_cap,delay_ms,obey_robots,crawl_mode) VALUES (?,?, 'running',2,0,1,'initial')",
            (domain, url),
        ).lastrowid
        inventory_id = upsert_inventory_url(con, domain, url, source="sitemap")
        seo.persist_page(con, run_id, domain, url, True, _fetch_result(url), parsed, inventory_id)
        edges = con.execute("SELECT target_url,anchor_text FROM crawl_link WHERE crawl_run_id=? ORDER BY target_url", (run_id,)).fetchall()
        page = con.execute("SELECT image_count,images_json FROM crawl_page WHERE crawl_run_id=?", (run_id,)).fetchone()
        issues = con.execute("SELECT issue_key FROM crawl_issue WHERE crawl_run_id=?", (run_id,)).fetchall()
    assert [(row["target_url"], row["anchor_text"]) for row in edges] == [
        ("https://example.com/about", "About | About our work"),
        ("https://example.com/empty", ""),
    ]
    assert page["image_count"] == 1
    assert json.loads(page["images_json"])[0]["width"] == "600"
    assert "multiple_title_elements" in {row["issue_key"] for row in issues}


def test_duplicate_metadata_checks_are_scoped_to_distinct_fetched_pages(tmp_path):
    from crawlers.seo import add_duplicate_metadata_issues

    db = tmp_path / "research.db"
    migrate_up(db)
    with connect_sqlite(db) as con:
        run_id = con.execute(
            "INSERT INTO crawl_run(domain,base_url,status,page_cap,delay_ms,obey_robots,crawl_mode) VALUES ('example.com','https://example.com','running',5,0,1,'initial')"
        ).lastrowid
        for url, final_url, title, description in (
            ("https://example.com/a", "https://example.com/a", "Same title", "Same description"),
            ("https://example.com/b", "https://example.com/b", " same   TITLE ", "Same description"),
            ("https://example.com/c", "https://example.com/b", " same   TITLE ", "Same description"),
        ):
            con.execute(
                "INSERT INTO crawl_page(crawl_run_id,url,final_url,path,status_code,content_type,content_bytes,response_ms,created_at,title,description,resource_type) VALUES(?,?,?,?,?,?,?,?,?,?,?,'html')",
                (run_id, url, final_url, url, 200, "text/html", 100, 10, "now", title, description),
            )
        add_duplicate_metadata_issues(con, run_id)
        rows = con.execute("SELECT DISTINCT issue_key,page_url FROM crawl_issue WHERE crawl_run_id=? ORDER BY issue_key,page_url", (run_id,)).fetchall()
    assert [(row["issue_key"], row["page_url"]) for row in rows] == [
        ("duplicate_meta_description", "https://example.com/a"),
        ("duplicate_meta_description", "https://example.com/b"),
        ("duplicate_page_title", "https://example.com/a"),
        ("duplicate_page_title", "https://example.com/b"),
    ]


def test_legacy_redirect_pair_is_repaired_to_final_resource(tmp_path):
    from crawlers import seo

    db = tmp_path / "research.db"
    migrate_up(db)
    domain = "example.com"
    alias, final = f"https://{domain}/about", f"https://{domain}/about/"
    with connect_sqlite(db) as con:
        alias_id = upsert_inventory_url(con, domain, alias, source="sitemap")
        final_id = upsert_inventory_url(con, domain, final, source="sitemap")
        con.execute("UPDATE crawl_url_inventory SET final_url=? WHERE id=?", (final, alias_id))
        con.execute(
            "UPDATE crawl_url_inventory SET eligibility='duplicate',decision_reason='exact_content_duplicate',duplicate_of_url=? WHERE id=?",
            (alias, final_id),
        )
        seo._reclassify_redirect_aliases(con, domain)
        rows = con.execute("SELECT url,eligibility,decision_reason,duplicate_of_url FROM crawl_url_inventory WHERE domain=?", (domain,)).fetchall()
    by_url = {row["url"]: row for row in rows}
    assert by_url[alias]["decision_reason"] == "redirect_alias"
    assert by_url[alias]["duplicate_of_url"] == final
    assert by_url[final]["eligibility"] == "eligible"
    assert by_url[final]["decision_reason"] == "redirect_final_resource"


def test_near_similar_template_pages_remain_distinct_crawl_candidates(tmp_path):
    from crawlers import seo

    db = tmp_path / "research.db"
    migrate_up(db)
    domain = "example.com"
    urls = [f"https://{domain}/about", f"https://{domain}/services"]
    shared = " ".join(f"navigation{index}" for index in range(120))
    texts = [f"{shared} about company history", f"{shared} professional dog walking services"]
    fingerprints = [seo._content_fingerprints(_parsed_page(text)) for text in texts]
    assert seo._hamming(fingerprints[0][1], fingerprints[1][1]) <= 3

    with connect_sqlite(db) as con:
        run_id = con.execute(
            """
            INSERT INTO crawl_run(domain,base_url,status,page_cap,delay_ms,obey_robots,crawl_mode)
            VALUES (?,?, 'running',2,0,1,'initial')
            """,
            (domain, f"https://{domain}"),
        ).lastrowid
        inventory_ids = [
            upsert_inventory_url(con, domain, url, source="sitemap") for url in urls
        ]
        con.commit()
        for url, inventory_id, text in zip(urls, inventory_ids, texts):
            seo.persist_page(
                con,
                run_id,
                domain,
                url,
                True,
                _fetch_result(url),
                _parsed_page(text),
                inventory_id,
            )
        rows = con.execute(
            """
            SELECT url,eligibility,duplicate_of_url,decision_reason
            FROM crawl_url_inventory WHERE domain=? ORDER BY url
            """,
            (domain,),
        ).fetchall()

    assert len(rows) == 2
    assert all(row["eligibility"] == "eligible" for row in rows)
    assert all(not row["duplicate_of_url"] for row in rows)
    assert all(row["decision_reason"] == "crawled" for row in rows)


def test_legacy_content_duplicates_are_reopened_but_canonicals_are_preserved(tmp_path, monkeypatch):
    from crawlers import seo

    db = tmp_path / "research.db"
    migrate_up(db)
    domain = "example.com"
    content_url = f"https://{domain}/services"
    canonical_url = f"https://{domain}/about-old"
    with connect_sqlite(db) as con:
        content_id = upsert_inventory_url(con, domain, content_url, source="sitemap")
        canonical_id = upsert_inventory_url(con, domain, canonical_url, source="sitemap")
        con.execute(
            """
            UPDATE crawl_url_inventory
            SET eligibility='duplicate',decision_reason='canonical_or_content_duplicate',
                duplicate_of_url=?,content_fingerprint='old',content_simhash='old'
            WHERE id=?
            """,
            (f"https://{domain}/", content_id),
        )
        con.execute(
            """
            UPDATE crawl_url_inventory
            SET eligibility='duplicate',decision_reason='canonical_or_content_duplicate',
                final_url=?,canonical_url=?,duplicate_of_url=?
            WHERE id=?
            """,
            (canonical_url, f"https://{domain}/about", f"https://{domain}/about", canonical_id),
        )
        con.commit()
        monkeypatch.setattr(
            seo,
            "discover_domain_sitemap_inventory",
            lambda *_args, **_kwargs: ([], f"https://{domain}/sitemap.xml", []),
        )
        seo._sync_url_inventory(con, domain, f"https://{domain}")
        content = con.execute(
            "SELECT * FROM crawl_url_inventory WHERE id=?", (content_id,)
        ).fetchone()
        canonical = con.execute(
            "SELECT * FROM crawl_url_inventory WHERE id=?", (canonical_id,)
        ).fetchone()

    assert content["eligibility"] == "eligible"
    assert content["decision_reason"] == "legacy_duplicate_revalidation"
    assert not content["duplicate_of_url"]
    assert not content["content_fingerprint"]
    assert canonical["eligibility"] == "duplicate"
    assert canonical["decision_reason"] == "canonical_duplicate"
    assert canonical["duplicate_of_url"] == f"https://{domain}/about"


@dataclass
class Response:
    content: bytes


class FixtureFetcher:
    def __init__(self, mapping):
        self.mapping = mapping

    def get(self, url, **_kwargs):
        return Response(self.mapping[url])


def _urlset(urls):
    body = "".join(
        f"<url><loc>{escape(url)}</loc><lastmod>2026-01-01</lastmod></url>" for url in urls
    )
    return (
        '<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + body
        + "</urlset>"
    ).encode()


def _fixture_mapping():
    manifest = json.loads((FIXTURE / "manifest.json").read_text())
    root_url = manifest["source"]
    mapping = {root_url: (FIXTURE / "sitemap_index.xml").read_bytes()}
    representatives = {
        "page-sitemap.xml": [
            "https://skeenagoldsilver.com/",
            "https://skeenagoldsilver.com/company/",
            "https://skeenagoldsilver.com/investors/",
            "https://skeenagoldsilver.com/projects/eskay-creek/",
            "https://skeenagoldsilver.com/projects/eskay-creek/technical-details/",
            "https://skeenagoldsilver.com/sustainability/",
            "https://skeenagoldsilver.com/contact/",
        ],
        "news-release-sitemap1.xml": [
            "https://skeenagoldsilver.com/news/skeena-announces-proposed-financing/",
            "https://skeenagoldsilver.com/news/skeena-announces-pricing-of-financing/",
            "https://skeenagoldsilver.com/news/skeena-completes-financing/",
        ],
        "category-sitemap.xml": [
            "https://skeenagoldsilver.com/category/uncategorized/"
        ],
    }
    prefixes = {
        "post-sitemap.xml": "blog",
        "page-sitemap.xml": "company-page",
        "article-sitemap.xml": "articles/coverage",
        "corporate-media-sitemap.xml": "corporate-media/item",
        "news-release-sitemap1.xml": "news/release-a",
        "news-release-sitemap2.xml": "news/release-b",
        "webcast-sitemap.xml": "webcasts/event",
        "category-sitemap.xml": "category/uncategorized",
    }
    for child, count in manifest["counts"].items():
        urls = list(representatives.get(child, []))
        for index in range(count - len(urls)):
            urls.append(f"https://{DOMAIN}/{prefixes[child]}-{index}/")
        mapping[f"https://{DOMAIN}/{child}"] = _urlset(urls)
    return manifest, mapping


def test_skeena_fixture_preserves_450_entries_and_child_provenance(tmp_path):
    manifest, mapping = _fixture_mapping()
    entries, errors = discover_sitemap_inventory(
        manifest["source"], DOMAIN, fetcher=FixtureFetcher(mapping)
    )
    assert errors == []
    assert len(entries) == manifest["total"] == 450
    assert len({entry.source_sitemap for entry in entries}) == 8

    db = tmp_path / "pulse.db"
    migrate_up(db)
    with connect_sqlite(db) as con:
        for entry in entries:
            upsert_inventory_url(
                con,
                DOMAIN,
                entry.url,
                source="sitemap",
                source_sitemap=entry.source_sitemap,
                sitemap_lastmod=entry.lastmod,
                sitemap_priority=entry.priority,
            )
        initial = select_initial_inventory(con, DOMAIN, 15)
        uncategorized = con.execute(
            "SELECT eligibility,decision_reason FROM crawl_url_inventory WHERE url=?",
            (f"https://{DOMAIN}/category/uncategorized",),
        ).fetchone()
        news_count = sum(row["classification"] == "news_release" for row in initial)
        core_count = sum(row["classification"] == "core_page" for row in initial)
        initial_urls = {row["url"] for row in initial}

    assert len(initial) == 15
    assert core_count >= 8
    assert 2 <= news_count <= 4
    assert f"https://{DOMAIN}/news/skeena-completes-financing" in initial_urls
    assert f"https://{DOMAIN}/news/skeena-announces-proposed-financing" not in initial_urls
    assert f"https://{DOMAIN}/news/skeena-announces-pricing-of-financing" not in initial_urls
    assert uncategorized["eligibility"] == "excluded"
    assert uncategorized["decision_reason"] == "taxonomy_archive_default"


def test_skeena_parameter_and_www_variants_do_not_multiply_inventory(tmp_path):
    db = tmp_path / "pulse.db"
    migrate_up(db)
    variants = [
        "https://www.skeenagoldsilver.com/blog/?utm_source=x&query-15-page=2&cst=",
        "https://skeenagoldsilver.com/blog/?cst=&query-15-page=2#results",
        "https://skeenagoldsilver.com/blog/?query-15-page=2&cst=",
    ]
    normalized = {normalize_candidate_url(url, DOMAIN) for url in variants}
    assert normalized == {f"https://{DOMAIN}/blog/?cst=&query-15-page=2"}
    with connect_sqlite(db) as con:
        for url in variants:
            upsert_inventory_url(con, DOMAIN, url, source="internal_link")
        rows = con.execute(
            "SELECT url,eligibility,decision_reason FROM crawl_url_inventory WHERE domain=?",
            (DOMAIN,),
        ).fetchall()
    assert len(rows) == 1
    assert rows[0]["eligibility"] == "excluded"
    assert rows[0]["decision_reason"] == "pagination_query"


def test_saved_policy_reclassifies_existing_inventory(tmp_path):
    db = tmp_path / "pulse.db"
    migrate_up(db)
    with connect_sqlite(db) as con:
        included = upsert_inventory_url(con, DOMAIN, f"https://{DOMAIN}/company/", source="sitemap")
        excluded = upsert_inventory_url(con, DOMAIN, f"https://{DOMAIN}/news/release/", source="sitemap")
        update_policy(con, DOMAIN, {"excluded_patterns_json": [r"/news/"]})
        rows = con.execute(
            "SELECT id,eligibility,decision_reason FROM crawl_url_inventory WHERE id IN (?,?) ORDER BY id",
            (included, excluded),
        ).fetchall()
    assert rows[0]["eligibility"] == "eligible"
    assert rows[1]["eligibility"] == "excluded"
    assert rows[1]["decision_reason"] == "domain_excluded_pattern"


def test_explicit_selection_cannot_override_saved_exclusion(tmp_path):
    db = tmp_path / "pulse.db"
    migrate_up(db)
    with connect_sqlite(db) as con:
        update_policy(con, DOMAIN, {"excluded_patterns_json": [r"/private/"]})
        selected = upsert_inventory_url(
            con,
            DOMAIN,
            f"https://{DOMAIN}/private/worker-notes/",
            source="operator",
            operator_selected=True,
        )
        row = con.execute(
            "SELECT eligibility,decision_reason FROM crawl_url_inventory WHERE id=?",
            (selected,),
        ).fetchone()
    assert row["eligibility"] == "excluded"
    assert row["decision_reason"] == "domain_excluded_pattern"


def test_report_page_candidates_prioritize_scope_and_hide_excluded_urls(monkeypatch):
    from crawlers import seo

    monkeypatch.setattr(
        seo,
        "discover_seed_urls",
        lambda _base, _domain: [
            "https://example.com/about/",
            "https://example.com/services/",
            "https://example.com/blocked/",
        ],
    )
    monkeypatch.setattr(
        seo,
        "fetch",
        lambda _url: {"body": b"", "content_type": "text/html"},
    )
    rows = seo.report_page_candidates(
        "https://example.com",
        "example.com",
        selected_count=2,
        priority_urls=["https://example.com/services/"],
        excluded_patterns=[r"/blocked/"],
    )
    selected = {row["url"] for row in rows if row["selected"]}
    assert len(selected) == 2
    assert "https://example.com/services/" in selected
    assert all("/blocked/" not in row["url"] for row in rows)


def test_report_page_candidates_deduplicate_trailing_slash_variants(monkeypatch):
    from crawlers import seo

    monkeypatch.setattr(
        seo,
        "discover_seed_urls",
        lambda _base, _domain: [
            "https://example.com/about",
            "https://example.com/about/",
            "https://example.com/about/?lang=en",
        ],
    )
    monkeypatch.setattr(
        seo,
        "fetch",
        lambda _url: {
            "body": b'<html><a href="/about/">About</a></html>',
            "content_type": "text/html",
        },
    )
    rows = seo.report_page_candidates("https://example.com", "example.com", selected_count=10)
    about_paths = [row["path"] for row in rows if row["path"].startswith("/about")]
    assert about_paths.count("/about") == 1
    assert about_paths.count("/about?lang=en") == 1


def test_report_page_candidates_exclude_non_html_document_urls(monkeypatch):
    from crawlers import seo

    monkeypatch.setattr(
        seo,
        "discover_seed_urls",
        lambda _base, _domain: [
            "https://example.com/about/",
            "https://example.com/system-initialization-specification-code.txt",
            "https://example.com/handbook.pdf",
        ],
    )
    monkeypatch.setattr(
        seo,
        "fetch",
        lambda _url: {
            "body": b'<html><a href="/about/">About</a><a href="/notes.txt">Notes</a></html>',
            "content_type": "text/html",
        },
    )

    rows = seo.report_page_candidates("https://example.com", "example.com", selected_count=10)
    urls = {row["url"] for row in rows}
    assert "https://example.com/about" in urls
    assert not any(url.lower().endswith((".txt", ".pdf")) for url in urls)


def test_saved_robots_policy_is_authoritative(tmp_path):
    db = tmp_path / "pulse.db"
    migrate_up(db)
    with connect_sqlite(db) as con:
        disabled = update_policy(con, DOMAIN, {"obey_robots": False})
        enabled = update_policy(con, DOMAIN, {"obey_robots": True})
        con.commit()
    assert disabled["obey_robots"] == 0
    assert enabled["obey_robots"] == 1


def test_parser_excludes_navigation_and_hidden_template_text():
    parser = PageParser()
    parser.feed(
        "<html><head><title>Page title</title></head><body>"
        "<nav>navigation repeated words</nav><main>Editorial evidence remains</main>"
        "<div hidden>hidden template copy</div><footer>footer copy</footer></body></html>"
    )
    parsed = parser.result()
    assert "Editorial evidence remains" in parsed["visible_text"]
    assert "navigation repeated words" not in parsed["visible_text"]
    assert "hidden template copy" not in parsed["visible_text"]
    assert "footer copy" not in parsed["visible_text"]


def test_parser_preserves_link_labels_including_image_alt():
    parser = PageParser()
    parser.feed('<a href="/about"><strong>About</strong> us</a><a href="/logo"><img src="x.png" alt="Company home" width="100" height="80" loading="lazy" srcset="x-2.png 2x"></a><a href="/empty"><svg></svg></a>')
    links = parser.result()["links"]
    assert [link["label"] for link in links] == ["About us", "Company home", ""]
    assert parser.result()["images"][0] == {
        "src": "x.png", "alt": "Company home", "width": "100", "height": "80",
        "srcset": "x-2.png 2x", "loading": "lazy",
    }


def test_initial_crawl_is_bounded_and_leaves_background_inventory(tmp_path, monkeypatch):
    from crawlers import seo

    db = tmp_path / "pulse.db"
    migrate_up(db)
    with connect_sqlite(db) as con:
        run_id = con.execute(
            """
            INSERT INTO crawl_run(domain,base_url,status,page_cap,delay_ms,obey_robots,crawl_mode)
            VALUES (?,?, 'queued',2,0,1,'initial')
            """,
            (DOMAIN, f"https://{DOMAIN}"),
        ).lastrowid
        con.commit()

    entries = [
        SitemapEntry(f"https://{DOMAIN}/company-page-{index}", f"https://{DOMAIN}/page-sitemap.xml")
        for index in range(5)
    ]
    monkeypatch.setattr(
        seo,
        "discover_domain_sitemap_inventory",
        lambda *_args, **_kwargs: (entries, f"https://{DOMAIN}/sitemap_index.xml", []),
    )
    monkeypatch.setattr(seo, "build_robot_parser", lambda _url: (None, f"https://{DOMAIN}/robots.txt", None))
    monkeypatch.setattr(
        seo,
        "fetch",
        lambda url, **_kwargs: {
            "ok": True,
            "status": 200,
            "final_url": url,
            "content_type": "text/html",
            "content_length": 100,
            "elapsed_ms": 1,
            "headers": {},
            "body": b"<html><head><title>Evidence page</title></head><body><h1>Evidence</h1><p>Useful company evidence.</p></body></html>",
            "error": None,
        },
    )

    status = seo.crawl_worker(
        run_id,
        DOMAIN,
        f"https://{DOMAIN}",
        2,
        0,
        True,
        lambda: connect_sqlite(db),
        crawl_mode="initial",
    )
    assert status == "completed"
    with connect_sqlite(db, readonly=True) as con:
        run = con.execute("SELECT * FROM crawl_run WHERE id=?", (run_id,)).fetchone()
        inventory = con.execute(
            "SELECT COUNT(*) AS n FROM crawl_url_inventory WHERE domain=?", (DOMAIN,)
        ).fetchone()["n"]
        frontier = con.execute(
            "SELECT COUNT(*) AS n FROM crawl_frontier WHERE crawl_run_id=?", (run_id,)
        ).fetchone()["n"]
    assert inventory == 6  # homepage plus five sitemap entries
    assert frontier == 2
    assert run["pages_crawled"] == 2
    assert run["pages_remaining"] == 4
