"""Compatibility import for the separated entity implementation."""
import sys
from entities.ai_observations import question_governance as _implementation
sys.modules[__name__] = _implementation
