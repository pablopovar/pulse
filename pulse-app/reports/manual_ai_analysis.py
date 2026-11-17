"""Compatibility import for the separated interpretation entity."""
import sys
from entities.interpretation import manual_ai_analysis as _implementation
sys.modules[__name__] = _implementation
