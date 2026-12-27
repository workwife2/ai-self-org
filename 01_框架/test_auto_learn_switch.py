# -*- coding: utf-8 -*-
"""票 06A：自动学习与自动采用控制层 · 接口红（只断言接口存在性）。

红阶段（HEAD 3d8c67f）：
  - Store 上没有 set_auto_learn
  - CLI 没有 auto-learn 子命令（退出码非 0）
本文件只做接口红，不得混入行为红；顶层不得 import auto_learn。
"""
from __future__ import annotations

import inspect
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import pheromone_engine as pe  # noqa: E402

PASS, FAIL = [], []
TMP = ""


def check(name, cond, detail=""):
    ok = bool(cond)
    line = ("PASS " if ok else "FAIL ") + name + ((" | " + str(detail)) if detail else "")
    print(line)
    (PASS if ok else FAIL).append(name)
    return ok


def brief(value):
    try:
        return json.dumps(value, ensure_ascii=False, default=str)[:300]
    except Exception:
        return str(value)[:300]


def new_db(name):
    d = Path(TMP) / name
    d.mkdir(parents=True, exist_ok=True)
    return d / "workspace.db"


def run_cli(db, *args):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-B", str(HERE / "pheromone_engine.py"), "--db", str(db), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90, env=env)


def params_of(db):
    conn = sqlite3.connect(str(db))
    try:
        return {r[0]: r[1] for r in conn.execute("SELECT k, v FROM params").fetchall()}
    finally:
        conn.close()


def g_interface():
    out = []
    db = new_db("switch_interface")
    st = pe.Store(str(db))
    try:
        out.append((
            "I1 Store 上有 set_auto_learn 方法",
            hasattr(st, "set_auto_learn"),
            "hasattr=%s" % hasattr(st, "set_auto_learn"),
        ))
        fn = getattr(st, "set_auto_learn", None)
        if fn is not None:
            try:
                sig = inspect.signature(fn)
                out.append((
                    "I2 set_auto_learn 签名含 enabled 参数且默认 False",
                    "enabled" in sig.parameters and sig.parameters["enabled"].default is False,
                    "sig=%s" % sig,
                ))
            except (TypeError, ValueError) as exc:
                out.append(("I2 set_auto_learn 签名可读", False, "%s: %s" % (type(exc).__name__, exc)))
        else:
            out.append(("I2 set_auto_learn 签名含 enabled 参数且默认 False", False, "方法不存在"))
    finally:
        st.close()
    return out


def g_cli():
    out = []
    db = new_db("switch_cli")
    pe.Store(str(db)).close()
    before = params_of(db)
    r_on = run_cli(db, "auto-learn", "--on")
    after = params_of(db)
    out.append((
        "I3 CLI `auto-learn --on` 存在且退出码 0，params.auto_learn_enabled 变为开",
        r_on.returncode == 0 and "auto_learn_enabled" in after,
        "rc=%s stdout=%s stderr=%s params_has_key=%s" % (
            r_on.returncode, (r_on.stdout or "").strip()[-160:],
            (r_on.stderr or "").strip()[-200:], "auto_learn_enabled" in after),
    ))
    r_off = run_cli(db, "auto-learn", "--off")
    out.append((
        "I4 CLI `auto-learn --off` 存在且退出码 0",
        r_off.returncode == 0,
        "rc=%s stderr=%s" % (r_off.returncode, (r_off.stderr or "").strip()[-200:]),
    ))
    r_both = run_cli(db, "auto-learn", "--on", "--off")
    out.append((
        "I5 CLI `auto-learn --on --off` 同给报错退出非 0",
        r_both.returncode != 0,
        "rc=%s" % r_both.returncode,
    ))
    out.append((
        "I6 CLI 未把四旧开关写进 params（只写 auto_learn_enabled）",
        all(k not in after for k in ("path_reuse_enabled", "node_creation_enabled",
                                     "path_compress_enabled", "attribution_shadow"))
        or all(after.get(k) == before.get(k) for k in (
            "path_reuse_enabled", "node_creation_enabled",
            "path_compress_enabled", "attribution_shadow")),
        "before=%s after=%s" % (brief(before), brief(after)),
    ))
    return out


def main():
    global TMP
    TMP = tempfile.mkdtemp(prefix="auto_learn_switch_")
    try:
        for fn in (g_interface, g_cli):
            try:
                results = fn()
            except Exception as exc:
                results = [("%s 执行异常" % fn.__name__, False,
                            "%s: %s" % (type(exc).__name__, str(exc)[:300]))]
            for name, ok, detail in results:
                check(name, ok, detail)
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    failed = len(FAIL)
    print("通过 %d 项 / 失败 %d 项" % (len(PASS), failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
