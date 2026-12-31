"""
The thresholds below which results are not written to the output tables
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from temoa.core.config import TemoaConfig

OUTPUT_THRESHOLD_DEFAULTS = {
    'capacity': 1e-3,
    'activity': 1e-3,
    'emission': 1e-3,
    'cost': 1e-2,
}


def _validate_threshold(
    threshold_name: str,
    threshold_value: float | int | None,
) -> float | None:
    """Validate output threshold inputs and normalize to float."""
    if threshold_value is None:
        return None
    numeric_value = float(threshold_value)
    if not math.isfinite(numeric_value):
        raise ValueError(f'Output threshold "{threshold_name}" must be finite')
    if numeric_value < 0:
        raise ValueError(f'Output threshold "{threshold_name}" must be non-negative')
    return numeric_value


def resolve_output_threshold(config: TemoaConfig, threshold_type: str) -> float:
    """Resolve threshold: TOML config if set, else hardcoded default."""
    if threshold_type not in OUTPUT_THRESHOLD_DEFAULTS:
        raise ValueError(f'Unknown output threshold type: {threshold_type}')

    toml_key = f'output_threshold_{threshold_type}'
    toml_value = _validate_threshold(toml_key, getattr(config, toml_key, None))
    if toml_value is not None:
        return toml_value

    return OUTPUT_THRESHOLD_DEFAULTS[threshold_type]
