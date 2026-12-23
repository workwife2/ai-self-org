# -*- coding: utf-8 -*-
"""schema_migrate 守卫契约：独立可导入、兼容导出、Store 私有方法边界、异常类名与文案。"""
import hashlib
import inspect
import io
import json
import os
import re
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

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pheromone_engine as m
import schema_migrate as sm

PASS, FAIL = [], []
NEW_COLS = ("evidence", "duration_ms", "fix_count", "risk_flag")
MOVED = ("_has_table", "_upgrade_v11", "_backup_before_upgrade", "_migrate_v11", "_migrate")
KEPT = ("_abort_open", "_json_str_list", "_terminal_tool_call")
COMPAT = ("SCHEMA", "SCHEMA_VERSION", "V11_TABLES", "V11_STEP_COLS",
          "V11_TASK_CARDS_DDL", "V11_TASK_CARD_RUNS_DDL",
          "V11_TASK_CARD_RUNS_INDEX", "BACKUP_TABLES", "MIGRATIONS")
REASON_FUTURE = "库 schema v13 高于本程序支持的 v12"
REASON_HALF = "库标为 v12 但表/列不全（半升级），拒绝打开"


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def backups_of(db):
    d = Path(db).parent
    return sorted(p.name for p in d.glob(Path(db).name + ".bak-*"))


def cols_of(conn, table):
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def tables_of(conn):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}


def open_like_store(db):
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def make_v10(db):
    st = m.Store(db)
    st.close()
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("DROP TABLE IF EXISTS task_card_runs")
        conn.execute("DROP TABLE IF EXISTS task_cards")
        conn.execute("DROP TABLE IF EXISTS attribution_ledger")
        have = set(cols_of(conn, "run_steps"))
        for c in NEW_COLS:
            if c in have:
                conn.execute(f"ALTER TABLE run_steps DROP COLUMN {c}")
        conn.execute("PRAGMA user_version=10")
        conn.commit()
    finally:
        conn.close()


def raises_call(fn):
    try:
        fn()
    except Exception as exc:
        return type(exc).__name__, str(exc)
    return None, ""


