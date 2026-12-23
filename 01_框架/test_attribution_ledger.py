"""F2-ROUTE-02 归属账本（attribution_ledger, schema 12）契约测试，33 项。"""
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pheromone_engine as m

BIZ_TABLES = ("nodes", "edges", "runs", "feedback_snapshots", "tool_calls",
              "run_steps", "task_cards", "task_card_runs")
OLD_SCOPES = ("user", "implicit", "pick", "tool", "autolog", "mcp", "synthetic",
              "unspecified", "run_outcome")
INSERT_SQL = ("INSERT INTO attribution_ledger(run_id, step_id, node_id, policy, state,"
              " local_outcome, verified_by, evidence, candidate_credit, applied, revision,"
              " voided, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)")
PASS = []
FAIL = []
TMP = ""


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


def ledger_count(st, run_id=None, active_only=False):
    sql = "SELECT COUNT(*) FROM attribution_ledger WHERE 1=1"
    args = []
    if run_id is not None:
        sql += " AND run_id=?"
        args.append(run_id)
    if active_only:
        sql += " AND voided=0"
    return st.conn.execute(sql, tuple(args)).fetchone()[0]


def events_of(st, run_id, kind):
    return [dict(r) for r in st.conn.execute(
        "SELECT * FROM events WHERE run_id=? AND kind=? ORDER BY id", (run_id, kind)).fetchall()]


def recorded_event_id(st, run_id, ledger_id):
    for r in reversed(events_of(st, run_id, "attribution_recorded")):
        if ledger_id is not None and str(ledger_id) in (r["detail"] or ""):
            return int(r["id"])
    return None


def table_hash(st, name):
    try:
        rows = st.conn.execute("SELECT * FROM %s ORDER BY rowid" % name).fetchall()
    except Exception:
        return "MISSING"
    payload = json.dumps([list(r) for r in rows], ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def biz_hashes(st):
    return {t: table_hash(st, t) for t in BIZ_TABLES}


def index_info(st):
    out = []
    for r in st.conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name='attribution_ledger'"
    ).fetchall():
        if r["sql"]:
            out.append(r["sql"])
    return out


def active_index_ok(st):
    sqls = [re.sub(r"\s+", "", s).upper() for s in index_info(st)]
    expr = any("UNIQUE" in s and "COALESCE(STEP_ID,-1)" in s and "WHEREVOIDED=0" in s for s in sqls)
    parts = (any("UNIQUE" in s and "WHERE" in s and "STEP_IDISNOTNULL" in s for s in sqls)
             and any("UNIQUE" in s and "WHERE" in s and "STEP_IDISNULL" in s for s in sqls))
    plain = any("UNIQUE" in s and "COALESCE" not in s and "RUN_ID,STEP_ID" in s for s in sqls)
    return (expr or parts) and not plain


def raw_ledger_insert(st, run_id, step_id, node_id, policy="used_only_v1", state="used",
                      local_outcome="success", verified_by="tool", evidence="fact:exit_code=0",
                      credit=1.0, applied=0, revision=1, voided=0):
    st.conn.execute(INSERT_SQL, (run_id, step_id, node_id, policy, state, local_outcome,
                                 verified_by, evidence, credit, applied, revision, voided, 1.0))
    st.conn.commit()


def a1():
    st = open_store("a1")
    try:
        st.set_attribution_shadow(True)
        s = seed(st)
        et, msg = err_of(lambda: st.record_attribution(
            s["run"], s["nodes"][0], "unknown", "user", evidence="user_confirm", step_id=s["step"]))
        cnt = ledger_count(st, s["run"])
        return et == "ValueError" and cnt == 0, "err=%s rows=%s %s" % (et, cnt, msg[:50])
    finally:
        st.close()


def a2():
    st = open_store("a2")
    try:
        st.set_attribution_shadow(True)
        s = seed(st)
        et, msg = err_of(lambda: st.record_attribution(
            s["run"], s["nodes"][0], "success", "none", evidence="user_confirm", step_id=s["step"]))
        cnt = ledger_count(st, s["run"])
        return et == "ValueError" and cnt == 0, "err=%s rows=%s %s" % (et, cnt, msg[:50])
    finally:
        st.close()


