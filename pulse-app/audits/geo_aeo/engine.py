"""Compatibility facade for crawler capture and interpretation evaluation."""
from entities.crawler.page_capture import (
    _accessible_link_label, capture_page, normalize_url,
)
from entities.interpretation.geo_engine import (
    build_report, evaluate, summarize,
)
