# -*- coding: utf-8 -*-
"""F2-ROUTE-05 熟路压缩与安全最短路线 · 契约红测：R1–R25 + RC-1~RC-4b 共 31 项 + D4-A A-1~A-5 共 36 项。

红基线：a5925fc（无 path_compress.py）→ 退出码 1，失败原因全部来自缺模块 / 缺接口 / 行为不符。
"""
import ast
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import unicodedata
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for _p in (HERE, ROOT / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import pheromone_engine as pe  # noqa: E402
import path_reuse as pr  # noqa: E402

try:
    import path_compress as pc  # noqa: E402
    PC_IMPORT_ERR = ""
except Exception as _exc:  # noqa: BLE001
    pc = None
    PC_IMPORT_ERR = "%s: %s" % (type(_exc).__name__, str(_exc)[:160])

try:
    import feedback_simulation_study as fs  # noqa: E402
except Exception as _exc2:  # noqa: BLE001
    fs = None
    FS_IMPORT_ERR = "%s: %s" % (type(_exc2).__name__, str(_exc2)[:160])

TMP = ""
LINES = []
BUSINESS_TABLES = ("nodes", "runs", "run_steps", "drafts", "task_cards",
                   "task_card_runs", "attribution_ledger", "params")
IFACES = ("set_path_compress", "find_shortcut_candidates", "plan_compressed_path")
SPEC_VERSION = "route_compress_v1"
COMPRESS_KINDS = ("route_compress_switch", "route_compress_blocked",
                  "route_compress_candidate_listed", "route_compress_refused",
                  "route_compress_no_hit", "route_compress_planned")
COST_DIMS = ("node_count", "step_count", "duration_ms", "tool_calls",
             "fix_count", "risk_count", "need_confirm_count")
FORBIDDEN_WORDS = ("已缩短执行路径", "缩短了执行路径", "learning_gain")
GOAL = "下载一个安装包"
GOLDEN_ROUTE_SHA = "3601e3d893a1d478f53a55d10a848e63d5e9962b491ad1fbf3df214da1fc896f"
GOLDEN_FIXTURE = (
    ("下载安装包并校验", "下载 软件 安装包 校验 安装"),
    ("整理归档资料目录", "整理 资料 目录 归档 文件"),
    ("剪辑并导出短视频", "剪辑 视频 导出 成片 字幕"),
)
GOLDEN_QUERY = "下载一个软件安装包并校验安装"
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


def norm(text):
    s = unicodedata.normalize("NFKC", str(text)).strip()
    return re.sub(r"\s+", " ", s).lower()


def fresh(sub):
    return pe.Store(os.path.join(TMP, sub + ".db"))


def fn_of(st, name):
    f = getattr(st, name, None)
    return f if callable(f) else None


def call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        return {"_exc": type(exc).__name__, "_msg": str(exc)[:200]}


def is_exc(result, etype=None):
    if not isinstance(result, dict) or "_exc" not in result:
        return False
    return etype is None or result["_exc"] == etype


def ready(st):
    if pc is None:
        return "缺 path_compress 模块（无法导入）：%s" % PC_IMPORT_ERR
    miss = [n for n in IFACES if fn_of(st, n) is None]
    if miss:
        return "缺接口：%s" % miss
    return ""


def boot(st, compress=True):
    e = ready(st)
    if e:
        return e
    r = call(st.set_path_reuse, True)
    if not (isinstance(r, dict) and r.get("ok") is True):
        return "set_path_reuse(True) 未成功：%r" % (r,)
    if compress:
        r = call(st.set_path_compress, True)
        if not (isinstance(r, dict) and r.get("ok") is True):
            return "set_path_compress(True) 未成功：%r" % (r,)
    return ""


def table_hash(st, table):
    try:
        rows = st.conn.execute("SELECT * FROM %s ORDER BY rowid" % table).fetchall()
    except sqlite3.Error:
        return "NO_TABLE"
    h = hashlib.sha256()
    for r in rows:
        d = {k: r[k] for k in r.keys()}
        h.update(json.dumps(d, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def business_hashes(st):
    return {t: table_hash(st, t) for t in BUSINESS_TABLES}


def max_event_id(st):
    return int(st.conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0])


def events_after(st, after_id):
    return [dict(r) for r in st.conn.execute(
        "SELECT * FROM events WHERE id > ? ORDER BY id", (after_id,)).fetchall()]


def detail_of(row):
    try:
        d = json.loads(row.get("detail") or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def reason_in(det, reason):
    if not isinstance(det, dict):
        return False
    if det.get("reason") == reason:
        return True
    rs = det.get("reasons")
    if isinstance(rs, (list, tuple)):
        if reason in rs:
            return True
        for x in rs:
            if isinstance(x, dict) and x.get("reason") == reason:
                return True
    return False


def f_find(st, **kw):
    f = fn_of(st, "find_shortcut_candidates")
    if f is None:
        return {"_exc": "MissingInterface", "_msg": "find_shortcut_candidates"}
    return call(f, **kw)


def f_plan(st, *args, **kw):
    f = fn_of(st, "plan_compressed_path")
    if f is None:
        return {"_exc": "MissingInterface", "_msg": "plan_compressed_path"}
    return call(f, *args, **kw)


def mk_nodes(st, n, prefix):
    return [st.add_node("%s节点%d" % (prefix, i + 1), "%s 触发 %d" % (prefix, i + 1))
            for i in range(n)]


def make_card(st, goal=GOAL, **over):
    kw = dict(BASE)
    kw.update(over)
    r = call(st.create_task_fingerprint, goal, **kw)
    if isinstance(r, dict) and r.get("ok") is True:
        return r
    return None


def stp(node, index=None, tools=("read",), in_="开始", out="中", **kw):
    d = {"node": node, "tools": tools, "in": in_, "out": out,
         "val": kw.pop("val", "success"), "err": kw.pop("err", ""),
         "dur": kw.pop("dur", 10), "fix": kw.pop("fix", 0),
         "risk": kw.pop("risk", None), "evidence": kw.pop("evidence", "user_confirm")}
    if index is not None:
        d["index"] = index
    d.update(kw)
    return d


def add_run(st, card_id, steps, path=None, outcome="success", verified_by="user",
            query=GOAL, link=True):
    nodes = [s["node"] for s in steps]
    p = list(nodes if path is None else path)
    run_id = int(st.log_run(query, p, [0.9] * len(p), len(p), 0.0, False))
    step_ids, call_ids = [], []
    for s in steps:
        tids = []
        tup = s.get("tools", ())
        if isinstance(tup, str):
            tup = (tup,)
        for tl in tup:
            if not tl:
                continue
            cid = int(st.log_tool_call(run_id, s["node"], str(tl), True, "fixture", "pending"))
            tids.append(cid)
            call_ids.append(cid)
        sids = [s["node"]] if s.get("node_ids") is None else s["node_ids"]
        idx = s.get("index", len(step_ids) + 1)
        sid = int(st.add_run_step(run_id, idx, node_ids=sids,
                                  tool_call_ids=tids if s.get("tool_call_ids") is None else s["tool_call_ids"],
                                  input_summary=s.get("in", ""),
                                  output_summary=s.get("out", ""),
                                  validation=s.get("val", "success"),
                                  error=s.get("err", ""),
                                  evidence=json.dumps(s.get("evidence", "user_confirm"), ensure_ascii=False),
                                  duration_ms=s.get("dur", 10),
                                  fix_count=s.get("fix", 0),
                                  risk_flag=s.get("risk")))
        step_ids.append(sid)
    if outcome is not None:
        r = call(st.set_run_outcome, run_id, outcome, verified_by)
        if isinstance(r, dict) and "_exc" in r:
            raise RuntimeError("set_run_outcome 失败: %r" % (r,))
    if link:
        st.link_task_card_run(card_id, run_id)
    return {"run_id": run_id, "step_ids": step_ids, "call_ids": call_ids}


def pair_steps(a, b, io=("开始", "中间结果", "完成结果"), tools=(("read",), ("write",)),
               dur=(100, 200), fix=(0, 1), vals=("success", "success"),
               errs=("", ""), risks=(None, None), evs=("user_confirm", "user_confirm")):
    return [
        stp(a, 1, tools=tools[0], in_=io[0], out=io[1], dur=dur[0], fix=fix[0],
            val=vals[0], err=errs[0], risk=risks[0], evidence=evs[0]),
        stp(b, 2, tools=tools[1], in_=io[1], out=io[2], dur=dur[1], fix=fix[1],
            val=vals[1], err=errs[1], risk=risks[1], evidence=evs[1]),
    ]


def pair_run(st, card_id, a, b, path=None, **kw):
    return add_run(st, card_id, pair_steps(a, b, **kw), path=path)


def cands_of(res):
    return (res.get("candidates") or []) if isinstance(res, dict) else []


def refused_of(res):
    return (res.get("refused") or []) if isinstance(res, dict) else []


def find_pair(res, pair):
    for x in cands_of(res):
        if tuple(x.get("node_pair") or []) == tuple(pair):
            return x
    return None


def refused_pair(res, pair, reason=None):
    for x in refused_of(res):
        if tuple(x.get("node_pair") or []) == tuple(pair) and (reason is None or x.get("reason") == reason):
            return x
    return None


def c_r1_constants():
    name = "R1 常量与版本"
    if pc is None:
        return check(name, False, "缺 path_compress 模块（无法导入）：%s" % PC_IMPORT_ERR)
    probs = []
    if getattr(pc, "SPEC_VERSION", None) != SPEC_VERSION:
        probs.append("SPEC_VERSION=%r" % (getattr(pc, "SPEC_VERSION", None),))
    kinds = tuple(getattr(pc, "COMPRESS_KINDS", ()) or ())
    if len(kinds) != 6 or set(kinds) != set(COMPRESS_KINDS):
        probs.append("COMPRESS_KINDS=%r" % (kinds,))
    if getattr(pc, "COMPRESS_SWITCH_KEY", None) != "path_compress_enabled":
        probs.append("SWITCH_KEY=%r" % (getattr(pc, "COMPRESS_SWITCH_KEY", None),))
    if getattr(pc, "COMPRESS_VOTES_NEEDED", None) != 2:
        probs.append("VOTES_NEEDED=%r" % (getattr(pc, "COMPRESS_VOTES_NEEDED", None),))
    if tuple(getattr(pc, "COMPRESS_COST_DIMS", ()) or ()) != COST_DIMS:
        probs.append("COST_DIMS=%r" % (getattr(pc, "COMPRESS_COST_DIMS", None),))
    if len(pe.SCOPES) != 10 or any(str(s).startswith("route_compress_") for s in pe.SCOPES):
        probs.append("SCOPES=%d" % len(pe.SCOPES))
    if len(pe.DEFAULT_PARAMS) != 25 or "path_compress_enabled" in pe.DEFAULT_PARAMS:
        probs.append("DEFAULT_PARAMS=%d" % len(pe.DEFAULT_PARAMS))
    if pe.SCHEMA_VERSION != 13:
        probs.append("SCHEMA_VERSION=%r" % (pe.SCHEMA_VERSION,))
    return check(name, not probs, "; ".join(probs) if probs else "全符")


def c_r2_whitelist_same_object():
    name = "R2 白名单同一对象"
    if pc is None:
        return check(name, False, "缺 path_compress 模块（无法导入）：%s" % PC_IMPORT_ERR)
    a = getattr(pc, "READ_ONLY_ACTIONS_V1", None)
    b = getattr(pr, "READ_ONLY_ACTIONS_V1", None)
    ok = a is b and a == frozenset()
    return check(name, ok, "same_obj=%s value=%r" % (a is b, a))


def c_r3_default_off():
    name = "R3 默认关：两接口返 route_compress_disabled 且各写 1 条 blocked、8 表哈希不变"
    st = fresh("r3")
    try:
        e = ready(st)
        if e:
            return check(name, False, e)
        row = st.conn.execute("SELECT v FROM params WHERE k='path_compress_enabled'").fetchone()
        h0 = business_hashes(st)
        n0 = max_event_id(st)
        r1 = f_find(st, task_card_id=1)
        ev1 = events_after(st, n0)
        n1 = max_event_id(st)
        r2 = f_plan(st, 1, 1)
        ev2 = events_after(st, n1)
        h1 = business_hashes(st)
        ok_dis = all(isinstance(r, dict) and r.get("ok") is False
                     and r.get("reason") == "route_compress_disabled" for r in (r1, r2))
        ok_ev = (len(ev1) == 1 and ev1[0]["kind"] == "route_compress_blocked"
                 and len(ev2) == 1 and ev2[0]["kind"] == "route_compress_blocked")
        ok = row is None and ok_dis and ok_ev and h0 == h1
        return check(name, ok, "params行=%r 结果=%r/%r 事件=%r/%r 哈希全等=%s"
                     % (row, r1.get("reason") if isinstance(r1, dict) else r1,
                        r2.get("reason") if isinstance(r2, dict) else r2,
                        [x["kind"] for x in ev1], [x["kind"] for x in ev2], h0 == h1))
    finally:
        st.close()


def c_r4_switch_bool_only():
    name = "R4 set_path_compress 只收 bool"
    st = fresh("r4")
    try:
        e = ready(st)
        if e:
            return check(name, False, e)
        h0 = business_hashes(st)
        excs = [is_exc(call(st.set_path_compress, v), "ValueError") for v in (1, "true", None)]
        h1 = business_hashes(st)
        n0 = max_event_id(st)
        rt = call(st.set_path_compress, True)
        evt = events_after(st, n0)
        p_on = st.conn.execute("SELECT v FROM params WHERE k='path_compress_enabled'").fetchone()
        n1 = max_event_id(st)
        rf = call(st.set_path_compress, False)
        evf = events_after(st, n1)
        p_off = st.conn.execute("SELECT v FROM params WHERE k='path_compress_enabled'").fetchone()
        ok_sw = ((isinstance(rt, dict) and rt.get("ok") is True)
                 and len(evt) == 1 and evt[0]["kind"] == "route_compress_switch"
                 and (isinstance(rf, dict) and rf.get("ok") is True)
                 and len(evf) == 1 and evf[0]["kind"] == "route_compress_switch")
        ok_on = p_on is not None and float(p_on["v"]) == 1.0
        ok_off = p_off is not None and float(p_off["v"]) == 0.0
        ok = all(excs) and h0 == h1 and ok_on and ok_off and ok_sw
        return check(name, ok, "ValueError=%s 不动表=%s on=%s off=%s 事件=%d/%d"
                     % (excs, h0 == h1, p_on["v"] if p_on else None,
                        p_off["v"] if p_off else None, len(evt), len(evf)))
    finally:
        st.close()


def c_r5_toggle_back():
    name = "R5 开→关翻回等同默认关"
    st = fresh("r5")
    try:
        e = ready(st)
        if e:
            return check(name, False, e)
        r1 = call(st.set_path_compress, True)
        r2 = call(st.set_path_compress, False)
        rf = f_find(st, task_card_id=1)
        rp = f_plan(st, 1, 1)
        ok = (isinstance(r1, dict) and r1.get("ok") is True
              and isinstance(r2, dict) and r2.get("ok") is True
              and isinstance(rf, dict) and rf.get("ok") is False
              and rf.get("reason") == "route_compress_disabled"
              and isinstance(rp, dict) and rp.get("ok") is False
              and rp.get("reason") == "route_compress_disabled")
        return check(name, ok, "find=%r plan=%r"
                     % (rf.get("reason") if isinstance(rf, dict) else rf,
                        rp.get("reason") if isinstance(rp, dict) else rp))
    finally:
        st.close()


def c_r6_route_off_golden():
    name = "R6 关时 route() 与 a5925fc 金标准逐项一致且除 runs/nodes 外表不变"
    st = fresh("r6")
    try:
        if pc is None:
            return check(name, False, "缺 path_compress 模块（无法导入）：%s" % PC_IMPORT_ERR)
        if fn_of(st, "set_path_compress") is None:
            return check(name, False, "缺接口：['set_path_compress']")
        if "path_compress_enabled" in pe.DEFAULT_PARAMS:
            return check(name, False, "DEFAULT_PARAMS 含 path_compress_enabled")
        for title, trig in GOLDEN_FIXTURE:
            st.add_node(title, trig)
        h0 = business_hashes(st)
        n0 = max_event_id(st)
        eng = pe.Engine(st, seed=7)
        res = eng.route(GOLDEN_QUERY, ant_shuffle_seed=11)
        row = st.conn.execute("SELECT path, scores, evidence FROM runs WHERE id=?",
                              (res.run_id,)).fetchone()
        payload = json.dumps([json.loads(row["path"]), json.loads(row["scores"]),
                              json.loads(row["evidence"])],
                             ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        sha = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        h1 = business_hashes(st)
        changed = [t for t in BUSINESS_TABLES if h0[t] != h1[t] and t not in ("runs", "nodes")]
        evs = events_after(st, n0)
        ok = (sha == GOLDEN_ROUTE_SHA and not changed and not evs
              and st.conn.execute("SELECT COUNT(*) FROM params WHERE k='path_compress_enabled'").fetchone()[0] == 0)
        return check(name, ok, "route_sha=%s 变更表=%r 事件=%d"
                     % (sha[:16], changed, len(evs)))
    finally:
        st.close()


def c_r7_candidates_from_run_steps():
    name = "R7 候选只从 run_steps，runs.path 只作对照"
    st = fresh("r7")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b, c = mk_nodes(st, 3, "r7")
        for _ in range(2):
            card = make_card(st)
            if card is None:
                return check(name, False, "create_task_fingerprint 未成功")
            add_run(st, card["task_card_id"], pair_steps(a, b), path=[c, b, a])
        q = make_card(st)
        res = f_find(st, task_card_id=q["task_card_id"])
        pairs = [tuple(x.get("node_pair") or []) for x in cands_of(res)]
        ok = isinstance(res, dict) and res.get("ok") is True and pairs == [(a, b)]
        return check(name, ok, "候选对=%r" % (pairs,))
    finally:
        st.close()


def c_r8_two_votes_threshold():
    name = "R8 票数 ≥ 2 才成候选（1 票 → no_hit + fallback=route）"
    st = fresh("r8")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b = mk_nodes(st, 2, "r8")
        c1 = make_card(st)
        pair_run(st, c1["task_card_id"], a, b)
        q = make_card(st)
        n0 = max_event_id(st)
        r1 = f_find(st, task_card_id=q["task_card_id"])
        ev1 = events_after(st, n0)
        one_vote_ok = (isinstance(r1, dict) and r1.get("fallback") == "route"
                       and cands_of(r1) == [] and len(ev1) == 1
                       and ev1[0]["kind"] == "route_compress_no_hit"
                       and detail_of(ev1[0]).get("votes") == 1)
        c2 = make_card(st)
        pair_run(st, c2["task_card_id"], a, b)
        n1 = max_event_id(st)
        r2 = f_find(st, task_card_id=q["task_card_id"])
        ev2 = events_after(st, n1)
        cd = find_pair(r2, (a, b)) or {}
        two_votes_ok = (cd.get("votes") == 2 and cd.get("needed") == 2
                        and len(ev2) == 1 and ev2[0]["kind"] == "route_compress_candidate_listed")
        ok = one_vote_ok and two_votes_ok
        return check(name, ok, "1票:%s 2票:%s"
                     % (one_vote_ok, two_votes_ok))
    finally:
        st.close()


def c_r9_vote_counting():
    name = "R9 计数口径：同卡多run算1票、同run同对算1次、votes=不同卡数"
    st = fresh("r9")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b = mk_nodes(st, 2, "r9")
        c1 = make_card(st)
        r_a = add_run(st, c1["task_card_id"], [
            stp(a, 1, tools=("read",), in_="开始", out="中"),
            stp(b, 2, tools=("write",), in_="中", out="完"),
            stp(a, 3, tools=("read",), in_="完", out="中"),
            stp(b, 4, tools=("write",), in_="中", out="也完"),
        ])
        r_b = pair_run(st, c1["task_card_id"], a, b)
        r_c = pair_run(st, c1["task_card_id"], a, b)
        c2 = make_card(st, objects=[{"type": "file", "name": "安装包2"}])
        r_d = pair_run(st, c2["task_card_id"], a, b)
        q = make_card(st)
        res = f_find(st, task_card_id=q["task_card_id"])
        cd = find_pair(res, (a, b)) or {}
        want = sorted([r_a["run_id"], r_b["run_id"], r_c["run_id"], r_d["run_id"]])
        ok = (cd.get("votes") == 2 and cd.get("run_ids") == want
              and len(cd.get("step_pairs") or []) == 4)
        return check(name, ok, "votes=%r run_ids=%r want=%r"
                     % (cd.get("votes"), cd.get("run_ids"), want))
    finally:
        st.close()


def two_steps(a, b, out1, in2, tools=(("read",), ("write",))):
    return [stp(a, 1, tools=tools[0], in_="开始", out=out1),
            stp(b, 2, tools=tools[1], in_=in2, out="完")]


def c_r10_adjacent_index():
    name = "R10 相邻 step_index 相差 1 才成对"
    st = fresh("r10")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b = mk_nodes(st, 2, "r10")
        for _ in range(2):
            card = make_card(st)
            add_run(st, card["task_card_id"], [
                stp(a, 1, tools=("read",), in_="开始", out="中"),
                stp(b, 3, tools=("write",), in_="中", out="完"),
            ])
        q = make_card(st)
        res = f_find(st, task_card_id=q["task_card_id"])
        ok = isinstance(res, dict) and res.get("ok") is True and cands_of(res) == []
        return check(name, ok, "候选数=%d" % len(cands_of(res)))
    finally:
        st.close()


def c_r11_node_shape():
    name = "R11 节点形状：node_ids 长度 2 / 自环 → 不产生候选、不写 refused"
    st = fresh("r11")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b = mk_nodes(st, 2, "r11")
        for _ in range(2):
            card = make_card(st)
            add_run(st, card["task_card_id"], [
                stp(a, 1, tools=("read",), in_="开始", out="中", node_ids=[a, b]),
                stp(b, 2, tools=("write",), in_="中", out="完"),
            ])
        for _ in range(2):
            card = make_card(st)
            add_run(st, card["task_card_id"], [
                stp(a, 1, tools=("read",), in_="开始", out="中"),
                stp(a, 2, tools=("write",), in_="中", out="完"),
            ])
        q = make_card(st)
        res = f_find(st, task_card_id=q["task_card_id"])
        cand_ok = cands_of(res) == []
        ref_ok = not any(tuple(x.get("node_pair") or []) == (a, a) for x in refused_of(res))
        ok = isinstance(res, dict) and res.get("ok") is True and cand_ok and ref_ok
        return check(name, ok, "候选数=%d 自环进refused=%s" % (len(cands_of(res)), not ref_ok))
    finally:
        st.close()


def c_r12_run_with_failed_step_excluded():
    name = "R12 run 内有 failed 或 error 非空 → 整条不参与"
    st = fresh("r12")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b, c = mk_nodes(st, 3, "r12")
        for _ in range(2):
            card = make_card(st)
            add_run(st, card["task_card_id"], [
                stp(a, 1, tools=("read",), in_="开始", out="中"),
                stp(b, 2, tools=("write",), in_="中", out="完"),
                stp(c, 3, tools=("read",), in_="完", out="再完", val="failed", err="失败"),
            ])
        for _ in range(2):
            card = make_card(st)
            add_run(st, card["task_card_id"], [
                stp(a, 1, tools=("read",), in_="开始", out="中"),
                stp(b, 2, tools=("write",), in_="中", out="完"),
                stp(c, 3, tools=("read",), in_="完", out="再完", err="boom"),
            ])
        q = make_card(st)
        res = f_find(st, task_card_id=q["task_card_id"])
        ok = isinstance(res, dict) and res.get("ok") is True and cands_of(res) == []
        return check(name, ok, "候选数=%d" % len(cands_of(res)))
    finally:
        st.close()


def c_r13_eligibility():
    name = "R13 资格：fingerprint为空 / verified_by=none / outcome非success / 无卡关联 都不计票"
    st = fresh("r13")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b = mk_nodes(st, 2, "r13")
        c0 = make_card(st)
        r0 = pair_run(st, c0["task_card_id"], a, b)
        c1 = make_card(st)
        st.conn.execute("UPDATE task_cards SET fingerprint=NULL WHERE id=?", (c1["task_card_id"],))
        st.conn.commit()
        pair_run(st, c1["task_card_id"], a, b)
        c2 = make_card(st)
        add_run(st, c2["task_card_id"], pair_steps(a, b), outcome="unknown", verified_by="none")
        c3 = make_card(st)
        add_run(st, c3["task_card_id"], pair_steps(a, b), outcome="failed", verified_by="user")
        add_run(st, None, pair_steps(a, b), link=False)
        q = make_card(st)
        res1 = f_find(st, task_card_id=q["task_card_id"])
        ok1 = cands_of(res1) == []
        c4 = make_card(st)
        r5 = pair_run(st, c4["task_card_id"], a, b)
        res2 = f_find(st, task_card_id=q["task_card_id"])
        cd = find_pair(res2, (a, b)) or {}
        want = sorted([r0["run_id"], r5["run_id"]])
        ok2 = cd.get("votes") == 2 and cd.get("run_ids") == want
        ok = isinstance(res1, dict) and ok1 and ok2
        return check(name, ok, "资格外票后 候选数=%d；投票=%r 期望run=%r"
                     % (len(cands_of(res1)), cd.get("run_ids"), want))
    finally:
        st.close()


def c_r14_e1_output_input():
    name = "R14 E1 输出→输入规范化不等或空 → refused output_input_mismatch"
    st = fresh("r14")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b, c, d = mk_nodes(st, 4, "r14")
        for _ in range(2):
            card = make_card(st)
            add_run(st, card["task_card_id"], two_steps(a, b, "结果甲", "结果乙"))
        for _ in range(2):
            card = make_card(st)
            add_run(st, card["task_card_id"], two_steps(b, c, "", ""))
        for _ in range(2):
            card = make_card(st)
            add_run(st, card["task_card_id"], two_steps(c, d, "一致", "一致"))
        q = make_card(st)
        res = f_find(st, task_card_id=q["task_card_id"])
        ok_m1 = refused_pair(res, (a, b), "output_input_mismatch") is not None
        ok_m2 = refused_pair(res, (b, c), "output_input_mismatch") is not None
        ok_ok = find_pair(res, (c, d)) is not None and res.get("fallback") == "none"
        ok = isinstance(res, dict) and res.get("ok") is True and ok_m1 and ok_m2 and ok_ok
        return check(name, ok, "不等:%s 空:%s 相等收:%s" % (ok_m1, ok_m2, ok_ok))
    finally:
        st.close()


def c_r15_e1_norm_equal_only():
    name = "R15 E1 补：规范化相等而原文不同 → norm_equal_only=true 且 need_confirm=true"
    st = fresh("r15")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b, c = mk_nodes(st, 3, "r15")
        for _ in range(2):
            card = make_card(st)
            add_run(st, card["task_card_id"], two_steps(a, b, "Ａ安装包", "a安装包"))
        for _ in range(2):
            card = make_card(st)
            add_run(st, card["task_card_id"], two_steps(b, c, "一致", "一致"))
        q = make_card(st)
        res = f_find(st, task_card_id=q["task_card_id"])
        c1 = find_pair(res, (a, b)) or {}
        c2 = find_pair(res, (b, c)) or {}
        ok = (c1.get("norm_equal_only") is True and c1.get("need_confirm") is True
              and c2.get("norm_equal_only") is False)
        return check(name, ok, "规整对=%r/%r 原文对=%r"
                     % (c1.get("norm_equal_only"), c1.get("need_confirm"),
                        c2.get("norm_equal_only")))
    finally:
        st.close()


def c_r16_e3_tool_sequence():
    name = "R16 E3 tool 序列：原顺序保留不合并，0 条 refused，解析不到写 unknown"
    st = fresh("r16")
    st2 = fresh("r16b")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        e2 = boot(st2)
        if e2:
            return check(name, False, e2)
        a, b, c, d = mk_nodes(st, 4, "r16")
        for _ in range(2):
            card = make_card(st)
            pair_run(st, card["task_card_id"], a, b, tools=(("read", "read"), ("write",)))
        for _ in range(2):
            card = make_card(st)
            pair_run(st, card["task_card_id"], c, d, tools=((), ()))
        q = make_card(st)
        res = f_find(st, task_card_id=q["task_card_id"])
        cd = find_pair(res, (a, b)) or {}
        ts = cd.get("tool_sequence") or {}
        sp = (cd.get("step_pairs") or [{}])[0]
        runs_rows = st.conn.execute(
            "SELECT id FROM tool_calls WHERE run_id=(SELECT run_id FROM task_card_runs ORDER BY id DESC LIMIT 1)").fetchall()
        ok_ref = refused_pair(res, (c, d), "tool_sequence_empty") is not None
        e, f = mk_nodes(st2, 2, "r16b")
        for _ in range(2):
            card = make_card(st2)
            r = pair_run(st2, card["task_card_id"], e, f, tools=(("read",), ("write",)))
            st2.conn.execute("UPDATE tool_calls SET tool='' WHERE id IN (%s)"
                             % ",".join(str(x) for x in r["call_ids"]))
        st2.conn.commit()
        q2 = make_card(st2)
        res2 = f_find(st2, task_card_id=q2["task_card_id"])
        c2 = find_pair(res2, (e, f)) or {}
        ts2 = c2.get("tool_sequence") or {}
        ok_seq = (len(ts.get("tool_call_ids") or []) == 3
                  and list(ts.get("tools") or []) == ["read", "read", "write"]
                  and ts.get("unknown") is False)
        ok_unk = (ts2.get("unknown") is True and "unknown" in (ts2.get("tools") or [])
                  and c2.get("need_confirm") is True)
        ok = ok_seq and ok_ref and ok_unk
        return check(name, ok, "序列=%r 空拒=%s unknown=%s/%s"
                     % (ts.get("tools"), ok_ref, ts2.get("unknown"), ok_unk))
    finally:
        st.close()
        st2.close()


def c_r17_e5_evidence():
    name = "R17 E5 证据：ab / 不存在 run_step / 空 → refused evidence_invalid；合法过"
    st = fresh("r17")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b, c, d, f = mk_nodes(st, 5, "r17")
        for _ in range(2):
            card = make_card(st)
            add_run(st, card["task_card_id"], pair_steps(a, b, evs=("ab", "user_confirm")))
        for _ in range(2):
            card = make_card(st)
            r = add_run(st, card["task_card_id"], pair_steps(b, c))
            st.conn.execute("UPDATE run_steps SET evidence='run_step:9999' WHERE id=?",
                            (r["step_ids"][0],))
        for _ in range(2):
            card = make_card(st)
            r = add_run(st, card["task_card_id"], pair_steps(c, d))
            st.conn.execute("UPDATE run_steps SET evidence='' WHERE id=?", (r["step_ids"][1],))
        st.conn.commit()
        for _ in range(2):
            card = make_card(st)
            add_run(st, card["task_card_id"], pair_steps(d, f))
        q = make_card(st)
        res = f_find(st, task_card_id=q["task_card_id"])
        ok1 = refused_pair(res, (a, b), "evidence_invalid") is not None
        ok2 = refused_pair(res, (b, c), "evidence_invalid") is not None
        ok3 = refused_pair(res, (c, d), "evidence_invalid") is not None
        ok4 = find_pair(res, (d, f)) is not None
        ok = isinstance(res, dict) and res.get("ok") is True and ok1 and ok2 and ok3 and ok4
        return check(name, ok, "ab:%s 不存在:%s 空:%s 合法:%s" % (ok1, ok2, ok3, ok4))
    finally:
        st.close()


def c_r18_e6_risk():
    name = "R18 E6 风险：mid / high → refused risk_too_high；low/None 过"
    st = fresh("r18")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b, c, d, f = mk_nodes(st, 5, "r18")
        for _ in range(2):
            card = make_card(st)
            pair_run(st, card["task_card_id"], a, b, risks=("mid", None))
        for _ in range(2):
            card = make_card(st)
            pair_run(st, card["task_card_id"], b, c, risks=(None, "high"))
        for _ in range(2):
            card = make_card(st)
            pair_run(st, card["task_card_id"], c, d, risks=("low", None))
        q = make_card(st)
        res = f_find(st, task_card_id=q["task_card_id"])
        ok1 = refused_pair(res, (a, b), "risk_too_high") is not None
        ok2 = refused_pair(res, (b, c), "risk_too_high") is not None
        ok3 = find_pair(res, (c, d)) is not None
        ok = isinstance(res, dict) and res.get("ok") is True and ok1 and ok2 and ok3
        return check(name, ok, "mid:%s high:%s low收:%s" % (ok1, ok2, ok3))
    finally:
        st.close()


def c_r19_e7_e8_redlines_and_need_confirm():
    name = "R19 E7/E8 红线原样且缺红线拒、need_confirm 与三次动作并集"
    st = fresh("r19")
    st2 = fresh("r19b")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        e2 = boot(st2)
        if e2:
            return check(name, False, e2)
        a, b = mk_nodes(st, 2, "r19")
        c1 = make_card(st)
        c2 = make_card(st)
        r = pair_run(st, c1["task_card_id"], a, b, tools=(("read", "read"), ("write",)))
        pair_run(st, c2["task_card_id"], a, b, tools=(("read", "read"), ("write",)))
        q = make_card(st)
        raw = st.conn.execute("SELECT redlines FROM task_cards WHERE id=?",
                              (q["task_card_id"],)).fetchone()["redlines"]
        res = f_find(st, task_card_id=q["task_card_id"])
        cd = find_pair(res, (a, b)) or {}
        pl = f_plan(st, r["run_id"], q["task_card_id"])
        ok_plan = (isinstance(pl, dict) and pl.get("ok") is True
                   and pl.get("redlines") == raw
                   and pl.get("need_confirm_count") == 3
                   and (pl.get("macro_step") or {}).get("need_confirm") is True)
        ok_cand = cd.get("need_confirm") is True and cd.get("need_confirm_count") == 3
        x, y = mk_nodes(st2, 2, "r19b")
        p1 = make_card(st2)
        p2 = make_card(st2)
        pair_run(st2, p1["task_card_id"], x, y)
        pair_run(st2, p2["task_card_id"], x, y)
        st2.conn.execute("UPDATE task_cards SET redlines=NULL WHERE id IN (?,?)",
                         (p1["task_card_id"], p2["task_card_id"]))
        st2.conn.commit()
        q2 = make_card(st2)
        res2 = f_find(st2, task_card_id=q2["task_card_id"])
        ok_miss = refused_pair(res2, (x, y), "redline_missing") is not None
        ok = ok_plan and ok_cand and ok_miss
        return check(name, ok, "红线原样=%s 需确认数=%r 缺红线拒=%s"
                     % (pl.get("redlines") == raw if isinstance(pl, dict) else False,
                        cd.get("need_confirm_count"), ok_miss))
    finally:
        st.close()
        st2.close()


def c_r20_cost_not_worse():
    name = "R20 代价 7 维不劣于且不谎报缩短；plan_items 2→1"
    st = fresh("r20")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b = mk_nodes(st, 2, "r20")
        c1 = make_card(st)
        c2 = make_card(st)
        r = pair_run(st, c1["task_card_id"], a, b, tools=(("read", "read"), ("write",)),
                     dur=(100, 200), fix=(1, 2))
        pair_run(st, c2["task_card_id"], a, b, tools=(("read", "read"), ("write",)),
                 dur=(100, 200), fix=(1, 2))
        q = make_card(st)
        res = f_find(st, task_card_id=q["task_card_id"])
        cd = find_pair(res, (a, b)) or {}
        want = {"node_count": 2, "step_count": 2, "duration_ms": 300, "tool_calls": 3,
                "fix_count": 3, "risk_count": 0, "need_confirm_count": 3}
        cost = cd.get("cost") or {}
        ok_find = (cost.get("original") == want and cost.get("compressed") == want
                   and cost.get("not_worse") is True)
        pl = f_plan(st, r["run_id"], q["task_card_id"])
        pcost = (pl.get("cost") or {}) if isinstance(pl, dict) else {}
        ok_plan = (pl.get("ok") is True and pcost.get("original") == want
                   and pcost.get("compressed") == want and pcost.get("not_worse") is True
                   and pl.get("plan_items") == {"before": 2, "after": 1, "reduced": True})
        blob = json.dumps(pl, ensure_ascii=False, default=str) + json.dumps(res, ensure_ascii=False, default=str)
        ok_word = not any(w in blob for w in FORBIDDEN_WORDS)
        ok = ok_find and ok_plan and ok_word
        return check(name, ok, "find代价=%r plan项=%r 无禁词=%s"
                     % (cost.get("original"), pl.get("plan_items") if isinstance(pl, dict) else None, ok_word))
    finally:
        st.close()


def c_r21_null_dim_unknown():
    name = "R21 任一维 NULL → cost unknown + fallback=route；plan 拒 cost_unknown"
    st = fresh("r21")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b = mk_nodes(st, 2, "r21")
        c1 = make_card(st)
        c2 = make_card(st)
        r = pair_run(st, c1["task_card_id"], a, b, dur=(None, 200))
        pair_run(st, c2["task_card_id"], a, b, dur=(None, 200))
        q = make_card(st)
        n0 = max_event_id(st)
        res = f_find(st, task_card_id=q["task_card_id"])
        ev = events_after(st, n0)
        cd = find_pair(res, (a, b)) or {}
        cost = cd.get("cost") or {}
        ok_c = (cd.get("status") == "unknown" and res.get("fallback") == "route"
                and cost.get("not_worse") is None
                and (cost.get("original") or {}).get("duration_ms") is None
                and len(ev) == 1 and ev[0]["kind"] == "route_compress_candidate_listed")
        n1 = max_event_id(st)
        pl = f_plan(st, r["run_id"], q["task_card_id"])
        ev2 = events_after(st, n1)
        ok_p = (isinstance(pl, dict) and pl.get("ok") is False
                and pl.get("reason") == "cost_unknown"
                and len(ev2) == 1 and ev2[0]["kind"] == "route_compress_refused")
        ok = ok_c and ok_p
        return check(name, ok, "候选status=%r fallback=%r 拒绝=%r 事件=%r/%r"
                     % (cd.get("status"), res.get("fallback") if isinstance(res, dict) else None,
                        pl.get("reason") if isinstance(pl, dict) else pl,
                        [x["kind"] for x in ev], [x["kind"] for x in ev2]))
    finally:
        st.close()


def c_r22_plan_expand_and_ro():
    name = "R22 plan 返回字段齐全、expand 可逐段回放、只写 shadow 事件"
    st = fresh("r22")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b = mk_nodes(st, 2, "r22")
        c1 = make_card(st)
        c2 = make_card(st)
        r = pair_run(st, c1["task_card_id"], a, b, tools=(("read", "edit"), ("write",)))
        pair_run(st, c2["task_card_id"], a, b, tools=(("read", "edit"), ("write",)))
        q = make_card(st)
        h0 = business_hashes(st)
        n0 = max_event_id(st)
        pl = f_plan(st, r["run_id"], q["task_card_id"])
        ev = events_after(st, n0)
        h1 = business_hashes(st)
        if not isinstance(pl, dict) or pl.get("ok") is not True:
            return check(name, False, "plan 未成功：%r" % (pl,))
        ms = pl.get("macro_step") or {}
        exp = ms.get("expand") or []
        want_e0 = {"step_index": 1, "step_row_id": r["step_ids"][0], "node_id": a,
                   "tool_call_ids": r["call_ids"][:2], "tools": ["read", "edit"],
                   "validation": "success", "output_summary": "中间结果", "input_summary": "开始"}
        want_e1 = {"step_index": 2, "step_row_id": r["step_ids"][1], "node_id": b,
                   "tool_call_ids": r["call_ids"][2:], "tools": ["write"],
                   "validation": "success", "output_summary": "完成结果", "input_summary": "中间结果"}
        ok_exp = (len(exp) == 2 and all(exp[0].get(k) == v for k, v in want_e0.items())
                  and all(exp[1].get(k) == v for k, v in want_e1.items()))
        acts = ms.get("actions") or []
        ok_acts = (len(acts) == 3
                   and [x.get("tool_call_id") for x in acts] == r["call_ids"]
                   and [x.get("tool") for x in acts] == ["read", "edit", "write"]
                   and all(x.get("need_confirm") is True for x in acts))
        ok_ms = (ms.get("node_ids") == [a, b] and "side_effect" in ms
                 and ms.get("need_confirm") is True)
        ok_top = (pl.get("executed") is False and pl.get("spec_version") == SPEC_VERSION
                  and pl.get("title") == "表示层宏动作压缩"
                  and pl.get("source_run_id") == r["run_id"]
                  and pl.get("task_card_id") == q["task_card_id"]
                  and pl.get("node_pair") == [a, b] and pl.get("votes") == 2
                  and pl.get("needed") == 2 and pl.get("fallback") == "none"
                  and isinstance(pl.get("note"), str) and pl.get("note")
                  and not any(w in json.dumps(pl, ensure_ascii=False, default=str)
                              for w in FORBIDDEN_WORDS))
        ok_ro = h0 == h1 and len(ev) == 1 and ev[0]["kind"] == "route_compress_planned"
        ok = ok_exp and ok_acts and ok_ms and ok_top and ok_ro
        return check(name, ok, "expand=%s actions=%s 顶层=%s 只读=%s"
                     % (ok_exp, ok_acts, ok_top, ok_ro))
    finally:
        st.close()


def shadow_fields_ok(ev):
    return (ev.get("scope") == "shadow" and float(ev.get("weight") or 0.0) == 0.0
            and ev.get("run_id") is None and ev.get("node_id") is None)


def c_r23_one_event_priority():
    name = "R23 每次调用恰好 1 条事件、优先级 blocked > refused > listed > no_hit"
    st = fresh("r23")
    st2 = fresh("r23b")
    st3 = fresh("r23c")
    try:
        e = ready(st)
        if e:
            return check(name, False, e)
        n0 = max_event_id(st)
        rb = f_find(st, task_card_id=1)
        ev_b = events_after(st, n0)
        ok_blocked = (len(ev_b) == 1 and ev_b[0]["kind"] == "route_compress_blocked"
                      and isinstance(rb, dict) and rb.get("reason") == "route_compress_disabled")
        call(st.set_path_compress, True)
        call(st.set_path_reuse, True)
        a, b, c, d = mk_nodes(st, 4, "r23")
        g1, g2 = make_card(st), make_card(st)
        pair_run(st, g1["task_card_id"], a, b)
        pair_run(st, g2["task_card_id"], a, b)
        b1, b2 = make_card(st), make_card(st)
        pair_run(st, b1["task_card_id"], c, d, tools=((), ()))
        pair_run(st, b2["task_card_id"], c, d, tools=((), ()))
        q = make_card(st)
        n1 = max_event_id(st)
        res = f_find(st, task_card_id=q["task_card_id"])
        ev_r = events_after(st, n1)
        ok_ref = (len(ev_r) == 1 and ev_r[0]["kind"] == "route_compress_refused"
                  and len(cands_of(res)) >= 1)
        e2 = boot(st2)
        if e2:
            return check(name, False, e2)
        x, y = mk_nodes(st2, 2, "r23b")
        k1, k2 = make_card(st2), make_card(st2)
        r_ok = pair_run(st2, k1["task_card_id"], x, y)
        pair_run(st2, k2["task_card_id"], x, y)
        q2 = make_card(st2)
        n2 = max_event_id(st2)
        f_find(st2, task_card_id=q2["task_card_id"])
        ev_l = events_after(st2, n2)
        ok_listed = len(ev_l) == 1 and ev_l[0]["kind"] == "route_compress_candidate_listed"
        n3 = max_event_id(st2)
        pl = f_plan(st2, r_ok["run_id"], q2["task_card_id"])
        ev_p = events_after(st2, n3)
        ok_planned = (isinstance(pl, dict) and pl.get("ok") is True
                      and len(ev_p) == 1 and ev_p[0]["kind"] == "route_compress_planned")
        n4 = max_event_id(st2)
        f_plan(st2, 999999, q2["task_card_id"])
        ev_f = events_after(st2, n4)
        ok_pref = len(ev_f) == 1 and ev_f[0]["kind"] == "route_compress_refused"
        e3 = boot(st3)
        if e3:
            return check(name, False, e3)
        q3 = make_card(st3)
        n5 = max_event_id(st3)
        f_find(st3, task_card_id=q3["task_card_id"])
        ev_n = events_after(st3, n5)
        ok_nohit = len(ev_n) == 1 and ev_n[0]["kind"] == "route_compress_no_hit"
        all_ev = ev_b + ev_r + ev_l + ev_p + ev_f + ev_n
        ok_sh = all(shadow_fields_ok(x) for x in all_ev)
        ok = ok_blocked and ok_ref and ok_listed and ok_planned and ok_pref and ok_nohit and ok_sh
        return check(name, ok, "blocked=%s refused优先=%s listed=%s planned=%s plan拒=%s no_hit=%s shadow=%s"
                     % (ok_blocked, ok_ref, ok_listed, ok_planned, ok_pref, ok_nohit, ok_sh))
    finally:
        st.close()
        st2.close()
        st3.close()


REQ_FIELDS = {
    "route_compress_switch": ("enabled",),
    "route_compress_blocked": ("reason",),
    "route_compress_candidate_listed": ("task_card_id", "node_pair", "votes", "needed",
                                        "run_ids", "step_pairs", "span_days", "policy",
                                        "reason", "listed_count"),
    "route_compress_refused": ("task_card_id", "node_pair", "votes", "needed", "run_ids",
                               "policy", "reason"),
    "route_compress_no_hit": ("task_card_id", "votes", "needed", "run_ids", "policy", "reason"),
    "route_compress_planned": ("task_card_id", "source_run_id", "node_pair", "votes", "needed",
                               "run_ids", "policy", "cost", "plan_items", "need_confirm_count",
                               "executed", "reason"),
}


def c_r24_detail_canonical():
    name = "R24 6 个 kind 全覆盖、detail 规范 JSON 且字段齐全不截断"
    st = fresh("r24")
    st_b = fresh("r24b")
    st_c = fresh("r24c")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b = mk_nodes(st, 2, "r24")
        g1, g2 = make_card(st), make_card(st)
        r_ok = pair_run(st, g1["task_card_id"], a, b)
        pair_run(st, g2["task_card_id"], a, b)
        q = make_card(st)
        f_find(st, task_card_id=q["task_card_id"])
        f_plan(st, r_ok["run_id"], q["task_card_id"])
        f_plan(st, 999999, q["task_card_id"])
        e2 = boot(st_b)
        if e2:
            return check(name, False, e2)
        call(st_b.set_path_compress, False)
        f_find(st_b, task_card_id=1)
        e3 = boot(st_c)
        if e3:
            return check(name, False, e3)
        q3 = make_card(st_c)
        f_find(st_c, task_card_id=q3["task_card_id"])
        evs = []
        for s in (st, st_b, st_c):
            evs += [dict(r) for r in s.conn.execute("SELECT * FROM events").fetchall()]
        comp = [x for x in evs if str(x.get("kind") or "").startswith("route_compress_")]
        kinds_seen = {x["kind"] for x in comp}
        probs = []
        if kinds_seen != set(COMPRESS_KINDS):
            probs.append("覆盖=%r" % (sorted(kinds_seen),))
        for x in comp:
            det = x.get("detail") or ""
            try:
                obj = json.loads(det)
            except Exception:
                probs.append("非JSON:%s" % x["kind"])
                continue
            canon = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if det != canon:
                probs.append("非规范:%s" % x["kind"])
            if obj.get("v") != 1 or obj.get("spec_version") != SPEC_VERSION:
                probs.append("头两键:%s" % x["kind"])
            miss = [f for f in REQ_FIELDS.get(x["kind"], ()) if f not in obj]
            if miss:
                probs.append("%s缺%s" % (x["kind"], miss))
            if not shadow_fields_ok(x):
                probs.append("scope/weight:%s" % x["kind"])
            if any(w in det for w in FORBIDDEN_WORDS):
                probs.append("禁词:%s" % x["kind"])
        dets = {x["kind"]: detail_of(x) for x in comp}
        if (dets.get("route_compress_candidate_listed") or {}).get("reason") != "votes_met":
            probs.append("listed.reason")
        if (dets.get("route_compress_no_hit") or {}).get("reason") != "votes_insufficient":
            probs.append("no_hit.reason")
        if (dets.get("route_compress_planned") or {}).get("reason") != "ok":
            probs.append("planned.reason")
        if (dets.get("route_compress_planned") or {}).get("executed") is not False:
            probs.append("planned.executed")
        return check(name, not probs, "; ".join(probs[:6]) if probs else "6 kind 全过，共 %d 条" % len(comp))
    finally:
        st.close()
        st_b.close()
        st_c.close()


def c_r25_readonly_boundary():
    name = "R25 只读边界：8 张业务表逐表哈希不变、events 只 +1、常量不变"
    st = fresh("r25")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b = mk_nodes(st, 2, "r25")
        c1, c2 = make_card(st), make_card(st)
        r = pair_run(st, c1["task_card_id"], a, b)
        pair_run(st, c2["task_card_id"], a, b)
        q = make_card(st)
        h0 = business_hashes(st)
        n0 = max_event_id(st)
        f_find(st, task_card_id=q["task_card_id"])
        h1 = business_hashes(st)
        ev1 = events_after(st, n0)
        n1 = max_event_id(st)
        pl = f_plan(st, r["run_id"], q["task_card_id"])
        h2 = business_hashes(st)
        ev2 = events_after(st, n1)
        consts_ok = (len(pe.SCOPES) == 10 and len(pe.DEFAULT_PARAMS) == 25
                     and pe.SCHEMA_VERSION == 13)
        ok = (h0 == h1 == h2 and len(ev1) == 1 and len(ev2) == 1 and consts_ok
              and isinstance(pl, dict) and pl.get("ok") is True)
        return check(name, ok, "哈希全等=%s/%s 事件=%d/%d 常量=%s"
                     % (h0 == h1, h1 == h2, len(ev1), len(ev2), consts_ok))
    finally:
        st.close()


def c_rc1_seven_dims_all_equal():
    name = "RC-1 7 维逐维相等也合法：compressed==original、plan_items 2→1、不写缩短"
    st = fresh("rc1")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b = mk_nodes(st, 2, "rc1")
        c1, c2 = make_card(st), make_card(st)
        r = pair_run(st, c1["task_card_id"], a, b)
        pair_run(st, c2["task_card_id"], a, b)
        q = make_card(st)
        pl = f_plan(st, r["run_id"], q["task_card_id"])
        if not isinstance(pl, dict) or pl.get("ok") is not True:
            return check(name, False, "plan 未成功：%r" % (pl,))
        cost = pl.get("cost") or {}
        orig, comp = cost.get("original") or {}, cost.get("compressed") or {}
        all_eq = (set(orig) == set(COST_DIMS) and set(comp) == set(COST_DIMS)
                  and all(comp.get(d) == orig.get(d) for d in COST_DIMS))
        ok = (all_eq and cost.get("not_worse") is True
              and pl.get("plan_items") == {"before": 2, "after": 1, "reduced": True}
              and not any(w in json.dumps(pl, ensure_ascii=False, default=str)
                          for w in FORBIDDEN_WORDS))
        return check(name, ok, "逐维相等=%s plan_items=%r" % (all_eq, pl.get("plan_items")))
    finally:
        st.close()


def c_rc2_pseudo_evidence_rejected():
    name = "RC-2 伪证据全拒：ab / 别 run 的 run_step / 随手编的 fact"
    st = fresh("rc2")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        x, y = mk_nodes(st, 2, "rc2x")
        other_card = make_card(st)
        other = pair_run(st, other_card["task_card_id"], x, y)
        a, b, c, d, f = mk_nodes(st, 5, "rc2")
        for _ in range(2):
            card = make_card(st)
            pair_run(st, card["task_card_id"], a, b, evs=("user_confirm", "ab"))
        for _ in range(2):
            card = make_card(st)
            pair_run(st, card["task_card_id"], b, c,
                     evs=("user_confirm", "run_step:%d" % other["step_ids"][0]))
        for _ in range(2):
            card = make_card(st)
            pair_run(st, card["task_card_id"], c, d,
                     evs=("user_confirm", "fact:随手编的"))
        for _ in range(2):
            card = make_card(st)
            pair_run(st, card["task_card_id"], d, f)
        q = make_card(st)
        res = f_find(st, task_card_id=q["task_card_id"])
        ok1 = refused_pair(res, (a, b), "evidence_invalid") is not None
        ok2 = refused_pair(res, (b, c), "evidence_invalid") is not None
        ok3 = refused_pair(res, (c, d), "evidence_invalid") is not None
        ok4 = find_pair(res, (d, f)) is not None
        ok = isinstance(res, dict) and res.get("ok") is True and ok1 and ok2 and ok3 and ok4
        return check(name, ok, "ab:%s 别run:%s 假fact:%s 合法:%s" % (ok1, ok2, ok3, ok4))
    finally:
        st.close()


def c_rc3_null_world_minimal():
    name = "RC-3 三世界门槛：null 世界最小对照（压缩关=基线，开−关门差 0）"
    if pc is None:
        return check(name, False, "缺 path_compress 模块（无法导入）：%s" % PC_IMPORT_ERR)
    if fs is None:
        return check(name, False, "缺 feedback_simulation_study 模块：%s" % FS_IMPORT_ERR)
    if (getattr(fs, "WORLDS", None) != ("null", "overlap", "easy")
            or getattr(fs, "SEEDS", None) != (0, 1, 2)
            or getattr(fs, "REPEATS", None) != 100
            or len(getattr(fs, "EVAL_QUERIES", ())) != 60):
        return check(name, False, "固件参数变了：WORLDS=%r SEEDS=%r REPEATS=%r EVAL=%d"
                     % (getattr(fs, "WORLDS", None), getattr(fs, "SEEDS", None),
                        getattr(fs, "REPEATS", None), len(getattr(fs, "EVAL_QUERIES", ()))))
    st = fresh("rc3")
    try:
        runs = fs.build_runs(0, 0, world="null")
        best = runs[0]["path"][0]
        off_tau = {n: (1.0 if n == best else 0.0) for n in fs.ALL_NODES}
        m_off = fs.eval_metrics(off_tau)
        sim_off = fs.simulate("path_model", runs)
        err_off = fs.error_events(sim_off["per_run"])
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b = mk_nodes(st, 2, "rc3")
        c1, c2 = make_card(st), make_card(st)
        pair_run(st, c1["task_card_id"], a, b)
        pair_run(st, c2["task_card_id"], a, b)
        q = make_card(st)
        f_find(st, task_card_id=q["task_card_id"])
        sim_on = fs.simulate("path_model", runs)
        err_on = fs.error_events(sim_on["per_run"])
        m_on = sim_on["eval"]
        ok_hi = m_on["top1_high_rate"] <= m_off["top1_high_rate"]
        ok_err = all(int(err_on.get(k) or 0) == int(err_off.get(k) or 0)
                     for k in ("rider", "failsrc", "lowtier"))
        ok = ok_hi and ok_err
        return check(name, ok, "top1_high 开=%.4f 关=%.4f 错误强化 开=%r 关=%r | 三世界×3seed×100次对照=未验"
                     % (m_on["top1_high_rate"], m_off["top1_high_rate"],
                        {k: err_on.get(k) for k in ("rider", "failsrc", "lowtier")},
                        {k: err_off.get(k) for k in ("rider", "failsrc", "lowtier")}))
    finally:
        st.close()


def c_rc4_registered_gate():
    name = "RC-4 check_all 已登记第 37 套（SUITES 37、EXPECTED 1128）+ path_compress.py 在位 + CHECKS=36"
    probs = []
    ca = ROOT / "tools" / "check_all.py"
    try:
        src = ca.read_text(encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        return check(name, False, "读不到 check_all.py：%s" % exc)
    if "test_path_compress" not in src:
        probs.append("check_all 里没有 test_path_compress")
    suites = None
    expected = None
    try:
        tree = ast.parse(src)
        for node in tree.body:
            if not isinstance(node, ast.Assign) or len(node.targets) != 1:
                continue
            tgt = node.targets[0]
            if not isinstance(tgt, ast.Name):
                continue
            try:
                val = ast.literal_eval(node.value)
            except Exception:  # noqa: BLE001
                continue
            if tgt.id == "SUITES":
                suites = val
            elif tgt.id == "EXPECTED":
                expected = val
    except Exception as exc:  # noqa: BLE001
        probs.append("解析 check_all 常量失败：%s" % exc)
    if not isinstance(suites, list):
        probs.append("找不到 SUITES")
    else:
        if len(suites) != 37:
            probs.append("SUITES=%d" % len(suites))
        if "test_path_compress.py" not in suites:
            probs.append("SUITES 里没有 test_path_compress.py")
        if "test_path_reuse.py" not in suites:
            probs.append("SUITES 里没有 test_path_reuse.py")
    if not isinstance(expected, dict):
        probs.append("找不到 EXPECTED")
    else:
        total = sum(int(v) for v in expected.values())
        if total != 1128:
            probs.append("EXPECTED 合计=%d" % total)
        if int(expected.get("test_path_compress.py") or 0) != 36:
            probs.append("EXPECTED[test_path_compress]=%r" % (expected.get("test_path_compress.py"),))
        if isinstance(suites, list) and len(expected) != len(suites):
            probs.append("EXPECTED 条目数=%d" % len(expected))
    if not (ROOT / "01_框架" / "path_compress.py").exists():
        probs.append("path_compress.py 不在位")
    if len(CHECKS) != 36:
        probs.append("CHECKS=%d" % len(CHECKS))
    return check(name, not probs, "; ".join(probs) if probs else "37 套/1128 已登记，CHECKS=36")


def _rc4_build_runs(st, prefix, n):
    a, b = mk_nodes(st, 2, prefix)
    made = []
    for _ in range(n):
        card = make_card(st)
        r = pair_run(st, card["task_card_id"], a, b)
        made.append(r["run_id"])
    return a, b, sorted(made)


def _rc4_rebuild_run_ids(st, a, b):
    out = set()
    rows = st.conn.execute(
        "SELECT tcr.run_id AS run_id, r.outcome AS outcome, r.verified_by AS verified_by"
        " FROM task_card_runs tcr JOIN runs r ON r.id = tcr.run_id").fetchall()
    for row in rows:
        if row["outcome"] != "success" or row["verified_by"] not in ("user", "tool", "fact"):
            continue
        rid = int(row["run_id"])
        steps = st.list_run_steps(rid)
        steps = sorted(steps, key=lambda s: (int(s["step_index"]), int(s["id"])))
        for i in range(len(steps) - 1):
            s1, s2 = steps[i], steps[i + 1]
            try:
                n1 = json.loads(s1.get("node_ids") or "[]")
                n2 = json.loads(s2.get("node_ids") or "[]")
            except Exception:  # noqa: BLE001
                continue
            if n1 == [a] and n2 == [b]:
                out.add(rid)
                break
    return sorted(out)


def _rc4_no_trunc(det, raw):
    bad_keys = [k for k in det
                if any(w in str(k).lower() for w in ("trunc", "omitted", "clipped"))]
    if bad_keys:
        return "截断字段=%r" % (bad_keys,)
    if "…" in raw or "truncated" in raw.lower():
        return "detail 原文有截断痕迹"
    return ""


def _rc4_step_rows_ok(st, sps, a, b):
    for sp in sps:
        rid = int(sp.get("run_id"))
        idxs = [int(x) for x in (sp.get("step_index") or [])]
        if len(idxs) != 2 or idxs[1] != idxs[0] + 1:
            return "run#%d 步号不合法 %r" % (rid, idxs)
        rows = st.conn.execute(
            "SELECT node_ids FROM run_steps WHERE run_id=? AND step_index IN (?,?)"
            " ORDER BY step_index", (rid, idxs[0], idxs[1])).fetchall()
        if len(rows) != 2:
            return "run#%d 回表步数=%d" % (rid, len(rows))
        try:
            n1 = json.loads(rows[0]["node_ids"] or "[]")
            n2 = json.loads(rows[1]["node_ids"] or "[]")
        except Exception:  # noqa: BLE001
            return "run#%d node_ids 不是 JSON" % rid
        if n1 != [a] or n2 != [b]:
            return "run#%d 回表节点对 %r/%r" % (rid, n1, n2)
    return ""


def c_rc4_long_run_ids_audit():
    name = "RC-4a 40 个不同 run_id 同候选：candidate_listed detail 40 条逐条完整、无截断、可回表重建"
    if pc is None:
        return check(name, False, "缺 path_compress 模块（无法导入）：%s" % PC_IMPORT_ERR)
    st = fresh("rc4a")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b, want = _rc4_build_runs(st, "rc4a", 40)
        q = make_card(st)
        n0 = max_event_id(st)
        res = f_find(st, task_card_id=q["task_card_id"])
        evs = events_after(st, n0)
        cand = find_pair(res, (a, b))
        probs = []
        if cand is None:
            return check(name, False, "没列出候选：%s" % str(res)[:160])
        if len(want) != 40:
            probs.append("构造 run 数=%d" % len(want))
        if cand.get("votes") != 40:
            probs.append("votes=%r" % (cand.get("votes"),))
        if cand.get("run_ids") != want:
            probs.append("返回 run_ids=%d 条" % len(cand.get("run_ids") or []))
        if len(cand.get("step_pairs") or []) != 40:
            probs.append("step_pairs=%d" % len(cand.get("step_pairs") or []))
        listed = [x for x in evs if x.get("kind") == "route_compress_candidate_listed"]
        det = {}
        if len(listed) != 1:
            probs.append("candidate_listed 事件=%d" % len(listed))
        else:
            raw = listed[0].get("detail") or ""
            det = detail_of(listed[0])
            if not det:
                probs.append("detail 不是合法 JSON")
            dr = det.get("run_ids")
            if not (isinstance(dr, list) and len(dr) == 40):
                probs.append("detail.run_ids=%r" % (len(dr) if isinstance(dr, list) else dr,))
            elif sorted(int(x) for x in dr) != want:
                probs.append("detail.run_ids 内容不符")
            sps = det.get("step_pairs") or []
            if len(sps) != 40:
                probs.append("detail.step_pairs=%d" % len(sps))
            t = _rc4_no_trunc(det, raw)
            if t:
                probs.append(t)
            t = _rc4_step_rows_ok(st, sps, a, b)
            if t:
                probs.append(t)
        rebuilt = _rc4_rebuild_run_ids(st, a, b)
        if rebuilt != want:
            probs.append("回表重建 run_ids=%d 条" % len(rebuilt))
        return check(name, not probs, "; ".join(probs[:6]) if probs else
                     "detail %d 字，run_ids=40、step_pairs=40、回表重建 40 条全等" % len(listed[0].get("detail") or "")
                     if listed else "")
    finally:
        st.close()


def c_rc4_planned_detail_audit():
    name = "RC-4b 40 个 run_id 上 plan_compressed_path：planned detail 40 条可 json.loads、逐条回表可重建"
    if pc is None:
        return check(name, False, "缺 path_compress 模块（无法导入）：%s" % PC_IMPORT_ERR)
    st = fresh("rc4b")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        a, b, want = _rc4_build_runs(st, "rc4b", 40)
        q = make_card(st)
        n0 = max_event_id(st)
        pl = f_plan(st, want[0], q["task_card_id"])
        evs = events_after(st, n0)
        probs = []
        if not (isinstance(pl, dict) and pl.get("ok") is True):
            return check(name, False, "plan 未成功：%s" % str(pl)[:160])
        if pl.get("votes") != 40:
            probs.append("votes=%r" % (pl.get("votes"),))
        if pl.get("run_ids") != want:
            probs.append("返回 run_ids=%d 条" % len(pl.get("run_ids") or []))
        planned = [x for x in evs if x.get("kind") == "route_compress_planned"]
        if len(planned) != 1:
            probs.append("planned 事件=%d" % len(planned))
        else:
            raw = planned[0].get("detail") or ""
            det = detail_of(planned[0])
            if not det:
                probs.append("detail 不是合法 JSON")
            dr = det.get("run_ids")
            if not (isinstance(dr, list) and len(dr) == 40):
                probs.append("detail.run_ids=%r" % (len(dr) if isinstance(dr, list) else dr,))
            elif sorted(int(x) for x in dr) != want:
                probs.append("detail.run_ids 内容不符")
            sps = det.get("step_pairs") or []
            if len(sps) != 40:
                probs.append("detail.step_pairs=%d" % len(sps))
            if det.get("executed") is not False:
                probs.append("executed=%r" % (det.get("executed"),))
            t = _rc4_no_trunc(det, raw)
            if t:
                probs.append(t)
            t = _rc4_step_rows_ok(st, sps, a, b)
            if t:
                probs.append(t)
        return check(name, not probs, "; ".join(probs[:6]) if probs else
                     "planned detail %d 字，run_ids=40、step_pairs=40、逐条回表对得上" % len(planned[0].get("detail") or "")
                     if planned else "")
    finally:
        st.close()


def _rc_seam(st, name):
    f = getattr(st, name, None)
    return f if callable(f) else None


def _rc_spy(attr, calls):
    orig = getattr(pc.PathCompressMixin, attr, None)
    if orig is None:
        return None

    def wrapped(self, *args, **kwargs):
        res = orig(self, *args, **kwargs)
        calls.append({"args": args, "kwargs": kwargs, "res": res})
        return res

    setattr(pc.PathCompressMixin, attr, wrapped)
    return orig


def _rc_unspy(attr, orig):
    if orig is not None:
        setattr(pc.PathCompressMixin, attr, orig)


def _rc_call_rep(c):
    if not c:
        return {}
    if len(c["args"]) > 1:
        return c["args"][1]
    return c["kwargs"].get("rep") or {}


def _old_resolve_tools(st, run_id, ids):
    tools = []
    unknown = False
    for tid in ids:
        name = "unknown"
        if isinstance(tid, int) and not isinstance(tid, bool):
            row = st.conn.execute(
                "SELECT tool FROM tool_calls WHERE id=? AND run_id=?",
                (int(tid), int(run_id))).fetchone()
            if row is not None and isinstance(row["tool"], str):
                nm = norm(row["tool"])
                if nm:
                    name = nm
        if name == "unknown":
            unknown = True
        tools.append(name)
    return tools, unknown


def c_a1_cross_entry_consistency():
    name = "A-1 跨入口一致性：find 候选与 plan 的 votes/run_ids/tool 序列/unknown/need_confirm_count 逐项相等，且两入口都走内部 seam"
    st = fresh("a1")
    sf = sp = None
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        probs = []
        miss = [n for n in ("_rc_group_stats", "_rc_assess") if _rc_seam(st, n) is None]
        if miss:
            probs.append("缺内部seam %s" % miss)
        a, b = mk_nodes(st, 2, "a1")
        c1, c2 = make_card(st), make_card(st)
        r1 = pair_run(st, c1["task_card_id"], a, b, tools=(("read", "edit"), ("write",)))
        r2 = pair_run(st, c2["task_card_id"], a, b, tools=(("read", "edit"), ("write",)))
        q = make_card(st)
        calls_f, calls_p = [], []
        if not miss:
            sf = _rc_spy("_rc_assess", calls_f)
            res = f_find(st, task_card_id=q["task_card_id"])
            _rc_unspy("_rc_assess", sf)
            sf = None
            sp = _rc_spy("_rc_assess", calls_p)
            pl = f_plan(st, r1["run_id"], q["task_card_id"])
            _rc_unspy("_rc_assess", sp)
            sp = None
        else:
            res = f_find(st, task_card_id=q["task_card_id"])
            pl = f_plan(st, r1["run_id"], q["task_card_id"])
        cd = find_pair(res, (a, b)) or {}
        want_rids = sorted([r1["run_id"], r2["run_id"]])
        ts = cd.get("tool_sequence") or {}
        ms = (pl.get("macro_step") or {}) if isinstance(pl, dict) else {}
        exp = ms.get("expand") or []
        ids1 = list(r1["call_ids"][:2])
        tools_f = list(ts.get("tools") or [])
        tools_p = []
        for x in exp:
            tools_p += list(x.get("tools") or [])
        if not cd:
            probs.append("find 未列出候选")
        if not (isinstance(pl, dict) and pl.get("ok") is True):
            probs.append("plan 未成功：%s" % str(pl)[:120])
        if len(calls_f) != 1 or len(calls_p) != 1:
            probs.append("seam 调用次数 find=%d plan=%d（各应 1）" % (len(calls_f), len(calls_p)))
        if cd.get("votes") != 2 or pl.get("votes") != 2:
            probs.append("votes find=%r plan=%r" % (cd.get("votes"), pl.get("votes")))
        if cd.get("run_ids") != want_rids or pl.get("run_ids") != want_rids:
            probs.append("run_ids find=%r plan=%r" % (cd.get("run_ids"), pl.get("run_ids")))
        if tools_f != tools_p or tools_f != ["read", "edit", "write"]:
            probs.append("tools find=%r plan=%r" % (tools_f, tools_p))
        if ts.get("unknown") is not False:
            probs.append("find unknown=%r" % (ts.get("unknown"),))
        if cd.get("need_confirm_count") != pl.get("need_confirm_count"):
            probs.append("need_confirm_count find=%r plan=%r"
                         % (cd.get("need_confirm_count"), pl.get("need_confirm_count")))
        if len(exp) == 2 and (list(exp[0].get("tools") or []) != tools_f[:len(ids1)]
                              or list(exp[1].get("tools") or []) != tools_f[len(ids1):]):
            probs.append("expand 切片与 find.tool_sequence 不一致")
        if calls_f and calls_p:
            rf, rp = _rc_call_rep(calls_f[0]), _rc_call_rep(calls_p[0])
            if rf.get("run_id") != r1["run_id"] or rp.get("run_id") != r1["run_id"]:
                probs.append("seam rep run_id find=%r plan=%r" % (rf.get("run_id"), rp.get("run_id")))
            if calls_f[0]["res"].get("votes") != 2 or calls_f[0]["res"].get("run_ids") != want_rids:
                probs.append("seam 返回（find）votes/run_ids 不符")
            if calls_p[0]["res"].get("votes") != 2 or calls_p[0]["res"].get("run_ids") != want_rids:
                probs.append("seam 返回（plan）votes/run_ids 不符")
        return check(name, not probs, "; ".join(probs[:6]) if probs else
                     "votes=2 run_ids=2条 tools=%r need_confirm_count=%r 两入口一致"
                     % (tools_f, cd.get("need_confirm_count")))
    finally:
        _rc_unspy("_rc_assess", sf)
        _rc_unspy("_rc_assess", sp)
        st.close()


def c_a2_rep_anchor_retained():
    name = "A-2 rep 锚点保留：find 取组内最小 run_id、plan 取来源 run 的步骤；非法 evidence 的来源 run 仍被 plan 拒 evidence_invalid"
    st = fresh("a2")
    sf = sp = None
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        probs = []
        miss = [n for n in ("_rc_group_stats", "_rc_assess") if _rc_seam(st, n) is None]
        if miss:
            probs.append("缺内部seam %s" % miss)
        a, b = mk_nodes(st, 2, "a2")
        c1, c2 = make_card(st), make_card(st)
        r_ok = pair_run(st, c1["task_card_id"], a, b)
        r_bad = pair_run(st, c2["task_card_id"], a, b, evs=("user_confirm", "ab"))
        if not r_ok["run_id"] < r_bad["run_id"]:
            probs.append("夹具顺序：最小 run 不是合法 run")
        q = make_card(st)
        calls_f, calls_p = [], []
        if not miss:
            sf = _rc_spy("_rc_assess", calls_f)
            res = f_find(st, task_card_id=q["task_card_id"])
            _rc_unspy("_rc_assess", sf)
            sf = None
            sp = _rc_spy("_rc_assess", calls_p)
            pl = f_plan(st, r_bad["run_id"], q["task_card_id"])
            _rc_unspy("_rc_assess", sp)
            sp = None
        else:
            res = f_find(st, task_card_id=q["task_card_id"])
            pl = f_plan(st, r_bad["run_id"], q["task_card_id"])
        cd = find_pair(res, (a, b))
        if cd is None or cd.get("votes") != 2:
            probs.append("find 未按最小 run 列出候选：%r" % (cd.get("votes") if cd else None,))
        rep_f = _rc_call_rep(calls_f[0]) if calls_f else {}
        rep_p = _rc_call_rep(calls_p[0]) if calls_p else {}
        if not calls_f or rep_f.get("run_id") != r_ok["run_id"]:
            probs.append("find rep run=%r 应为 %d" % (rep_f.get("run_id"), r_ok["run_id"]))
        if not calls_p or rep_p.get("run_id") != r_bad["run_id"]:
            probs.append("plan rep run=%r 应为 %d" % (rep_p.get("run_id"), r_bad["run_id"]))
        if not (isinstance(pl, dict) and pl.get("ok") is False and pl.get("reason") == "evidence_invalid"):
            probs.append("plan 应拒 evidence_invalid，实得 %r"
                         % (pl.get("reason") if isinstance(pl, dict) else pl,))
        return check(name, not probs, "; ".join(probs[:6]) if probs else
                     "find rep=run#%d 列候选；plan rep=run#%d 拒 evidence_invalid"
                     % (r_ok["run_id"], r_bad["run_id"]))
    finally:
        _rc_unspy("_rc_assess", sf)
        _rc_unspy("_rc_assess", sp)
        st.close()


def c_a3_priority_retained():
    name = "A-3 优先级保留：votes<2 且 E 不过时 find 出 refused(E原因)、plan 出 votes_insufficient；seam 调用顺序不变"
    st = fresh("a3")
    sf = sp = None
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        probs = []
        miss = [n for n in ("_rc_group_stats", "_rc_assess") if _rc_seam(st, n) is None]
        if miss:
            probs.append("缺内部seam %s" % miss)
        a, b = mk_nodes(st, 2, "a3")
        c1 = make_card(st)
        r = pair_run(st, c1["task_card_id"], a, b, evs=("user_confirm", "ab"))
        q = make_card(st)
        calls_f, calls_p = [], []
        if not miss:
            sf = _rc_spy("_rc_assess", calls_f)
            res = f_find(st, task_card_id=q["task_card_id"])
            _rc_unspy("_rc_assess", sf)
            sf = None
            sp = _rc_spy("_rc_assess", calls_p)
            pl = f_plan(st, r["run_id"], q["task_card_id"])
            _rc_unspy("_rc_assess", sp)
            sp = None
        else:
            res = f_find(st, task_card_id=q["task_card_id"])
            pl = f_plan(st, r["run_id"], q["task_card_id"])
        if refused_pair(res, (a, b), "evidence_invalid") is None:
            probs.append("find 未按 E 原因进 refused")
        if find_pair(res, (a, b)) is not None:
            probs.append("find 不应列候选")
        if len(calls_f) != 1:
            probs.append("find 组内 seam 调用=%d（应先评估 1 次）" % len(calls_f))
        if not (isinstance(pl, dict) and pl.get("ok") is False and pl.get("reason") == "votes_insufficient"):
            probs.append("plan 应拒 votes_insufficient，实得 %r"
                         % (pl.get("reason") if isinstance(pl, dict) else pl,))
        if len(calls_p) != 0:
            probs.append("plan 在票数门槛前就调了 seam %d 次（应 0）" % len(calls_p))
        return check(name, not probs, "; ".join(probs[:6]) if probs else
                     "find refused=evidence_invalid(seam 1 次)；plan votes_insufficient(seam 0 次)")
    finally:
        _rc_unspy("_rc_assess", sf)
        _rc_unspy("_rc_assess", sp)
        st.close()


def c_a4_tool_resolve_equivalence():
    name = "A-4 tool 解析等价：plan 只调 1 次 _rc_resolve_tools，按 len(ids1) 切片，actions/expand 与旧逻辑逐项相同"
    st = fresh("a4")
    sa = sr = None
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        probs = []
        a, b = mk_nodes(st, 2, "a4")
        c1, c2 = make_card(st), make_card(st)
        r = pair_run(st, c1["task_card_id"], a, b, tools=(("read", "read"), ("write", "  ")))
        ids1 = [r["call_ids"][0], r["call_ids"][1], "not-an-int", 9999999, r["call_ids"][0]]
        ids2 = [r["call_ids"][2], None, r["call_ids"][3]]
        st.conn.execute("UPDATE run_steps SET tool_call_ids=? WHERE id=?",
                        (json.dumps(ids1), r["step_ids"][0]))
        st.conn.execute("UPDATE run_steps SET tool_call_ids=? WHERE id=?",
                        (json.dumps(ids2), r["step_ids"][1]))
        st.conn.commit()
        pair_run(st, c2["task_card_id"], a, b)
        q = make_card(st)
        calls_a, calls_r = [], []
        sa = _rc_spy("_rc_assess", calls_a)
        sr = _rc_spy("_rc_resolve_tools", calls_r)
        pl = f_plan(st, r["run_id"], q["task_card_id"])
        _rc_unspy("_rc_assess", sa)
        sa = None
        _rc_unspy("_rc_resolve_tools", sr)
        sr = None
        old1, u1 = _old_resolve_tools(st, r["run_id"], ids1)
        old2, u2 = _old_resolve_tools(st, r["run_id"], ids2)
        old_all = old1 + old2
        res_a = calls_a[0]["res"] if calls_a else {}
        ms = (pl.get("macro_step") or {}) if isinstance(pl, dict) else {}
        acts = ms.get("actions") or []
        exp = ms.get("expand") or []
        exp_need = [t not in pc.READ_ONLY_ACTIONS_V1 for t in old_all]
        if _rc_seam(st, "_rc_assess") is None:
            probs.append("缺内部seam _rc_assess")
        if len(calls_r) != 1:
            probs.append("plan 调 _rc_resolve_tools=%d 次（应 1）" % len(calls_r))
        if len(res_a.get("tools") or []) != len(ids1) + len(ids2):
            probs.append("res['tools'] 长度=%r 应为 %d"
                         % (len(res_a.get("tools") or []), len(ids1) + len(ids2)))
        if list(res_a.get("tools") or []) != old_all:
            probs.append("res['tools'] 与旧逻辑不同：%r" % (res_a.get("tools"),))
        if res_a.get("unknown") != (u1 or u2):
            probs.append("res['unknown']=%r 应为 %r" % (res_a.get("unknown"), u1 or u2))
        if not (isinstance(pl, dict) and pl.get("ok") is True):
            probs.append("plan 未成功：%s" % str(pl)[:120])
        if len(acts) != len(old_all):
            probs.append("actions 条数=%d 应为 %d" % (len(acts), len(old_all)))
        else:
            if [x.get("tool_call_id") for x in acts] != list(ids1) + list(ids2):
                probs.append("actions.tool_call_id 与 ids1+ids2 不同")
            if [x.get("tool") for x in acts] != old_all:
                probs.append("actions.tool 与旧逻辑不同：%r" % ([x.get("tool") for x in acts],))
            if [x.get("need_confirm") for x in acts] != exp_need:
                probs.append("actions.need_confirm 与旧逻辑不同")
        if len(exp) != 2:
            probs.append("expand 段数=%d" % len(exp))
        else:
            if list(exp[0].get("tools") or []) != old1 or list(exp[0].get("tool_call_ids") or []) != ids1:
                probs.append("expand[0] 与旧逻辑不同：tools=%r" % (exp[0].get("tools"),))
            if list(exp[1].get("tools") or []) != old2 or list(exp[1].get("tool_call_ids") or []) != ids2:
                probs.append("expand[1] 与旧逻辑不同：tools=%r" % (exp[1].get("tools"),))
        if isinstance(pl, dict) and pl.get("need_confirm_count") != sum(1 for x in exp_need if x):
            probs.append("need_confirm_count=%r 应为 %d"
                         % (pl.get("need_confirm_count"), sum(1 for x in exp_need if x)))
        if ms.get("need_confirm") is not True:
            probs.append("macro_step.need_confirm=%r" % (ms.get("need_confirm"),))
        rf = f_find(st, task_card_id=q["task_card_id"])
        cd = find_pair(rf, (a, b)) or {}
        ts = cd.get("tool_sequence") or {}
        if list(ts.get("tools") or []) != old_all or ts.get("unknown") is not True:
            probs.append("find tool_sequence 与旧逻辑不同：%r unknown=%r"
                         % (ts.get("tools"), ts.get("unknown")))
        return check(name, not probs, "; ".join(probs[:6]) if probs else
                     "_rc_resolve_tools 1 次；tools=%r；actions=%d、expand 两段与旧逻辑逐项相同"
                     % (old_all, len(acts)))
    finally:
        _rc_unspy("_rc_assess", sa)
        _rc_unspy("_rc_resolve_tools", sr)
        st.close()


def c_a5_guard_retained():
    name = "A-5 守卫保留：_rc_scan 的 int(task_card_id) 守卫在位、card_id 恒为 int；_rc_group_stats 的 votes 过滤 None"
    st = fresh("a5")
    try:
        e = boot(st)
        if e:
            return check(name, False, e)
        probs = []
        src = (HERE / "path_compress.py").read_text(encoding="utf-8")
        idx = src.find("def _rc_scan")
        seg = src[idx:idx + 2500] if idx >= 0 else ""
        if not re.search(r'card_id\s*=\s*int\(row\[["\']task_card_id["\']\]\)', seg):
            probs.append("_rc_scan 缺 int(task_card_id) 守卫")
        gs = _rc_seam(st, "_rc_group_stats")
        if gs is None:
            probs.append("缺内部seam _rc_group_stats")
        else:
            v, rids = gs([{"card_id": 1, "run_id": 3}, {"card_id": 1, "run_id": 5},
                          {"card_id": None, "run_id": 4}, {"card_id": 2, "run_id": 6}])
            if v != 2 or rids != [3, 4, 5, 6]:
                probs.append("_rc_group_stats votes=%r run_ids=%r 应为 2/[3,4,5,6]" % (v, rids))
        a, b = mk_nodes(st, 2, "a5")
        c1, c2 = make_card(st), make_card(st)
        pair_run(st, c1["task_card_id"], a, b)
        pair_run(st, c2["task_card_id"], a, b)
        occs = (st._rc_scan() or {}).get((a, b)) or []
        bad = [o for o in occs
               if isinstance(o.get("card_id"), bool) or not isinstance(o.get("card_id"), int)]
        if len(occs) != 2 or bad:
            probs.append("_rc_scan occs=%d card_id 非 int=%d" % (len(occs), len(bad)))
        return check(name, not probs, "; ".join(probs[:6]) if probs else
                     "守卫在位；votes 过滤 None；_rc_scan 2 个 occ 的 card_id 都是 int")
    finally:
        st.close()


CHECKS = [
    ("R1", c_r1_constants),
    ("R2", c_r2_whitelist_same_object),
    ("R3", c_r3_default_off),
    ("R4", c_r4_switch_bool_only),
    ("R5", c_r5_toggle_back),
    ("R6", c_r6_route_off_golden),
    ("R7", c_r7_candidates_from_run_steps),
    ("R8", c_r8_two_votes_threshold),
    ("R9", c_r9_vote_counting),
    ("R10", c_r10_adjacent_index),
    ("R11", c_r11_node_shape),
    ("R12", c_r12_run_with_failed_step_excluded),
    ("R13", c_r13_eligibility),
    ("R14", c_r14_e1_output_input),
    ("R15", c_r15_e1_norm_equal_only),
    ("R16", c_r16_e3_tool_sequence),
    ("R17", c_r17_e5_evidence),
    ("R18", c_r18_e6_risk),
    ("R19", c_r19_e7_e8_redlines_and_need_confirm),
    ("R20", c_r20_cost_not_worse),
    ("R21", c_r21_null_dim_unknown),
    ("R22", c_r22_plan_expand_and_ro),
    ("R23", c_r23_one_event_priority),
    ("R24", c_r24_detail_canonical),
    ("R25", c_r25_readonly_boundary),
    ("RC-1", c_rc1_seven_dims_all_equal),
    ("RC-2", c_rc2_pseudo_evidence_rejected),
    ("RC-3", c_rc3_null_world_minimal),
    ("RC-4", c_rc4_registered_gate),
    ("RC-4a", c_rc4_long_run_ids_audit),
    ("RC-4b", c_rc4_planned_detail_audit),
    ("A-1", c_a1_cross_entry_consistency),
    ("A-2", c_a2_rep_anchor_retained),
    ("A-3", c_a3_priority_retained),
    ("A-4", c_a4_tool_resolve_equivalence),
    ("A-5", c_a5_guard_retained),
]


def main():
    global TMP
    TMP = tempfile.mkdtemp(prefix="path_compress_red_")
    try:
        for _name, fn in CHECKS:
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                check(_name, False, "异常：%s: %s" % (type(exc).__name__, str(exc)[:160]))
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    n_pass = sum(1 for x in LINES if x.startswith("PASS "))
    n_fail = len(LINES) - n_pass
    verdict = "PASS" if (n_fail == 0 and len(CHECKS) == 36 and len(LINES) == 36) else "FAIL"
    print("合计: 共 %d 项 / 通过 %d / 失败 %d / 期望 %d → %s"
          % (len(LINES), n_pass, n_fail, len(CHECKS), verdict))
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