def a3():
    st = open_store("a3")
    try:
        st.set_attribution_shadow(True)
        s = seed(st)
        errs = []
        for i, lo in enumerate(("success", "partial", "failed")):
            et, _ = err_of(lambda lo=lo, i=i: st.record_attribution(
                s["run"], s["nodes"][i], lo, "user", evidence=None, step_id=s["step"]))
            errs.append(et)
        cnt = ledger_count(st, s["run"])
        return all(e == "ValueError" for e in errs) and cnt == 0, "errs=%s rows=%s" % (errs, cnt)
    finally:
        st.close()


def a4():
    st = open_store("a4")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 12)
        combos = [(lo, vb) for lo in ("success", "partial", "failed") for vb in ("user", "tool", "fact")]
        statuses, states = [], []
        for i, (lo, vb) in enumerate(combos):
            ev = {"user": "user_confirm", "tool": "tool_call:%d" % s["call"],
                  "fact": "fact:exit_code=0"}[vb]
            r = st.record_attribution(s["run"], s["nodes"][i], lo, vb, evidence=ev, step_id=s["step"])
            statuses.append(r.get("status"))
            states.append((lo, r.get("state")))
        none_errs = []
        for i, lo in enumerate(("success", "partial", "failed"), start=9):
            et, _ = err_of(lambda lo=lo, i=i: st.record_attribution(
                s["run"], s["nodes"][i], lo, "none", evidence="user_confirm", step_id=s["step"]))
            none_errs.append(et)
        expect = {"success": "used", "partial": "used", "failed": "failed"}
        state_ok = all(states[i][1] == expect[states[i][0]] for i in range(9))
        rows = ledger_count(st, s["run"])
        ok = statuses == ["written"] * 9 and state_ok and all(e == "ValueError" for e in none_errs) and rows == 9
        return ok, "statuses=%s state_ok=%s none=%s rows=%s" % (statuses, state_ok, none_errs, rows)
    finally:
        st.close()


def a5():
    st = open_store("a5")
    try:
        st.set_attribution_shadow(True)
        s = seed(st)
        et, msg = err_of(lambda: st.record_attribution(
            s["run"], s["nodes"][0], "success", "human", evidence="user_confirm", step_id=s["step"]))
        return et == "ValueError" and ledger_count(st, s["run"]) == 0, "err=%s %s" % (et, msg[:50])
    finally:
        st.close()


def a6():
    st = open_store("a6")
    try:
        st.set_attribution_shadow(True)
        s = seed(st)
        et, msg = err_of(lambda: st.record_attribution(
            s["run"], s["nodes"][0], "ok", "tool", evidence="fact:exit_code=0", step_id=s["step"]))
        return et == "ValueError" and ledger_count(st, s["run"]) == 0, "err=%s %s" % (et, msg[:50])
    finally:
        st.close()


def a7():
    st = open_store("a7")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 6)
        tokens = [("run_step:%d" % s["step"], "tool", "success"),
                  ("tool_call:%d" % s["call"], "tool", "success"),
                  ("user_confirm", "user", "success"),
                  ("user_reject", "user", "failed"),
                  ("fact:run_step:%d" % s["step"], "fact", "success")]
        statuses = []
        for i, (ev, vb, lo) in enumerate(tokens):
            r = st.record_attribution(s["run"], s["nodes"][i], lo, vb, evidence=ev, step_id=s["step"])
            statuses.append(r.get("status"))
        bad = []
        for ev in ("run_step:99999", "tool_call:99999"):
            et, _ = err_of(lambda ev=ev: st.record_attribution(
                s["run"], s["nodes"][5], "success", "tool", evidence=ev, step_id=s["step"]))
            bad.append(et)
        et, _ = err_of(lambda: st.record_attribution(
            s["run"], s["nodes"][5], "success", "fact", evidence="感觉还不错", step_id=s["step"]))
        bad.append(et)
        rows = ledger_count(st, s["run"])
        ok = statuses == ["written"] * 5 and all(e == "ValueError" for e in bad) and rows == 5
        return ok, "statuses=%s bad=%s rows=%s" % (statuses, bad, rows)
    finally:
        st.close()


