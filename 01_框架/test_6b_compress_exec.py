from __future__ import annotations

import hashlib
import importlib
import json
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

import launcher
import path_compress as pc
import pheromone_engine as pe
import switch_gate as sg
import task_runner as tr

TMP = ""
DEFAULT_DB = HERE / "pheromone.db"
SAMPLE_DB = HERE.parent / "05_运行数据" / "clean_sample.db"
EXEC_ENTRY = "execute_compressed_path"
EXEC_SPEC = "compress_exec_v1"
REFUSED_KIND = "route_compress_exec_refused"
EXECUTED_KIND = "route_compress_executed"
BASE = {
    "objects": [{"type": "file", "name": "安装包"}],
    "env": {"os": "windows", "cwd": "d:/work", "runtime": "python", "network": "on"},
    "preconditions": [{"key": "disk", "kind": "must", "value": "free"}],
    "redlines": [{"key": "source", "kind": "must_not", "text": "非官网"}],
    "inputs": ["url"],
    "outputs": ["文件"],
}
GOLDEN_SCHEMA_SHA = "ac9ae508822b61f998302a5d7a7bcf0f44e26ac42560bc52940ba598f7c06c70"
GOLDEN_SCHEMA_TABLES = 15
PASSED = []
FAILED = []
DEFAULT_BEFORE = None


def ce():
    return importlib.import_module("compress_exec")


def has_entry(st):
    return callable(getattr(st, EXEC_ENTRY, None))


def sha_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def db_file(sub):
    d = Path(TMP) / sub
    d.mkdir(parents=True, exist_ok=True)
    return (d / "ce.db").resolve()


def cnt(st, table, where="", args=()):
    return int(st.conn.execute("SELECT COUNT(*) FROM %s %s" % (table, where), args).fetchone()[0])


def parsed(row):
    try:
        d = json.loads(row.get("detail") or "{}")
    except (ValueError, TypeError):
        return {}
    return d if isinstance(d, dict) else {}


def events_of(st, kind):
    return [dict(r) for r in st.conn.execute(
        "SELECT * FROM events WHERE kind=? ORDER BY id", (kind,)).fetchall()]


def used_events(st):
    return [dict(r, parsed=parsed(dict(r))) for r in events_of(st, "user_confirm_consumed")]


def consumed_for(st, eid):
    return [r for r in used_events(st) if r["parsed"].get("confirm_event_id") == eid]


def counts(st):
    return {
        "runs": cnt(st, "runs"), "run_steps": cnt(st, "run_steps"),
        "tool_calls": cnt(st, "tool_calls"), "task_card_runs": cnt(st, "task_card_runs"),
        "attribution_ledger": cnt(st, "attribution_ledger"),
        "consumed": cnt(st, "events", "WHERE kind='user_confirm_consumed'"),
        "executed": cnt(st, "events", "WHERE kind=?", (EXECUTED_KIND,)),
        "refused": cnt(st, "events", "WHERE kind=?", (REFUSED_KIND,)),
    }


def integrity(st):
    return str(st.conn.execute("PRAGMA integrity_check").fetchone()[0])


def table_digest(st, name):
    rows = st.conn.execute("SELECT * FROM %s ORDER BY id" % name).fetchall()
    h = hashlib.sha256()
    for r in rows:
        h.update(json.dumps(list(r), ensure_ascii=False, default=str).encode("utf-8"))
        h.update(b"\n")
    return len(rows), h.hexdigest()


def run_digest(st, table, run_id):
    if table == "runs":
        rows = st.conn.execute("SELECT * FROM runs WHERE id=?", (int(run_id),)).fetchall()
    else:
        rows = st.conn.execute(
            "SELECT * FROM %s WHERE run_id=? ORDER BY id" % table, (int(run_id),)).fetchall()
    h = hashlib.sha256()
    for r in rows:
        h.update(json.dumps(list(r), ensure_ascii=False, default=str).encode("utf-8"))
        h.update(b"\n")
    return len(rows), h.hexdigest()


