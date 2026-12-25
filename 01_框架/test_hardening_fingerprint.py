# -*- coding: utf-8 -*-
"""产品硬化 · 缺口3：任务指纹不再隐形依赖 ④ 开关（红基线 c0197f8）。

④关⑤开时：无指纹的卡在 ⑤ 里被静默跳过；指纹只能由 ④ 的 create_task_fingerprint 生成。
要求：指纹写入与开关解耦（attach_task_fingerprint），但四开关全关时必须拒绝；
⑤ 遇到缺指纹时静默跳过，公开返回结构与 c0197f8 一致，不得新增字段；
且四个开关互不偷开。
"""
from __future__ import annotations

import json
import os
import shutil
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
import path_reuse as pr  # noqa: E402

TMP = ""
LINES = []
REUSE_KEY = "path_reuse_enabled"
COMPRESS_KEY = "path_compress_enabled"
BASE = {
    "objects": [{"type": "file", "name": "安装包"}],
    "env": {"os": "windows", "cwd": "d:/work", "runtime": "python", "network": "on"},
    "preconditions": [{"key": "disk", "kind": "must", "value": "free"}],
    "redlines": [{"key": "source", "kind": "must_not", "text": "非官网"}],
    "inputs": ["url"],
    "outputs": ["文件"],
}


def check(name, cond, detail=""):
    line = ("PASS " if cond else "FAIL ") + name + ("  | " + str(detail) if detail else "")
    print(line)
    LINES.append(line)
    return bool(cond)


def fresh(sub):
    return pe.Store(os.path.join(TMP, sub + ".db"))


def mk_nodes(st, n, prefix):
    return [st.add_node("%s节点%d" % (prefix, i + 1), "%s 触发 %d" % (prefix, i + 1))
            for i in range(n)]


def stp(node, index, tool, in_, out):
    return {"node": node, "index": index, "tool": tool, "in": in_, "out": out}


def pair_steps(a, b):
    return [stp(a, 1, "read", "开始", "中间结果"),
            stp(b, 2, "write", "中间结果", "完成结果")]


def add_pair_run(st, card_id, a, b):
    steps = pair_steps(a, b)
    run_id = int(st.log_run("下载安装包", [a, b], [0.9, 0.9], 2, 0.0, False))
    for i, s in enumerate(steps):
        cid = int(st.log_tool_call(run_id, s["node"], s["tool"], True, "fixture", "pending"))
        st.add_run_step(run_id, s["index"], node_ids=[s["node"]], tool_call_ids=[cid],
                        input_summary=s["in"], output_summary=s["out"],
                        validation="success", error="",
                        evidence=json.dumps("user_confirm", ensure_ascii=False),
                        duration_ms=100 * (i + 1), fix_count=i, risk_flag=None)
    st.set_run_outcome(run_id, "success", "user")
    st.link_task_card_run(card_id, run_id)
    return run_id


def attach(st, card_id, **over):
    fn = getattr(st, "attach_task_fingerprint", None)
    if not callable(fn):
        return {"_missing": "attach_task_fingerprint"}
    kw = dict(BASE)
    kw.update(over)
    try:
        return fn(card_id, **kw)
    except Exception as exc:  # noqa: BLE001
        return {"_exc": type(exc).__name__, "_msg": str(exc)[:200]}


BASELINE_KEYS = {"ok", "spec_version", "policy", "query", "candidates",
                 "refused", "fallback", "note"}


def c_r1_missing_fp_explained():
    name = "H3-R1 ④关⑤开：缺指纹卡静默跳过且返回结构与 c0197f8 一致"
    st = fresh("f1")
    try:
        st.set_path_compress(True)
        a, b = mk_nodes(st, 2, "h3r1")
        c1 = st.create_task_card("下载安装包", redlines=["不得覆盖原件"])
        c2 = st.create_task_card("下载安装包副", redlines=["不得覆盖原件"])
        add_pair_run(st, c1, a, b)
        add_pair_run(st, c2, a, b)
        q = st.create_task_card("下载安装包查询", redlines=["不得覆盖原件"])
        res = st.find_shortcut_candidates(task_card_id=q)
        keys = set(res.keys()) if isinstance(res, dict) else set()
        okr = (isinstance(res, dict) and res.get("ok") is True
               and res.get("candidates") == []
               and keys == BASELINE_KEYS)
        return check(name, okr, "keys=%s" % sorted(keys))
    finally:
        st.close()


def c_r2_attach_without_switch():
    name = "H3-R2 四开关全关：attach_task_fingerprint 必须拒绝（不偷开④）"
    st = fresh("f2")
    try:
        c1 = st.create_task_card("下载安装包", redlines=["不得覆盖原件"])
        r = attach(st, c1)
        row = st.conn.execute("SELECT fingerprint FROM task_cards WHERE id=?", (c1,)).fetchone()
        no_fp = row["fingerprint"] is None
        off_ok = (float(st.get_param(REUSE_KEY)) < 0.5 and st._rr_on() is False
                  and float(st.get_param(COMPRESS_KEY)) < 0.5 and st._rc_on() is False)
        refused = (isinstance(r, dict) and r.get("ok") is False
                   and r.get("reason") == "switches_off")
        return check(name, refused and no_fp and off_ok,
                     "refused=%s no_fp=%s 开关未偷开=%s r=%r"
                     % (refused, no_fp, off_ok, r))
    finally:
        st.close()


