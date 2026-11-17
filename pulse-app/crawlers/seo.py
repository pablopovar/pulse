"""Compatibility import for the separated crawler entity."""
import sys
from entities.crawler import seo as _implementation
sys.modules[__name__] = _implementation
