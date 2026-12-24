# -*- coding: utf-8 -*-
"""F2-ROUTE-03 节点自创（node creation）契约测试：T1–T20 + B1 令牌边界补测。

红基线：干净 1849bc0 上 10 个公开接口未实现，本套件在基线上应当是有效红（缺接口/缺状态/缺字段），
不是导入或路径错误。

契约约定（见 规格_F2-ROUTE-03_20261224.md §4、§7 与 B2 票 01–08）：
- 10 个公开接口：8 个节点接口 + record_user_confirm（受信用户确认入口）+ check_low_efficiency（低效扫描）；
  不存在公开入口 record_node_support。
- 用户确认令牌边界：用户界面（launcher.AppState）持有本次运行的 App 令牌；Store.record_user_confirm
  只接受该令牌（常量时间比较），进程内未注册 App 令牌、令牌缺失或错误一律拒绝并写 user_confirm_rejected；
  调用方传 actor 且不为 'user' 一律拒绝。HTTP 通道为 POST /api/user-confirm，头 X-App-Token。
- 引擎（promote_candidate / merge_decision / retire_node / reopen_node）只认 record_user_confirm 写入的
  user_confirm 事件 id，其他来源的 user_confirm 事件不算；user_confirm 的 actor 与候选 proposed_by 相同则拒绝。
- 新事件全部 scope='shadow'；不改 schema（仍 12）；不改 DEFAULT_PARAMS / SCOPES；不写死 new_node_ratio。
- 只用临时库；不碰默认库 pheromone.db。
"""
from __future__ import annotations

import hashlib
import inspect
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

sys.dont_write_bytecode = True
FW = Path(__file__).resolve().parent
if str(FW) not in sys.path:
    sys.path.insert(0, str(FW))

import launcher  # noqa: E402
import pheromone_engine as pe  # noqa: E402

TMP = ""
LINES: list[str] = []
IFACES = (
    "set_node_creation", "propose_from_step", "check_merge", "promote_candidate",
    "merge_decision", "expire_candidates", "retire_node", "reopen_node",
    "record_user_confirm", "check_low_efficiency",
)
SIGS = {
    "set_node_creation": ["enabled"],
    "propose_from_step": ["run_id", "step_id", "title", "trigger", "proposed_by", "body", "tool"],
    "check_merge": ["draft_id", "target_id"],
    "promote_candidate": ["draft_id", "user_confirm_event_id"],
    "merge_decision": ["draft_id", "target_id", "user_confirm_event_id"],
    "expire_candidates": ["now"],
    "retire_node": ["node_id", "policy", "user_confirm_event_id"],
    "reopen_node": ["node_id", "run_id", "step_id", "user_confirm_event_id"],
    "record_user_confirm": ["run_id", "node_id", "content", "channel", "app_token"],
    "check_low_efficiency": ["node_id"],
}
SNAP_TABLES = ("nodes", "edges", "drafts", "runs", "run_steps", "tool_calls",
               "node_versions", "attribution_ledger", "merge_conflicts", "params")
DAY14 = 14 * 86400


def check(name: str, cond, detail: str = "") -> bool:
    line = ("PASS " if cond else "FAIL ") + name + ((" | " + detail) if detail else "")
    print(line)
    LINES.append(line)
    return bool(cond)


def db_file(sub: str) -> Path:
    d = Path(TMP) / sub
    d.mkdir(parents=True, exist_ok=True)
    return d / "nc.db"


def open_store(sub: str):
    return pe.Store(str(db_file(sub)))


def with_app(sub: str):
    db = db_file(sub)
    state = launcher.AppState(db, base=db.parent)
    st = pe.Store(str(db))
    fn = fn_of(st, "set_node_creation")
    if fn is not None:
        fn(True)
    return st, state


def fn_of(st, name: str):
    f = getattr(st, name, None)
    return f if callable(f) else None


def call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except Exception as exc:
        return {"_exc": type(exc).__name__, "_msg": str(exc)[:200]}


def call_confirm(st, *a, **kw):
    f = fn_of(st, "record_user_confirm")
    if f is None:
        return None
    return call(f, *a, **kw)


def do(st, name: str, *a, **kw):
    f = fn_of(st, name)
    return None if f is None else call(f, *a, **kw)


def blocked(r) -> bool:
    if r is None:
        return False
    if isinstance(r, dict):
        if "_exc" in r:
            return True
        return r.get("ok") is False
    return False


def accepted(r) -> bool:
    if r is None or isinstance(r, bool):
        return False
    if isinstance(r, int):
        return True
    if isinstance(r, dict):
        return "_exc" not in r and r.get("ok") is not False
    return False


def ev_rows(st, kind=None, run_id=None):
    sql = "SELECT * FROM events WHERE 1=1"
    args = []
    if kind is not None:
        sql += " AND kind=?"
        args.append(kind)
    if run_id is not None:
        sql += " AND run_id=?"
        args.append(run_id)
    sql += " ORDER BY id"
    return [dict(r) for r in st.conn.execute(sql, tuple(args)).fetchall()]


