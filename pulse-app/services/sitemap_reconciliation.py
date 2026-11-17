"""Compatibility import for the separated crawler entity."""
import sys
from entities.crawler import sitemap_reconciliation as _implementation
sys.modules[__name__] = _implementation
