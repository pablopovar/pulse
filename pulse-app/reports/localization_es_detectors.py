"""Compatibility import for the separated entity implementation."""
import sys
from entities.evidence_visualization import localization_es_detectors as _implementation
sys.modules[__name__] = _implementation