def b1():
    st = open_store("b1")
    try:
        st.set_attribution_shadow(True)
        ns = [st.add_node("节点%d" % i, "触发%d" % i, "正文", "echo") for i in (1, 2)]
        run = st.log_run("查二", ns, [0.6, 0.5], 2, 0.0, False)
        et, _ = err_of(lambda: st.record_attribution(
            run, ns[0], "success", "tool", evidence="fact:exit_code=0"))
        r1 = st.record_unused_attribution(run, ns[0])
        r2 = st.record_unused_attribution(run, ns[1])
        rows = st.list_attribution(run)
        ok = (et == "ValueError" and r1.get("status") == "written" and r2.get("status") == "written"
              and len(rows) == 2 and all(x["state"] == "unused" for x in rows))
        return ok, "err=%s r1=%s rows=%s" % (et, r1.get("status"), len(rows))
    finally:
        st.close()


def b2():
    st = open_store("b2")
    try:
        st.set_attribution_shadow(True)
        ns = [st.add_node("节点%d" % i, "触发%d" % i, "正文", "echo") for i in (1, 2)]
        run = st.log_run("查二", ns, [0.6, 0.5], 2, 0.0, False)
        step = st.add_run_step(run, 1, node_ids=[], validation="unknown")
        et, _ = err_of(lambda: st.record_attribution(
            run, ns[0], "success", "tool", evidence="fact:exit_code=0", step_id=step))
        rows = st.list_attribution(run)
        return et == "ValueError" and len(rows) == 0, "err=%s rows=%s" % (et, len(rows))
    finally:
        st.close()


def b3():
    st = open_store("b3")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 2, step_nodes=1)
        run2 = st.log_run("查二", s["nodes"], [0.6, 0.5], 2, 0.0, False)
        et, _ = err_of(lambda: st.record_attribution(
            run2, s["nodes"][0], "success", "tool", evidence="fact:exit_code=0", step_id=s["step"]))
        rows = st.list_attribution(run2)
        return et == "ValueError" and len(rows) == 0, "err=%s rows=%s" % (et, len(rows))
    finally:
        st.close()


def b4():
    st = open_store("b4")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 2, step_nodes=1)
        et, _ = err_of(lambda: st.record_attribution(
            s["run"], s["nodes"][1], "success", "tool", evidence="fact:exit_code=0", step_id=s["step"]))
        rej = events_of(st, s["run"], "attribution_rejected")
        rows = st.list_attribution(s["run"])
        ok = et == "ValueError" and len(rej) >= 1 and len(rows) == 0
        return ok, "err=%s rej=%s rows=%s" % (et, len(rej), len(rows))
    finally:
        st.close()


def b5():
    st = open_store("b5")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 2, step_nodes=1)
        path_before = st.get_run(s["run"])["path"]
        steps_before = st.list_run_steps(s["run"])
        r = st.record_attribution(
            s["run"], s["nodes"][0], "success", "tool",
            evidence="tool_call:%d" % s["call"], step_id=s["step"])
        path_after = st.get_run(s["run"])["path"]
        steps_after = st.list_run_steps(s["run"])
        same = (path_after == path_before and len(steps_after) == 1
                and steps_after == steps_before
                and json.loads(steps_after[0]["node_ids"]) == [s["nodes"][0]])
        return r.get("status") == "written" and same, "status=%s same=%s" % (r.get("status"), same)
    finally:
        st.close()


def b6():
    st = open_store("b6")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 2, step_nodes=1)
        call2 = st.log_tool_call(s["run"], s["nodes"][1], "echo", True, "ok", status="success")
        et, _ = err_of(lambda: st.record_attribution(
            s["run"], s["nodes"][1], "success", "tool",
            evidence="tool_call:%d" % call2, step_id=s["step"]))
        rows = st.list_attribution(s["run"])
        return et == "ValueError" and len(rows) == 0, "err=%s rows=%s" % (et, len(rows))
    finally:
        st.close()


