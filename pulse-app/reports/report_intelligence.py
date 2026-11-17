"""Compatibility import for the separated interpretation entity."""
import sys
from entities.interpretation import report_intelligence as _implementation
sys.modules[__name__] = _implementation
