"""Compatibility import for the separated entity implementation."""
import sys
from entities.interpretation import cross_model as _implementation
sys.modules[__name__] = _implementation
