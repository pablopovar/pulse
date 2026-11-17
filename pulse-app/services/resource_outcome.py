"""Compatibility import for the separated crawler entity."""
import sys
from entities.crawler import resource_outcome as _implementation
sys.modules[__name__] = _implementation
