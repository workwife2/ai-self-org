# -*- coding: utf-8 -*-
"""产品硬化 · 缺口2：③的转正结果必须成为④的治理门（红基线 c0197f8）。

现状：find_similar_paths / plan_replay 只看指纹相似度与 run 是否成功，
不看该路径上的节点是否经 ③ 转正（drafts.status='promoted' 且 nodes.status='active'）。

要求（G1–G3、G5）：
  G1 ③ 从未转正（draft 仍是 candidate）的路径，④ 不得给出候选；
  G2 ③ 已转正（promoted + node active）的路径，④ 仍能正常给出候选（对照，防一刀切）；
  G3 ③ 已退役（retired）的节点，④ 不得给出候选；
  G5 ④ 的候选/计划里必须能读到治理来源（verified 状态），不能只有工具名。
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
import launcher  # noqa: E402

TMP = ""
LINES = []
GOAL = "下载一个安装包"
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


def call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except Exception as exc:  # noqa: BLE001
        return {"_exc": type(exc).__name__, "_msg": str(exc)[:200]}


def mk_run(st):
    return st.log_run(GOAL, [], [], 0, 0.0, False)


def mk_step(st, run_id, idx=1, tool="read", in_sum="开始", out_sum="中间结果",
            validation="success", node_ids=None, risk_flag="low"):
    cid = st.log_tool_call(run_id, 0, tool, True, "执行成功", status="success")
    err = "校验未通过" if validation in ("failed", "partial") else ""
    sid = st.add_run_step(
        run_id, idx, node_ids=list(node_ids or []), tool_call_ids=[cid],
        input_summary=in_sum, output_summary=out_sum, validation=validation,
        error=err, evidence=json.dumps(["tool_call:%d" % cid], ensure_ascii=False),
        duration_ms=1200, fix_count=0, risk_flag=risk_flag)
    return {"run": run_id, "step": sid, "call": cid}


def make_fp(st, goal=GOAL, **over):
    kw = dict(BASE)
    kw.update(over)
    r = call(st.create_task_fingerprint, goal, **kw)
    if not isinstance(r, dict) or r.get("ok") is not True:
        return None, "create_task_fingerprint 未成功: %r" % (r,)
    return r.get("task_card_id") or r.get("card_id") or r.get("id"), ""


def last_draft_id(st):
    rows = st.conn.execute("SELECT id FROM drafts ORDER BY id").fetchall()
    return int(rows[-1]["id"]) if rows else None


def add_support(st, draft_id, run_id, step_id):
    d = {"v": 1, "draft_id": int(draft_id), "run_id": int(run_id), "step_id": int(step_id),
         "validation": "success", "evidence": ["tool_call:1"], "cost_ms": 1200,
         "cost_tool_calls": None, "verified_by": "tool", "proposed_by": "tester-1",
         "actor": "tester-1"}
    return st.add_event(run_id, None, "candidate_support", "shadow", 0.0,
                        json.dumps(d, ensure_ascii=False))


def build_candidate(st, title="下载安装包", trigger="下载 安装包", tool="read",
                    risk_flag="low"):
    run = mk_run(st)
    fx = mk_step(st, run, 1, tool=tool, risk_flag=risk_flag)
    r = call(st.propose_from_step, run, fx["step"], title, trigger, "tester-1",
             body="候选正文", tool=tool)
    did = last_draft_id(st)
    return did, run, fx, r


def promote(st, did, state, run_id, content="确认转正"):
    eid = call(st.record_user_confirm, run_id, content=content, app_token=state.token)
    if not isinstance(eid, int) or isinstance(eid, bool):
        return None, "record_user_confirm 未返回事件id: %r" % (eid,)
    r = call(st.promote_candidate, did, user_confirm_event_id=eid)
    return r, ""


def seed_reuse_ready(st, state, sub):
    """建一张已转正节点的路径 + 一张同指纹目标卡，返回 (source_run_id, target_card_id, node_id)。"""
    did, run, fx, _ = build_candidate(st, title="下载安装包", trigger="下载 安装包", tool="read")
    if not did:
        return None, None, None, "候选未建"
    add_support(st, did, run, fx["step"])
    run2 = mk_run(st)
    fx2 = mk_step(st, run2, 1, tool="read")
    add_support(st, did, run2, fx2["step"])
    r, msg = promote(st, did, state, run)
    if msg:
        return None, None, None, msg
    d = st.get_draft(did)
    node_id = None
    for k in ("node_id", "promoted_node_id", "target_node_id"):
        if isinstance(d, dict) and d.get(k):
            node_id = int(d[k])
            break
    if node_id is None:
        row = st.conn.execute("SELECT id FROM nodes ORDER BY id DESC LIMIT 1").fetchone()
        node_id = int(row["id"]) if row else None
    src_run = run2
    st.conn.execute("UPDATE runs SET outcome='success' WHERE id=?", (src_run,))
    st.conn.execute("UPDATE runs SET path=? WHERE id=?",
                    (json.dumps([node_id] if node_id else [], ensure_ascii=False), src_run))
    st.conn.commit()
    src_card, msg = make_fp(st)
    if msg:
        return None, None, None, msg
    if hasattr(st, "link_task_card_run"):
        st.link_task_card_run(src_card, src_run)
    tgt, msg = make_fp(st)
    if msg:
        return None, None, None, msg
    return src_run, tgt, node_id, ""


def c_g1_unpromoted_not_candidate():
    st = fresh("g1")
    state = launcher.AppState(Path(os.path.join(TMP, "g1.db")), base=Path(TMP))
    try:
        st.set_path_reuse(True)
        st.set_node_creation(True)
        did, run, fx, _ = build_candidate(st)
        add_support(st, did, run, fx["step"])
        run2 = mk_run(st)
        fx2 = mk_step(st, run2, 1)
        add_support(st, did, run2, fx2["step"])
        st.conn.execute("UPDATE runs SET outcome='success', path=? WHERE id=?",
                        (json.dumps([1], ensure_ascii=False), run2))
        st.conn.commit()
        link = getattr(st, "link_task_card_run", None)
        src_card, msg = make_fp(st)
        if msg:
            return check("G1 未转正路径不得成为④候选", False, msg)
        if callable(link):
            link(src_card, run2)
        tgt, msg = make_fp(st)
        if msg:
            return check("G1 未转正路径不得成为④候选", False, msg)
        res = call(st.find_similar_paths, task_card_id=tgt)
        cands = res.get("candidates") if isinstance(res, dict) else None
        leaked = [c for c in (cands or []) if int(c.get("run_id", -1)) == int(run2)]
        return check("G1 未转正路径不得成为④候选", not leaked,
                     "draft=%s status=%s candidates=%d leaked=%d" % (
                         did, st.get_draft(did).get("status"), len(cands or []), len(leaked)))
    finally:
        st.close()


def c_g2_promoted_is_candidate():
    st = fresh("g2")
    state = launcher.AppState(Path(os.path.join(TMP, "g2.db")), base=Path(TMP))
    try:
        st.set_path_reuse(True)
        st.set_node_creation(True)
        src_run, tgt, node_id, msg = seed_reuse_ready(st, state, "g2")
        if msg:
            return check("G2 已转正路径仍可成为④候选", False, msg)
        res = call(st.find_similar_paths, task_card_id=tgt)
        cands = res.get("candidates") if isinstance(res, dict) else []
        hit = [c for c in (cands or []) if int(c.get("run_id", -1)) == int(src_run)]
        return check("G2 已转正路径仍可成为④候选", bool(hit),
                     "node=%s candidates=%d hit=%d" % (node_id, len(cands or []), len(hit)))
    finally:
        st.close()


def c_g3_retired_not_candidate():
    st = fresh("g3")
    state = launcher.AppState(Path(os.path.join(TMP, "g3.db")), base=Path(TMP))
    try:
        st.set_path_reuse(True)
        st.set_node_creation(True)
        src_run, tgt, node_id, msg = seed_reuse_ready(st, state, "g3")
        if msg:
            return check("G3 已退役节点不得成为④候选", False, msg)
        if node_id is not None:
            st.conn.execute("UPDATE nodes SET status='retired' WHERE id=?", (node_id,))
            st.conn.commit()
        res = call(st.find_similar_paths, task_card_id=tgt)
        cands = res.get("candidates") if isinstance(res, dict) else []
        leaked = [c for c in (cands or []) if int(c.get("run_id", -1)) == int(src_run)]
        return check("G3 已退役节点不得成为④候选", not leaked,
                     "node=%s candidates=%d leaked=%d" % (node_id, len(cands or []), len(leaked)))
    finally:
        st.close()


def c_g5_verified_visible():
    st = fresh("g5")
    state = launcher.AppState(Path(os.path.join(TMP, "g5.db")), base=Path(TMP))
    try:
        st.set_path_reuse(True)
        st.set_node_creation(True)
        src_run, tgt, node_id, msg = seed_reuse_ready(st, state, "g5")
        if msg:
            return check("G5 ④候选必须带治理来源 verified", False, msg)
        res = call(st.find_similar_paths, task_card_id=tgt)
        cands = res.get("candidates") if isinstance(res, dict) else []
        hit = [c for c in (cands or []) if int(c.get("run_id", -1)) == int(src_run)]
        if not hit:
            return check("G5 ④候选必须带治理来源 verified", False, "无候选")
        c = hit[0]
        has_verified = any(k in c for k in ("verified", "governance", "verified_by",
                                            "node_status", "governance_status"))
        return check("G5 ④候选必须带治理来源 verified", has_verified,
                     "candidate keys=%s" % sorted(c.keys()))
    finally:
        st.close()


def main():
    global TMP
    TMP = tempfile.mkdtemp(prefix="hard_gov_")
    try:
        c_g1_unpromoted_not_candidate()
        c_g2_promoted_is_candidate()
        c_g3_retired_not_candidate()
        c_g5_verified_visible()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    n_pass = sum(1 for l in LINES if l.startswith("PASS "))
    n_fail = sum(1 for l in LINES if l.startswith("FAIL "))
    print("TOTAL %d PASS %d FAIL %d" % (len(LINES), n_pass, n_fail))
    return 0 if n_fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