def evd(row) -> dict:
    try:
        d = json.loads(row["detail"] or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def cnt(st, table: str, where: str = "", args=()) -> int:
    return int(st.conn.execute("SELECT COUNT(*) FROM %s %s" % (table, where), args).fetchone()[0])


def table_sig(st, tables=SNAP_TABLES) -> dict:
    out = {}
    for t in tables:
        try:
            rows = st.conn.execute("SELECT * FROM %s ORDER BY id" % t).fetchall()
        except sqlite3.Error:
            rows = st.conn.execute("SELECT * FROM %s" % t).fetchall()
        payload = json.dumps([list(r) for r in rows], ensure_ascii=False, default=str)
        out[t] = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return out


def diff_sig(a: dict, b: dict) -> list:
    return [k for k in a if a.get(k) != b.get(k)]


def mk_run(st, path=None) -> int:
    return st.log_run("候选查询", list(path or []), [], 0, 0.0, False)


def mk_step(st, run_id, idx=1, with_call=True, with_ev=True, validation="success",
            node_ids=None, tool="tool-x", input_summary="查到 A", output_summary="输出 A",
            evidence="auto"):
    cid = st.log_tool_call(run_id, 0, tool, True, "执行成功", status="success") if with_call else None
    if evidence == "auto":
        ev_str = json.dumps(["tool_call:%d" % cid], ensure_ascii=False) if (with_ev and cid) else None
    else:
        ev_str = evidence
    err = "校验未通过" if validation in ("failed", "partial") else ""
    sid = st.add_run_step(
        run_id, idx, node_ids=list(node_ids or []),
        tool_call_ids=[cid] if cid else None,
        input_summary=input_summary, output_summary=output_summary,
        validation=validation, error=err, evidence=ev_str,
        duration_ms=1500, fix_count=0, risk_flag="low")
    return {"run": run_id, "step": sid, "call": cid, "ev": ev_str}


def prep(sub: str):
    st = open_store(sub)
    do(st, "set_node_creation", True)
    return st


def propose(st, run_id, step_id, title="候选标题", trigger="候选 触发词",
            proposed_by="tester-1", body="候选正文", tool="tool-x"):
    f = fn_of(st, "propose_from_step")
    if f is None:
        return None
    return call(f, run_id, step_id, title, trigger, proposed_by, body=body, tool=tool)


def draft_rows(st):
    return [dict(r) for r in st.conn.execute("SELECT * FROM drafts ORDER BY id").fetchall()]


def last_draft_id(st):
    rows = draft_rows(st)
    return int(rows[-1]["id"]) if rows else None


def origin_of(row) -> dict:
    try:
        d = json.loads(row.get("origin") or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def add_support(st, draft_id, run_id, step_id, proposed_by="tester-1", **extra):
    d = {"v": 1, "draft_id": int(draft_id), "run_id": int(run_id), "step_id": int(step_id),
         "validation": "success", "evidence": ["tool_call:1"], "cost_ms": 1500,
         "cost_tool_calls": None, "verified_by": "tool", "proposed_by": proposed_by,
         "actor": proposed_by}
    d.update(extra)
    return st.add_event(run_id, None, "candidate_support", "shadow", 0.0,
                        json.dumps(d, ensure_ascii=False, separators=(",", ":")))


def one_candidate(st, title="候选标题", trigger="候选 触发词", proposed_by="tester-1",
                  body="候选正文", tool="tool-x", in_sum="查到 A", out_sum="输出 A"):
    run = mk_run(st)
    fx = mk_step(st, run, input_summary=in_sum, output_summary=out_sum, tool=tool)
    propose(st, run, fx["step"], title=title, trigger=trigger,
            proposed_by=proposed_by, body=body, tool=tool)
    did = last_draft_id(st)
    return did, run, fx


def add_second_support(st, did, proposed_by="tester-1", in_sum="查到 A", out_sum="输出 A",
                       tool="tool-x"):
    if not did:
        return None, None
    run = mk_run(st)
    fx = mk_step(st, run, input_summary=in_sum, output_summary=out_sum, tool=tool)
    add_support(st, did, run, fx["step"], proposed_by=proposed_by)
    return run, fx


def two_support_candidate(st, title="候选标题", trigger="候选 触发词", proposed_by="tester-1",
                          body="候选正文", tool="tool-x", in_sum="查到 A", out_sum="输出 A"):
    did, run1, fx1 = one_candidate(st, title=title, trigger=trigger, proposed_by=proposed_by,
                                   body=body, tool=tool, in_sum=in_sum, out_sum=out_sum)
    if not did:
        return None, (run1, fx1), (None, None)
    run2, fx2 = add_second_support(st, did, proposed_by=proposed_by, in_sum=in_sum,
                                   out_sum=out_sum, tool=tool)
    return did, (run1, fx1), (run2, fx2)


def low_eff_runs(st, nid, n_success=2, n_failed=8, tag="L"):
    total = n_success + n_failed
    st.set_attribution_shadow(True)
    for i in range(total):
        run = st.log_run("%s查询%d" % (tag, i), [nid], [0.9], 1, 0.0, False)
        outcome = "success" if i < n_success else "failed"
        step = st.add_run_step(run, 1, node_ids=[nid], validation=outcome,
                               error=("失败" if outcome == "failed" else ""),
                               evidence=json.dumps(["fact:ok"]))
        st.record_attribution(run, nid, outcome, "fact", evidence="fact:ok", step_id=step)


def retired_node(st, title="低效节点", trigger="低效 触发", token_env=None):
    nid = st.add_node(title, trigger, "正文", "tool-x", pheromone=0.5)
    low_eff_runs(st, nid)
    eid = None
    if token_env is not None:
        run_any = int(st.conn.execute("SELECT MIN(run_id) FROM attribution_ledger").fetchone()[0])
        eid = call_confirm(st, run_any, content="确认退役", app_token=token_env)
    return nid, eid


def c_ifaces():
    st = open_store("ifaces")
    try:
        missing = [n for n in IFACES if fn_of(st, n) is None]
        extra = fn_of(st, "record_node_support") is not None
        return (not missing and not extra), "missing=%s extra_record_node_support=%s" % (missing, extra)
    finally:
        st.close()


def c_signatures():
    st = open_store("sigs")
    try:
        fns = {n: fn_of(st, n) for n in IFACES}
        missing = [n for n, f in fns.items() if f is None]
        if missing:
            return False, "missing=%s" % missing
        bad = []
        for name, params in SIGS.items():
            sig = inspect.signature(fns[name])
            got = list(sig.parameters)
            if got != params:
                bad.append("%s:%s!=%s" % (name, got, params))
        def par(n, p):
            return inspect.signature(fns[n]).parameters[p]
        if par("propose_from_step", "proposed_by").default is not inspect.Parameter.empty:
            bad.append("proposed_by 不得有默认值")
        if par("propose_from_step", "body").default != "" or par("propose_from_step", "tool").default != "":
            bad.append("body/tool 默认应为空串")
        if par("retire_node", "user_confirm_event_id").default is not inspect.Parameter.empty:
            bad.append("retire_node 的 user_confirm_event_id 应为必填")
        for n in ("promote_candidate", "merge_decision", "reopen_node"):
            if par(n, "user_confirm_event_id").default is not None:
                bad.append("%s 的 user_confirm_event_id 默认应为 None" % n)
        rp = inspect.signature(fns["record_user_confirm"]).parameters
        if rp["channel"].kind is not inspect.Parameter.KEYWORD_ONLY or rp["channel"].default != "user_ui":
            bad.append("record_user_confirm.channel 应为仅关键字且默认 user_ui")
        if rp["app_token"].kind is not inspect.Parameter.KEYWORD_ONLY or rp["app_token"].default is not None:
            bad.append("record_user_confirm.app_token 应为仅关键字且默认 None")
        if rp["node_id"].default is not None or rp["content"].default is not None:
            bad.append("node_id/content 默认应为 None")
        if "stats" in inspect.signature(fns["retire_node"]).parameters:
            bad.append("retire_node 不得接受 stats")
        if "actor" in rp:
            bad.append("record_user_confirm 不得暴露 actor 形参")
        if inspect.signature(fns["expire_candidates"]).parameters["now"].default is not None:
            bad.append("expire_candidates.now 默认应为 None")
        return (not bad), "bad=%s" % bad
    finally:
        st.close()


def c_schema_unchanged():
    st = open_store("schema")
    try:
        row = st.conn.execute("PRAGMA user_version").fetchone()
        got = int(row[0]) if row else -1
        ok = (int(pe.SCHEMA_VERSION) == 13 and got == 13
              and "node_creation_enabled" not in pe.DEFAULT_PARAMS
              and len(pe.SCOPES) == 10 and len(set(pe.SCOPES)) == 10)
        return ok, "SCHEMA_VERSION=%s user_version=%s scopes=%d default_params_has_switch=%s" % (
            pe.SCHEMA_VERSION, got, len(pe.SCOPES), "node_creation_enabled" in pe.DEFAULT_PARAMS)
    finally:
        st.close()


def c_switch_default():
    st = open_store("sw_default")
    try:
        row = st.conn.execute("SELECT v FROM params WHERE k='node_creation_enabled'").fetchone()
        ok = (row is None and st.get_param("node_creation_enabled") == 0.0
              and "node_creation_enabled" not in pe.DEFAULT_PARAMS)
        return ok, "row=%s param=%s" % (row, st.get_param("node_creation_enabled"))
    finally:
        st.close()


def c_switch_toggle():
    st = open_store("sw_toggle")
    try:
        if fn_of(st, "set_node_creation") is None:
            return False, "缺 set_node_creation"
        r1 = do(st, "set_node_creation", True)
        ev1 = ev_rows(st, "node_creation_switch")
        d1 = evd(ev1[0]) if ev1 else {}
        pr1 = st.conn.execute("SELECT v FROM params WHERE k='node_creation_enabled'").fetchone()
        ok1 = (accepted(r1) and st.get_param("node_creation_enabled") == 1.0
               and pr1 is not None and float(pr1[0]) == 1.0
               and len(ev1) == 1 and ev1[0]["scope"] == "shadow"
               and d1.get("v") == 1 and d1.get("enabled") is True and d1.get("actor") == "user")
        r2 = do(st, "set_node_creation", False)
        ev2 = ev_rows(st, "node_creation_switch")
        d2 = evd(ev2[-1]) if len(ev2) == 2 else {}
        pr2 = st.conn.execute("SELECT v FROM params WHERE k='node_creation_enabled'").fetchone()
        ok2 = (accepted(r2) and st.get_param("node_creation_enabled") == 0.0
               and pr2 is not None and float(pr2[0]) == 0.0
               and len(ev2) == 2 and d2.get("enabled") is False and d2.get("actor") == "user")
        return (ok1 and ok2), "open=%s close=%s events=%d d1=%s d2=%s" % (ok1, ok2, len(ev2), d1, d2)
    finally:
        st.close()


def c_switch_block():
    st = open_store("sw_block")
    try:
        run = mk_run(st)
        fx = mk_step(st, run)
        nid = st.add_node("旧节点", "旧节点 触发", "正文", "")
        did = st.add_draft("旧草稿", "旧草稿 触发", "正文", "", "{}")
        calls = (
            ("propose_from_step", (fx["run"], fx["step"], "标题", "触发", "tester-1"), {}),
            ("promote_candidate", (did,), {}),
            ("retire_node", (nid, "low_efficiency_v1", None), {}),
            ("reopen_node", (nid, fx["run"], fx["step"]), {}),
        )
        missing = [n for n, _, _ in calls if fn_of(st, n) is None]
        if missing:
            return False, "missing=%s" % missing
        before = table_sig(st, ("nodes", "edges", "drafts", "runs", "run_steps",
                                "node_versions", "attribution_ledger", "params"))
        res = {}
        for n, a, kw in calls:
            res[n] = call(fn_of(st, n), *a, **kw)
        ok_reason = all(isinstance(r, dict) and r.get("ok") is False
                        and r.get("reason") == "node_creation_disabled" for r in res.values())
        ev = ev_rows(st, "node_creation_blocked")
        after = table_sig(st, ("nodes", "edges", "drafts", "runs", "run_steps",
                               "node_versions", "attribution_ledger", "params"))
        ok = (ok_reason and len(ev) == 4 and all(e["scope"] == "shadow" for e in ev)
              and not diff_sig(before, after))
        return ok, "res=%s blocked_ev=%d changed=%s" % (res, len(ev), diff_sig(before, after))
    finally:
        st.close()


def _seed_compare_db(sub: str, switch_on: bool):
    st = open_store(sub)
    ns = []
    for i in range(4):
        ns.append(st.add_node("节点%d" % i, "查询 词 %d 说明" % i, "正文%d" % i, "tool-x"))
    st.bump_edge(ns[0], ns[1], 0.5)
    st.bump_edge(ns[1], ns[2], 0.4)
    if switch_on:
        r = do(st, "set_node_creation", True)
        if fn_of(st, "set_node_creation") is None:
            st.close()
            return None, None, "缺 set_node_creation"
        if not accepted(r):
            st.close()
            return None, None, "set_node_creation(True) 被拒: %s" % (r,)
    eng = pe.Engine(st, seed=20261224)
    res = eng.route("查询 词 1 说明", k=3, ant_shuffle_seed=7)
    norm = {
        "path": [int(n["id"]) for n in res.nodes],
        "scores": [round(float(x), 9) for x in res.scores],
        "status": res.status,
    }
    run = st.conn.execute("SELECT query, path, scores, candidates, epsilon, cold, evidence"
                          " FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    norm["runs"] = [run["query"], run["path"], run["scores"], run["evidence"]]
    sw = st.conn.execute("SELECT v FROM params WHERE k='node_creation_enabled'").fetchone()
    sw_ok = (sw is not None and float(sw[0]) == 1.0) if switch_on else (sw is None)
    if not sw_ok:
        st.close()
        return None, None, "开关行与期望不符 switch_on=%s row=%s" % (switch_on, sw)
    nrows = [list(r) for r in st.conn.execute(
        "SELECT id, title, trigger, body, tool, pheromone, visits, status, version"
        " FROM nodes ORDER BY id").fetchall()]
    sig = table_sig(st, ("edges", "drafts"))
    sig["nodes"] = hashlib.sha256(
        json.dumps(nrows, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()
    prow = [list(r) for r in st.conn.execute(
        "SELECT k, v FROM params WHERE k<>'node_creation_enabled' ORDER BY k").fetchall()]
    sig["params_rest"] = hashlib.sha256(
        json.dumps(prow, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()
    st.close()
    return norm, sig, ""


def c_switch_compare():
    if fn_of(open_store("cmp_probe"), "set_node_creation") is None:
        return False, "缺 set_node_creation"
    off_n, off_s, err1 = _seed_compare_db("cmp_off", False)
    on_n, on_s, err2 = _seed_compare_db("cmp_on", True)
    if off_n is None or on_n is None:
        return False, "off=%s on=%s" % (err1, err2)
    if diff_sig(off_n, on_n):
        return False, "route 不同: %s off=%s on=%s" % (diff_sig(off_n, on_n), off_n, on_n)
    d = diff_sig(off_s, on_s)
    return (not d), "route 一致; 表哈希差异=%s" % d


def c_old_behavior_unchanged():
    route_sig = list(inspect.signature(pe.Engine.route).parameters)
    rec_sig = list(inspect.signature(pe.Engine.record_feedback).parameters)
    undo_sig = list(inspect.signature(pe.Engine.undo_feedback).parameters)
    prop_sig = list(inspect.signature(pe.Engine.propose_node).parameters)
    appr_sig = list(inspect.signature(pe.Engine.approve_draft).parameters)
    prune_sig = list(inspect.signature(pe.Engine.prune).parameters)
    rest_sig = list(inspect.signature(pe.Store.restore_node).parameters)
    attr_sig = list(inspect.signature(pe.Store.record_attribution).parameters)
    ok = (route_sig[:3] == ["self", "query", "k"]
          and rec_sig[:5] == ["self", "run_id", "score", "used_ids", "source"]
          and undo_sig[:2] == ["self", "run_id"]
          and appr_sig[:3] == ["self", "draft_id", "force_new"]
          and prop_sig[:5] == ["self", "title", "trigger", "body", "tool"]
          and prune_sig == ["self"] and rest_sig == ["self", "node_id"]
          and attr_sig[:6] == ["self", "run_id", "node_id", "local_outcome", "verified_by", "evidence"])
    return ok, "route=%s record_feedback=%s approve_draft=%s" % (route_sig, rec_sig, appr_sig)


def c_t1_no_trace():
    st = prep("t1")
    try:
        run = mk_run(st)
        fx = mk_step(st, run, with_call=False, with_ev=False)
        before = table_sig(st, ("drafts", "nodes"))
        r = propose(st, run, fx["step"])
        ok = (fn_of(st, "propose_from_step") is not None and blocked(r)
              and cnt(st, "drafts") == 0 and cnt(st, "events", "WHERE kind='candidate_support'") == 0
              and not diff_sig(before, table_sig(st, ("drafts", "nodes"))))
        return ok, "r=%s drafts=%d" % (r, cnt(st, "drafts"))
    finally:
        st.close()


def c_t2_not_success():
    st = prep("t2")
    try:
        bad = []
        for i, v in enumerate(("failed", "partial", "unknown")):
            run = mk_run(st)
            fx = mk_step(st, run, validation=v)
            r = propose(st, run, fx["step"], title="候选%d" % i)
            if not blocked(r):
                bad.append((v, r))
        ok = (fn_of(st, "propose_from_step") is not None and not bad
              and cnt(st, "drafts") == 0 and cnt(st, "events", "WHERE kind='candidate_support'") == 0)
        return ok, "bad=%s drafts=%d" % (bad, cnt(st, "drafts"))
    finally:
        st.close()


def c_t3_run_step_mismatch():
    st = prep("t3")
    try:
        r_a = mk_run(st)
        mk_step(st, r_a)
        r_b = mk_run(st)
        fx_b = mk_step(st, r_b)
        r1 = propose(st, r_a, fx_b["step"])
        r2 = propose(st, 999999, fx_b["step"])
        ok = (fn_of(st, "propose_from_step") is not None and blocked(r1) and blocked(r2)
              and cnt(st, "drafts") == 0)
        return ok, "cross=%s ghost=%s" % (r1, r2)
    finally:
        st.close()


def c_t3b_step_has_nodes():
    st = prep("t3b")
    try:
        nid = st.add_node("已有节点", "已有 触发", "正文", "tool-x")
        run = mk_run(st, [nid])
        fx = mk_step(st, run, node_ids=[nid])
        r = propose(st, run, fx["step"])
        ok = fn_of(st, "propose_from_step") is not None and blocked(r) and cnt(st, "drafts") == 0
        return ok, "r=%s" % (r,)
    finally:
        st.close()


def c_t4_title_trigger_nonempty():
    st = prep("t4a")
    try:
        run = mk_run(st)
        fx = mk_step(st, run)
        outs = [propose(st, run, fx["step"], title="  ", trigger="触发"),
                propose(st, run, fx["step"], title="标题", trigger="   "),
                propose(st, run, fx["step"], title="", trigger="")]
        ok = (fn_of(st, "propose_from_step") is not None and all(blocked(x) for x in outs)
              and cnt(st, "drafts") == 0)
        r_empty_bt = propose(st, run, fx["step"], title="有标题", trigger="有触发", body="", tool="")
        ok2 = accepted(r_empty_bt) and cnt(st, "drafts") == 1
        return (ok and ok2), "outs=%s empty_body_tool=%s" % (outs, r_empty_bt)
    finally:
        st.close()


def c_t5_candidate_support_event():
    st = prep("t5")
    try:
        run = mk_run(st)
        fx = mk_step(st, run)
        r = propose(st, run, fx["step"])
        rows = draft_rows(st)
        if fn_of(st, "propose_from_step") is None or not rows:
            return False, "r=%s drafts=%d" % (r, len(rows))
        d = rows[0]
        o = origin_of(d)
        evs = ev_rows(st, "candidate_support")
        detail = evd(evs[0]) if evs else {}
        need_ev = ("draft_id", "run_id", "step_id", "validation", "evidence", "cost",
                   "verified_by", "proposed_by", "actor")
        need_o = ("kind", "run_id", "step_id", "evidence", "cost_ms", "cost_tool_calls",
                  "verified_by", "proposed_by", "actor")
        ok = (accepted(r) and d["status"] == "candidate" and d["merge_target"] is None
              and o.get("kind") == "run_step" and o.get("run_id") == run and o.get("step_id") == fx["step"]
              and o.get("proposed_by") == "tester-1" and o.get("actor") == "tester-1"
              and o.get("verified_by") in ("tool", "fact", "user")
              and o.get("cost_ms") == 1500 and o.get("cost_tool_calls") is None
              and o.get("evidence")
              and len(evs) == 1 and evs[0]["scope"] == "shadow"
              and all(k in detail for k in need_ev) and all(k in o for k in need_o)
              and detail.get("draft_id") == d["id"] and detail.get("run_id") == run
              and detail.get("step_id") == fx["step"] and detail.get("validation") == "success"
              and detail.get("proposed_by") == "tester-1" and detail.get("actor") == "tester-1"
              and detail.get("verified_by") in ("tool", "fact", "user")
              and len(pe.SCOPES) == 10)
        return ok, "draft=%s origin=%s ev=%s" % (d, o, detail)
    finally:
        st.close()


def c_t15_runs_path_not_evidence():
    st = prep("t15")
    try:
        nid = st.add_node("路径节点", "路径 触发", "正文", "tool-x")
        run = st.log_run("带路径", [nid], [0.9], 1, 0.0, False)
        r = propose(st, run, 987654)
        ok = (fn_of(st, "propose_from_step") is not None and blocked(r)
              and cnt(st, "drafts") == 0 and cnt(st, "events", "WHERE kind='candidate_support'") == 0)
        return ok, "r=%s" % (r,)
    finally:
        st.close()


def c_t21_proposed_by():
    st = prep("t21")
    try:
        run = mk_run(st)
        fx = mk_step(st, run)
        f = fn_of(st, "propose_from_step")
        if f is None:
            return False, "缺 propose_from_step"
        outs = [call(f, run, fx["step"], "标题", "触发", ""),
                call(f, run, fx["step"], "标题", "触发", "   "),
                call(f, run, fx["step"], "标题", "触发", None),
                call(f, run, fx["step"], "标题", "触发")]
        ok_rej = all(blocked(x) for x in outs) and cnt(st, "drafts") == 0
        r = propose(st, run, fx["step"], title="有提出者", trigger="触发词", proposed_by="agent-a")
        rows = draft_rows(st)
        d = rows[0] if rows else {}
        o = origin_of(d)
        evs = ev_rows(st, "candidate_support")
        det = evd(evs[-1]) if evs else {}
        ok_ok = (accepted(r) and o.get("proposed_by") == "agent-a" and o.get("actor") == "agent-a"
                 and det.get("proposed_by") == "agent-a" and det.get("actor") == "agent-a")
        return (ok_rej and ok_ok), "rejects=%s o=%s det=%s" % ([blocked(x) for x in outs], o, det)
    finally:
        st.close()


def c_t4_dup_marks_only():
    st = prep("t4dup")
    try:
        did1, run1, fx1 = one_candidate(st, title="相同标题", trigger="相同 触发", in_sum="查到 A")
        nid = st.add_node("相同标题", "相同 触发", "已有正文", "tool-x")
        st.set_param("merge_threshold", 0.72)
        run2 = mk_run(st)
        fx2 = mk_step(st, run2, input_summary="查到 A", output_summary="输出 A")
        propose(st, run2, fx2["step"], title="相同标题", trigger="相同 触发")
        rows = draft_rows(st)
        if len(rows) < 2:
            return False, "drafts=%d" % len(rows)
        d2 = rows[-1]
        o2 = origin_of(d2)
        d1 = st.get_draft(did1)
        pdup = ev_rows(st, "possible_duplicate")
        targets = [o.get("possible_duplicate_of") for o in (origin_of(d1), o2)]
        hit = any(t in ("#%d" % did1, "#%d" % nid, did1, nid) or
                  str(did1) in str(t) or str(nid) in str(t) for t in targets if t is not None)
        ok = (len(rows) == 2 and d1["status"] == "candidate" and d2["status"] == "candidate"
              and d1["merge_target"] is None and d2["merge_target"] is None
              and hit and len(pdup) >= 1 and all(e["scope"] == "shadow" for e in pdup)
              and cnt(st, "events", "WHERE kind='draft_merged'") == 0)
        return ok, "targets=%s pdup=%d statuses=%s/%s" % (targets, len(pdup), d1["status"], d2["status"])
    finally:
        st.close()


def c_t4_check_merge():
    st = prep("t4cm")
    try:
        did_a, _, _ = one_candidate(st, title="合并甲", trigger="合并 触发", in_sum="查到 A", out_sum="输出 A")
        did_b, _, _ = one_candidate(st, title="合并甲", trigger="合并  触发", in_sum="查到 A", out_sum="输出 A")
        did_c, _, _ = one_candidate(st, title="合并丙", trigger="合并 触发", in_sum="", out_sum="输出 A")
        did_d, _, _ = one_candidate(st, title="合并丁", trigger="合并 触发", in_sum="查到 B", out_sum="输出 A")
        f = fn_of(st, "check_merge")
        if f is None or not did_a:
            return False, "缺 check_merge 或候选未建"
        before = table_sig(st)
        r1 = call(f, did_a, did_b)
        r_unknown = call(f, did_c, did_a)
        r_mis = call(f, did_d, did_a)
        after = table_sig(st)
        if not isinstance(r1, dict) or "_exc" in r1:
            return False, "r1=%s" % (r1,)
        fields = r1.get("fields") or {}
        ok1 = (r1.get("ok") is True and r1.get("need_user_confirm") is False
               and r1.get("mismatched") == []
               and fields.get("tool") == "match" and fields.get("input") == "match"
               and fields.get("output") == "match" and fields.get("trigger") == "match"
               and fields.get("evidence") == "match")
        fu = (r_unknown.get("fields") or {}) if isinstance(r_unknown, dict) else {}
        ok_u = (isinstance(r_unknown, dict) and r_unknown.get("ok") is not True
                and r_unknown.get("need_user_confirm") is True and fu.get("input") == "unknown")
        fm = (r_mis.get("fields") or {}) if isinstance(r_mis, dict) else {}
        ok_m = (isinstance(r_mis, dict) and r_mis.get("ok") is False
                and fm.get("input") == "mismatch" and "input" in (r_mis.get("mismatched") or []))
        ok_ro = not diff_sig(before, after)
        return (ok1 and ok_u and ok_m and ok_ro), "match=%s unknown=%s mismatch=%s readonly=%s" % (
            ok1, ok_u, ok_m, ok_ro)
    finally:
        st.close()


def c_t4_evidence_check():
    st = prep("t4ev")
    try:
        run1 = mk_run(st)
        step1 = st.add_run_step(run1, 1, tool_call_ids=None, input_summary="查到 A",
                                output_summary="输出 A", validation="success",
                                evidence=json.dumps(["tool_call:999999"]), duration_ms=1)
        propose(st, run1, step1, title="坏证据甲", trigger="坏证据 触发")
        did_bad = last_draft_id(st)
        did_ok, _, _ = one_candidate(st, title="好证据乙", trigger="坏证据 触发", in_sum="查到 A", out_sum="输出 A")
        f = fn_of(st, "check_merge")
        if f is None or not did_bad:
            return False, "缺 check_merge 或候选未建"
        r = call(f, did_bad, did_ok)
        if not isinstance(r, dict) or "_exc" in r:
            return False, "r=%s" % (r,)
        fields = r.get("fields") or {}
        ok = (fields.get("evidence") != "match" and r.get("ok") is not True
              and (r.get("need_user_confirm") is True or "evidence" in (r.get("mismatched") or [])))
        return ok, "fields=%s ok=%s need=%s mismatched=%s" % (
            fields, r.get("ok"), r.get("need_user_confirm"), r.get("mismatched"))
    finally:
        st.close()


def c_t4_merge_decision():
    st, state = with_app("t4md")
    try:
        did_a, run_a, _ = one_candidate(st, title="合甲", trigger="合 触发", in_sum="查到 A", out_sum="输出 A")
        did_b, run_b, _ = one_candidate(st, title="合甲", trigger="合 触发", in_sum="查到 A", out_sum="输出 A")
        did_c, run_c, _ = one_candidate(st, title="合丙", trigger="合 触发", in_sum="", out_sum="输出 A")
        did_d, run_d, _ = one_candidate(st, title="合丁", trigger="合 触发", in_sum="查到 B", out_sum="输出 A")
        md = fn_of(st, "merge_decision")
        if md is None or not did_a:
            return False, "缺 merge_decision 或候选未建"
        r_bool = call(md, did_a, did_b, user_confirmed=True)
        ok_bool = blocked(r_bool) and st.get_draft(did_a)["status"] == "candidate"
        r_full = call(md, did_a, did_b)
        da = st.get_draft(did_a)
        ok_full = (accepted(r_full) and da["status"] == "merged" and da["merge_target"] == did_b
                   and "duplicate_of:#%d" % did_b in (da["reason"] or "")
                   and cnt(st, "events", "WHERE kind='draft_merged' AND scope='shadow'") >= 1)
        r_mis = call(md, did_d, did_b)
        ok_mis = (blocked(r_mis) and st.get_draft(did_d)["status"] == "candidate")
        r_unk = call(md, did_c, did_b)
        ok_unk = (blocked(r_unk) and st.get_draft(did_c)["status"] == "candidate")
        eid_c = call_confirm(st, run_c, content="确认合并丙", app_token=state.token)
        if not isinstance(eid_c, int) or isinstance(eid_c, bool):
            return False, "record_user_confirm 未返回事件id: %s (ok_bool=%s ok_full=%s)" % (
                eid_c, ok_bool, ok_full)
        r_unk_c = call(md, did_c, did_b, user_confirm_event_id=eid_c)
        ok_unk_c = accepted(r_unk_c) and st.get_draft(did_c)["status"] == "merged"
        r_after = call(md, did_d, did_b, user_confirm_event_id=eid_c)
        ok_term = (blocked(r_after) and st.get_draft(did_d)["status"] == "candidate"
                   and cnt(st, "events", "WHERE kind='draft_transition_rejected' AND scope='shadow'") >= 1)
        ok = ok_bool and ok_full and ok_mis and ok_unk and ok_unk_c and ok_term
        return ok, "bool=%s full=%s mis=%s unk=%s unk_confirm=%s terminal=%s" % (
            ok_bool, ok_full, ok_mis, ok_unk, ok_unk_c, ok_term)
    finally:
        st.close()


def c_t22_confirm_token():
    st, state = with_app("t22")
    try:
        run = mk_run(st)
        f = fn_of(st, "record_user_confirm")
        if f is None:
            return False, "缺 record_user_confirm"
        before = table_sig(st, ("nodes", "drafts", "runs", "run_steps", "params",
                                "node_versions", "attribution_ledger"))
        n_ev0 = cnt(st, "events")
        outs = {
            "none": call(f, run, content="确认", app_token=None),
            "noarg": call(f, run, content="确认"),
            "empty": call(f, run, content="确认", app_token=""),
            "wrong": call(f, run, content="确认", app_token="wrong-token-should-fail"),
            "prefix": call(f, run, content="确认", app_token=str(state.token)[:-1]),
        }
        rej_all = all(not accepted(v) for v in outs.values())
        ok_ev = (cnt(st, "events", "WHERE kind='user_confirm'") == 0
                 and cnt(st, "events", "WHERE kind='user_confirm_rejected' AND scope='shadow'") >= 5)
        ok_tbl = not diff_sig(before, table_sig(st, ("nodes", "drafts", "runs", "run_steps", "params",
                                                     "node_versions", "attribution_ledger")))
        ok_grew = cnt(st, "events") >= n_ev0 + 5
        return (rej_all and ok_ev and ok_tbl and ok_grew), "outs=%s rejected_ev=%d" % (
            outs, cnt(st, "events", "WHERE kind='user_confirm_rejected'"))
    finally:
        st.close()


def c_t23_confirm_ok_event():
    st, state = with_app("t23")
    try:
        run = mk_run(st)
        f = fn_of(st, "record_user_confirm")
        if f is None:
            return False, "缺 record_user_confirm"
        r = call(f, run, node_id=None, content="我确认", app_token=state.token)
        evs = ev_rows(st, "user_confirm")
        if not isinstance(r, int) or isinstance(r, bool) or not evs:
            return False, "r=%s user_confirm=%d" % (r, len(evs))
        e = evs[-1]
        d = evd(e)
        ok = (len(evs) == 1 and int(e["id"]) == r and e["scope"] == "shadow"
              and e["run_id"] == run
              and d.get("v") == 1 and d.get("actor") == "user" and d.get("channel") == "user_ui"
              and d.get("run_id") == run and d.get("node_id") is None and d.get("content") == "我确认")
        r_cli = call(f, run, content="照抄", channel="cli", app_token=state.token)
        ok_cli = blocked(r_cli) and len(ev_rows(st, "user_confirm")) == 1
        nid = st.add_node("确认节点", "确认 触发", "正文", "tool-x")
        r_node = call(f, run, node_id=nid, content="节点确认", app_token=state.token)
        evn = ev_rows(st, "user_confirm")
        dn = evd(evn[-1]) if len(evn) == 2 else {}
        ok_node = (isinstance(r_node, int) and not isinstance(r_node, bool)
                   and dn.get("node_id") == nid and dn.get("actor") == "user")
        return (ok and ok_cli and ok_node), "ok=%s cli=%s node=%s detail=%s" % (ok, ok_cli, ok_node, d)
    finally:
        st.close()


def c_t24_forge_actor():
    st, state = with_app("t24")
    try:
        run = mk_run(st)
        f = fn_of(st, "record_user_confirm")
        if f is None:
            return False, "缺 record_user_confirm"
        outs = [call(f, run, content="冒充", app_token=state.token, actor="admin"),
                call(f, run, content="冒充", app_token=state.token, actor="user_ui"),
                call(f, run, content="冒充", actor="admin")]
        ok_rej = all(not accepted(x) for x in outs) and cnt(st, "events", "WHERE kind='user_confirm'") == 0
        r_ok = call(f, run, content="真确认", app_token=state.token)
        ev = ev_rows(st, "user_confirm")
        ok_ok = isinstance(r_ok, int) and not isinstance(r_ok, bool) and len(ev) == 1 \
            and evd(ev[0]).get("actor") == "user" and evd(ev[0]).get("channel") == "user_ui"
        return (ok_rej and ok_ok), "rej=%s r_ok=%s ev=%d" % (
            [blocked(x) for x in outs], r_ok, len(ev))
    finally:
        st.close()


def c_t25_no_app_process():
    st = open_store("t25")
    try:
        run = mk_run(st)
        mk_step(st, run)
    finally:
        st.close()
    db = str(db_file("t25"))
    code = (
        "import json,sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import pheromone_engine as pe\n"
        "st = pe.Store(r'%s')\n"
        "fn = getattr(st, 'record_user_confirm', None)\n"
        "if not callable(fn):\n"
        "    print(json.dumps({'missing': True})); sys.exit(0)\n"
        "try:\n"
        "    r = fn(%d, content='x', app_token='any-token')\n"
        "    print(json.dumps({'accepted': True, 'r': str(r)}))\n"
        "except Exception as exc:\n"
        "    print(json.dumps({'accepted': False, 'err': type(exc).__name__}))\n"
        "finally:\n"
        "    st.close()\n"
    ) % (str(FW), db, run)
    p = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120)
    out = (p.stdout or "").strip().splitlines()
    data = {}
    try:
        data = json.loads(out[-1]) if out else {}
    except Exception:
        data = {}
    if data.get("missing"):
        return False, "缺 record_user_confirm"
    conn = sqlite3.connect(db)
    try:
        n_ok = conn.execute("SELECT COUNT(*) FROM events WHERE kind='user_confirm'").fetchone()[0]
        n_rej = conn.execute("SELECT COUNT(*) FROM events WHERE kind='user_confirm_rejected'").fetchone()[0]
    finally:
        conn.close()
    ok = (data.get("accepted") is False and n_ok == 0 and n_rej >= 1)
    return ok, "subproc=%s user_confirm=%d rejected=%d stderr=%s" % (
        data, n_ok, n_rej, (p.stderr or "").strip()[:120])


def _post(port, path, payload, token=None):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    if token is not None:
        req.add_header("X-App-Token", token)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return int(resp.status), json.loads(raw or "{}")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            body = json.loads(raw or "{}")
        except Exception:
            body = {"raw": raw[:200]}
        return int(e.code), body


def c_t26_http_confirm():
    tmp = Path(tempfile.mkdtemp(prefix="nc_http_"))
    srv = None
    st = None
    try:
        db = tmp / "nc.db"
        state = launcher.AppState(db, base=tmp)
        st = pe.Store(str(db))
        run = mk_run(st)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), launcher.Handler)
        srv.app = state
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        s1, b1 = _post(port, "/api/user-confirm", {"run_id": run, "content": "确认"}, None)
        s2, b2 = _post(port, "/api/user-confirm", {"run_id": run, "content": "确认"}, "bad-token")
        ok_missing = (s1 == 403 and cnt(st, "events", "WHERE kind='user_confirm'") == 0)
        ok_wrong = (s2 == 403 and cnt(st, "events", "WHERE kind='user_confirm'") == 0)
        s3, b3 = _post(port, "/api/user-confirm", {"run_id": run, "content": "页面确认"}, state.token)
        ev = ev_rows(st, "user_confirm")
        d = evd(ev[-1]) if ev else {}
        ok_ok = (s3 == 200 and isinstance(b3, dict) and b3.get("ok") is True
                 and isinstance(b3.get("event_id"), int) and len(ev) == 1
                 and int(ev[0]["id"]) == b3.get("event_id") and ev[0]["scope"] == "shadow"
                 and d.get("actor") == "user" and d.get("channel") == "user_ui"
                 and d.get("run_id") == run and d.get("content") == "页面确认")
        n_rej = cnt(st, "events", "WHERE kind='user_confirm_rejected'")
        s4, b4 = _post(port, "/api/user-confirm",
                       {"run_id": run, "content": "冒充", "actor": "admin"}, state.token)
        ok_forge = (s4 >= 400 or (isinstance(b4, dict) and b4.get("ok") is False))
        ok_forge = (ok_forge and cnt(st, "events", "WHERE kind='user_confirm'") == 1
                    and cnt(st, "events", "WHERE kind='user_confirm_rejected'") > n_rej)
        ok = ok_missing and ok_wrong and ok_ok and ok_forge
        return ok, "missing=%s(%s,%s) wrong=%s(%s) ok=%s(%s,%s) forge=%s(%s,%s)" % (
            ok_missing, s1, b1, ok_wrong, s2, ok_ok, s3, b3, ok_forge, s4, b4)
    finally:
        if st is not None:
            st.close()
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        shutil.rmtree(tmp, ignore_errors=True)


def c_t27_no_mcp_cli_exposure():
    mcp_file = FW / "mcp_server.py"
    mcp_txt = mcp_file.read_text(encoding="utf-8", errors="replace") if mcp_file.exists() else ""
    mcp_ok = ("record_user_confirm" not in mcp_txt and "user-confirm" not in mcp_txt
              and "user_confirm" not in mcp_txt)
    p = subprocess.run([sys.executable, "-B", str(FW / "pheromone_engine.py"), "--help"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=120, cwd=str(FW))
    out = (p.stdout or "") + (p.stderr or "")
    cli_ok = ("user-confirm" not in out and "user_confirm" not in out
              and "node-creation" not in out and "node_creation" not in out)
    src = (FW / "launcher.py").read_text(encoding="utf-8", errors="replace")
    ui_ok = ("X-App-Token" in src and "token" in inspect.getsource(launcher.AppState))
    return (mcp_ok and cli_ok and ui_ok), "mcp=%s cli=%s launcher=%s" % (mcp_ok, cli_ok, ui_ok)


def c_t6_single_run_blocked():
    st = prep("t6")
    try:
        did, run1, fx1 = one_candidate(st)
        if not did:
            return False, "缺 propose_from_step（候选未建）"
        add_support(st, did, run1, fx1["step"])
        before = table_sig(st, ("nodes", "node_versions"))
        r = do(st, "promote_candidate", did)
        d = st.get_draft(did) if did else {}
        ok = (fn_of(st, "promote_candidate") is not None and blocked(r)
              and d.get("status") == "candidate" and d.get("node_id") is None
              and not diff_sig(before, table_sig(st, ("nodes", "node_versions")))
              and cnt(st, "events", "WHERE kind='node_promoted'") == 0)
        return ok, "r=%s status=%s" % (r, d.get("status"))
    finally:
        st.close()


def c_t7_two_runs_promote():
    st = prep("t7")
    try:
        n1 = st.add_node("老一", "老一 触发", "正文", "t", pheromone=0.5)
        n2 = st.add_node("老二", "老二 触发", "正文", "t", pheromone=1.0)
        st.set_param("new_node_ratio", 0.6)
        did, _, _ = two_support_candidate(st, title="新候选节点", trigger="新候选 触发")
        if not did:
            return False, "缺 propose_from_step（候选未建）"
        n_before = cnt(st, "nodes")
        r = do(st, "promote_candidate", did)
        d = st.get_draft(did)
        new_id = d.get("node_id") if d else None
        nd = st.get_node(int(new_id)) if new_id else None
        mean = (float(st.get_node(n1)["pheromone"]) + float(st.get_node(n2)["pheromone"])) / 2.0
        exp = mean * 0.6
        ev = ev_rows(st, "node_promoted")
        det = evd(ev[-1]) if ev else {}
        nv = [dict(x) for x in st.conn.execute(
            "SELECT * FROM node_versions WHERE node_id=? ORDER BY id", (int(new_id),)).fetchall()] if new_id else []
        ok = (accepted(r) and cnt(st, "nodes") == n_before + 1 and nd is not None
              and nd["status"] == "active" and int(nd["version"]) == 1
              and abs(float(nd["pheromone"]) - exp) <= 1e-9
              and d.get("status") == "approved" and d.get("decided_at")
              and len(nv) == 1 and "promoted_from_draft_%d" % did in str(nv[0].get("reason") or "")
              and len(ev) == 1 and ev[0]["scope"] == "shadow" and ev[0]["node_id"] == int(new_id)
              and "draft_id" in det and det.get("draft_id") == did
              and "run_ids" in det and "supports" in det)
        return ok, "r=%s node=%s exp=%r" % (r, nd, exp)
    finally:
        st.close()


def c_t8_same_run_dedup():
    st = prep("t8")
    try:
        did, run1, fx1 = one_candidate(st)
        if not did:
            return False, "缺 propose_from_step（候选未建）"
        run2 = mk_run(st)
        fx2 = mk_step(st, run2)
        for _ in range(2):
            add_support(st, did, run1, fx1["step"])
        r = do(st, "promote_candidate", did)
        ok = blocked(r) and st.get_draft(did)["status"] == "candidate" and cnt(st, "nodes") == 0
        return ok, "r=%s supports=%d" % (r, cnt(st, "events", "WHERE kind='candidate_support'"))
    finally:
        st.close()


def c_t9_condition_y_confirm():
    st, state = with_app("t9")
    try:
        did, run1, fx1 = one_candidate(st, proposed_by="tester-1")
        eid = call_confirm(st, run1, content="确认转正", app_token=state.token)
        if not isinstance(eid, int) or isinstance(eid, bool):
            return False, "record_user_confirm 未返回事件id: %s" % (eid,)
        r = do(st, "promote_candidate", did, user_confirm_event_id=eid)
        d = st.get_draft(did)
        nid = d.get("node_id")
        nd = st.get_node(int(nid)) if nid else None
        ok = (fn_of(st, "promote_candidate") is not None and accepted(r) and nd is not None
              and nd["status"] == "active" and int(nd["version"]) == 1
              and d["status"] == "approved" and len(ev_rows(st, "node_promoted")) == 1)
        return ok, "r=%s draft=%s" % (r, d.get("status"))
    finally:
        st.close()


def c_t24_self_confirm_rejected():
    st, state = with_app("t24b")
    try:
        did, run1, fx1 = one_candidate(st, proposed_by="user")
        eid = call_confirm(st, run1, content="我自己确认", app_token=state.token)
        if not isinstance(eid, int) or isinstance(eid, bool):
            return False, "record_user_confirm 未返回事件id: %s" % (eid,)
        n_ev = cnt(st, "events", "WHERE scope='shadow'")
        r = do(st, "promote_candidate", did, user_confirm_event_id=eid)
        ok = (blocked(r) and cnt(st, "nodes") == 0
              and st.get_draft(did)["status"] == "candidate"
              and cnt(st, "events", "WHERE scope='shadow'") > n_ev)
        r2 = do(st, "merge_decision", did, 999999, user_confirm_event_id=eid)
        ok2 = blocked(r2) and st.get_draft(did)["status"] == "candidate"
        return (ok and ok2), "promote=%s merge=%s" % (r, r2)
    finally:
        st.close()


def c_t25_untrusted_confirm_rejected():
    st, state = with_app("t25b")
    try:
        did, run1, fx1 = one_candidate(st, proposed_by="tester-1")
        if not did or fn_of(st, "promote_candidate") is None:
            return False, "缺 propose_from_step 或 promote_candidate"
        forged = st.add_event(run1, None, "user_confirm", "shadow", 0.0, json.dumps(
            {"v": 1, "actor": "user", "channel": "user_ui", "confirmed_by": "user",
             "run_id": run1, "node_id": None, "content": "伪造事件"}, ensure_ascii=False))
        r1 = do(st, "promote_candidate", did, user_confirm_event_id=forged)
        r2 = do(st, "promote_candidate", did, user_confirm_event_id=987654321)
        r3 = do(st, "promote_candidate", did, user_confirm_event_id=True)
        ok = (fn_of(st, "promote_candidate") is not None and all(blocked(x) for x in (r1, r2, r3))
              and cnt(st, "nodes") == 0 and st.get_draft(did)["status"] == "candidate")
        return ok, "forge=%s ghost=%s bool=%s" % (r1, r2, r3)
    finally:
        st.close()


def c_t18_empty_body_tool():
    st = prep("t18")
    try:
        did, _, _ = two_support_candidate(st, title="空内容候选", trigger="空内容 触发", body="", tool="")
        if not did:
            return False, "缺 propose_from_step（候选未建）"
        r = do(st, "promote_candidate", did)
        ok = (fn_of(st, "promote_candidate") is not None and blocked(r)
              and cnt(st, "nodes") == 0 and st.get_draft(did)["status"] == "candidate")
        return ok, "r=%s" % (r,)
    finally:
        st.close()


def c_t20_promote_snapshot():
    st = prep("t20")
    try:
        did, _, _ = two_support_candidate(st, title="快照候选", trigger="快照 触发")
        if not did:
            return False, "缺 propose_from_step（候选未建）"
        r = do(st, "promote_candidate", did)
        d = st.get_draft(did)
        nid = d.get("node_id") if d else None
        nv = []
        if nid:
            nv = [dict(x) for x in st.conn.execute(
                "SELECT * FROM node_versions WHERE node_id=? ORDER BY id", (int(nid),)).fetchall()]
        ev = ev_rows(st, "node_promoted")
        ok = (accepted(r) and nid is not None and len(nv) >= 1
              and int(st.get_node(int(nid))["version"]) >= 1
              and any("promoted_from_draft_%d" % did in str(x.get("reason") or "") for x in nv)
              and len(ev) == 1 and ev[0]["scope"] == "shadow")
        return ok, "r=%s nv=%d ev=%d" % (r, len(nv), len(ev))
    finally:
        st.close()


def c_t10_merge_into_active():
    st, state = with_app("t10")
    try:
        nid = st.add_node("合并目标标题", "合并目标 触发", "目标正文", "tool-x", pheromone=0.5)
        did, run1, _ = one_candidate(st, title="合并目标标题", trigger="合并目标 触发",
                                     proposed_by="tester-1", tool="tool-x")
        if not did:
            return False, "缺 propose_from_step（候选未建）"
        add_second_support(st, did, tool="tool-x")
        d0 = st.get_draft(did)
        o0 = origin_of(d0)
        ok_mark = (d0["status"] == "candidate" and d0["merge_target"] is None
                   and str(o0.get("possible_duplicate_of")) in ("#%d" % nid, str(nid)))
        md = fn_of(st, "merge_decision")
        if md is None:
            return False, "缺 merge_decision"
        before_v = int(st.get_node(nid)["version"])
        before_n = cnt(st, "nodes")
        before_nv = cnt(st, "node_versions")
        before_mc = cnt(st, "merge_conflicts")
        r_no = call(md, did, nid)
        d_no = st.get_draft(did)
        ok_no = blocked(r_no) and d_no["status"] == "candidate" \
            and int(st.get_node(nid)["version"]) == before_v
        eid = call_confirm(st, run1, content="确认并入目标节点",
                   app_token=state.token)
        if not isinstance(eid, int) or isinstance(eid, bool):
            return False, "record_user_confirm 未返回事件id: %s" % (eid,)
        r_yes = call(md, did, nid, user_confirm_event_id=eid)
        d1 = st.get_draft(did)
        if d1["status"] == "candidate" and d1.get("merge_target"):
            call(fn_of(st, "promote_candidate"), did, user_confirm_event_id=eid)
            d1 = st.get_draft(did)
        after_v = int(st.get_node(nid)["version"])
        ok_yes = (accepted(r_yes) and d1["status"] in ("merged", "approved")
                  and d1.get("merge_target") == nid
                  and "duplicate_of:#%d" % nid in (d1.get("reason") or "")
                  and cnt(st, "nodes") == before_n and after_v == before_v + 1
                  and cnt(st, "node_versions") > before_nv
                  and cnt(st, "merge_conflicts") > before_mc
                  and cnt(st, "events", "WHERE kind IN ('draft_merged','node_promoted') AND scope='shadow'") >= 1)
        r_again = call(md, did, nid, user_confirm_event_id=eid)
        ok_term = blocked(r_again) and int(st.get_node(nid)["version"]) == after_v
        ok = ok_mark and ok_no and ok_yes and ok_term
        return ok, "mark=%s noconfirm=%s merge=%s terminal=%s v=%d->%d" % (
            ok_mark, ok_no, ok_yes, ok_term, before_v, after_v)
    finally:
        st.close()


def c_t11_low_efficiency_warning():
    st = prep("t11")
    try:
        nid = st.add_node("低效统计节点", "低效统计 触发", "正文", "tool-x", pheromone=0.5)
        low_eff_runs(st, nid, n_success=2, n_failed=8)
        run_u = st.log_run("unused查询", [nid], [0.9], 1, 0.0, False)
        st.add_run_step(run_u, 1, node_ids=None, validation="success",
                        evidence=json.dumps(["fact:ok"]))
        st.record_unused_attribution(run_u, nid)
        run_k = st.log_run("unknown查询", [nid], [0.9], 1, 0.0, False)
        step_k = st.add_run_step(run_k, 1, node_ids=[nid], validation="unknown")
        st.record_attribution(run_k, nid, "unknown", "none", evidence=None, step_id=step_k)
        run_v = st.log_run("voided查询", [nid], [0.9], 1, 0.0, False)
        step_v = st.add_run_step(run_v, 1, node_ids=[nid], validation="success",
                                 evidence=json.dumps(["fact:ok"]))
        rv = st.record_attribution(run_v, nid, "success", "fact", evidence="fact:ok", step_id=step_v)
        st.conn.execute("UPDATE attribution_ledger SET voided=1 WHERE id=?", (rv["id"],))
        st.conn.commit()
        fn = fn_of(st, "check_low_efficiency")
        if fn is None:
            return False, "缺 check_low_efficiency"
        r1 = call(fn, nid)
        w1 = ev_rows(st, "low_efficiency_warning")
        d1 = evd(w1[-1]) if w1 else {}
        ok1 = (isinstance(r1, list) and len(r1) >= 1 and len(w1) == 1
               and w1[0]["scope"] == "shadow" and w1[0]["node_id"] == nid
               and d1.get("v") == 1 and d1.get("policy") == "used_only_v1"
               and d1.get("n") == 10 and d1.get("success") == 2 and d1.get("failed") == 8
               and st.get_node(nid)["status"] == "active")
        r2 = call(fn, nid)
        w2 = ev_rows(st, "low_efficiency_warning")
        ok2 = len(w2) == 1
        run_x = st.log_run("新增失败", [nid], [0.9], 1, 0.0, False)
        step_x = st.add_run_step(run_x, 1, node_ids=[nid], validation="failed", error="又失败",
                                 evidence=json.dumps(["fact:ok"]))
        st.record_attribution(run_x, nid, "failed", "fact", evidence="fact:ok", step_id=step_x)
        r3 = call(fn, nid)
        w3 = ev_rows(st, "low_efficiency_warning")
        d3 = evd(w3[-1]) if len(w3) >= 2 else {}
        ok3 = (len(w3) == 2 and d3.get("n") == 11 and d3.get("success") == 2
               and d3.get("failed") == 9 and st.get_node(nid)["status"] == "active")
        return (ok1 and ok2 and ok3), "r1=%s d1=%s idem=%s new=%s d3=%s" % (
            r1, d1, ok2, ok3, d3)
    finally:
        st.close()


def c_t11b_same_run_failed():
    st = prep("t11b")
    try:
        nid = st.add_node("同run双结果", "同run 触发", "正文", "tool-x", pheromone=0.5)
        st.set_attribution_shadow(True)
        for i in range(10):
            run = st.log_run("双查询%d" % i, [nid], [0.9], 1, 0.0, False)
            s1 = st.add_run_step(run, 1, node_ids=[nid], validation="success",
                                 evidence=json.dumps(["fact:ok"]))
            s2 = st.add_run_step(run, 2, node_ids=[nid], validation="failed", error="后一步失败",
                                 evidence=json.dumps(["fact:ok"]))
            st.record_attribution(run, nid, "success", "fact", evidence="fact:ok", step_id=s1)
            st.record_attribution(run, nid, "failed", "fact", evidence="fact:ok", step_id=s2)
        fn = fn_of(st, "check_low_efficiency")
        if fn is None:
            return False, "缺 check_low_efficiency"
        call(fn, nid)
        w = ev_rows(st, "low_efficiency_warning")
        d = evd(w[-1]) if w else {}
        ok = (len(w) == 1 and d.get("n") == 10 and d.get("success") == 0
              and d.get("failed") == 10)
        return ok, "d=%s" % d
    finally:
        st.close()


def c_t11_retire_node():
    st, state = with_app("t11r")
    try:
        nid = st.add_node("退役目标", "退役 触发", "正文", "tool-x", pheromone=0.5)
        low_eff_runs(st, nid, n_success=2, n_failed=8)
        fn = fn_of(st, "retire_node")
        if fn is None:
            return False, "缺 retire_node"
        r_no = call(fn, nid, "low_efficiency_v1", None)
        ok_no = blocked(r_no) and st.get_node(nid)["status"] == "active"
        eid = call_confirm(st, int(
            st.conn.execute("SELECT MIN(run_id) FROM attribution_ledger").fetchone()[0]),
            node_id=nid, content="确认退役", app_token=state.token)
        if not isinstance(eid, int) or isinstance(eid, bool):
            return False, "record_user_confirm 未返回事件id: %s" % (eid,)
        bogus_run = mk_run(st)
        eid_other = call_confirm(st, bogus_run, content="别的run确认",
                         app_token=state.token)
        r_bad = call(fn, nid, "low_efficiency_v1", eid_other)
        r_ok = call(fn, nid, "low_efficiency_v1", eid)
        nd = st.get_node(nid)
        reason = {}
        try:
            reason = json.loads(nd.get("retire_reason") or "{}")
        except Exception:
            reason = {}
        ev = ev_rows(st, "node_retired")
        stats = r_ok.get("stats") if isinstance(r_ok, dict) else None
        ok_yes = (accepted(r_ok) and nd["status"] == "retired" and nd.get("retired_at")
                  and reason.get("v") == 1 and reason.get("policy") == "low_efficiency_v1"
                  and reason.get("n") == 10 and reason.get("success") == 2 and reason.get("failed") == 8
                  and reason.get("confirmed_by") == "user" and reason.get("user_confirm_event_id") == eid
                  and len(ev) == 1 and ev[0]["scope"] == "shadow"
                  and isinstance(stats, dict) and stats.get("n") == 10
                  and stats.get("success") == 2 and stats.get("failed") == 8)
        return (ok_no and blocked(r_bad) and ok_yes), "noc=%s badconf=%s ok=%s stats=%s reason=%s" % (
            ok_no, r_bad, ok_yes, stats, reason)
    finally:
        st.close()


def c_t13_expire_candidates():
    st = prep("t13")
    try:
        did, run1, fx1 = one_candidate(st, title="过期候选", trigger="过期 触发")
        fn = fn_of(st, "expire_candidates")
        if fn is None or not did:
            return False, "缺 expire_candidates 或候选未建"
        t0 = time.time()
        call(fn, now=t0 + DAY14 - 3600)
        ok_early = st.get_draft(did)["status"] == "candidate"
        r = call(fn, now=t0 + DAY14 + 60)
        d = st.get_draft(did)
        ev = ev_rows(st, "candidate_expired")
        ok_exp = (isinstance(r, list) and did in [x if isinstance(x, int) else x.get("draft_id")
                                                  for x in r if isinstance(x, (int, dict))]
                  and d["status"] == "stale" and len(ev) == 1 and ev[0]["scope"] == "shadow")
        n_drafts = cnt(st, "drafts")
        run2 = mk_run(st)
        fx2 = mk_step(st, run2, input_summary="查到 A", output_summary="输出 A")
        propose(st, run2, fx2["step"], title="过期候选", trigger="过期 触发")
        d2 = st.get_draft(did)
        sup = [e for e in ev_rows(st, "candidate_support") if evd(e).get("draft_id") == did]
        ok_back = (d2["status"] == "candidate" and cnt(st, "drafts") == n_drafts
                   and len(sup) >= 2)
        return (ok_early and ok_exp and ok_back), "early=%s expired=%s back=%s drafts=%d" % (
            ok_early, ok_exp, ok_back, cnt(st, "drafts"))
    finally:
        st.close()


def c_t14_reopen_node():
    st, state = with_app("t14")
    try:
        nid = st.add_node("重开节点", "重开 触发", "正文", "tool-x", pheromone=0.5)
        low_eff_runs(st, nid, n_success=2, n_failed=8)
        old_run = int(st.conn.execute("SELECT MIN(run_id) FROM run_steps WHERE node_ids LIKE ?",
                                      ("%" + str(nid) + "%",)).fetchone()[0])
        old_step = int(st.conn.execute("SELECT id FROM run_steps WHERE run_id=? ORDER BY id LIMIT 1",
                                       (old_run,)).fetchone()[0])
        eid = call_confirm(st, old_run, node_id=nid, content="确认退役",
                   app_token=state.token)
        rr = do(st, "retire_node", nid, "low_efficiency_v1", eid)
        nd0 = st.get_node(nid)
        if not (accepted(rr) and nd0["status"] == "retired"):
            return False, "退役未成功: %s" % (rr,)
        fn = fn_of(st, "reopen_node")
        if fn is None:
            return False, "缺 reopen_node"
        v0 = int(nd0["version"])
        r_old = call(fn, nid, old_run, old_step)
        ok_old = blocked(r_old) and st.get_node(nid)["status"] == "retired"
        time.sleep(0.02)
        run_a = mk_run(st, [nid])
        fx_a = mk_step(st, run_a, node_ids=[nid], tool="tool-x", evidence=None)
        run_b = mk_run(st, [nid])
        fx_b = mk_step(st, run_b, node_ids=[nid], tool="tool-x", evidence=None)
        add_support(st, 1, run_a, fx_a["step"])
        r_one = call(fn, nid, run_a, fx_a["step"])
        ok_one = blocked(r_one) and st.get_node(nid)["status"] == "retired"
        r_two = call(fn, nid, run_b, fx_b["step"])
        ns = ev_rows(st, "node_support")
        ok_ns = len(ns) >= 2 and all(e["scope"] == "shadow" for e in ns)
        nd1 = st.get_node(nid)
        nv = [dict(x) for x in st.conn.execute(
            "SELECT * FROM node_versions WHERE node_id=? ORDER BY id", (nid,)).fetchall()]
        ok_two = (accepted(r_two) and nd1["status"] == "active" and nd1.get("retired_at") is None
                  and int(nd1["version"]) == v0 + 1 and len(nv) >= 1
                  and len(ev_rows(st, "node_reopened")) == 1
                  and ev_rows(st, "node_reopened")[0]["scope"] == "shadow")
        return (ok_old and ok_one and ok_ns and ok_two), "old=%s one=%s ns=%d two=%s v=%d->%s" % (
            ok_old, ok_one, len(ns), ok_two, v0, nd1["version"])
    finally:
        st.close()


def c_t14b_reopen_with_confirm():
    st, state = with_app("t14b")
    try:
        nid = st.add_node("重开确认节点", "重开确认 触发", "正文", "tool-x", pheromone=0.5)
        low_eff_runs(st, nid, n_success=2, n_failed=8)
        first_run = int(st.conn.execute("SELECT MIN(run_id) FROM attribution_ledger").fetchone()[0])
        eid = call_confirm(st, first_run, node_id=nid, content="确认退役",
                   app_token=state.token)
        rr = do(st, "retire_node", nid, "low_efficiency_v1", eid)
        if not accepted(rr):
            return False, "退役未成功: %s" % (rr,)
        v0 = int(st.get_node(nid)["version"])
        time.sleep(0.02)
        run_c = mk_run(st, [nid])
        fx_c = mk_step(st, run_c, node_ids=[nid], tool="tool-x", evidence=None)
        eid2 = call_confirm(st, run_c, node_id=nid, content="确认重开",
                    app_token=state.token)
        if not isinstance(eid2, int) or isinstance(eid2, bool):
            return False, "record_user_confirm 未返回事件id: %s" % (eid2,)
        r = do(st, "reopen_node", nid, run_c, fx_c["step"], user_confirm_event_id=eid2)
        nd = st.get_node(nid)
        ok = (fn_of(st, "reopen_node") is not None and accepted(r) and nd["status"] == "active"
              and int(nd["version"]) == v0 + 1 and nd.get("retired_at") is None
              and len(ev_rows(st, "node_reopened")) == 1)
        return ok, "r=%s status=%s v=%d->%s" % (r, nd["status"], v0, nd["version"])
    finally:
        st.close()


def c_t19_state_machine():
    st = prep("t19")
    try:
        did, _, _ = two_support_candidate(st, title="终态候选", trigger="终态 触发")
        if not did:
            return False, "缺 propose_from_step（候选未建）"
        call(fn_of(st, "promote_candidate"), did)
        d0 = st.get_draft(did)
        if not d0 or d0["status"] != "approved":
            return False, "候选未转正，无法测终态: %s" % (d0,)
        n_rej0 = cnt(st, "events", "WHERE kind='draft_transition_rejected'")
        r_merge = do(st, "merge_decision", did, did)
        r_pro2 = do(st, "promote_candidate", did)
        ok_term = (blocked(r_merge) and blocked(r_pro2)
                   and st.get_draft(did)["status"] == "approved"
                   and cnt(st, "events", "WHERE kind='draft_transition_rejected' AND scope='shadow'") > n_rej0)
        call(fn_of(st, "expire_candidates"), now=time.time() + DAY14 * 3)
        ok_exp = st.get_draft(did)["status"] == "approved"
        nid = st.add_node("旧路节点", "旧路 触发", "正文", "", pheromone=0.4)
        old_id = st.add_draft("旧草稿", "旧草稿 触发", "正文", "", "{}")
        d_old = st.get_draft(old_id)
        r_old = call(pe.Engine(st).approve_draft, old_id)
        d_after = st.get_draft(old_id)
        ok_old = (d_old["status"] == "pending" and isinstance(r_old, dict) and r_old.get("ok") is True
                  and d_after["status"] == "approved")
        return (ok_term and ok_exp and ok_old), "term=%s exp=%s old=%s" % (ok_term, ok_exp, ok_old)
    finally:
        st.close()


def c_t28_restart_confirm_reuse():
    st, state = with_app("t28")
    try:
        did, run1, fx1 = one_candidate(st, title="重启候选一", trigger="重启 候选一")
        eid = call_confirm(st, run1, content="确认转正一", app_token=state.token)
        if not isinstance(eid, int) or isinstance(eid, bool):
            return False, "record_user_confirm 未返回事件id: %s" % (eid,)
        r1 = do(st, "promote_candidate", did, user_confirm_event_id=eid)
        if not accepted(r1) or st.get_draft(did)["status"] != "approved":
            return False, "首次消费未成功: %s" % (r1,)
        did2, run2, _ = one_candidate(st, title="重启候选二", trigger="重启 候选二")
        n_nodes = cnt(st, "nodes")
    finally:
        st.close()
    db = str(db_file("t28"))
    code = (
        "import json,sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import pheromone_engine as pe\n"
        "pe.register_app_token(r'%s', r'%s')\n"
        "st = pe.Store(r'%s')\n"
        "try:\n"
        "    r = st.promote_candidate(%d, user_confirm_event_id=%d)\n"
        "    print(json.dumps({'r': r, 'status': st.get_draft(%d)['status'],\n"
        "        'nodes': int(st.conn.execute('SELECT COUNT(*) FROM nodes').fetchone()[0])},\n"
        "        ensure_ascii=False, default=str))\n"
        "finally:\n"
        "    st.close()\n"
    ) % (str(FW), db, state.token, db, did2, eid, did2)
    p = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120)
    lines = (p.stdout or "").strip().splitlines()
    data = {}
    try:
        data = json.loads(lines[-1]) if lines else {}
    except Exception:
        data = {}
    r = data.get("r") if isinstance(data.get("r"), dict) else {}
    ok = (p.returncode == 0 and r.get("ok") is False
          and data.get("status") == "candidate" and data.get("nodes") == n_nodes)
    return ok, "subproc=%s rc=%d stderr=%s" % (data, p.returncode, (p.stderr or "").strip()[:120])


def c_t28b_confirm_consume_once_concurrent():
    st, state = with_app("t28b")
    try:
        did1, run1, fx1 = one_candidate(st, title="并发候选一", trigger="并发 候选一")
        did2, run2, fx2 = one_candidate(st, title="并发候选二", trigger="并发 候选二")
        eid = call_confirm(st, run1, content="确认并发", app_token=state.token)
        if not isinstance(eid, int) or isinstance(eid, bool):
            return False, "record_user_confirm 未返回事件id: %s" % (eid,)
        if fn_of(st, "promote_candidate") is None:
            return False, "缺 promote_candidate"
        n_nodes = cnt(st, "nodes")
    finally:
        st.close()
    db = str(db_file("t28b"))
    token = state.token
    barrier = threading.Barrier(2)
    results = [None, None]

    def worker(i, did):
        pe.register_app_token(db, token)
        s = pe.Store(db)
        try:
            barrier.wait(timeout=30)
            try:
                results[i] = s.promote_candidate(did, user_confirm_event_id=eid)
            except Exception as exc:  # noqa: BLE001
                results[i] = {"_exc": type(exc).__name__, "_msg": str(exc)[:120]}
        finally:
            s.close()

    ts = [threading.Thread(target=worker, args=(i, d)) for i, d in ((0, did1), (1, did2))]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=60)
    ok_true = sum(1 for r in results if isinstance(r, dict) and r.get("ok") is True)
    rej = sum(1 for r in results if isinstance(r, dict) and r.get("ok") is False and "_exc" not in r)
    chk = pe.Store(db)
    try:
        nodes = cnt(chk, "nodes")
        s1 = chk.get_draft(did1)["status"]
        s2 = chk.get_draft(did2)["status"]
    finally:
        chk.close()
    ok = (ok_true == 1 and rej == 1 and nodes == n_nodes + 1
          and sorted([s1, s2]) == ["approved", "candidate"])
    return ok, "results=%s nodes=%d->%d drafts=%s/%s" % (results, n_nodes, nodes, s1, s2)


def c_t29_failed_write_keeps_confirm_promote():
    st, state = with_app("t29a")
    try:
        did, run1, fx1 = one_candidate(st, title="必败转正候选", trigger="必败 转正")
        did2, run2, fx2 = one_candidate(st, title="合法候选甲", trigger="合法 候选甲")
        if not did or not did2:
            return False, "候选准备失败 did=%s did2=%s" % (did, did2)
        eid = call_confirm(st, run1, content="确认必败转正", app_token=state.token)
        if not isinstance(eid, int) or isinstance(eid, bool):
            return False, "record_user_confirm 未返回事件id: %s" % (eid,)
        st.conn.execute(
            "CREATE TRIGGER nc_t29a_abort BEFORE INSERT ON nodes"
            " WHEN NEW.title='必败转正候选'"
            " BEGIN SELECT RAISE(ABORT, 't29a injected'); END")
        st.conn.commit()
        r_fail = do(st, "promote_candidate", did, user_confirm_event_id=eid)
        n1 = cnt(st, "events", "WHERE kind='user_confirm_consumed'")
        s1 = st.get_draft(did)["status"]
        st.conn.execute("DROP TRIGGER nc_t29a_abort")
        st.conn.commit()
        r_ok = do(st, "promote_candidate", did, user_confirm_event_id=eid)
        n2 = cnt(st, "events", "WHERE kind='user_confirm_consumed'")
        d_ok = st.get_draft(did)
        r_again = do(st, "promote_candidate", did2, user_confirm_event_id=eid)
        n3 = cnt(st, "events", "WHERE kind='user_confirm_consumed'")
        s_again = st.get_draft(did2)["status"]
        ok = (blocked(r_fail) and n1 == 0 and s1 == "candidate"
              and accepted(r_ok) and d_ok["status"] == "approved" and d_ok.get("node_id")
              and n2 == 1
              and blocked(r_again) and n3 == 1 and s_again == "candidate")
        return ok, "fail=%s consumed=%d status=%s | ok=%s node=%s consumed=%d | again=%s consumed=%d status=%s" % (
            r_fail, n1, s1, r_ok, d_ok.get("node_id"), n2, r_again, n3, s_again)
    finally:
        st.close()


def c_t29b_rejected_promote_keeps_confirm():
    st, state = with_app("t29b")
    try:
        run_empty = mk_run(st)
        fx_empty = mk_step(st, run_empty, input_summary="查到 E", output_summary="输出 E")
        propose(st, run_empty, fx_empty["step"], title="空正文候选", trigger="空正文 触发",
                body="", tool="")
        did_empty = last_draft_id(st)
        did_ok, run2, fx2 = one_candidate(st, title="合法候选乙", trigger="合法 候选乙")
        if not did_empty or not did_ok:
            return False, "候选准备失败 empty=%s ok=%s" % (did_empty, did_ok)
        eid = call_confirm(st, run_empty, content="确认空正文候选", app_token=state.token)
        if not isinstance(eid, int) or isinstance(eid, bool):
            return False, "record_user_confirm 未返回事件id: %s" % (eid,)
        r_bad = do(st, "promote_candidate", did_empty, user_confirm_event_id=eid)
        n1 = cnt(st, "events", "WHERE kind='user_confirm_consumed'")
        s_bad = st.get_draft(did_empty)["status"]
        r_ok = do(st, "promote_candidate", did_ok, user_confirm_event_id=eid)
        n2 = cnt(st, "events", "WHERE kind='user_confirm_consumed'")
        s_ok = st.get_draft(did_ok)["status"]
        ok = (blocked(r_bad) and n1 == 0 and s_bad == "candidate"
              and accepted(r_ok) and n2 == 1 and s_ok == "approved")
        return ok, "bad=%s consumed=%d status=%s | ok=%s consumed=%d status=%s" % (
            r_bad, n1, s_bad, r_ok, n2, s_ok)
    finally:
        st.close()


def c_t29c_failed_write_keeps_confirm_merge():
    st, state = with_app("t29c")
    try:
        st.add_node("占位节点", "占位 触发", "正文", "tool-x", pheromone=0.5)
        nid = st.add_node("并入目标标题", "并入目标 触发", "目标正文", "tool-x", pheromone=0.5)
        did, run1, fx1 = one_candidate(st, title="并入目标标题", trigger="并入目标 触发",
                                       body="并入正文", tool="tool-x")
        if not did:
            return False, "候选准备失败 did=%s" % (did,)
        eid = call_confirm(st, run1, content="确认并入", app_token=state.token)
        if not isinstance(eid, int) or isinstance(eid, bool):
            return False, "record_user_confirm 未返回事件id: %s" % (eid,)
        v0 = int(st.get_node(nid)["version"])
        st.conn.execute(
            "CREATE TRIGGER nc_t29c_abort BEFORE INSERT ON merge_conflicts"
            " BEGIN SELECT RAISE(ABORT, 't29c injected'); END")
        st.conn.commit()
        r_fail = do(st, "merge_decision", did, nid, user_confirm_event_id=eid)
        n1 = cnt(st, "events", "WHERE kind='user_confirm_consumed'")
        s1 = st.get_draft(did)["status"]
        v1 = int(st.get_node(nid)["version"])
        st.conn.execute("DROP TRIGGER nc_t29c_abort")
        st.conn.commit()
        r_ok = do(st, "merge_decision", did, nid, user_confirm_event_id=eid)
        n2 = cnt(st, "events", "WHERE kind='user_confirm_consumed'")
        s2 = st.get_draft(did)["status"]
        v2 = int(st.get_node(nid)["version"])
        ok = (blocked(r_fail) and n1 == 0 and s1 == "candidate" and v1 == v0
              and accepted(r_ok) and n2 == 1 and s2 == "merged" and v2 == v0 + 1)
        return ok, "fail=%s consumed=%d status=%s v=%d->%d | ok=%s consumed=%d status=%s v=%d" % (
            r_fail, n1, s1, v0, v1, r_ok, n2, s2, v2)
    finally:
        st.close()


def c_t29d_failed_write_keeps_confirm_retire():
    st, state = with_app("t29d")
    try:
        nid = st.add_node("退役必败节点", "退役必败 触发", "正文", "tool-x", pheromone=0.5)
        low_eff_runs(st, nid, n_success=2, n_failed=8)
        run_any = int(st.conn.execute("SELECT MIN(run_id) FROM attribution_ledger").fetchone()[0])
        eid = call_confirm(st, run_any, node_id=nid, content="确认退役", app_token=state.token)
        if not isinstance(eid, int) or isinstance(eid, bool):
            return False, "record_user_confirm 未返回事件id: %s" % (eid,)
        st.conn.execute(
            "CREATE TRIGGER nc_t29d_abort BEFORE UPDATE OF status ON nodes"
            " WHEN NEW.status='retired'"
            " BEGIN SELECT RAISE(ABORT, 't29d injected'); END")
        st.conn.commit()
        r_fail = do(st, "retire_node", nid, "low_efficiency_v1", eid)
        n1 = cnt(st, "events", "WHERE kind='user_confirm_consumed'")
        s1 = st.get_node(nid)["status"]
        st.conn.execute("DROP TRIGGER nc_t29d_abort")
        st.conn.commit()
        r_ok = do(st, "retire_node", nid, "low_efficiency_v1", eid)
        n2 = cnt(st, "events", "WHERE kind='user_confirm_consumed'")
        s2 = st.get_node(nid)["status"]
        ok = (blocked(r_fail) and n1 == 0 and s1 == "active"
              and accepted(r_ok) and n2 == 1 and s2 == "retired")
        return ok, "fail=%s consumed=%d status=%s | ok=%s consumed=%d status=%s" % (
            r_fail, n1, s1, r_ok, n2, s2)
    finally:
        st.close()


def c_t29e_failed_write_keeps_confirm_reopen():
    st, state = with_app("t29e")
    try:
        nid = st.add_node("重开必败节点", "重开必败 触发", "正文", "tool-x", pheromone=0.5)
        low_eff_runs(st, nid, n_success=2, n_failed=8)
        first_run = int(st.conn.execute("SELECT MIN(run_id) FROM attribution_ledger").fetchone()[0])
        eid = call_confirm(st, first_run, node_id=nid, content="确认退役", app_token=state.token)
        rr = do(st, "retire_node", nid, "low_efficiency_v1", eid)
        if not accepted(rr):
            return False, "退役未成功: %s" % (rr,)
        time.sleep(0.02)
        run_c = mk_run(st, [nid])
        fx_c = mk_step(st, run_c, node_ids=[nid], tool="tool-x", evidence=None)
        eid2 = call_confirm(st, run_c, node_id=nid, content="确认重开", app_token=state.token)
        if not isinstance(eid2, int) or isinstance(eid2, bool):
            return False, "record_user_confirm 未返回事件id: %s" % (eid2,)
        base = cnt(st, "events", "WHERE kind='user_confirm_consumed'")
        st.conn.execute(
            "CREATE TRIGGER nc_t29e_abort BEFORE UPDATE OF status ON nodes"
            " WHEN NEW.status='active'"
            " BEGIN SELECT RAISE(ABORT, 't29e injected'); END")
        st.conn.commit()
        r_fail = do(st, "reopen_node", nid, run_c, fx_c["step"], user_confirm_event_id=eid2)
        n1 = cnt(st, "events", "WHERE kind='user_confirm_consumed'")
        s1 = st.get_node(nid)["status"]
        st.conn.execute("DROP TRIGGER nc_t29e_abort")
        st.conn.commit()
        r_ok = do(st, "reopen_node", nid, run_c, fx_c["step"], user_confirm_event_id=eid2)
        n2 = cnt(st, "events", "WHERE kind='user_confirm_consumed'")
        s2 = st.get_node(nid)["status"]
        ok = (blocked(r_fail) and n1 == base and s1 == "retired"
              and accepted(r_ok) and n2 == base + 1 and s2 == "active")
        return ok, "fail=%s consumed=%d(base=%d) status=%s | ok=%s consumed=%d status=%s" % (
            r_fail, n1, base, s1, r_ok, n2, s2)
    finally:
        st.close()


CHECKS = [
    ("A1 10个公开接口齐全且无 record_node_support", c_ifaces),
    ("A2 10个接口签名冻结（与规格4.1逐项一致）", c_signatures),
    ("T16 schema 仍 12 / DEFAULT_PARAMS 未改 / SCOPES 仍 10 项", c_schema_unchanged),
    ("T17a 开关默认关（params 无 node_creation_enabled 行）", c_switch_default),
    ("T17b set_node_creation 开关写 params 与 node_creation_switch 事件", c_switch_toggle),
    ("T17c 开关关闭时 4 个写接口被拒并写 node_creation_blocked、表不变", c_switch_block),
    ("T17d 开关开/关两独立库同 seed 对照：route 与表哈希一致", c_switch_compare),
    ("T07-旧行为 旧方法签名不变", c_old_behavior_unchanged),
    ("T1 无执行痕迹的 step 提候选被拒", c_t1_no_trace),
    ("T2 validation 非 success 不能提候选", c_t2_not_success),
    ("T3 run_id 与 step_id 不匹配/不存在被拒", c_t3_run_step_mismatch),
    ("T3b step 已有 node_ids 被拒", c_t3b_step_has_nodes),
    ("T4a title/trigger 空白被拒；body/tool 可空", c_t4_title_trigger_nonempty),
    ("T5 提出成功写 drafts(candidate) 与 candidate_support(shadow) 事件", c_t5_candidate_support_event),
    ("T15 runs.path 里的 id 不能当证据", c_t15_runs_path_not_evidence),
    ("T21 proposed_by 必填非空且 origin/support 记录同一 proposed_by", c_t21_proposed_by),
    ("T4 相似≥0.72 只标 possible_duplicate，不自动合并不改状态", c_t4_dup_marks_only),
    ("T4 check_merge 只读五字段匹配/unknown/mismatch", c_t4_check_merge),
    ("T4 证据核对复用 _attr_validate_evidence（坏引用不算 match）", c_t4_evidence_check),
    ("T4 merge_decision 全 match / 需确认 / 裸布尔被拒 / 终态拒绝", c_t4_merge_decision),
    ("T22 record_user_confirm 无令牌/空令牌/错令牌被拒且不改有效表", c_t22_confirm_token),
    ("T23 正确 App 令牌写 user_confirm(shadow)；channel 伪造被拒", c_t23_confirm_ok_event),
    ("T24 record_user_confirm 伪造 actor 被拒", c_t24_forge_actor),
    ("T25 进程内无 AppState 时（子进程 CLI/MCP 路径）一律拒绝", c_t25_no_app_process),
    ("T26 真实 launcher HTTP /api/user-confirm 令牌边界", c_t26_http_confirm),
    ("T27 record_user_confirm 未暴露给 MCP 与普通 CLI", c_t27_no_mcp_cli_exposure),
    ("T6 1 个 run 不能转正", c_t6_single_run_blocked),
    ("T7 2 个不同 run 的 success 可转正（version=1，均值×new_node_ratio）", c_t7_two_runs_promote),
    ("T8 同 run 多次支持只算 1 次", c_t8_same_run_dedup),
    ("T9 1 个 support + 可审计 user_confirm 可转正（门槛 Y）", c_t9_condition_y_confirm),
    ("T24 用户确认 actor 与 proposed_by 相同被拒", c_t24_self_confirm_rejected),
    ("T25 伪造/不存在/裸布尔的 user_confirm 事件不被消费", c_t25_untrusted_confirm_rejected),
    ("T18 转正前 body 与 tool 都空被拒", c_t18_empty_body_tool),
    ("T20 转正写 events + node_versions 快照 + version", c_t20_promote_snapshot),
    ("T10 命中 active 节点：确认后并入目标（merge_nodes/version+1/merge_conflicts）", c_t10_merge_into_active),
    ("T11 低效统计口径与 low_efficiency_warning 幂等", c_t11_low_efficiency_warning),
    ("T4b 同 run 有 success 又有 failed 记 failed run", c_t11b_same_run_failed),
    ("T11 retire_node 只认 Store 现算统计与有效 user_confirm", c_t11_retire_node),
    ("T13 候选 14 天无新支持只标 stale，新证据回 candidate 不新建", c_t13_expire_candidates),
    ("T14 reopen_node 只数 retired_at 之后 node_support，node_support 不混数", c_t14_reopen_node),
    ("T14b reopen_node 1 个新 run + user_confirm 可重开（version+1）", c_t14b_reopen_with_confirm),
    ("T19 非法状态迁移被拒（draft_transition_rejected），旧 draft 生命周期不变", c_t19_state_machine),
    ("T28 重启后复用已消费 user_confirm 被拒（消费记录落盘 events）", c_t28_restart_confirm_reuse),
    ("T28b 并发复用同一 user_confirm 只允许一次消费", c_t28b_confirm_consume_once_concurrent),
    ("T29 转正业务写入失败不烧 user_confirm（同令牌随后成功一次）", c_t29_failed_write_keeps_confirm_promote),
    ("T29b 缺 body/tool 转正被拒不烧令牌（同令牌随后转正成功一次）", c_t29b_rejected_promote_keeps_confirm),
    ("T29c 并入业务写入失败不烧 user_confirm（同令牌随后成功一次）", c_t29c_failed_write_keeps_confirm_merge),
    ("T29d 退役业务写入失败不烧 user_confirm（同令牌随后成功一次）", c_t29d_failed_write_keeps_confirm_retire),
    ("T29e 重开业务写入失败不烧 user_confirm（同令牌随后成功一次）", c_t29e_failed_write_keeps_confirm_reopen),
]


def main() -> int:
    global TMP
    TMP = tempfile.mkdtemp(prefix="node_creation_")
    try:
        for name, fn in CHECKS:
            try:
                ok, detail = fn()
            except Exception as exc:  # noqa: BLE001
                ok, detail = False, "异常 %s: %s" % (type(exc).__name__, str(exc)[:200])
            check(name, ok, detail)
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    passed = sum(1 for l in LINES if l.startswith("PASS"))
    failed = sum(1 for l in LINES if l.startswith("FAIL"))
    print("通过 %d 失败 %d 总计 %d" % (passed, failed, passed + failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
