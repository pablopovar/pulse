"""Compatibility import for the separated entity implementation."""
import sys
from entities.evidence_visualization import full_pdf as _implementation
sys.modules[__name__] = _implementation
