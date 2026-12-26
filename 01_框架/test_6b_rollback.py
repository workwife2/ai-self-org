from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import attribution_ledger as al
import launcher
import node_creation as nc
import pheromone_engine as pe
import task_runner as tr

TMP = ""
LINES = []
CONFIRM_REASONS = ("need_more_support", "confirm_required")
REJECT_KINDS = ("promotion_blocked", "draft_transition_rejected")
BASE = {
    "objects": [{"type": "file", "name": "安装包"}],
    "env": {"os": "windows", "cwd": "d:/work", "runtime": "python", "network": "on"},
    "preconditions": [{"key": "disk", "kind": "must", "value": "free"}],
    "redlines": [{"key": "source", "kind": "must_not", "text": "非官网"}],
    "inputs": ["url"],
    "outputs": ["文件"],
}


def check(name, cond, detail=""):
    line = ("PASS " if cond else "FAIL ") + name + ((" | " + str(detail)) if detail else "")
    print(line)
    LINES.append(line)
    return bool(cond)


def db_file(sub):
    d = Path(TMP) / sub
    d.mkdir(parents=True, exist_ok=True)
    return d / "rb.db"


def with_app(sub):
    db = db_file(sub)
    state = launcher.AppState(db, base=db.parent)
    st = pe.Store(str(db))
    st.set_node_creation(True)
    return st, state, db


def cnt(st, table, where="", args=()):
    return int(st.conn.execute("SELECT COUNT(*) FROM %s %s" % (table, where), args).fetchone()[0])


def integrity(st):
    return str(st.conn.execute("PRAGMA integrity_check").fetchone()[0])


def max_event_id(st):
    return int(st.conn.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0])


def parsed(row):
    try:
        d = json.loads(row.get("detail") or "{}")
    except (ValueError, TypeError):
        return {}
    return d if isinstance(d, dict) else {}