def main():
    tmp = tempfile.mkdtemp(prefix="schema_migrate_contract_")
    try:
        code = (
            "import sys, json\n"
            f"sys.path.insert(0, {HERE!r})\n"
            "import schema_migrate\n"
            "print(json.dumps(sorted(k for k in sys.modules if k.startswith('pheromone'))))\n"
        )
        r = subprocess.run([sys.executable, "-c", code], capture_output=True,
                           text=True, cwd=HERE, timeout=60)
        loaded = None
        try:
            loaded = json.loads(r.stdout.strip().splitlines()[-1])
        except Exception:
            loaded = None
        check("T1 独立子进程 import schema_migrate 时未加载 pheromone_engine",
              r.returncode == 0 and loaded == [],
              f"rc={r.returncode} loaded={loaded}")

        src = io.open(sm.__file__, encoding="utf-8").read()
        imports = sorted(l.strip() for l in src.splitlines()
                         if l.startswith(("import ", "from ")))
        want_imports = sorted(["from __future__ import annotations",
                               "import sqlite3",
                               "from datetime import datetime",
                               "from pathlib import Path"])
        sig = list(inspect.signature(sm.ensure_schema).parameters)
        check("T2 独立模块自洽：无 Store、只引入标准库、签名与异常基类正确",
              callable(sm.ensure_schema) and sig == ["conn", "path"]
              and issubclass(sm.SchemaError, RuntimeError)
              and sm.SCHEMA_VERSION == 12 and not hasattr(sm, "Store")
              and imports == want_imports,
              f"sig={sig} imports={imports}")

        same = [n for n in COMPAT
                if hasattr(m, n) and getattr(m, n) is getattr(sm, n)]
        funcs = (m.SchemaError is sm.SchemaError and m.ensure_schema is sm.ensure_schema
                 and getattr(m.ensure_schema, "__module__", "") == "schema_migrate")
        check("T3 九个 schema 常量与 SchemaError/ensure_schema 在引擎侧是同一对象",
              len(same) == len(COMPAT) and funcs,
              f"same={len(same)}/{len(COMPAT)} funcs={funcs}")

        store_cls = m.Store
        priv = sorted(n for n in vars(store_cls)
                      if n.startswith("_") and not n.startswith("__"))
        pub = sorted(n for n in vars(store_cls)
                     if callable(getattr(store_cls, n)) and not n.startswith("_"))
        init_src = inspect.getsource(store_cls.__init__)
        engine_src = io.open(m.__file__, encoding="utf-8").read()
        defs_left = [n for n in MOVED if f"    def {n}(" in engine_src]
        check("T4 Store 私有方法只剩 3 个守住的、公开方法 58 个、模块内已无 5 个被移走函数",
              sorted(priv) == sorted(KEPT) and len(pub) == 58 and defs_left == []
              and "ensure_schema(self.conn, self.path)" in init_src
              and "except SchemaError as exc:" in init_src,
              f"priv={priv} pub={len(pub)} defs_left={defs_left}")

        d5 = os.path.join(tmp, "upgrade")
        os.makedirs(d5)
        db5 = os.path.join(d5, "old.db")
        make_v10(db5)
        conn = open_like_store(db5)
        try:
            before_cols = cols_of(conn, "run_steps")
            sm.ensure_schema(conn, Path(db5))
            after_ver = conn.execute("PRAGMA user_version").fetchone()[0]
            after_cols = cols_of(conn, "run_steps")
            tabs = tables_of(conn)
            integ = conn.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            conn.close()
        baks = backups_of(db5)
        bak_ok = False
        if len(baks) == 1:
            bc = sqlite3.connect(str(Path(d5) / baks[0]))
            try:
                bak_ok = (bc.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                          and bc.execute("PRAGMA user_version").fetchone()[0] == 10)
            finally:
                bc.close()
        check("T5 v10 旧库经 ensure_schema 升到 v12，建备份且备份完整可检",
              len(before_cols) == 10 and after_ver == 12 and len(after_cols) == 14
              and {"task_cards", "task_card_runs", "attribution_ledger"} <= tabs and integ == "ok"
              and len(baks) == 1 and bool(re.search(r"\.bak-v10-\d{8}-\d{6}-\d{6}$", baks[0]))
              and bak_ok,
              f"ver={after_ver} cols={len(after_cols)} baks={len(baks)}")

        conn = open_like_store(db5)
        try:
            sm.ensure_schema(conn, Path(db5))
            conn.execute("PRAGMA user_version")
            ver2 = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
        check("T6 已是 v12 再调 ensure_schema 幂等、不新增备份",
              ver2 == 12 and backups_of(db5) == baks,
              f"ver={ver2} baks={len(backups_of(db5))}")

        d7 = os.path.join(tmp, "reject")
        os.makedirs(d7)
        db_v12 = os.path.join(d7, "future.db")
        st = m.Store(db_v12)
        st.close()
        c = sqlite3.connect(db_v12)
        c.execute("PRAGMA user_version=13")
        c.commit()
        c.close()
        h12 = sha(db_v12)
        c = open_like_store(db_v12)
        try:
            k1, msg1 = raises_call(lambda: sm.ensure_schema(c, Path(db_v12)))
        finally:
            c.close()

        db_half = os.path.join(d7, "half.db")
        st = m.Store(db_half)
        st.close()
        c = sqlite3.connect(db_half)
        c.execute("DROP TABLE task_card_runs")
        c.commit()
        c.close()
        hh = sha(db_half)
        c = open_like_store(db_half)
        try:
            k2, msg2 = raises_call(lambda: sm.ensure_schema(c, Path(db_half)))
        finally:
            c.close()

        check("T7 未来版本与半升级直接抛 SchemaError、reason 逐字正确、不生成备份不改库字节",
              k1 == "SchemaError" and msg1 == REASON_FUTURE
              and k2 == "SchemaError" and msg2 == REASON_HALF
              and sha(db_v12) == h12 and sha(db_half) == hh
              and backups_of(db_v12) == [] and backups_of(db_half) == [],
              f"k1={k1}({msg1}) k2={k2}({msg2})")

        k3, m3 = raises_call(lambda: m.Store(db_v12))
        k4, m4 = raises_call(lambda: m.Store(db_half))
        want3 = f"数据库无法使用：{REASON_FUTURE}（路径：{Path(db_v12)}）"
        want4 = f"数据库无法使用：{REASON_HALF}（路径：{Path(db_half)}）"
        check("T8 Store 同两例仍抛 DBError，报错文案与旧格式逐字一致",
              k3 == "DBError" and m3 == want3 and k4 == "DBError" and m4 == want4
              and backups_of(db_v12) == [] and backups_of(db_half) == [],
              f"k3={k3} m3={m3} k4={k4} m4={m4}")

        total = len(PASS) + len(FAIL)
        print(f"--- 共 {total} 项：通过 {len(PASS)}，失败 {len(FAIL)}")
        if FAIL:
            print("失败项：")
            for nm in FAIL:
                print(f"  - {nm}")
            return 1
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
