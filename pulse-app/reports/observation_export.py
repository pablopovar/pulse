"""Compatibility import for the separated entity implementation."""
import sys
from entities.evidence_visualization import export as _implementation
sys.modules[__name__] = _implementation