def events_after(st, eid):
    rows = st.conn.execute("SELECT * FROM events WHERE id>? ORDER BY id", (int(eid),)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["parsed"] = parsed(d)
        out.append(d)
    return out


def events_of(st, kind):
    return [dict(r) for r in st.conn.execute("SELECT * FROM events WHERE kind=? ORDER BY id", (kind,)).fetchall()]


def mk_run(st):
    return st.log_run("候选查询", [], [], 0, 0.0, False)


def mk_step(st, run_id, tool="tool-x", input_summary="查到 A", output_summary="输出 A"):
    cid = st.log_tool_call(run_id, 0, tool, True, "执行成功", status="success")
    sid = st.add_run_step(
        run_id, 1, node_ids=[], tool_call_ids=[cid],
        input_summary=input_summary, output_summary=output_summary,
        validation="success", error="",
        evidence=json.dumps(["tool_call:%d" % cid]), duration_ms=1500,
        fix_count=0, risk_flag="low")
    return {"run": run_id, "step": sid, "call": cid}


def one_candidate(st, title="候选标题", trigger="候选 触发词", proposed_by="tester-1",
                  body="候选正文", tool="tool-x"):
    run = mk_run(st)
    fx = mk_step(st, run, tool=tool)
    res = st.propose_from_step(run, fx["step"], title, trigger, proposed_by, body=body, tool=tool)
    return res.get("draft_id"), run, fx, res


def confirm(st, run_id, token, content="确认转正", node_id=None):
    return st.record_user_confirm(run_id, node_id=node_id, content=content, app_token=token)


def consumed_rows(st, eid=None):
    out = []
    for r in events_of(st, "user_confirm_consumed"):
        d = parsed(r)
        if eid is None or d.get("confirm_event_id") == eid:
            out.append((int(r["id"]), d))
    return out


def exc_name(fn):
    try:
        fn()
    except Exception as exc:
        return type(exc).__name__
    return None


def table_digest(st, name):
    rows = st.conn.execute("SELECT * FROM %s ORDER BY id" % name).fetchall()
    h = hashlib.sha256()
    for r in rows:
        h.update(json.dumps(list(r), ensure_ascii=False, default=str).encode("utf-8"))
        h.update(b"\n")
    return len(rows), h.hexdigest()


def five_digests(st):
    return {t: table_digest(st, t) for t in ("runs", "run_steps", "task_cards", "nodes", "attribution_ledger")}


def attributed(st, tag, record_outcome="success", n_success=1, n_failed=0):
    nid = st.add_node("归属节点%s" % tag, "归属 触发 %s" % tag, "正文 %s" % tag, "tool-x")
    runs = []
    rec = None
    step = None
    for i in range(n_success + n_failed):
        outcome = "success" if i < n_success else "failed"
        run = st.log_run("归属查询%s%d" % (tag, i), [nid], [0.9], 1, 0.0, False)
        step = st.add_run_step(run, 1, node_ids=[nid], validation=outcome,
                               error=("失败" if outcome == "failed" else ""),
                               evidence=json.dumps(["fact:ok"]))
        rec = st.record_attribution(run, nid, outcome, "fact", evidence="fact:ok", step_id=step)
        runs.append(run)
    return {"node": nid, "runs": runs, "run": runs[-1], "step": step, "rec": rec}


def recorded_events(st, ledger_id):
    out = []
    for r in events_of(st, "attribution_recorded"):
        if parsed(r).get("ledger_id") == ledger_id:
            out.append(r)
    return out


def add_pair_run(st, card_id, a, b):
    run_id = int(st.log_run("下载安装包", [a, b], [0.9, 0.9], 2, 0.0, False))
    for i, (node, index, tool, in_, out) in enumerate((
            (a, 1, "read", "开始", "中间结果"),
            (b, 2, "write", "中间结果", "完成结果"))):
        cid = int(st.log_tool_call(run_id, node, tool, True, "fixture", "pending"))
        st.add_run_step(run_id, index, node_ids=[node], tool_call_ids=[cid],
                        input_summary=in_, output_summary=out,
                        validation="success", error="",
                        evidence=json.dumps("user_confirm", ensure_ascii=False),
                        duration_ms=100 * (index), fix_count=i, risk_flag=None)
    st.set_run_outcome(run_id, "success", "user")
    st.link_task_card_run(card_id, run_id)
    return run_id


def d_01a():
    st, state, _ = with_app("d01a")
    try:
        did, run, fx, pr = one_candidate(st, title="回滚候选甲", trigger="回滚 甲")
        if not isinstance(did, int):
            return False, "候选准备失败: %s" % (pr,)
        before = {
            "nodes": cnt(st, "nodes"), "versions": cnt(st, "node_versions"),
            "consumed": cnt(st, "events", "WHERE kind='user_confirm_consumed'"),
            "promoted": cnt(st, "events", "WHERE kind='node_promoted'"),
            "drafts": cnt(st, "drafts"), "ev": max_event_id(st),
        }
        res = st.promote_candidate(did, user_confirm_event_id=None)
        d = st.get_draft(did)
        new = events_after(st, before["ev"])
        after = {
            "nodes": cnt(st, "nodes"), "versions": cnt(st, "node_versions"),
            "consumed": cnt(st, "events", "WHERE kind='user_confirm_consumed'"),
            "promoted": cnt(st, "events", "WHERE kind='node_promoted'"),
            "drafts": cnt(st, "drafts"),
        }
        same = all(after[k] == before[k] for k in after)
        kinds = [e["kind"] for e in new]
        scopes = [e["scope"] for e in new]
        ok = (res.get("ok") is False and res.get("reason") in CONFIRM_REASONS
              and d["status"] == "candidate" and d.get("node_id") is None
              and same
              and len(new) == 1 and kinds[0] in REJECT_KINDS and scopes == ["shadow"]
              and integrity(st) == "ok")
        return ok, ("res=%s/%s draft=%s node_id=%s counts=%s new=%s/%s integrity=%s"
                    % (res.get("ok"), res.get("reason"), d["status"], d.get("node_id"),
                       after, kinds, scopes, integrity(st)))
    finally:
        st.close()


def d_01b():
    st, state, _ = with_app("d01b")
    try:
        did, run, fx, pr = one_candidate(st, title="回滚候选乙", trigger="回滚 乙")
        if not isinstance(did, int):
            return False, "候选准备失败: %s" % (pr,)
        some = st.conn.execute(
            "SELECT id FROM events WHERE kind<>'user_confirm' ORDER BY id LIMIT 1").fetchone()
        bad_eids = [999999, "not-an-eid", int(some["id"]) if some else 1]
        outs = []
        ok = True
        for eid in bad_eids:
            ev0 = max_event_id(st)
            n0, v0 = cnt(st, "nodes"), cnt(st, "node_versions")
            c0 = cnt(st, "events", "WHERE kind='user_confirm_consumed'")
            res = st.promote_candidate(did, user_confirm_event_id=eid)
            d = st.get_draft(did)
            new = events_after(st, ev0)
            good = (res.get("ok") is False and res.get("reason") in CONFIRM_REASONS
                    and d["status"] == "candidate" and d.get("node_id") is None
                    and cnt(st, "nodes") == n0 and cnt(st, "node_versions") == v0
                    and cnt(st, "events", "WHERE kind='user_confirm_consumed'") == c0
                    and len(new) == 1 and new[0]["kind"] in REJECT_KINDS
                    and new[0]["scope"] == "shadow" and integrity(st) == "ok")
            ok = ok and good
            outs.append((eid, res.get("ok"), res.get("reason"), [e["kind"] for e in new]))
        return ok, "outs=%s" % (outs,)
    finally:
        st.close()


def d_02a():
    st, state, _ = with_app("d02a")
    try:
        did, run, fx, pr = one_candidate(st, title="转正候选乙", trigger="转正 乙")
        eid = confirm(st, run, state.token, "确认转正乙")
        n0, v0 = cnt(st, "nodes"), cnt(st, "node_versions")
        res = st.promote_candidate(did, eid)
        nid = res.get("node_id")
        d = st.get_draft(did)
        ver = st.conn.execute(
            "SELECT * FROM node_versions WHERE node_id=? ORDER BY id", (nid,)).fetchall() if isinstance(nid, int) else []
        cons = consumed_rows(st, eid)
        promoted = [r for r in events_of(st, "node_promoted") if parsed(r).get("draft_id") == did]
        ok = (res.get("ok") is True and isinstance(nid, int)
              and cnt(st, "nodes") == n0 + 1 and cnt(st, "node_versions") == v0 + 1
              and d["status"] == "approved" and d.get("node_id") == nid
              and len(ver) == 1 and ver[0]["reason"] == "promoted_from_draft_%d" % did
              and len(cons) == 1 and len(promoted) == 1 and integrity(st) == "ok")
        return ok, ("res=%s node_id=%s draft=%s/%s versions=%d reason=%s consumed=%d promoted=%d nodes=%d->%d"
                    % (res.get("ok"), nid, d["status"], d.get("node_id"), len(ver),
                       ver[0]["reason"] if ver else None, len(cons), len(promoted), n0, cnt(st, "nodes")))
    finally:
        st.close()


def d_02b():
    st, state, _ = with_app("d02b")
    try:
        did, run, fx, pr = one_candidate(st, title="转正候选丙", trigger="转正 丙")
        eid = confirm(st, run, state.token, "确认转正丙")
        res = st.promote_candidate(did, eid)
        nid = res.get("node_id")
        if not isinstance(nid, int):
            return False, "转正失败: %s" % (res,)
        eid2 = confirm(st, run, state.token, "确认退役丙", node_id=nid)
        ev0 = max_event_id(st)
        r2 = st.retire_node(nid, nc.LOW_EFF_POLICY, eid2)
        row = st.conn.execute("SELECT status, retired_at FROM nodes WHERE id=?", (nid,)).fetchone()
        new = events_after(st, ev0)
        rej = [e for e in new if e["kind"] == "node_retire_rejected"]
        ok = (r2.get("ok") is False and r2.get("reason") == "not_low_efficiency"
              and row["status"] == "active" and not row["retired_at"]
              and len(rej) == 1 and rej[0]["parsed"].get("reason") == "not_low_efficiency"
              and cnt(st, "events", "WHERE kind='node_retired'") == 0
              and len(consumed_rows(st, eid2)) == 0
              and len(consumed_rows(st)) == 1 and integrity(st) == "ok")
        return ok, ("r2=%s/%s status=%s retired_at=%s new=%s consumed_total=%d"
                    % (r2.get("ok"), r2.get("reason"), row["status"], row["retired_at"],
                       [e["kind"] for e in new], len(consumed_rows(st))))
    finally:
        st.close()


def d_03a():
    st, state, _ = with_app("d03a")
    try:
        st.set_attribution_shadow(True)
        fx = attributed(st, "一")
        lid = fx["rec"].get("id")
        evs = recorded_events(st, lid)
        if not isinstance(lid, int) or len(evs) != 1:
            return False, "归属写入失败: rec=%s evs=%d" % (fx["rec"], len(evs))
        ev_id = int(evs[0]["id"])
        s0 = st.attribution_summary()
        r1 = st.undo_attribution(lid, source_event_id=ev_id)
        row = st.conn.execute("SELECT voided FROM attribution_ledger WHERE id=?", (lid,)).fetchone()
        s1 = st.attribution_summary()
        undone1 = len(events_of(st, "attribution_undone"))
        r2 = st.undo_attribution(lid, source_event_id=ev_id)
        s2 = st.attribution_summary()
        undone2 = len(events_of(st, "attribution_undone"))
        ok = (r1.get("status") == "voided" and int(row["voided"]) == 1
              and undone1 == 1
              and s1.get("voided_rows") == 1 and s1.get("total_active") == s0.get("total_active") - 1
              and r2.get("status") == "already" and undone2 == undone1
              and s2.get("voided_rows") == 1 and integrity(st) == "ok")
        return ok, ("r1=%s voided=%s undone=%d summary0=%s summary1=%s r2=%s undone2=%d integrity=%s"
                    % (r1.get("status"), row["voided"], undone1,
                       (s0.get("total_active"), s0.get("voided_rows")),
                       (s1.get("total_active"), s1.get("voided_rows")),
                       r2.get("status"), undone2, integrity(st)))
    finally:
        st.close()


def d_03b():
    st, state, _ = with_app("d03b")
    try:
        st.set_attribution_shadow(True)
        f1 = attributed(st, "甲")
        f2 = attributed(st, "乙")
        ev1 = recorded_events(st, f1["rec"].get("id"))
        ev2 = recorded_events(st, f2["rec"].get("id"))
        if len(ev1) != 1 or len(ev2) != 1:
            return False, "recorded 事件缺失 ev1=%d ev2=%d" % (len(ev1), len(ev2))
        ev1_id, ev2_id = int(ev1[0]["id"]), int(ev2[0]["id"])
        r1 = st.undo_attribution(f1["rec"]["id"], source_event_id=ev1_id)
        others = [ev1_id, None, int(events_of(st, "node_creation_switch")[0]["id"])
                  if events_of(st, "node_creation_switch") else -1]
        outs = []
        ok = (r1.get("status") == "voided")
        for bad in others:
            name = exc_name(lambda b=bad: st.undo_attribution(f2["rec"]["id"], source_event_id=b))
            row2 = st.conn.execute(
                "SELECT voided FROM attribution_ledger WHERE id=?", (f2["rec"]["id"],)).fetchone()
            ok = ok and name == "ValueError" and int(row2["voided"]) == 0
            outs.append((bad, name, int(row2["voided"])))
        undone_before = len(events_of(st, "attribution_undone"))
        r2 = st.undo_attribution(f2["rec"]["id"], source_event_id=ev2_id)
        row2b = st.conn.execute(
            "SELECT voided FROM attribution_ledger WHERE id=?", (f2["rec"]["id"],)).fetchone()
        ok = ok and r2.get("status") == "voided" and int(row2b["voided"]) == 1 \
            and len(events_of(st, "attribution_undone")) == undone_before + 1 \
            and integrity(st) == "ok"
        return ok, ("outs=%s r2=%s voided2=%s undone=%d integrity=%s"
                    % (outs, r2.get("status"), row2b["voided"],
                       len(events_of(st, "attribution_undone")), integrity(st)))
    finally:
        st.close()


def d_04a():
    st, state, _ = with_app("d04a")
    try:
        st.set_attribution_shadow(True)
        n1 = st.add_node("拒绝节点1", "拒绝 触发1", "正文1", "tool-x")
        n2 = st.add_node("拒绝节点2", "拒绝 触发2", "正文2", "tool-x")
        run = st.log_run("拒绝查询", [n1, n2], [0.9, 0.9], 2, 0.0, False)
        s1 = st.add_run_step(run, 1, node_ids=[n1], validation="success",
                             evidence=json.dumps(["fact:ok"]))
        cases = [
            ("wrong_node", n2, "success", al.ATTRIBUTION_POLICY, "fact:ok"),
            ("wrong_policy", n1, "success", "bogus_policy", "fact:ok"),
            ("wrong_outcome", n1, "bogus_outcome", al.ATTRIBUTION_POLICY, "fact:ok"),
        ]
        outs = []
        ok = True
        for name, node, outcome, policy, evidence in cases:
            l0 = cnt(st, "attribution_ledger")
            r0 = cnt(st, "events", "WHERE kind='attribution_rejected'")
            ev0 = max_event_id(st)
            exc = exc_name(lambda n=node, o=outcome, p=policy, e=evidence:
                           st.record_attribution(run, n, o, "fact", evidence=e, step_id=s1, policy=p))
            new = events_after(st, ev0)
            rej = [e for e in new if e["kind"] == "attribution_rejected"]
            good = (exc == "ValueError"
                    and cnt(st, "attribution_ledger") == l0
                    and cnt(st, "events", "WHERE kind='attribution_rejected'") == r0 + 1
                    and len(new) == 1 and len(rej) == 1
                    and rej[0]["scope"] == "shadow" and rej[0]["node_id"] == node
                    and integrity(st) == "ok")
            ok = ok and good
            outs.append((name, exc, cnt(st, "attribution_ledger"), len(new),
                         rej[0]["scope"] if rej else None, rej[0]["node_id"] if rej else None))
        return ok, "outs=%s" % (outs,)
    finally:
        st.close()


def d_04b():
    st, state, _ = with_app("d04b")
    try:
        st.set_attribution_shadow(True)
        n1 = st.add_node("接缝拒绝节点1", "接缝拒绝 触发1", "正文1", "tool-x")
        n2 = st.add_node("接缝拒绝节点2", "接缝拒绝 触发2", "正文2", "tool-x")
        run = st.log_run("接缝拒绝查询", [n1, n2], [0.9, 0.9], 2, 0.0, False)
        s1 = st.add_run_step(run, 1, node_ids=[n1], validation="success",
                             evidence=json.dumps(["fact:ok"]))
        s2 = st.add_run_step(run, 2, node_ids=[n2], validation="success",
                             evidence=json.dumps(["fact:ok"]))
        real = al.record
        calls = {"n": 0}

        def flaky(store, run_id, node_id, *a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ValueError("注入拒绝")
            return real(store, run_id, node_id, *a, **kw)

        al.record = flaky
        try:
            out = tr._seam_after_feedback(st, run, True, "ok")
        finally:
            al.record = real
        att = out.get("attribution") or []
        written = [a for a in att if a.get("status") == "written"]
        ok = (isinstance(out, dict)
              and "attribution:ValueError" in (out.get("errors") or [])
              and len(written) == 1 and written[0].get("node_id") == n2
              and written[0].get("step_id") == s2
              and cnt(st, "attribution_ledger") == 1
              and cnt(st, "events", "WHERE kind='attribution_recorded'") == 1
              and calls["n"] == 2 and integrity(st) == "ok")
        return ok, ("errors=%s attribution=%s written=%d ledger=%d calls=%d integrity=%s"
                    % (out.get("errors"), [(a.get("node_id"), a.get("status")) for a in att],
                       len(written), cnt(st, "attribution_ledger"), calls["n"], integrity(st)))
    finally:
        st.close()


def d_05a():
    st, state, _ = with_app("d05a")
    try:
        st.set_attribution_shadow(True)
        fx = attributed(st, "低效", n_success=2, n_failed=8)
        nid = fx["node"]
        runs = fx["runs"]
        eid = confirm(st, runs[0], state.token, "确认退役低效")
        n_ret0 = cnt(st, "events", "WHERE kind='node_retired'")
        ev0 = max_event_id(st)
        res = st.retire_node(nid, nc.LOW_EFF_POLICY, eid)
        row = st.conn.execute("SELECT status, retired_at, retire_reason, version FROM nodes WHERE id=?",
                              (nid,)).fetchone()
        new = events_after(st, ev0)
        retired_ev = [e for e in new if e["kind"] == "node_retired"]
        cons = consumed_rows(st, eid)
        ok = (res.get("ok") is True and row["status"] == "retired" and row["retired_at"]
              and len(retired_ev) == 1 and len(cons) == 1
              and cnt(st, "events", "WHERE kind='node_retired'") == n_ret0 + 1
              and res.get("stats", {}).get("n") == 10 and res.get("stats", {}).get("success") == 2
              and res.get("stats", {}).get("failed") == 8
              and integrity(st) == "ok")
        return ok, ("res=%s status=%s stats=%s retired_ev=%d consumed=%d consumed_detail=%s integrity=%s"
                    % (res.get("ok"), row["status"], res.get("stats"), len(retired_ev),
                       len(cons), cons[0][1] if cons else None, integrity(st)))
    finally:
        st.close()


def d_05b():
    st, state, _ = with_app("d05b")
    try:
        st.set_attribution_shadow(True)
        fx = attributed(st, "重开", n_success=2, n_failed=8)
        nid = fx["node"]
        eid1 = confirm(st, fx["runs"][0], state.token, "确认退役重开")
        r_ret = st.retire_node(nid, nc.LOW_EFF_POLICY, eid1)
        if r_ret.get("ok") is not True:
            return False, "退役准备失败: %s" % (r_ret,)
        time.sleep(0.05)
        v_before = int(st.conn.execute("SELECT version FROM nodes WHERE id=?", (nid,)).fetchone()[0])
        run_post = st.log_run("重开支持查询", [nid], [0.9], 1, 0.0, False)
        step_post = st.add_run_step(run_post, 1, node_ids=[nid], validation="success",
                                    evidence=json.dumps(["fact:ok"]))
        r_bad = st.reopen_node(nid, run_post, step_post, eid1)
        row_mid = st.conn.execute("SELECT status, version FROM nodes WHERE id=?", (nid,)).fetchone()
        cons_mid = len(consumed_rows(st))
        eid2 = st.record_user_confirm(run_post, node_id=nid, content="确认重开", app_token=state.token)
        n_ro0 = cnt(st, "events", "WHERE kind='node_reopened'")
        r_ok = st.reopen_node(nid, run_post, step_post, eid2)
        row_after = st.conn.execute(
            "SELECT status, version, retired_at FROM nodes WHERE id=?", (nid,)).fetchone()
        ok = (r_bad.get("ok") is False and r_bad.get("reason") in CONFIRM_REASONS
              and row_mid["status"] == "retired" and int(row_mid["version"]) == v_before
              and cons_mid == 1
              and r_ok.get("ok") is True and row_after["status"] == "active"
              and int(row_after["version"]) == v_before + 1 and not row_after["retired_at"]
              and cnt(st, "events", "WHERE kind='node_reopened'") == n_ro0 + 1
              and len(consumed_rows(st, eid2)) == 1
              and len(consumed_rows(st)) == 2
              and integrity(st) == "ok")
        return ok, ("bad=%s/%s mid=%s/%s cons_mid=%d ok=%s after=%s v=%d->%d reopened=%d consumed=%d integrity=%s"
                    % (r_bad.get("ok"), r_bad.get("reason"), row_mid["status"], row_mid["version"],
                       cons_mid, r_ok.get("ok"), row_after["status"], v_before,
                       int(row_after["version"]), cnt(st, "events", "WHERE kind='node_reopened'"),
                       len(consumed_rows(st)), integrity(st)))
    finally:
        st.close()


def prepare_compress(sub):
    st = pe.Store(str(db_file(sub)))
    st.set_path_compress(True)
    a = st.add_node("压缩节点1", "压缩 触发1")
    b = st.add_node("压缩节点2", "压缩 触发2")
    cards = []
    for i in range(2):
        c = st.create_task_card("下载安装包%d" % i, redlines=["不得覆盖原件"])
        st.attach_task_fingerprint(c, **BASE)
        add_pair_run(st, c, a, b)
        cards.append(c)
    q = st.create_task_card("下载安装包查询", redlines=["不得覆盖原件"])
    st.attach_task_fingerprint(q, **BASE)
    hit = st.find_shortcut_candidates(task_card_id=q)
    src = st.conn.execute(
        "SELECT run_id FROM task_card_runs WHERE task_card_id=? ORDER BY run_id LIMIT 1",
        (cards[0],)).fetchone()
    return st, {"q": q, "cards": cards, "a": a, "b": b, "hit": hit,
                "src_run": int(src[0]) if src else None}


def d_06():
    st, fx = prepare_compress("d06")
    try:
        if fx["src_run"] is None:
            return False, "夹具未挂上 run: hit=%s" % (fx["hit"],)
        d0 = five_digests(st)
        p0 = cnt(st, "events", "WHERE kind='route_compress_planned'")
        ev0 = max_event_id(st)
        res = st.plan_compressed_path(fx["src_run"], task_card_id=fx["q"])
        d1 = five_digests(st)
        p1 = cnt(st, "events", "WHERE kind='route_compress_planned'")
        new1 = events_after(st, ev0)
        ev1 = max_event_id(st)
        res2 = st.plan_compressed_path(fx["src_run"], task_card_id=fx["q"])
        d2 = five_digests(st)
        p2 = cnt(st, "events", "WHERE kind='route_compress_planned'")
        new2 = events_after(st, ev1)
        plan1 = [e for e in new1 if e["kind"] == "route_compress_planned"]
        plan2 = [e for e in new2 if e["kind"] == "route_compress_planned"]
        ok = (res.get("ok") is True and res.get("executed") is False
              and res.get("plan_items") == {"before": 2, "after": 1, "reduced": True}
              and res.get("node_pair") == [fx["a"], fx["b"]]
              and d0 == d1 == d2
              and p1 == p0 + 1 and p2 == p1 + 1
              and len(new1) == 1 and len(plan1) == 1
              and plan1[0]["parsed"].get("executed") is False
              and plan1[0]["parsed"].get("task_card_id") == fx["q"]
              and len(new2) == 1 and len(plan2) == 1
              and plan2[0]["parsed"].get("executed") is False
              and res2.get("ok") is True and res2.get("executed") is False
              and integrity(st) == "ok")
        return ok, ("res=%s/%s items=%s pair=%s same5=%s planned=%d->%d->%d new1=%s new2=%s integrity=%s"
                    % (res.get("ok"), res.get("executed"), res.get("plan_items"),
                       res.get("node_pair"), d0 == d1 == d2, p0, p1, p2,
                       [e["kind"] for e in new1], [e["kind"] for e in new2], integrity(st)))
    finally:
        st.close()


def d_07():
    st, state, _ = with_app("d07")
    try:
        st.set_attribution_shadow(True)
        n1 = st.add_node("接缝隔离节点1", "接缝隔离 触发1", "正文1", "tool-x")
        run = st.log_run("接缝隔离查询", [n1], [0.9], 1, 0.0, False)
        s_attr = st.add_run_step(run, 1, node_ids=[n1], validation="success",
                                 evidence=json.dumps(["fact:ok"]))
        cid = st.log_tool_call(run, 0, "tool-y", True, "执行成功", status="success")
        s_cand = st.add_run_step(run, 2, node_ids=[], tool_call_ids=[cid],
                                 input_summary="查到 B", output_summary="输出 B",
                                 validation="success", evidence=json.dumps(["tool_call:%d" % cid]))
        st.set_run_outcome(run, "success", "user")
        run_before = st.get_run(run)
        real = al.record

        def boom(*a, **kw):
            raise RuntimeError("boom")

        al.record = boom
        try:
            out = tr._seam_after_feedback(st, run, True, "ok")
        finally:
            al.record = real
        run_after = st.get_run(run)
        cands = out.get("candidate") or []
        draft_ids = [c.get("draft_id") for c in cands if isinstance(c.get("draft_id"), int)]
        ok = (isinstance(out, dict)
              and "attribution:RuntimeError" in (out.get("errors") or [])
              and (out.get("attribution") or []) == []
              and len(cands) == 1 and cands[0].get("step_id") == s_cand
              and len(draft_ids) == 1
              and cnt(st, "drafts") == 1
              and run_after.get("outcome") == run_before.get("outcome") == "success"
              and run_after.get("verified_by") == run_before.get("verified_by") == "user"
              and cnt(st, "attribution_ledger") == 0
              and integrity(st) == "ok")
        return ok, ("errors=%s attribution=%s candidate_steps=%s draft_ids=%s outcome=%s->%s ledger=%d integrity=%s"
                    % (out.get("errors"), out.get("attribution"),
                       [c.get("step_id") for c in cands], draft_ids,
                       run_before.get("outcome"), run_after.get("outcome"),
                       cnt(st, "attribution_ledger"), integrity(st)))
    finally:
        st.close()


def d_07b():
    st, state, _ = with_app("d07b_cand")
    try:
        st.set_attribution_shadow(True)
        n1 = st.add_node("接缝隔离节点2", "接缝隔离 触发2", "正文2", "tool-x")
        run = st.log_run("接缝隔离查询2", [n1], [0.9], 1, 0.0, False)
        s_attr = st.add_run_step(run, 1, node_ids=[n1], validation="success",
                                 evidence=json.dumps(["fact:ok"]))
        cid = st.log_tool_call(run, 0, "tool-y", True, "执行成功", status="success")
        s_cand = st.add_run_step(run, 2, node_ids=[], tool_call_ids=[cid],
                                 input_summary="查到 C", output_summary="输出 C",
                                 validation="success", evidence=json.dumps(["tool_call:%d" % cid]))
        orig_propose = st.propose_from_step

        def bad_propose(*a, **kw):
            raise RuntimeError("boom")

        st.propose_from_step = bad_propose
        try:
            out = tr._seam_after_feedback(st, run, True, "ok")
        finally:
            st.propose_from_step = orig_propose
        att = out.get("attribution") or []
        written = [a for a in att if a.get("status") == "written"]
        ok = (isinstance(out, dict)
              and "candidate:RuntimeError" in (out.get("errors") or [])
              and len(out.get("candidate") or []) == 0
              and len(written) == 1 and written[0].get("node_id") == n1
              and written[0].get("step_id") == s_attr
              and cnt(st, "drafts") == 0
              and cnt(st, "attribution_ledger") == 1
              and integrity(st) == "ok")
        return ok, ("errors=%s attribution=%s candidate=%s drafts=%d ledger=%d integrity=%s"
                    % (out.get("errors"), out.get("attribution"), out.get("candidate"),
                       cnt(st, "drafts"), cnt(st, "attribution_ledger"), integrity(st)))
    finally:
        st.close()


def residual_report(db_path):
    conn = sqlite3.connect(str(db_path))
    try:
        integ = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        seen = {}
        for (detail,) in conn.execute("SELECT detail FROM events WHERE kind='user_confirm_consumed'").fetchall():
            try:
                d = json.loads(detail or "{}")
            except (ValueError, TypeError):
                d = {}
            k = d.get("confirm_event_id") if isinstance(d, dict) else None
            seen[k] = seen.get(k, 0) + 1
        cons_dups = [k for k, v in seen.items() if v > 1]
        half = [tuple(r) for r in conn.execute(
            "SELECT id, status, node_id FROM drafts WHERE status='approved' AND node_id IS NULL").fetchall()]
        dup_titles = [tuple(r) for r in conn.execute(
            "SELECT title, COUNT(*) c FROM nodes GROUP BY title HAVING c > 1").fetchall()]
        orphans = int(conn.execute(
            "SELECT COUNT(*) FROM node_versions v WHERE NOT EXISTS"
            " (SELECT 1 FROM nodes n WHERE n.id = v.node_id)").fetchone()[0])
        bad_voided = int(conn.execute(
            "SELECT COUNT(*) FROM attribution_ledger WHERE voided NOT IN (0,1)").fetchone()[0])
        return {"integrity": integ, "cons_dups": cons_dups, "half": half,
                "dup_titles": dup_titles, "orphans": orphans, "bad_voided": bad_voided}
    finally:
        conn.close()


def d_08():
    dbs = sorted(Path(TMP).rglob("*.db"))
    bad = []
    checked = 0
    for p in dbs:
        rep = residual_report(p)
        checked += 1
        good = (rep["integrity"] == "ok" and not rep["cons_dups"] and not rep["half"]
                and not rep["dup_titles"] and rep["orphans"] == 0 and rep["bad_voided"] == 0)
        if not good:
            bad.append((p.parent.name, rep))
    return checked > 0 and not bad, "checked_dbs=%d bad=%s" % (checked, bad)


CHECKS = [
    ("D-01a promote 缺 eid：ok=False 且草稿/节点/版本/消费计数全不变，只多 1 条 shadow 拒绝事件", d_01a),
    ("D-01b promote 非法 eid（不存在/非整数/别类事件）：逐个拒绝且零副作用", d_01b),
    ("D-02a 合法转正：nodes+1、draft approved 且 node_id 对齐、版本 reason=promoted_from_draft_<id>、consumed 1、node_promoted 1", d_02a),
    ("D-02b 刚建节点直接退役被拒 not_low_efficiency：节点仍 active、consumed 不增、无 node_retired", d_02b),
    ("D-03a 归属账本 undo：status=voided、voided=1、attribution_undone 1 条、summary 对齐；重复 undo=already 不增事件", d_03a),
    ("D-03b undo 换别 run 的 recorded 事件/None/非 recorded 事件均 ValueError 且行 voided 不变；本行事件可正常撤销", d_03b),
    ("D-04a 归属写入被拒（错 node/错 policy/错 outcome）：ValueError、账本不增、各多 1 条 shadow attribution_rejected", d_04a),
    ("D-04b 接缝层吞 ValueError 进 errors（attribution:ValueError），后续好步骤仍产出 attribution 条目", d_04b),
    ("D-05a 低效退役：n=10/success=2/failed=8 有合法 eid 时 ok=True、status=retired、node_retired 1、consumed 1", d_05a),
    ("D-05b 同 eid 重开被拒且节点仍 retired；新 eid + retired 后成功步骤重开 ok=True、status=active、version+1、node_reopened 1", d_05b),
    ("D-06 压缩计划零副作用：五表 ORDER BY id 哈希全等、每次只多 1 条 route_compress_planned(executed=False)、plan_items={2,1,true}", d_06),
    ("D-07 接缝异常隔离：record 打桩抛 RuntimeError，接缝不抛、errors 含 attribution:RuntimeError、candidate 条目仍落、runs.outcome 不改", d_07),
    ("D-07b 反向隔离：propose_from_step 抛 RuntimeError 时 errors 含 candidate:RuntimeError 且接缝仍返回 dict", d_07b),
    ("D-08 回滚后无残留：所有临时库 integrity=ok、consumed 无重复 confirm_event_id、无半截 approved draft、无重名节点、无孤儿版本", d_08),
]


def main() -> int:
    global TMP
    TMP = tempfile.mkdtemp(prefix="rollback_")
    try:
        for name, fn in CHECKS:
            try:
                ok, detail = fn()
            except Exception as exc:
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