def c1():
    st = open_store("c1")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 3)
        vbs = ("user", "tool", "fact")
        evs = ("user_confirm", "tool_call:%d" % s["call"], "fact:exit_code=0")
        rs = []
        for i in range(3):
            rs.append(st.record_attribution(
                s["run"], s["nodes"][i], "success", vbs[i], evidence=evs[i], step_id=s["step"]))
        rows = st.list_attribution(s["run"])
        ok = (all(r.get("status") == "written" and r.get("state") == "used"
                  and float(r.get("candidate_credit", 0)) > 0 for r in rs)
              and len(rows) == 3
              and all(x["state"] == "used" and float(x["candidate_credit"]) == 1.0 for x in rows)
              and all(x["credit_reason"] == "used_only_v1:used+success" for x in rows))
        return ok, "credits=%s" % [r.get("candidate_credit") for r in rs]
    finally:
        st.close()


def c2():
    st = open_store("c2")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 3, step_nodes=1)
        r1 = st.record_unused_attribution(s["run"], s["nodes"][1])
        r2 = st.record_unused_attribution(s["run"], s["nodes"][2])
        rows = st.list_attribution(s["run"])
        unused = [x for x in rows if x["state"] == "unused"]
        bad = st.conn.execute(
            "SELECT COUNT(*) FROM attribution_ledger WHERE state='unused' AND candidate_credit > 0").fetchone()[0]
        ok = (r1.get("status") == "written" and r2.get("status") == "written"
              and float(r1.get("candidate_credit", -1)) == 0.0
              and len(unused) == 2 and bad == 0
              and all(float(x["candidate_credit"]) == 0.0 for x in unused)
              and all("rider" in (x["credit_reason"] or "") for x in unused))
        return ok, "unused=%s bad=%s" % (len(unused), bad)
    finally:
        st.close()


def c3():
    st = open_store("c3")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 2)
        r = st.record_attribution(
            s["run"], s["nodes"][0], "failed", "user", evidence="user_reject", step_id=s["step"])
        rows = st.list_attribution(s["run"])
        ok = (r.get("status") == "written" and r.get("state") == "failed"
              and float(r.get("candidate_credit", -1)) == 0.0
              and len(rows) == 1 and rows[0]["state"] == "failed"
              and float(rows[0]["candidate_credit"]) == 0.0)
        return ok, "r=%s" % r
    finally:
        st.close()


def c4():
    st = open_store("c4")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 3)
        st.record_attribution(
            s["run"], s["nodes"][0], "success", "tool",
            evidence="tool_call:%d" % s["call"], step_id=s["step"])
        r = st.record_attribution(
            s["run"], s["nodes"][1], "unknown", "none", evidence=None, step_id=s["step"])
        su = st.attribution_summary(s["run"])
        ok = (r.get("status") == "written" and r.get("state") == "unknown"
              and float(r.get("candidate_credit", -1)) == 0.0
              and su.get("effect_denominator") == 1 and su.get("unknown_rows") == 1
              and su.get("total_active") == 2)
        return ok, "r=%s summary=%s" % (r, su)
    finally:
        st.close()


def c5():
    st = open_store("c5")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 3)
        st.record_attribution(s["run"], s["nodes"][0], "success", "tool",
                              evidence="tool_call:%d" % s["call"], step_id=s["step"])
        st.record_attribution(s["run"], s["nodes"][1], "partial", "user",
                              evidence="user_confirm", step_id=s["step"])
        st.record_attribution(s["run"], s["nodes"][2], "success", "fact",
                              evidence="fact:exit_code=0", step_id=s["step"])
        before = {x["id"]: (x["state"], float(x["candidate_credit"]), x["voided"])
                  for x in st.list_attribution(s["run"])}
        r = st.record_attribution(s["run"], s["nodes"][1], "failed", "user",
                                  evidence="user_reject", step_id=None)
        after = st.list_attribution(s["run"])
        new_rows = [x for x in after if x["id"] not in before]
        others_same = all(before[x["id"]] == (x["state"], float(x["candidate_credit"]), x["voided"])
                          for x in after if x["id"] in before)
        ok = (r.get("status") == "written" and r.get("state") == "failed"
              and float(r.get("candidate_credit", -1)) == 0.0
              and len(new_rows) == 1 and new_rows[0]["node_id"] == s["nodes"][1]
              and new_rows[0]["local_outcome"] == "failed"
              and new_rows[0]["verified_by"] == "user"
              and "user_reject" in (new_rows[0]["evidence"] or "")
              and new_rows[0]["step_id"] is None and others_same)
        return ok, "new=%s others_same=%s" % (len(new_rows), others_same)
    finally:
        st.close()