def digest_spec(plan, policy=None, spec_version=EXEC_SPEC):
    payload = {
        "source_run_id": plan["source_run_id"],
        "task_card_id": plan["task_card_id"],
        "node_pair": [int(x) for x in plan["node_pair"]],
        "policy": dict(pc.COMPRESS_POLICY) if policy is None else policy,
        "expand": plan["macro_step"]["expand"],
        "spec_version": spec_version,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def confirm(st, state, run_id, digest=None, content="确认执行宏压缩"):
    if digest is not None:
        return st.record_compress_plan_confirm(run_id, digest, content=content,
                                                app_token=state.token)
    return st.record_user_confirm(run_id, content=content, app_token=state.token)


def add_pair_run(st, card_id, a, b, validation="success"):
    run_id = int(st.log_run("下载安装包", [a, b], [0.9, 0.9], 2, 0.0, False))
    err = "只完成一部分" if validation in ("failed", "partial") else ""
    for i, (node, index, tool, in_, out) in enumerate((
            (a, 1, "read", "开始", "中间结果"),
            (b, 2, "write", "中间结果", "完成结果"))):
        cid = int(st.log_tool_call(run_id, node, tool, True, "fixture", "pending"))
        st.add_run_step(run_id, index, node_ids=[node], tool_call_ids=[cid],
                        input_summary=in_, output_summary=out,
                        validation=validation, error=err,
                        evidence=json.dumps("user_confirm", ensure_ascii=False),
                        duration_ms=5000 * index, fix_count=i, risk_flag=None)
    st.set_run_outcome(run_id, "success", "user")
    st.link_task_card_run(card_id, run_id)
    return run_id


def prepare_exec(sub, validation="success", compress_on=True):
    db = db_file(sub)
    state = launcher.AppState(db, base=db.parent)
    st = pe.Store(str(db))
    if compress_on:
        st.set_path_compress(True)
    a = st.add_node("压缩节点1", "压缩 触发1")
    b = st.add_node("压缩节点2", "压缩 触发2")
    cards = []
    for i in range(2):
        c = st.create_task_card("下载安装包%d" % i, redlines=["不得覆盖原件"])
        st.attach_task_fingerprint(c, **BASE)
        add_pair_run(st, c, a, b, validation=validation)
        cards.append(c)
    q = st.create_task_card("下载安装包查询", redlines=["不得覆盖原件"])
    st.attach_task_fingerprint(q, **BASE)
    row = st.conn.execute(
        "SELECT run_id FROM task_card_runs WHERE task_card_id=? ORDER BY run_id LIMIT 1",
        (cards[0],)).fetchone()
    return st, state, {"q": q, "cards": cards, "a": a, "b": b,
                       "src": int(row[0]) if row else None, "db": str(db)}


def f_01():
    st, state, fx = prepare_exec("f01")
    try:
        src, q = fx["src"], fx["q"]
        if src is None:
            return False, "夹具没挂上 run"
        if not has_entry(st):
            return False, "缺少公开执行入口 %s" % EXEC_ENTRY
        if not callable(getattr(ce(), "plan_digest", None)):
            return False, "缺少 compress_exec.plan_digest"
        plan = st.plan_compressed_path(src, task_card_id=q)
        if plan.get("ok") is not True:
            return False, "计划未出: %s" % (plan.get("reason"),)
        if plan.get("executed") is not False:
            return False, "计划 executed 不是 False"
        digest = digest_spec(plan)
        impl_digest = ce().plan_digest(plan)
        if impl_digest != digest:
            return False, "plan_digest 与规格公式不一致 实现=%s 规格=%s" % (impl_digest, digest)
        c0 = counts(st)
        d0 = run_digest(st, "runs", src) + run_digest(st, "run_steps", src) + run_digest(st, "tool_calls", src)
        r_no = st.execute_compressed_path(src, task_card_id=q)
        c_a = counts(st)
        ok_a = (r_no.get("ok") is False
                and r_no.get("reason") in ("confirm_required", "need_confirm", "need_confirm_flag")
                and c_a["runs"] == c0["runs"] and c_a["run_steps"] == c0["run_steps"]
                and c_a["tool_calls"] == c0["tool_calls"]
                and c_a["consumed"] == c0["consumed"]
                and c_a["refused"] == c0["refused"] + 1)
        wrong = "0" * 64
        eid_bad = confirm(st, state, src, wrong)
        r_bad = st.execute_compressed_path(src, task_card_id=q, user_confirm_event_id=eid_bad)
        ev_bad = events_of(st, REFUSED_KIND)[-1]
        p_bad = parsed(ev_bad)
        c_b = counts(st)
        ok_b = (r_bad.get("ok") is False
                and r_bad.get("reason") in ("plan_digest_mismatch", "field_mismatch", "bad_confirm")
                and ev_bad["scope"] == pc.SHADOW and float(ev_bad["weight"]) == 0.0
                and p_bad.get("reason") == r_bad.get("reason")
                and p_bad.get("plan_digest") == wrong
                and p_bad.get("recomputed_plan_digest") == impl_digest
                and p_bad.get("source_run_id") == src
                and p_bad.get("task_card_id") == q
                and p_bad.get("eid") == eid_bad
                and c_b["runs"] == c0["runs"] and c_b["run_steps"] == c0["run_steps"]
                and c_b["tool_calls"] == c0["tool_calls"]
                and c_b["consumed"] == c0["consumed"]
                and len(consumed_for(st, eid_bad)) == 0
                and c_b["executed"] == c0["executed"]
                and c_b["refused"] == c0["refused"] + 2)
        eid_old = st.record_user_confirm(src, content="旧式确认", app_token=state.token)
        r_old = st.execute_compressed_path(src, task_card_id=q, user_confirm_event_id=eid_old)
        c_c = counts(st)
        ok_c = (r_old.get("ok") is False
                and r_old.get("reason") in ("plan_digest_missing", "plan_digest_mismatch",
                                            "field_mismatch", "bad_confirm", "confirm_required")
                and len(consumed_for(st, eid_old)) == 0 and c_c["runs"] == c0["runs"]
                and c_c["refused"] == c0["refused"] + 3)
        eid_tamper = confirm(st, state, src, impl_digest)
        row = st.conn.execute("SELECT detail FROM events WHERE id=?", (eid_tamper,)).fetchone()
        det = json.loads(row["detail"])
        det["plan_digest"] = "f" * 64
        st.conn.execute(
            "UPDATE events SET detail=? WHERE id=?",
            (json.dumps(det, ensure_ascii=False, separators=(",", ":"), sort_keys=True), eid_tamper))
        st.conn.commit()
        r_tamper = st.execute_compressed_path(src, task_card_id=q, user_confirm_event_id=eid_tamper)
        c_d = counts(st)
        ok_d = (r_tamper.get("ok") is False and c_d["runs"] == c0["runs"]
                and c_d["run_steps"] == c0["run_steps"] and c_d["tool_calls"] == c0["tool_calls"]
                and len(consumed_for(st, eid_tamper)) == 0
                and c_d["refused"] == c0["refused"] + 4)
        eid_ok = confirm(st, state, src, impl_digest)
        mod = ce()
        real_fin = getattr(mod, "_x_finalize", None)
        if real_fin is None:
            return False, "compress_exec 缺 _x_finalize 回滚注入点"

        def boom(*a, **kw):
            raise RuntimeError("boom")

        mod._x_finalize = boom
        try:
            r_boom = st.execute_compressed_path(src, task_card_id=q, user_confirm_event_id=eid_ok)
        finally:
            mod._x_finalize = real_fin
        c_rb = counts(st)
        ok_rb = (r_boom.get("ok") is False and c_rb["runs"] == c0["runs"]
                 and c_rb["run_steps"] == c0["run_steps"] and c_rb["tool_calls"] == c0["tool_calls"]
                 and c_rb["task_card_runs"] == c0["task_card_runs"]
                 and c_rb["consumed"] == c0["consumed"]
                 and len(consumed_for(st, eid_ok)) == 0 and c_rb["executed"] == c0["executed"]
                 and c_rb["refused"] == c0["refused"] + 5)
        r_ok = st.execute_compressed_path(src, task_card_id=q, user_confirm_event_id=eid_ok)
        c_e = counts(st)
        cons = consumed_for(st, eid_ok)
        d1 = run_digest(st, "runs", src) + run_digest(st, "run_steps", src) + run_digest(st, "tool_calls", src)
        ok_e = (r_ok.get("ok") is True and isinstance(r_ok.get("new_run_id"), int)
                and r_ok.get("new_run_id") != src
                and r_ok.get("plan_digest") == impl_digest
                and len(cons) == 1 and cons[0]["parsed"].get("plan_digest") == impl_digest
                and c_e["consumed"] == c0["consumed"] + 1 and c_e["runs"] == c0["runs"] + 1
                and c_e["executed"] == c0["executed"] + 1
                and c_e["refused"] == c_rb["refused"] and d0 == d1)
        parts = [("a_no_confirm", ok_a), ("b_digest_mismatch", ok_b), ("c_legacy_no_digest", ok_c),
                 ("d_tampered_sig", ok_d), ("e_rollback_no_consume", ok_rb), ("f_success_consume", ok_e)]
        bad = [n for n, v in parts if not v]
        if bad:
            return False, "未过: %s | no=%s bad=%s old=%s tamper=%s rb=%s ok=%s cons=%d runs=%d" % (
                ",".join(bad), r_no.get("reason"), r_bad.get("reason"), r_old.get("reason"),
                r_tamper.get("reason"), r_boom.get("reason"), r_ok.get("reason"), len(cons), c_e["runs"])
        return True, "六段全过 digest=%s" % impl_digest[:12]
    finally:
        st.close()


def f_02():
    st, state, fx = prepare_exec("f02")
    try:
        src, q, a, b = fx["src"], fx["q"], fx["a"], fx["b"]
        if not has_entry(st):
            return False, "缺少公开执行入口 %s" % EXEC_ENTRY
        plan = st.plan_compressed_path(src, task_card_id=q)
        if plan.get("ok") is not True:
            return False, "计划未出: %s" % (plan.get("reason"),)
        dig = ce().plan_digest(plan)
        nodes0 = table_digest(st, "nodes")
        old_calls = {int(r["id"]) for r in st.conn.execute(
            "SELECT id FROM tool_calls WHERE run_id=?", (src,)).fetchall()}
        old_steps = run_digest(st, "run_steps", src)
        old_run = run_digest(st, "runs", src)
        old_tool = run_digest(st, "tool_calls", src)
        eid = confirm(st, state, src, dig)
        res = st.execute_compressed_path(src, task_card_id=q, user_confirm_event_id=eid)
        if res.get("ok") is not True:
            return False, "执行未成功: %s" % (res.get("reason"),)
        nr = int(res["new_run_id"])
        steps = sorted(st.list_run_steps(nr), key=lambda s: int(s["step_index"]))
        ex = plan["macro_step"]["expand"]
        nodes_ok = [json.loads(s["node_ids"]) for s in steps] == [[int(e["node_id"])] for e in ex]
        idx_ok = [int(s["step_index"]) for s in steps] == [1, 2] == list(range(1, len(ex) + 1))
        new_calls = set()
        per_step_ok = True
        trace_ok = True
        for s in steps:
            cids = json.loads(s["tool_call_ids"])
            if not cids:
                per_step_ok = False
                continue
            for cid in cids:
                row = st.conn.execute("SELECT id, run_id FROM tool_calls WHERE id=?", (cid,)).fetchone()
                if row is None or int(row["run_id"]) != nr:
                    per_step_ok = False
                new_calls.add(int(cid))
            ev = json.loads(s["evidence"] or "{}")
            if not isinstance(ev, dict) or not ev.get("source_tool_call_ids") or ev.get("plan_digest") != dig:
                trace_ok = False
        nr_calls = [dict(r) for r in st.conn.execute(
            "SELECT * FROM tool_calls WHERE run_id=?", (nr,)).fetchall()]
        calls_ok = len(nr_calls) >= 2 and all(int(c["run_id"]) == nr for c in nr_calls)
        overlap = new_calls & old_calls
        no_overlap = len(overlap) == 0 and new_calls != old_calls and len(new_calls) == len(old_calls)
        old_ok = (run_digest(st, "runs", src) == old_run and run_digest(st, "run_steps", src) == old_steps
                  and run_digest(st, "tool_calls", src) == old_tool)
        nodes_ok2 = table_digest(st, "nodes") == nodes0
        ok = nodes_ok and idx_ok and per_step_ok and trace_ok and calls_ok and no_overlap and old_ok and nodes_ok2
        if not ok:
            return False, ("nodes=%s idx=%s stepcalls=%s trace=%s calls=%d overlap=%s old=%s nodediff=%s"
                           % (nodes_ok, idx_ok, per_step_ok, trace_ok, len(nr_calls), sorted(overlap),
                              old_ok, nodes_ok2))
        return True, "新 run#%d 两步 nodes=%s 新 call_ids=%s 旧 %s" % (
            nr, [json.loads(s["node_ids"]) for s in steps], sorted(new_calls), sorted(old_calls))
    finally:
        st.close()


def f_03():
    st, state, fx = prepare_exec("f03")
    try:
        src, q = fx["src"], fx["q"]
        if not has_entry(st):
            return False, "缺少公开执行入口 %s" % EXEC_ENTRY
        plan = st.plan_compressed_path(src, task_card_id=q)
        if plan.get("ok") is not True:
            return False, "计划未出: %s" % (plan.get("reason"),)
        eid = confirm(st, state, src, ce().plan_digest(plan))
        res = st.execute_compressed_path(src, task_card_id=q, user_confirm_event_id=eid)
        if res.get("ok") is not True:
            return False, "执行未成功: %s" % (res.get("reason"),)
        orig = (plan.get("cost") or {}).get("original") or {}
        cost = res.get("cost") or {}
        comp = cost.get("compressed") or {}
        ok_keys = (set(comp.keys()) == set(pc.COMPRESS_COST_DIMS)
                   and set(orig.keys()) == set(pc.COMPRESS_COST_DIMS))
        ok_nums = all(isinstance(comp.get(d), int) and not isinstance(comp.get(d), bool)
                      for d in pc.COMPRESS_COST_DIMS)
        ok_le = ok_keys and ok_nums and all(comp[d] <= orig[d] for d in pc.COMPRESS_COST_DIMS)
        ok_items = (res.get("plan_items") == dict(pc.COMPRESS_PLAN_ITEMS)
                    and plan.get("plan_items") == dict(pc.COMPRESS_PLAN_ITEMS))
        ok_red = (res["plan_items"]["before"] == 2 and res["plan_items"]["after"] == 1
                  and res["plan_items"]["reduced"] is True)
        ok_note = res.get("note") == pc.COMPRESS_NOTE
        ok_nw = cost.get("not_worse") is True and cost.get("original") == orig
        res_wo_note = {k: v for k, v in res.items() if k != "note"}
        ev3 = [{k: v for k, v in e.items() if k != "detail"} | {
            "detail": json.dumps({kk: vv for kk, vv in parsed(e).items() if kk != "note"},
                                 ensure_ascii=False)} for e in events_of(st, EXECUTED_KIND)]
        blob = json.dumps(res_wo_note, ensure_ascii=False) + json.dumps(
            ev3, ensure_ascii=False, default=str)
        bad_words = [w for w in ("更快", "耗时更少", "耗时更短", "步骤更少", "faster", "less_time") if w in blob]
        if not ok_le:
            return False, "cost 不劣于原路径不成立 original=%s compressed=%s" % (orig, comp)
        ok = ok_items and ok_red and ok_note and ok_nw and not bad_words
        if not ok:
            return False, "items=%s red=%s note=%s nw=%s bad=%s" % (ok_items, ok_red, ok_note, ok_nw, bad_words)
        return True, "plan_items=%s cost=%s" % (res["plan_items"], comp)
    finally:
        st.close()


def f_04():
    st, state, fx = prepare_exec("f04")
    try:
        src, q = fx["src"], fx["q"]
        if not has_entry(st):
            return False, "缺少公开执行入口 %s" % EXEC_ENTRY
        plan = st.plan_compressed_path(src, task_card_id=q)
        if plan.get("ok") is not True:
            return False, "计划未出: %s" % (plan.get("reason"),)
        old_run = run_digest(st, "runs", src)
        old_steps = run_digest(st, "run_steps", src)
        old_calls = run_digest(st, "tool_calls", src)
        old_attr = table_digest(st, "attribution_ledger")
        eid = confirm(st, state, src, ce().plan_digest(plan))
        res = st.execute_compressed_path(src, task_card_id=q, user_confirm_event_id=eid)
        if res.get("ok") is not True:
            return False, "执行未成功: %s" % (res.get("reason"),)
        nr = int(res["new_run_id"])
        row = st.conn.execute("SELECT outcome, verified_by FROM runs WHERE id=?", (nr,)).fetchone()
        outcome = str(row["outcome"]) if row else None
        verified_by = str(row["verified_by"]) if row else None
        ok_out = outcome in ("success", "failed") and outcome == res.get("outcome")
        ok_vb = verified_by in pc.COMPRESS_VERIFIED_BY and verified_by == res.get("verified_by")
        links = [int(r["task_card_id"]) for r in st.conn.execute(
            "SELECT task_card_id FROM task_card_runs WHERE run_id=?", (nr,)).fetchall()]
        ok_link = links == [q]
        attr_rows = st.conn.execute(
            "SELECT applied FROM attribution_ledger WHERE run_id=?", (nr,)).fetchall()
        ok_attr = all(int(r["applied"]) == 0 for r in attr_rows)
        ok_old = (run_digest(st, "runs", src) == old_run and run_digest(st, "run_steps", src) == old_steps
                  and run_digest(st, "tool_calls", src) == old_calls)
        ok_attr_tab = table_digest(st, "attribution_ledger") == old_attr
        ok = ok_out and ok_vb and ok_link and ok_attr and ok_old and ok_attr_tab
        if not ok:
            return False, "outcome=%s vb=%s link=%s attr=%s old=%s attrtab=%s" % (
                ok_out, ok_vb, ok_link, ok_attr, ok_old, ok_attr_tab)
        return True, "新 run#%d outcome=%s verified_by=%s 关联卡=%s" % (nr, outcome, verified_by, links)
    finally:
        st.close()


def f_05():
    st, state, fx = prepare_exec("f05")
    try:
        src, q = fx["src"], fx["q"]
        if not has_entry(st):
            return False, "缺少公开执行入口 %s" % EXEC_ENTRY
        plan = st.plan_compressed_path(src, task_card_id=q)
        if plan.get("ok") is not True:
            return False, "计划未出: %s" % (plan.get("reason"),)
        dig = ce().plan_digest(plan)
        c0 = counts(st)
        eid = confirm(st, state, src, dig)
        r1 = st.execute_compressed_path(src, task_card_id=q, user_confirm_event_id=eid)
        if r1.get("ok") is not True:
            return False, "首次执行未成功: %s" % (r1.get("reason"),)
        r2 = st.execute_compressed_path(src, task_card_id=q, user_confirm_event_id=eid)
        reason2 = str(r2.get("reason") or "")
        c2 = counts(st)
        ok_second = (r2.get("ok") is False
                     and ("executed" in reason2 or "consumed" in reason2
                          or reason2 in ("plan_already_executed", "confirm_required"))
                     and c2["runs"] == c0["runs"] + 1 and c2["consumed"] == c0["consumed"] + 1
                     and c2["executed"] == c0["executed"] + 1)
        eid_diff = confirm(st, state, src, digest_spec(plan, spec_version="compress_exec_v0"))
        r3 = st.execute_compressed_path(src, task_card_id=q, user_confirm_event_id=eid_diff)
        c3 = counts(st)
        ok_diff = (r3.get("ok") is False and c3["runs"] == c2["runs"]
                   and c3["run_steps"] == c2["run_steps"] and c3["tool_calls"] == c2["tool_calls"]
                   and len(consumed_for(st, eid_diff)) == 0 and c3["consumed"] == c2["consumed"]
                   and c3["executed"] == c2["executed"])
        ev_ok_cnt = c3["executed"]
        ok = ok_second and ok_diff and ev_ok_cnt == 1 and c3["consumed"] - c0["consumed"] == 1
        if not ok:
            return False, "second=%s(%s) diff=%s runs=%d cons=%d exec=%d" % (
                r2.get("ok"), reason2, r3.get("reason"), c3["runs"] - c0["runs"],
                c3["consumed"] - c0["consumed"], ev_ok_cnt)
        return True, "二次请求 reason=%s；换摘要 reason=%s；executed=1 consumed=1" % (
            reason2, r3.get("reason"))
    finally:
        st.close()


def f_06():
    st, state, fx = prepare_exec("f06")
    try:
        src, q = fx["src"], fx["q"]
        if not has_entry(st):
            return False, "缺少公开执行入口 %s" % EXEC_ENTRY
        plan = st.plan_compressed_path(src, task_card_id=q)
        if plan.get("ok") is not True:
            return False, "计划未出: %s" % (plan.get("reason"),)
        actions = plan["macro_step"]["actions"]
        if not actions or not all(a.get("need_confirm") is True for a in actions):
            return False, "当前 actions 不满足 need_confirm 全 True: %s" % (actions,)
        if plan["macro_step"].get("need_confirm") is not True:
            return False, "macro_step.need_confirm 不是 True"
        if tuple(pc.READ_ONLY_ACTIONS_V1) != ():
            return False, "READ_ONLY_ACTIONS_V1 非空，与规格现状不符: %s" % (pc.READ_ONLY_ACTIONS_V1,)
        c0 = counts(st)
        r = st.execute_compressed_path(src, task_card_id=q)
        c1 = counts(st)
        ok_rej = (r.get("ok") is False and r.get("reason") in ("confirm_required", "need_confirm")
                  and c1["runs"] == c0["runs"] and c1["run_steps"] == c0["run_steps"]
                  and c1["tool_calls"] == c0["tool_calls"] and c1["consumed"] == c0["consumed"])
        return ok_rej, ("need_confirm 全 True(%d 项) 无确认 reason=%s；"
                        "只读免确认分支在 READ_ONLY_ACTIONS_V1 为空表下不可达，未测" % (
                            len(actions), r.get("reason")))
    finally:
        st.close()


def f_07():
    st, state, fx = prepare_exec("f07", validation="unknown")
    try:
        src, q = fx["src"], fx["q"]
        if not has_entry(st):
            return False, "缺少公开执行入口 %s" % EXEC_ENTRY
        plan = st.plan_compressed_path(src, task_card_id=q)
        if plan.get("ok") is not True:
            return False, "计划未出: %s" % (plan.get("reason"),)
        dig = ce().plan_digest(plan)
        old_run = run_digest(st, "runs", src)
        old_steps = run_digest(st, "run_steps", src)
        c0 = counts(st)
        r_rej = st.execute_compressed_path(src, task_card_id=q)
        c_rej = counts(st)
        ev_rej = events_of(st, REFUSED_KIND)
        last_rej = parsed(ev_rej[-1]) if ev_rej else {}
        ok_rej = (r_rej.get("ok") is False and c_rej["runs"] == c0["runs"]
                  and c_rej["run_steps"] == c0["run_steps"] and c_rej["tool_calls"] == c0["tool_calls"]
                  and c_rej["refused"] == c0["refused"] + 1
                  and last_rej.get("reason") == r_rej.get("reason")
                  and ev_rej[-1]["scope"] == pc.SHADOW and float(ev_rej[-1]["weight"]) == 0.0)
        eid = confirm(st, state, src, dig)
        res = st.execute_compressed_path(src, task_card_id=q, user_confirm_event_id=eid)
        if res.get("ok") is not True:
            return False, "unknown 计划执行未成功: %s" % (res.get("reason"),)
        nr = int(res["new_run_id"])
        row = st.conn.execute("SELECT outcome, verified_by FROM runs WHERE id=?", (nr,)).fetchone()
        steps = sorted(st.list_run_steps(nr), key=lambda s: int(s["step_index"]))
        vals = [str(s["validation"]) for s in steps]
        attr_rows = st.conn.execute(
            "SELECT applied FROM attribution_ledger WHERE run_id=?", (nr,)).fetchall()
        ok_fail = (str(row["outcome"]) == "failed" and res.get("outcome") == "failed"
                   and str(row["verified_by"]) in pc.COMPRESS_VERIFIED_BY
                   and vals == ["failed", "failed"]
                   and all(int(r["applied"]) == 0 for r in attr_rows)
                   and run_digest(st, "runs", src) == old_run
                   and run_digest(st, "run_steps", src) == old_steps)
        mod = ce()
        real_fin = getattr(mod, "_x_finalize", None)
        if real_fin is None:
            return False, "compress_exec 缺 _x_finalize 回滚注入点"
        eid2 = confirm(st, state, src, ce().plan_digest(plan))
        c_before = counts(st)

        def boom(*a, **kw):
            raise RuntimeError("boom")

        mod._x_finalize = boom
        try:
            r_boom = st.execute_compressed_path(src, task_card_id=q, user_confirm_event_id=eid2)
        finally:
            mod._x_finalize = real_fin
        c_rb = counts(st)
        ok_rb = (r_boom.get("ok") is False and c_rb["runs"] == c_before["runs"]
                 and c_rb["run_steps"] == c_before["run_steps"]
                 and c_rb["tool_calls"] == c_before["tool_calls"]
                 and len(consumed_for(st, eid2)) == 0
                 and c_rb["consumed"] == c_before["consumed"])
        ok = ok_rej and ok_fail and ok_rb
        if not ok:
            return False, "rej=%s fail=%s(%s,%s) rb=%s" % (
                ok_rej, ok_fail, row["outcome"] if row else None, vals, ok_rb)
        return True, "partial→新 run#%d outcome=failed steps=%s；拒绝只多 1 事件；抛错回滚无行" % (nr, vals)
    finally:
        st.close()


def f_08():
    st, state, fx = prepare_exec("f08", compress_on=False)
    try:
        src, q = fx["src"], fx["q"]
        if not has_entry(st):
            return False, "缺少公开执行入口 %s" % EXEC_ENTRY
        if tr._seam_on(st).get(pc.COMPRESS_SWITCH_KEY) is not False:
            return False, "compress 开关不是默认关"
        plan_blocked = st.plan_compressed_path(src, task_card_id=q)
        c0 = counts(st)
        ev0 = cnt(st, "events", "WHERE kind='route_compress_blocked'")
        eid = confirm(st, state, src, "a" * 64)
        r = st.execute_compressed_path(src, task_card_id=q, user_confirm_event_id=eid)
        c1 = counts(st)
        ev1 = cnt(st, "events", "WHERE kind='route_compress_blocked'")
        ok_same = r == plan_blocked
        ok_rej = (r.get("ok") is False and r.get("reason") == "route_compress_disabled")
        ok_rows = (c1["runs"] == c0["runs"] and c1["run_steps"] == c0["run_steps"]
                   and c1["tool_calls"] == c0["tool_calls"]
                   and c1["task_card_runs"] == c0["task_card_runs"]
                   and c1["consumed"] == c0["consumed"] and c1["executed"] == c0["executed"]
                   and len(consumed_for(st, eid)) == 0)
        ok_ev = ev1 == ev0 + 1
        ok = ok_same and ok_rej and ok_rows and ok_ev
        if not ok:
            return False, "same=%s rej=%s rows=%s ev=%s(%d→%d)" % (
                ok_same, ok_rej, ok_rows, ok_ev, ev0, ev1)
        return True, "关闭即拒 reason=%s，与 plan 的 blocked 同口径，业务表零写入" % r.get("reason")
    finally:
        st.close()


def f_09():
    global DEFAULT_BEFORE, SAMPLE_SCHEMA
    try:
        db = db_file("f09_default_off")
        if not str(db).startswith(str(Path(TMP))):
            return False, "夹具库不在临时目录: %s" % db
        st = pe.Store(str(db))
        try:
            seam = tr._seam_on(st)
            keys = tuple(sg.SWITCH_KEYS)
            want = ("path_reuse_enabled", "node_creation_enabled",
                    "path_compress_enabled", "attribution_shadow")
            ok_keys = keys == want and len(keys) == 4
            ok_off = all(seam.get(k) is False for k in keys) and len(seam) == len(keys)
            params = {r["k"] for r in st.conn.execute("SELECT k FROM params").fetchall()}
            ok_params = not (set(keys) & params)
            ok_int = integrity(st) == "ok"
            mine = sorted(r[0] for r in st.conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND sql IS NOT NULL").fetchall())
            schema_sha = hashlib.sha256("\n".join(mine).encode("utf-8")).hexdigest()
            ok_schema = schema_sha == GOLDEN_SCHEMA_SHA and len(mine) == GOLDEN_SCHEMA_TABLES
            ok_def = True
            if DEFAULT_BEFORE is not None:
                now_size = DEFAULT_DB.stat().st_size
                now_sha = sha_file(DEFAULT_DB)
                ok_def = (now_size, now_sha) == DEFAULT_BEFORE
            ok = ok_keys and ok_off and ok_params and ok_int and ok_schema and ok_def
            if not ok:
                return False, "keys=%s off=%s params=%s int=%s schema=%s def=%s" % (
                    ok_keys, ok_off, ok_params, ok_int, ok_schema, ok_def)
            return True, "SWITCH_KEYS 四键序未变；新库四开关默认关=%s；默认库哈希未变=%s" % (keys, ok_def)
        finally:
            st.close()
    except Exception as exc:
        return False, "异常 %s: %s" % (type(exc).__name__, exc)


def check(name, ok, detail):
    line = "%s %s | %s" % ("[PASS]" if ok else "[FAIL]", name, detail)
    print(line)
    (PASSED if ok else FAILED).append(name)


def run_one(name, fn):
    try:
        ok, detail = fn()
    except Exception as exc:
        ok, detail = False, "异常 %s: %s" % (type(exc).__name__, exc)
    check(name, ok, detail)


def main():
    global TMP, DEFAULT_BEFORE
    TMP = tempfile.mkdtemp(prefix="compress_exec_")
    if not DEFAULT_DB.exists():
        print("默认库缺失: %s" % DEFAULT_DB)
        return 2
    DEFAULT_BEFORE = (DEFAULT_DB.stat().st_size, sha_file(DEFAULT_DB))
    print("TMP=%s" % TMP)
    print("默认库=%s 大小=%d sha=%s" % (DEFAULT_DB, DEFAULT_BEFORE[0], DEFAULT_BEFORE[1]))
    print("基线 schema sha=%s 表数=%d" % (GOLDEN_SCHEMA_SHA, GOLDEN_SCHEMA_TABLES))
    run_one("F-01 plan_digest绑定确认/不符拒并写shadow审计事件/不消费/回滚不消耗", f_01)
    run_one("F-02 新run新建tool_calls与run_steps、call_id无交集、旧run不动", f_02)
    run_one("F-03 plan_items与7维cost不劣于原路径、note原样、无更快类文案", f_03)
    run_one("F-04 新run outcome/verified_by落库、卡关联、applied=0、原run哈希不变", f_04)
    run_one("F-05 同摘要再次请求必拒、换摘要原eid拒且不消费、计数各恰1", f_05)
    run_one("F-06 need_confirm无确认拒confirm_required不建run", f_06)
    run_one("F-07 执行前被拒无行只多1事件、unknown步→outcome=failed、抛错回滚", f_07)
    run_one("F-08 compress关闭即拒，与plan的blocked同口径，零写入", f_08)
    run_one("F-09 6B边界：四键序未变/默认全关/schema未变/默认库哈希未变", f_09)
    print("套件 test_6b_compress_exec 通过 %d 项 / 失败 %d 项" % (len(PASSED), len(FAILED)))
    if FAILED:
        print("失败项: %s" % ", ".join(FAILED))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
