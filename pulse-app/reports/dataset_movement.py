"""Compatibility import for the separated entity implementation."""
import sys
from entities.evidence_visualization import dataset_movement as _implementation
sys.modules[__name__] = _implementation
