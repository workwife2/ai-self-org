# -*- coding: utf-8 -*-
"""attribution_ledger 拆分守卫契约（A 方向）：独立可导入、兼容导出、Store 薄壳、影子账本口径。"""
import inspect
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pheromone_engine as m

try:
    import attribution_ledger as al
    AL_ERR = ""
except Exception as exc:
    al = None
    AL_ERR = f"{type(exc).__name__}: {exc}"

PASS, FAIL = [], []
PRIV = ("_attr_evidence_tokens", "_attr_steps", "_attr_reject_event", "_attr_active_id",
        "_attr_next_revision", "_attr_state_credit", "_attr_validate_evidence",
        "_attr_validate", "_attr_insert")
PUB = ("set_shadow", "record", "record_unused", "undo", "list_rows", "summary")
CONSTS = ("SCOPE_SHADOW", "RUN_VERIFIED_BY", "RUN_STEP_VALIDATIONS",
          "ATTRIBUTION_POLICY", "ATTRIBUTION_STATES")
WANT_IMPORTS = sorted(["from __future__ import annotations", "from auto_learn import effective_on", "from switch_gate import SWITCH_ATTRIBUTION_SHADOW, switch_on",
                       "import json", "import re", "import sqlite3", "import time"])
WANT_SCOPES = ("user", "implicit", "pick", "tool", "autolog", "mcp", "synthetic",
               "unspecified", "run_outcome", "shadow")
SIGS = {
    "set_attribution_shadow": "(self, enabled: 'bool') -> 'None'",
    "record_attribution": ("(self, run_id, node_id, local_outcome, verified_by, "
                           "evidence=None, step_id=None, policy='used_only_v1', "
                           "cost_ms=None, cost_tool_calls=None) -> 'dict'"),
    "record_unused_attribution": "(self, run_id, node_id, policy='used_only_v1') -> 'dict'",
    "undo_attribution": "(self, ledger_id, source_event_id=None) -> 'dict'",
    "list_attribution": "(self, run_id=None, include_voided: 'bool' = False) -> 'list'",
    "attribution_summary": "(self, run_id=None) -> 'dict'",
}
TMP = ""


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))


def open_store(sub):
    d = os.path.join(TMP, sub)
    os.makedirs(d, exist_ok=True)
    return m.Store(os.path.join(d, "attr.db"))


def seed(st, n=3, step_nodes=None):
    ns = [st.add_node("节点%d" % i, "触发%d" % i, "正文%d" % i, "echo") for i in range(1, n + 1)]
    run = st.log_run("查一", ns, [round(0.9 - 0.05 * i, 2) for i in range(n)], n, 0.0, False)
    call = st.log_tool_call(run, ns[0], "echo", True, "ok", status="success")
    picked = ns if step_nodes is None else ns[:step_nodes]
    step = st.add_run_step(run, 1, node_ids=picked, tool_call_ids=[call], validation="success")
    return {"nodes": ns, "run": run, "call": call, "step": step}


def err_of(fn):
    try:
        fn()
    except Exception as exc:
        return type(exc).__name__, str(exc)
    return None, ""


def recorded_event_id(st, ledger_id):
    rows = st.conn.execute(
        "SELECT id, detail FROM events WHERE kind='attribution_recorded' ORDER BY id").fetchall()
    for r in reversed(rows):
        if f'"ledger_id":{ledger_id},' in (r["detail"] or ""):
            return int(r["id"])
    return None


def rows_of(st):
    return [dict(r) for r in st.conn.execute(
        "SELECT * FROM attribution_ledger ORDER BY id").fetchall()]


