# -*- coding: utf-8 -*-
"""开关口径单一事实来源：switch_on(value) -> bool。"""
from __future__ import annotations

import math

__all__ = ["switch_on"]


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
