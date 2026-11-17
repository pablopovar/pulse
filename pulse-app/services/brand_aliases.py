"""Compatibility import for the separated AI observations entity."""
import sys
from entities.ai_observations import brand_attribution as _implementation
sys.modules[__name__] = _implementation