def c6():
    st = open_store("c6")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 2)
        errs = []
        for lo in ("success", "partial", "failed"):
            for ev in ("", "   ", None):
                et, _ = err_of(lambda lo=lo, ev=ev: st.record_attribution(
                    s["run"], s["nodes"][0], lo, "tool", evidence=ev, step_id=s["step"]))
                errs.append(et)
        rows = ledger_count(st, s["run"])
        ok = all(e == "ValueError" for e in errs) and rows == 0
        return ok, "errs=%s rows=%s" % (errs, rows)
    finally:
        st.close()


def c7():
    st = open_store("c7")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 1)
        et1, _ = err_of(lambda: st.record_attribution(
            s["run"], s["nodes"][0], "success", "tool", evidence="fact:exit_code=0",
            step_id=s["step"], policy="beta_binomial"))
        et2, _ = err_of(lambda: raw_ledger_insert(
            st, s["run"], s["step"], s["nodes"][0], policy="other_v1"))
        st.conn.rollback()
        rows = st.list_attribution(s["run"])
        ok = et1 == "ValueError" and et2 == "IntegrityError" and len(rows) == 0
        return ok, "api=%s sql=%s rows=%s" % (et1, et2, len(rows))
    finally:
        st.close()


def c8():
    st = open_store("c8")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 2, step_nodes=1)
        r1 = st.record_attribution(s["run"], s["nodes"][0], "failed", "user",
                                   evidence="user_reject", step_id=None)
        et2, _ = err_of(lambda: st.record_attribution(
            s["run"], s["nodes"][1], "failed", "user", evidence="user_reject", step_id=None))
        rows = st.list_attribution(s["run"])
        rej = events_of(st, s["run"], "attribution_rejected")
        ok = (r1.get("status") == "written" and len(rows) == 1
              and rows[0]["step_id"] is None and rows[0]["node_id"] == s["nodes"][0]
              and et2 == "ValueError" and len(rej) >= 1)
        return ok, "r1=%s err2=%s rows=%s rej=%s" % (r1.get("status"), et2, len(rows), len(rej))
    finally:
        st.close()


def c9():
    st = open_store("c9")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 3)
        st.record_attribution(s["run"], s["nodes"][0], "success", "tool",
                              evidence="tool_call:%d" % s["call"], step_id=s["step"])
        st.record_attribution(s["run"], s["nodes"][1], "success", "fact",
                              evidence="fact:exit_code=0", step_id=s["step"])
        ru = st.record_attribution(s["run"], s["nodes"][2], "unknown", "none",
                                   evidence=None, step_id=s["step"])
        s1 = st.attribution_summary(s["run"])
        eid = recorded_event_id(st, s["run"], ru.get("id"))
        un = st.undo_attribution(ru["id"], eid) if eid is not None else {}
        s2 = st.attribution_summary(s["run"])
        cov1 = s1.get("unknown_coverage")
        ok = (s1.get("effect_denominator") == 2 and s1.get("unknown_rows") == 1
              and cov1 is not None and abs(float(cov1) - 1.0 / 3.0) < 1e-9
              and un.get("status") == "voided"
              and s2.get("effect_denominator") == 2 and s2.get("unknown_rows") == 0
              and s2.get("unknown_coverage") == 0.0)
        return ok, "s1=%s s2=%s" % (s1, s2)
    finally:
        st.close()


def d1():
    st = open_store("d1")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 3)
        h1 = biz_hashes(st)
        r = st.record_attribution(s["run"], s["nodes"][0], "success", "tool",
                                  evidence="tool_call:%d" % s["call"], step_id=s["step"])
        h2 = biz_hashes(st)
        diff = [k for k in BIZ_TABLES if h1[k] != h2[k]]
        return r.get("status") == "written" and not diff, "status=%s diff=%s" % (r.get("status"), diff)
    finally:
        st.close()


def d2():
    st = open_store("d2")
    try:
        s = seed(st, 1)
        param0 = st.get_param("attribution_shadow")
        h1 = biz_hashes(st)
        r = st.record_attribution(s["run"], s["nodes"][0], "success", "tool",
                                  evidence="fact:exit_code=0", step_id=s["step"])
        rows = st.list_attribution(s["run"])
        h2 = biz_hashes(st)
        ok = (float(param0) == 0.0 and r.get("status") == "shadow_off" and rows == []
              and h1 == h2 and ledger_count(st, s["run"]) == 0)
        return ok, "param=%s r=%s rows=%s" % (param0, r.get("status"), len(rows))
    finally:
        st.close()


