"""Compatibility API for the AI checkout scenarios."""

from .checkout import (
    AI_SUBMISSION as SUBMISSION,
    CRITERIA,
    PREVIEW,
    checkout_context,
    observations,
    validate_settings,
)


SCENARIOS = {PREVIEW, SUBMISSION}
