# -*- coding: utf-8 -*-
"""开关口径单一事实来源：switch_on(value) -> bool。"""
from __future__ import annotations

import math

SWITCH_PATH_REUSE = "path_reuse_enabled"
SWITCH_NODE_CREATION = "node_creation_enabled"
SWITCH_PATH_COMPRESS = "path_compress_enabled"
SWITCH_ATTRIBUTION_SHADOW = "attribution_shadow"

SWITCH_KEYS = (
    SWITCH_PATH_REUSE,
    SWITCH_NODE_CREATION,
    SWITCH_PATH_COMPRESS,
    SWITCH_ATTRIBUTION_SHADOW,
)

__all__ = [
    "switch_on",
    "SWITCH_PATH_REUSE",
    "SWITCH_NODE_CREATION",
    "SWITCH_PATH_COMPRESS",
    "SWITCH_ATTRIBUTION_SHADOW",
    "SWITCH_KEYS",
]


def switch_on(value) -> bool:
    if isinstance(value, bool):
        return value
    try:
        x = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    if math.isnan(x) or not (0.0 <= x <= 1.0):
        return False
    return x >= 0.5