def main():
    global TMP
    TMP = tempfile.mkdtemp(prefix="attribution_ledger_contract_")
    try:
        code = ("import sys, json\n"
                f"sys.path.insert(0, {HERE!r})\n"
                "import attribution_ledger\n"
                "print(json.dumps(sorted(k for k in sys.modules if k.startswith('pheromone'))))\n")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True,
                           text=True, cwd=HERE, timeout=60)
        loaded = None
        try:
            loaded = json.loads(r.stdout.strip().splitlines()[-1])
        except Exception:
            loaded = None
        check("G1 独立子进程 import attribution_ledger 成功且不加载 pheromone_engine",
              r.returncode == 0 and loaded == [],
              f"rc={r.returncode} loaded={loaded} err={(r.stderr or '').strip()[-120:]}")

        al_src = io.open(al.__file__, encoding="utf-8").read() if al is not None else ""
        imports = sorted(l.strip() for l in al_src.splitlines()
                         if l.startswith(("import ", "from ")))
        g2 = (al is not None and imports == WANT_IMPORTS
              and "pheromone_engine" not in al_src and "schema_migrate" not in al_src
              and all(t not in al_src for t in ("CREATE TABLE", "CREATE INDEX", "PRAGMA"))
              and all(("def %s(" % n) in al_src for n in PRIV)
              and all(callable(getattr(al, n, None)) for n in PUB)
              and all(hasattr(al, n) for n in CONSTS)
              and not hasattr(al, "Store"))
        check("G2 模块自洽：只引标准库 5 行+叶子模块 switch_gate 1 行、不引引擎/schema 与 DDL、9 私有+6 公开+5 常量齐全",
              g2, f"imports={imports if al is not None else AL_ERR}")

        engine_src = io.open(m.__file__, encoding="utf-8").read()
        left = [n for n in PRIV if hasattr(m, n)]
        check("G3 engine 已 import attribution_ledger、源码无 def _attr_、9 个旧私有函数不在 engine",
              "import attribution_ledger" in engine_src and "def _attr_" not in engine_src
              and left == [] and getattr(m, "_attr_validate", None) is None,
              f"left={left}")

        same = al is not None and all(getattr(m, n) is getattr(al, n) for n in CONSTS)
        check("G4 兼容导出：5 常量与 attribution_ledger 同一对象；SCOPES 仍是原 10 项元组",
              same and isinstance(m.SCOPES, tuple) and len(m.SCOPES) == 10
              and m.SCOPES == WANT_SCOPES,
              f"same={same} scopes_ok={m.SCOPES == WANT_SCOPES}")

        bad, shell_bad = [], []
        for n, want in SIGS.items():
            fn = getattr(m.Store, n, None)
            got = str(inspect.signature(fn)) if callable(fn) else "MISSING"
            if got != want:
                bad.append((n, got))
            try:
                src = inspect.getsource(fn)
            except Exception:
                src = ""
            if ("attribution_ledger." not in src
                    or any(t in src for t in ("INSERT", "UPDATE", "SELECT"))):
                shell_bad.append(n)
        mod_ok = all(getattr(getattr(m.Store, n), "__module__", "") == "pheromone_engine"
                     for n in SIGS)
        check("G5 Store 6 方法签名与基线快照逐字一致、__module__ 不变、方法体只转发 attribution_ledger",
              not bad and mod_ok and not shell_bad,
              f"bad={bad} mod_ok={mod_ok} shell_bad={shell_bad}")

        st = open_store("g6")
        try:
            before = st.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            out = [st.record_attribution(1, 1, "success", "tool", evidence="run_step:1"),
                   st.record_unused_attribution(1, 1),
                   st.undo_attribution(1)]
            led = st.conn.execute("SELECT COUNT(*) FROM attribution_ledger").fetchone()[0]
            ev = st.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        finally:
            st.close()
        check("G6 影子默认关：三写接口都回 shadow_off、账本 0 行、事件 0 新增",
              out == [{"status": "shadow_off"}] * 3 and led == 0 and ev == before,
              f"out={out} ledger={led} events={before}->{ev}")

        st = open_store("g7")
        try:
            st.set_attribution_shadow(True)
            s = seed(st, n=4, step_nodes=3)
            ns, run, step = s["nodes"], s["run"], s["step"]
            ev_step = "run_step:%d" % step
            st.record_attribution(run, ns[0], "success", "tool", evidence=ev_step, step_id=step)
            st.record_attribution(run, ns[1], "partial", "tool", evidence=ev_step, step_id=step)
            st.record_attribution(run, ns[2], "failed", "tool", evidence=ev_step, step_id=step)
            st.record_attribution(run, ns[0], "unknown", "none", step_id=None)
            st.record_unused_attribution(run, ns[3])
            rows = rows_of(st)
        finally:
            st.close()
        got7 = [(r["state"], float(r["candidate_credit"]), r["credit_reason"], int(r["applied"]))
                for r in rows]
        want7 = [("used", 1.0, "used_only_v1:used+success", 0),
                 ("used", 0.0, "used_only_v1:used+partial", 0),
                 ("failed", 0.0, "used_only_v1:failed", 0),
                 ("unknown", 0.0, "used_only_v1:unknown", 0),
                 ("unused", 0.0, "used_only_v1:rider", 0)]
        check("G7 applied 恒 0；只有 used+success 记 1.0；五条 credit_reason 逐字",
              got7 == want7, f"got={got7}")

        st = open_store("g8")
        try:
            st.set_attribution_shadow(True)
            s = seed(st)
            ns, run, step = s["nodes"], s["run"], s["step"]
            ev_step = "run_step:%d" % step
            e1 = err_of(lambda: st.record_attribution(run, ns[0], "success", "tool",
                                                       evidence="", step_id=step))
            e2 = err_of(lambda: st.record_attribution(run, ns[0], "success", "tool",
                                                       evidence=ev_step, step_id=step,
                                                       policy="x"))
            e3 = err_of(lambda: st.record_attribution(run, ns[0], "unknown", "user",
                                                       evidence="user_confirm", step_id=step))
            rej = [dict(r) for r in st.conn.execute(
                "SELECT scope, kind FROM events WHERE kind='attribution_rejected' "
                "ORDER BY id").fetchall()]
            w = st.record_attribution(run, ns[0], "success", "tool", evidence=ev_step,
                                      step_id=step)
            dup = st.record_attribution(run, ns[0], "success", "tool", evidence=ev_step,
                                        step_id=step)
            src = recorded_event_id(st, w.get("id"))
            un = st.undo_attribution(w.get("id"), src)
            after = st.conn.execute(
                "SELECT voided FROM attribution_ledger WHERE id=?", (w.get("id"),)).fetchone()
            un2 = st.undo_attribution(w.get("id"), src)
        finally:
            st.close()
        g8 = (e1 == ("ValueError", "需要证据：evidence 不能为空")
              and e2 == ("ValueError", "policy 只允许 used_only_v1，收到 'x'")
              and e3 == ("ValueError", "unknown 只能配 verified_by=none")
              and len(rej) == 3 and all(x["scope"] == "shadow" for x in rej)
              and w.get("status") == "written"
              and dup == {"status": "already", "id": w.get("id")}
              and un == {"status": "voided", "id": w.get("id")}
              and after is not None and int(after["voided"]) == 1
              and un2 == {"status": "already", "id": w.get("id")})
        check("G8 三条错误文案逐字并留 rejected 事件；重复回 already；撤销 voided=1 不删行、再撤 already",
              g8, f"e1={e1} e2={e2} e3={e3} rej={len(rej)} dup={dup} un={un} un2={un2}")

        st = open_store("g9")
        try:
            st.set_attribution_shadow(True)
            s = seed(st, n=4, step_nodes=3)
            ns, run, step = s["nodes"], s["run"], s["step"]
            ev_step = "run_step:%d" % step
            st.record_attribution(run, ns[0], "success", "tool", evidence=ev_step, step_id=step)
            st.record_attribution(run, ns[1], "partial", "tool", evidence=ev_step, step_id=step)
            f = st.record_attribution(run, ns[2], "failed", "tool", evidence=ev_step, step_id=step)
            st.record_attribution(run, ns[0], "unknown", "none")
            st.record_unused_attribution(run, ns[3])
            src = recorded_event_id(st, f["id"])
            st.undo_attribution(f["id"], src)
            got9 = st.attribution_summary()
        finally:
            st.close()
        want9 = {"total_active": 4, "effect_denominator": 3, "unknown_rows": 1,
                 "unknown_coverage": 0.25,
                 "state_counts": {"used": 2, "unused": 1, "failed": 0, "unknown": 1},
                 "voided_rows": 1}
        check("G9 summary 口径：分母不含 unknown、unknown_coverage 另报、作废行不进分子分母",
              got9 == want9, f"got={got9}")

        total = len(PASS) + len(FAIL)
        print(f"--- 共 {total} 项：通过 {len(PASS)}，失败 {len(FAIL)}")
        if FAIL:
            print("失败项：")
            for nm in FAIL:
                print(f"  - {nm}")
            return 1
        return 0
    finally:
        shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