def d3():
    st = open_store("d3")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 1)
        r1 = st.record_attribution(s["run"], s["nodes"][0], "success", "tool",
                                   evidence="fact:exit_code=0", step_id=s["step"])
        rows1 = st.list_attribution(s["run"])
        r2 = st.record_attribution(s["run"], s["nodes"][0], "success", "tool",
                                   evidence="fact:exit_code=0", step_id=s["step"])
        rows2 = st.list_attribution(s["run"])
        ok = (r1.get("status") == "written" and r2.get("status") == "already"
              and r2.get("id") == r1.get("id") and len(rows2) == 1 and rows1 == rows2)
        return ok, "r1=%s r2=%s rows=%s" % (r1.get("status"), r2.get("status"), len(rows2))
    finally:
        st.close()


def d4():
    st = open_store("d4")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 1)
        r = st.record_attribution(s["run"], s["nodes"][0], "success", "tool",
                                  evidence="fact:exit_code=0", step_id=s["step"])
        eid = recorded_event_id(st, s["run"], r.get("id"))
        u1 = st.undo_attribution(r["id"], eid)
        rows = st.list_attribution(s["run"], include_voided=True)
        row = [x for x in rows if x["id"] == r["id"]][0] if rows else {}
        ev_rec = events_of(st, s["run"], "attribution_recorded")
        ev_un1 = events_of(st, s["run"], "attribution_undone")
        u2 = st.undo_attribution(r["id"], eid)
        ev_un2 = events_of(st, s["run"], "attribution_undone")
        ok = (u1.get("status") == "voided" and row.get("voided") == 1
              and len(ev_rec) == 1 and len(ev_un1) == 1
              and u2.get("status") == "already" and len(ev_un2) == 1)
        return ok, "u1=%s u2=%s ev=%s/%s/%s" % (u1.get("status"), u2.get("status"),
                                                len(ev_rec), len(ev_un1), len(ev_un2))
    finally:
        st.close()


def d5():
    st = open_store("d5")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 1)
        r1 = st.record_attribution(s["run"], s["nodes"][0], "success", "tool",
                                   evidence="fact:exit_code=0", step_id=s["step"])
        eid = recorded_event_id(st, s["run"], r1.get("id"))
        st.undo_attribution(r1["id"], eid)
        r2 = st.record_attribution(s["run"], s["nodes"][0], "success", "tool",
                                   evidence="fact:exit_code=0", step_id=s["step"])
        rows = st.list_attribution(s["run"], include_voided=True)
        old = [x for x in rows if x["id"] == r1["id"]]
        new = [x for x in rows if x["id"] == r2.get("id")]
        ok = (r2.get("status") == "written" and r2.get("revision") == 2
              and r2.get("id") != r1.get("id") and len(rows) == 2
              and len(old) == 1 and old[0]["voided"] == 1 and old[0]["revision"] == 1
              and len(new) == 1 and new[0]["revision"] == 2 and new[0]["voided"] == 0)
        return ok, "r1=%s r2=%s rows=%s" % (r1.get("id"), r2.get("id"), len(rows))
    finally:
        st.close()


