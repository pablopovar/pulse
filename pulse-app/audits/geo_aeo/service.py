"""Compatibility import for the separated interpretation entity."""
import sys
from entities.interpretation import geo_service as _implementation
sys.modules[__name__] = _implementation
