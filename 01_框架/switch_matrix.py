from __future__ import annotations

from switch_gate import (SWITCH_ATTRIBUTION_SHADOW, SWITCH_KEYS,
                         SWITCH_NODE_CREATION, SWITCH_PATH_COMPRESS,
                         SWITCH_PATH_REUSE)

__all__ = ["MASK_COUNT", "COMBO_PREFIX", "ensure_mask", "combo_name",
           "flags_for_mask", "before_expect", "after_expect", "matrix"]

MASK_COUNT = 1 << len(SWITCH_KEYS)
COMBO_PREFIX = "C"

_BEFORE_BITS = (SWITCH_PATH_REUSE, SWITCH_PATH_COMPRESS)
_AFTER_BITS = (SWITCH_NODE_CREATION, SWITCH_ATTRIBUTION_SHADOW)


def ensure_mask(mask: int) -> int:
    if isinstance(mask, bool) or not isinstance(mask, int):
        raise ValueError("mask 必须是整数，收到 %r" % (mask,))
    if mask < 0 or mask >= MASK_COUNT:
        raise ValueError("mask 越界 %r，合法范围 0..%d" % (mask, MASK_COUNT - 1))
    return mask


def combo_name(mask: int) -> str:
    return "%s%d" % (COMBO_PREFIX, ensure_mask(mask))


def flags_for_mask(mask: int) -> dict:
    m = ensure_mask(mask)
    return {key: bool((m >> i) & 1) for i, key in enumerate(SWITCH_KEYS)}


def before_expect(flags: dict) -> dict:
    on = any(bool(flags.get(k)) for k in _BEFORE_BITS)
    return {"skipped": None if on else "switches_off",
            "task_card": on,
            "reuse": bool(flags.get(SWITCH_PATH_REUSE)),
            "compress": bool(flags.get(SWITCH_PATH_COMPRESS))}


def after_expect(flags: dict) -> dict:
    on = any(bool(flags.get(k)) for k in _AFTER_BITS)
    return {"skipped": None if on else "switches_off",
            "attribution": bool(flags.get(SWITCH_ATTRIBUTION_SHADOW)),
            "candidate": bool(flags.get(SWITCH_NODE_CREATION))}


def matrix() -> list:
    rows = []
    for m in range(MASK_COUNT):
        flags = flags_for_mask(m)
        rows.append({"mask": m, "combo": combo_name(m), "flags": flags,
                     "before": before_expect(flags), "after": after_expect(flags)})
    return rows