def d6():
    st = open_store("d6")
    s = seed(st, 1)
    st.set_attribution_shadow(True)
    path = os.path.join(TMP, "d6", "attr.db")
    st.close()
    results, errs = [], []
    gate = threading.Barrier(2)

    def worker():
        stt = None
        try:
            stt = m.Store(path)
            gate.wait(20)
            r = stt.record_attribution(s["run"], s["nodes"][0], "success", "tool",
                                       evidence="fact:exit_code=0", step_id=s["step"])
            results.append(r.get("status"))
        except Exception as exc:
            errs.append("%s: %s" % (type(exc).__name__, str(exc)[:60]))
        finally:
            if stt is not None:
                stt.close()

    ts = [threading.Thread(target=worker) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    st2 = m.Store(path)
    cnt = ledger_count(st2, s["run"], active_only=True)
    st2.close()
    ok = not errs and len(results) == 2 and sorted(results) == ["already", "written"] and cnt == 1
    return ok, "results=%s errs=%s rows=%s" % (results, errs[:2], cnt)


def d7():
    st = open_store("d7")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 1)
        st.record_attribution(s["run"], s["nodes"][0], "success", "tool",
                              evidence="fact:exit_code=0", step_id=s["step"])
        evs = events_of(st, s["run"], "attribution_recorded")
        ok = (len(evs) == 1 and evs[0]["scope"] == "shadow"
              and all(sc in m.SCOPES for sc in OLD_SCOPES) and "shadow" in m.SCOPES)
        return ok, "n=%s scope=%s has_shadow=%s" % (
            len(evs), evs[0]["scope"] if evs else None, "shadow" in m.SCOPES)
    finally:
        st.close()


def d8():
    st = open_store("d8")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 1)
        st.record_attribution(s["run"], s["nodes"][0], "success", "tool",
                              evidence="fact:exit_code=0", step_id=s["step"])
        rows = st.list_attribution(s["run"])
        et2, _ = err_of(lambda: raw_ledger_insert(
            st, s["run"], s["step"], s["nodes"][0] + 100, applied=1))
        st.conn.rollback()
        ok = len(rows) == 1 and rows[0]["applied"] == 0 and et2 == "IntegrityError"
        return ok, "applied=%s sql=%s" % (rows[0]["applied"] if rows else None, et2)
    finally:
        st.close()


def d9():
    st = open_store("d9")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 1)
        st.record_attribution(s["run"], s["nodes"][0], "success", "tool",
                              evidence="fact:exit_code=0", step_id=s["step"])
        et2, _ = err_of(lambda: raw_ledger_insert(
            st, s["run"], s["step"], s["nodes"][0], policy="beta_binomial"))
        st.conn.rollback()
        et1, _ = err_of(lambda: st.record_attribution(
            s["run"], s["nodes"][0], "success", "tool", evidence="fact:exit_code=0",
            step_id=s["step"], policy="beta_binomial"))
        rows = st.list_attribution(s["run"])
        ok = et2 == "IntegrityError" and et1 == "ValueError" and len(rows) == 1
        return ok, "sql=%s api=%s rows=%s" % (et2, et1, len(rows))
    finally:
        st.close()


def d10():
    st = open_store("d10")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 1)
        r = st.record_attribution(s["run"], s["nodes"][0], "success", "tool",
                                  evidence="fact:exit_code=0", step_id=s["step"])
        eid = recorded_event_id(st, s["run"], r.get("id"))
        et_none, _ = err_of(lambda: st.undo_attribution(r["id"], None))
        et_bad, _ = err_of(lambda: st.undo_attribution(r["id"], 999999))
        run2 = st.log_run("查二", s["nodes"], [0.5], 1, 0.0, False)
        step2 = st.add_run_step(run2, 1, node_ids=s["nodes"], validation="unknown")
        r2 = st.record_attribution(run2, s["nodes"][0], "unknown", "none",
                                   evidence=None, step_id=step2)
        eid2 = recorded_event_id(st, run2, r2.get("id"))
        et_cross, _ = err_of(lambda: st.undo_attribution(r["id"], eid2))
        mid = [x for x in st.list_attribution(s["run"]) if x["id"] == r["id"]]
        u = st.undo_attribution(r["id"], eid)
        ev_un = events_of(st, s["run"], "attribution_undone")
        detail = ev_un[0]["detail"] if ev_un else ""
        ok = (et_none == "ValueError" and et_bad == "ValueError" and et_cross == "ValueError"
              and len(mid) == 1 and mid[0]["voided"] == 0
              and u.get("status") == "voided" and len(ev_un) == 1
              and str(eid) in detail and str(r["id"]) in detail)
        return ok, "errs=%s/%s/%s undo=%s detail=%s" % (
            et_none, et_bad, et_cross, u.get("status"), detail[:40])
    finally:
        st.close()


