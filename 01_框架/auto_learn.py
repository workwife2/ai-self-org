# -*- coding: utf-8 -*-
"""自动学习与自动采用控制层：一次性总开关 + 有效判定函数。"""
from __future__ import annotations

from switch_gate import switch_on

AUTO_LEARN_KEY = "auto_learn_enabled"

__all__ = [
    "AUTO_LEARN_KEY",
    "auto_learn_on",
    "effective_on",
    "effective_learning_write",
    "AutoLearnMixin",
]


def auto_learn_on(store) -> bool:
    try:
        return switch_on(store.get_param(AUTO_LEARN_KEY))
    except Exception:
        return False


def effective_on(store, key: str) -> bool:
    return switch_on(store.get_param(key)) or auto_learn_on(store)


def effective_learning_write(store, allow_flag: bool) -> bool:
    return bool(allow_flag) or auto_learn_on(store)


class AutoLearnMixin:
    def set_auto_learn(self, enabled: bool = False) -> dict:
        if not isinstance(enabled, bool):
            raise ValueError("enabled 必须是 bool")
        self.set_param(AUTO_LEARN_KEY, 1.0 if enabled else 0.0)
        return {"ok": True, "auto_learn_enabled": enabled, "switches_untouched": True}
