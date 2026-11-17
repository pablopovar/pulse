"""Compatibility import for the separated AI observations entity."""
import sys
from entities.ai_observations import source as _implementation
sys.modules[__name__] = _implementation