def c_r3_five_on_four_off_works():
    name = "H3-R3 ④关⑤开：打完指纹后 ⑤ 命中 2 票候选并出宏计划"
    st = fresh("f3")
    try:
        st.set_path_compress(True)
        a, b = mk_nodes(st, 2, "h3r3")
        cards = []
        for i in range(2):
            c = st.create_task_card("下载安装包%d" % i, redlines=["不得覆盖原件"])
            r = attach(st, c)
            if not (isinstance(r, dict) and r.get("ok") is True):
                return check(name, False, "attach 未成功：%r" % (r,))
            add_pair_run(st, c, a, b)
            cards.append(c)
        q = st.create_task_card("下载安装包查询", redlines=["不得覆盖原件"])
        rq = attach(st, q)
        if not (isinstance(rq, dict) and rq.get("ok") is True):
            return check(name, False, "查询卡 attach 未成功：%r" % (rq,))
        res = st.find_shortcut_candidates(task_card_id=q)
        cands = res.get("candidates") or [] if isinstance(res, dict) else []
        hit = any(c.get("node_pair") == [a, b] and c.get("votes") == 2 for c in cands)
        src = int(st.conn.execute(
            "SELECT run_id FROM task_card_runs WHERE task_card_id=? ORDER BY run_id LIMIT 1",
            (cards[0],)).fetchone()["run_id"])
        plan = st.plan_compressed_path(src, task_card_id=q)
        plan_ok = (isinstance(plan, dict) and plan.get("ok") is True
                   and plan.get("node_pair") == [a, b]
                   and plan.get("executed") is False)
        reuse_off = st.find_similar_paths(task_card_id=q).get("ok") is False
        ok = hit and plan_ok and reuse_off
        return check(name, ok, "hit=%s plan=%s ④未偷开=%s" % (hit, plan_ok, reuse_off))
    finally:
        st.close()


def c_r4_gated_entry_contract_kept():
    name = "H3-R4 ④关时 create_task_fingerprint 仍返回 blocked（契约不变）"
    st = fresh("f4")
    try:
        r = st.create_task_fingerprint("下载安装包", **BASE)
        ok_blocked = (isinstance(r, dict) and r.get("ok") is False
                      and r.get("reason") == "route_reuse_disabled")
        st.set_path_reuse(True)
        ok_on = st.get_param(REUSE_KEY) >= 0.5 and st._rr_on() is True
        r2 = st.create_task_fingerprint("下载安装包", **BASE)
        ok_ok = isinstance(r2, dict) and r2.get("ok") is True
        return check(name, ok_blocked and ok_on and ok_ok,
                     "关时blocked=%s 开后ok=%s" % (ok_blocked, ok_ok))
    finally:
        st.close()


def c_r5_other_switch_untouched():
    name = "H3-R5 attach/⑤ 不写其它开关参数（四开关各自独立）"
    st = fresh("f5")
    try:
        st.set_path_compress(True)
        c = st.create_task_card("下载安装包", redlines=["不得覆盖原件"])
        attach(st, c)
        st.find_shortcut_candidates(task_card_id=c)
        keys = {r["k"] for r in st.conn.execute(
            "SELECT k FROM params WHERE k IN (?, ?, ?, ?)",
            (REUSE_KEY, COMPRESS_KEY, "node_creation_enabled",
             "attribution_ledger_enabled")).fetchall()}
        want = {COMPRESS_KEY}
        return check(name, keys == want, "params keys=%s" % sorted(keys))
    finally:
        st.close()


def c_r6_attach_with_reuse_on():
    name = "H3-R6 ④开：attach_task_fingerprint 正常写入且不偷开⑤"
    st = fresh("f6")
    try:
        st.set_path_reuse(True)
        c1 = st.create_task_card("下载安装包", redlines=["不得覆盖原件"])
        r = attach(st, c1)
        if not isinstance(r, dict) or r.get("ok") is not True:
            return check(name, False, "attach 未成功：%r" % (r,))
        row = st.conn.execute("SELECT fingerprint FROM task_cards WHERE id=?", (c1,)).fetchone()
        fp_ok = pr._parse_fp(row["fingerprint"]) is not None
        comp_off = st._rc_on() is False and float(st.get_param(COMPRESS_KEY)) < 0.5
        return check(name, fp_ok and comp_off, "fp_ok=%s ⑤仍关=%s" % (fp_ok, comp_off))
    finally:
        st.close()


CHECKS = [
    ("H3-R1", c_r1_missing_fp_explained),
    ("H3-R2", c_r2_attach_without_switch),
    ("H3-R3", c_r3_five_on_four_off_works),
    ("H3-R4", c_r4_gated_entry_contract_kept),
    ("H3-R5", c_r5_other_switch_untouched),
    ("H3-R6", c_r6_attach_with_reuse_on),
]


def main():
    global TMP
    TMP = tempfile.mkdtemp(prefix="hardening_fp_")
    passed = failed = 0
    try:
        for name, fn in CHECKS:
            try:
                ok = fn()
            except Exception as exc:  # noqa: BLE001
                ok = check(name, False, "异常 %s: %s" % (type(exc).__name__, str(exc)[:160]))
            if ok:
                passed += 1
            else:
                failed += 1
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print("通过 %d 失败 %d 总计 %d" % (passed, failed, passed + failed))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
