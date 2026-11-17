"""On-demand collection of technical site evidence."""

from entities.crawler.execution import run_background_crawl, run_crawl
from entities.crawler.page_capture import capture_page

__all__ = ["capture_page", "run_background_crawl", "run_crawl"]