def d11():
    st = open_store("d11")
    try:
        st.set_attribution_shadow(True)
        s = seed(st, 1)
        r1 = st.record_attribution(s["run"], s["nodes"][0], "failed", "user",
                                   evidence="user_reject", step_id=None)
        r2 = st.record_attribution(s["run"], s["nodes"][0], "failed", "user",
                                   evidence="user_reject", step_id=None)
        idx_ok = active_index_ok(st)
        et_raw, _ = err_of(lambda: raw_ledger_insert(
            st, s["run"], None, s["nodes"][0], state="failed", local_outcome="failed",
            verified_by="user", evidence="user_reject", credit=0.0))
        st.conn.rollback()
        act = ledger_count(st, s["run"], active_only=True)
        ok = (r1.get("status") == "written" and r2.get("status") == "already"
              and r2.get("id") == r1.get("id") and act == 1 and idx_ok and et_raw == "IntegrityError")
        return ok, "r1=%s r2=%s active=%s idx=%s raw=%s" % (
            r1.get("status"), r2.get("status"), act, idx_ok, et_raw)
    finally:
        st.close()


CHECKS = [
    ("A1 unknown 配 verified_by=user 被拒", a1),
    ("A2 success 配 verified_by=none 被拒", a2),
    ("A3 success/partial/failed 缺证据一律拒", a3),
    ("A4 user/tool/fact × 三态合法组合可写、none 被拒", a4),
    ("A5 verified_by 枚举外被拒（human）", a5),
    ("A6 local_outcome 枚举外被拒（ok）", a6),
    ("A7 evidence 五种 token 可写、坏引用/自由文本被拒", a7),
    ("B1 只在 runs.path 无 run_steps：不能记 used，unused 走专用方法", b1),
    ("B2 run_steps.node_ids 为空时不入账", b2),
    ("B3 step_id 指向别的 run 被拒", b3),
    ("B4 node 不在 run_steps.node_ids 被拒并记 attribution_rejected", b4),
    ("B5 写账本不改 runs.path 也不改 run_steps", b5),
    ("B6 tool_calls 有 node_id 但不在 run_steps.node_ids 也被拒", b6),
    ("C1 used+success 三种 verified_by 都是 1.0 且 reason 正确", c1),
    ("C2 unused 恒 0、全表无 unused 行 credit>0、reason 标 rider", c2),
    ("C3 failed 恒 0", c3),
    ("C4 unknown 恒 0 且不进效果分母", c4),
    ("C5 点这条不对只加被点节点一条 failed/user 行，其他行不动", c5),
    ("C6 需证据的三类缺证据一律拒（空串/空白/None）", c6),
    ("C7 policy 列 CHECK 只许 used_only_v1（API 与 SQL 都拒）", c7),
    ("C8 节点级 step_id 可为 NULL；不在步骤里的 node 被拒并留 rejected 事件", c8),
    ("C9 unknown 覆盖率另报，作废行不进分母与分子", c9),
    ("D1 影子开写账本前后 8 张业务表哈希逐表相等", d1),
    ("D2 影子关：返回 shadow_off、账本 0 行、业务表不动、默认关", d2),
    ("D3 重复有效提交同键 already，行数不变", d3),
    ("D4 撤销 voided=1 留 undone 事件，原事件不删，重复撤销 already", d4),
    ("D5 撤销后重新归属新行 revision=2，旧行保留 voided=1", d5),
    ("D6 两连接并发同键只留 1 行、无锁错误", d6),
    ("D7 recorded 事件 scope=shadow，旧 9 个 scope 不变", d7),
    ("D8 applied 恒 0（SQL 插 applied=1 被 CHECK 拒）", d8),
    ("D9 同键换 policy 被 CHECK 拒", d9),
    ("D10 撤销不绑事件/绑错事件被拒且行不动；绑对后 undone 事件含两 id", d10),
    ("D11 节点级 step NULL 重复被 already 拦，索引是 COALESCE 表达式部分唯一", d11),
]


def main():
    global TMP
    TMP = tempfile.mkdtemp(prefix="attr_ledger_")
    try:
        for name, fn in CHECKS:
            try:
                ok, detail = fn()
            except Exception as exc:
                ok, detail = False, "%s: %s" % (type(exc).__name__, exc)
            (PASS if ok else FAIL).append(name)
            print("%s | %s | %s" % ("PASS" if ok else "FAIL", name, detail))
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print("共 %d 项：通过 %d，失败 %d" % (len(CHECKS), len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
