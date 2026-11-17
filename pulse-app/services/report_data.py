"""Compatibility import for the separated entity implementation."""
import sys
from entities.evidence_visualization import data as _implementation
sys.modules[__name__] = _implementation
