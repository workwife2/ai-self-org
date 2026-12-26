# -*- coding: utf-8 -*-
"""6B C 组：user_confirm 一次性消费、跨入口共享、双连接并发、伪造面与拒绝路径。

全部在临时库上跑；线程各自开自己的连接，主线程只在 join 之后读库。
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

sys.dont_write_bytecode = True
FW = Path(__file__).resolve().parent
if str(FW) not in sys.path:
    sys.path.insert(0, str(FW))

import launcher
import pheromone_engine as pe

TMP = ""
LINES: list[str] = []
SENTINEL = object()
LEGAL_DRAFT_STATUS = ("pending", "candidate", "approved", "merged", "stale")
RACE_REASONS = ("not_candidate", "confirm_required", "need_more_support", "tx_busy")
CONFIRM_REASONS = ("need_more_support", "confirm_required")


def check(name: str, cond, detail: str = "") -> bool:
    line = ("PASS " if cond else "FAIL ") + name + ((" | " + detail) if detail else "")
    print(line)
    LINES.append(line)
    return bool(cond)


def db_file(sub: str) -> Path:
    d = Path(TMP) / sub
    d.mkdir(parents=True, exist_ok=True)
    return d / "cc.db"


def with_app(sub: str):
    db = db_file(sub)
    state = launcher.AppState(db, base=db.parent)
    st = pe.Store(str(db))
    st.set_node_creation(True)
    return st, state, db


def cnt(st, table: str, where: str = "", args=()) -> int:
    return int(st.conn.execute("SELECT COUNT(*) FROM %s %s" % (table, where), args).fetchone()[0])


def mk_run(st) -> int:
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
                  body="候选正文", tool="tool-x", in_sum="查到 A", out_sum="输出 A"):
    run = mk_run(st)
    fx = mk_step(st, run, tool=tool, input_summary=in_sum, output_summary=out_sum)
    res = st.propose_from_step(run, fx["step"], title, trigger, proposed_by,
                               body=body, tool=tool)
    return res.get("draft_id"), run, fx, res


def confirm(st, run_id, token, content="确认转正"):
    return st.record_user_confirm(run_id, content=content, app_token=token)


def consumed_rows(st, eid=None):
    rows = st.conn.execute(
        "SELECT id, detail FROM events WHERE kind='user_confirm_consumed' ORDER BY id").fetchall()
    out = []
    for r in rows:
        try:
            d = json.loads(r["detail"] or "{}")
        except ValueError:
            d = {}
        if not isinstance(d, dict):
            d = {}
        if eid is None or d.get("confirm_event_id") == eid:
            out.append((int(r["id"]), d))
    return out


def ev_detail(st, event_id):
    row = st.conn.execute("SELECT detail FROM events WHERE id=?", (int(event_id),)).fetchone()
    if row is None:
        return {}
    try:
        d = json.loads(row["detail"] or "{}")
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


def insert_event(st, run_id, node_id, kind, scope, weight, detail_text) -> int:
    cur = st.conn.execute(
        "INSERT INTO events(run_id, node_id, call_id, kind, scope, weight, detail, created_at)"
        " VALUES (?, ?, NULL, ?, ?, ?, ?, ?)",
        (run_id, node_id, kind, scope, float(weight), str(detail_text), time.time()))
    st.conn.commit()
    return int(cur.lastrowid)


def race_once(sub: str) -> dict:
    db = db_file(sub)
    state = launcher.AppState(db, base=db.parent)
    st = pe.Store(str(db))
    try:
        st.set_node_creation(True)
        did, run1, fx, pr = one_candidate(st, title="并发候选 " + sub, trigger="并发 候选 " + sub)
        eid = confirm(st, run1, state.token, "确认并发 " + sub)
        nodes_before = cnt(st, "nodes")
    finally:
        st.close()
    token = state.token
    barrier = threading.Barrier(2)
    results = [SENTINEL, SENTINEL]

    def worker(i):
        s = None
        try:
            pe.register_app_token(str(db), token)
            s = pe.Store(str(db))
            s.conn.execute("PRAGMA busy_timeout=5000")
            barrier.wait(timeout=30)
            results[i] = s.promote_candidate(did, user_confirm_event_id=eid)
        except Exception as exc:
            results[i] = {"_exc": type(exc).__name__, "_msg": str(exc)[:160]}
        finally:
            try:
                if s is not None:
                    if s.conn.in_transaction:
                        s.conn.rollback()
                    s.close()
            except Exception:
                pass

    ts = [threading.Thread(target=worker, args=(i,), name="cc-race-%d" % i) for i in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=90)
    chk = pe.Store(str(db))
    try:
        results_pub = [None if r is SENTINEL else r for r in results]
        draft = chk.get_draft(did)
        info = {
            "db": str(db), "did": did, "eid": eid,
            "results": results_pub,
            "ok_true": sum(1 for r in results_pub if isinstance(r, dict) and r.get("ok") is True),
            "ok_false": sum(1 for r in results_pub
                            if isinstance(r, dict) and r.get("ok") is False and "_exc" not in r),
            "draft_status": draft["status"] if draft else None,
            "draft_node_id": draft.get("node_id") if draft else None,
            "nodes_before": nodes_before,
            "nodes_after": cnt(chk, "nodes"),
            "consumed": len(consumed_rows(chk, eid)),
            "integrity": str(chk.conn.execute("PRAGMA integrity_check").fetchone()[0]),
            "threads_alive": [t.is_alive() for t in ts],
        }
    finally:
        chk.close()
    return info


def c_01():
    st, state, _ = with_app("c01")
    try:
        did, run1, fx, pr = one_candidate(st, title="一次性候选一", trigger="一次性 候选一")
        if not isinstance(did, int):
            return False, "候选准备失败: %s" % (pr,)
        eid = confirm(st, run1, state.token, "确认转正一")
        r1 = st.promote_candidate(did, user_confirm_event_id=eid)
        r2 = st.promote_candidate(did, user_confirm_event_id=eid)
        nodes_after = cnt(st, "nodes")
        d = st.get_draft(did)
        cons = consumed_rows(st, eid)
        prom = [r for r in st.conn.execute(
            "SELECT detail FROM events WHERE kind='node_promoted'").fetchall()
            if json.loads(r["detail"] or "{}").get("draft_id") == did]
        ok = (r1.get("ok") is True and r2.get("ok") is False
              and len(cons) == 1 and nodes_after == 1
              and d["status"] == "approved" and d.get("node_id") == r1.get("node_id")
              and isinstance(d.get("node_id"), int) and len(prom) == 1)
        return ok, ("r1=%s r2=%s/%s consumed=%d nodes=%d status=%s node_id=%s promoted=%d"
                    % (r1, r2.get("ok"), r2.get("reason"), len(cons), nodes_after,
                       d["status"], d.get("node_id"), len(prom)))
    finally:
        st.close()


def c_01b():
    st, state, _ = with_app("c01b")
    try:
        did1, run1, fx1, p1 = one_candidate(st, title="一次性候选甲", trigger="一次性 甲")
        did2, run2, fx2, p2 = one_candidate(st, title="一次性候选乙", trigger="一次性 乙")
        did3, run3, fx3, p3 = one_candidate(st, title="一次性候选丙", trigger="一次性 丙")
        if not all(isinstance(x, int) for x in (did1, did2, did3)):
            return False, "候选准备失败: %s / %s / %s" % (p1, p2, p3)
        eid1 = confirm(st, run1, state.token, "确认甲")
        eid2 = confirm(st, run3, state.token, "确认丙")
        r1 = st.promote_candidate(did1, user_confirm_event_id=eid1)
        n_after1 = cnt(st, "nodes")
        r2 = st.promote_candidate(did2, user_confirm_event_id=eid1)
        d2 = st.get_draft(did2)
        cons1 = len(consumed_rows(st, eid1))
        n_after2 = cnt(st, "nodes")
        r3 = st.promote_candidate(did2, user_confirm_event_id=eid2)
        d2b = st.get_draft(did2)
        ok = (r1.get("ok") is True and n_after1 == 1
              and r2.get("ok") is False and r2.get("reason") in CONFIRM_REASONS
              and d2["status"] == "candidate" and cons1 == 1 and n_after2 == 1
              and r3.get("ok") is True and d2b["status"] == "approved"
              and cnt(st, "nodes") == 2 and len(consumed_rows(st, eid2)) == 1)
        return ok, ("r1=%s r2=%s/%s status_after_r2=%s consumed_eid1=%d nodes=%d->%d r3=%s final=%s"
                    % (r1.get("ok"), r2.get("ok"), r2.get("reason"), d2["status"],
                       cons1, n_after1, n_after2, r3.get("ok"), d2b["status"]))
    finally:
        st.close()


def c_02a():
    st, state, _ = with_app("c02a")
    try:
        tgt = st.add_node("合并目标标题一", "合并目标 触发一", "目标正文一", "tool-x", pheromone=0.5)
        did_m, run_m, fx_m, pm = one_candidate(st, title="合并目标标题一", trigger="合并目标 触发一",
                                               tool="tool-x")
        did_p, run_p, fx_p, pp = one_candidate(st, title="转正候选一", trigger="转正 候选一")
        if not (isinstance(did_m, int) and isinstance(did_p, int)):
            return False, "候选准备失败: %s / %s" % (pm, pp)
        dup = json.loads(st.get_draft(did_m)["origin"] or "{}").get("possible_duplicate_of")
        if str(dup) not in ("#%d" % tgt, str(tgt)):
            return False, "夹具未标出 possible_duplicate_of: %s (tgt=%s)" % (dup, tgt)
        eid = confirm(st, run_p, state.token, "确认转正一")
        rp = st.promote_candidate(did_p, user_confirm_event_id=eid)
        n_nodes_after_promote = cnt(st, "nodes")
        rm = st.merge_decision(did_m, tgt, user_confirm_event_id=eid)
        dm = st.get_draft(did_m)
        cons = consumed_rows(st, eid)
        ok = (rp.get("ok") is True and rm.get("ok") is False
              and rm.get("reason") == "confirm_required"
              and dm["status"] == "candidate" and len(cons) == 1
              and n_nodes_after_promote == 2 and cnt(st, "nodes") == 2
              and cnt(st, "merge_conflicts") == 0)
        return ok, ("promote=%s merge=%s/%s draft=%s consumed=%d nodes=%d->%d conflicts=%d"
                    % (rp.get("ok"), rm.get("ok"), rm.get("reason"), dm["status"],
                       len(cons), n_nodes_after_promote, cnt(st, "nodes"),
                       cnt(st, "merge_conflicts")))
    finally:
        st.close()


def c_02b():
    st, state, _ = with_app("c02b")
    try:
        tgt = st.add_node("合并目标标题二", "合并目标 触发二", "目标正文二", "tool-x", pheromone=0.5)
        did_m, run_m, fx_m, pm = one_candidate(st, title="合并目标标题二", trigger="合并目标 触发二",
                                               tool="tool-x")
        did_p, run_p, fx_p, pp = one_candidate(st, title="转正候选二", trigger="转正 候选二")
        if not (isinstance(did_m, int) and isinstance(did_p, int)):
            return False, "候选准备失败: %s / %s" % (pm, pp)
        dup = json.loads(st.get_draft(did_m)["origin"] or "{}").get("possible_duplicate_of")
        if str(dup) not in ("#%d" % tgt, str(tgt)):
            return False, "夹具未标出 possible_duplicate_of: %s (tgt=%s)" % (dup, tgt)
        eid = confirm(st, run_m, state.token, "确认合并二")
        n_ver0 = cnt(st, "node_versions", "WHERE node_id=?", (tgt,))
        rm = st.merge_decision(did_m, tgt, user_confirm_event_id=eid)
        dm = st.get_draft(did_m)
        cons_after_merge = len(consumed_rows(st, eid))
        rp = st.promote_candidate(did_p, user_confirm_event_id=eid)
        dp = st.get_draft(did_p)
        cons = consumed_rows(st, eid)
        ok = (rm.get("ok") is True and dm["status"] == "merged" and cons_after_merge == 1
              and rp.get("ok") is False and rp.get("reason") in CONFIRM_REASONS
              and dp["status"] == "candidate" and len(cons) == 1
              and len(consumed_rows(st)) == 1 and cnt(st, "nodes") == 1
              and cnt(st, "node_versions", "WHERE node_id=?", (tgt,)) == n_ver0 + 1)
        return ok, ("merge=%s draft=%s consumed_after_merge=%d promote=%s/%s draft_p=%s consumed=%d nodes=%d"
                    % (rm.get("ok"), dm["status"], cons_after_merge, rp.get("ok"),
                       rp.get("reason"), dp["status"], len(cons), cnt(st, "nodes")))
    finally:
        st.close()


def c_03():
    info = race_once("c03")
    res = info["results"]
    reasons = [r.get("reason") for r in res if isinstance(r, dict) and r.get("ok") is False]
    excs = [r for r in res if isinstance(r, dict) and "_exc" in r]
    ok = (info["ok_true"] == 1 and info["ok_false"] == 1 and not excs
          and len(reasons) == 1 and reasons[0] in RACE_REASONS
          and info["consumed"] == 1
          and info["nodes_after"] == info["nodes_before"] + 1
          and info["draft_status"] == "approved"
          and isinstance(info["draft_node_id"], int)
          and info["integrity"] == "ok" and not any(info["threads_alive"]))
    return ok, ("ok_true=%d ok_false=%d reasons=%s consumed=%d nodes=%d->%d status=%s node_id=%s "
                "integrity=%s results=%s"
                % (info["ok_true"], info["ok_false"], reasons, info["consumed"],
                   info["nodes_before"], info["nodes_after"], info["draft_status"],
                   info["draft_node_id"], info["integrity"], res))


def c04_base(sub: str):
    st, state, _ = with_app(sub)
    did, run1, fx, pr = one_candidate(st, title="伪造候选 " + sub, trigger="伪造 候选 " + sub)
    eid_v = confirm(st, run1, state.token, "确认正本 " + sub)
    base = ev_detail(st, eid_v)
    return st, state, did, run1, eid_v, base


def forged_verdict(st, did, forged_ids, nodes_before):
    outs = []
    for fe in forged_ids:
        try:
            r = st.promote_candidate(did, user_confirm_event_id=fe)
            outs.append({"eid": fe, "ok": r.get("ok"), "reason": r.get("reason")})
        except Exception as exc:
            if st.conn.in_transaction:
                st.conn.rollback()
            outs.append({"eid": fe, "_exc": type(exc).__name__, "_msg": str(exc)[:80]})
    cons = [len(consumed_rows(st, fe)) for fe in forged_ids]
    d = st.get_draft(did)
    nodes_after = cnt(st, "nodes")
    good = (all(o.get("ok") is False and "_exc" not in o for o in outs)
            and all(c == 0 for c in cons)
            and len(consumed_rows(st)) == 0 and d["status"] == "candidate"
            and nodes_after == nodes_before)
    return good, ("try=%s consumed_per_face=%s consumed_total=%d status=%s nodes=%d->%d"
                  % (outs, cons, len(consumed_rows(st)), d["status"],
                     nodes_before, nodes_after))


def c_04a():
    st, state, did, run1, eid_v, base = c04_base("c04a")
    try:
        if not isinstance(did, int) or not isinstance(eid_v, int):
            return False, "夹具准备失败 did=%s eid=%s" % (did, eid_v)
        n0 = cnt(st, "nodes")
        forged = int(st.conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]) + 1000
        return forged_verdict(st, did, [forged], n0)
    finally:
        st.close()


def c_04b():
    st, state, did, run1, eid_v, base = c04_base("c04b")
    try:
        if not isinstance(did, int) or not isinstance(eid_v, int):
            return False, "夹具准备失败 did=%s eid=%s" % (did, eid_v)
        n0 = cnt(st, "nodes")
        other = st.add_event(run1, None, "route_reuse_candidate_listed", "shadow", 0.0,
                             json.dumps({"v": 1, "note": "非确认事件"}, ensure_ascii=False))
        return forged_verdict(st, did, [int(other)], n0)
    finally:
        st.close()


def c_04c():
    st, state, did, run1, eid_v, base = c04_base("c04c")
    try:
        if not isinstance(did, int) or not isinstance(eid_v, int):
            return False, "夹具准备失败 did=%s eid=%s" % (did, eid_v)
        n0 = cnt(st, "nodes")
        forged = insert_event(st, run1, None, "user_confirm", "run", 0.0,
                              json.dumps(base, ensure_ascii=False))
        return forged_verdict(st, did, [forged], n0)
    finally:
        st.close()


def c_04d():
    st, state, did, run1, eid_v, base = c04_base("c04d")
    try:
        if not isinstance(did, int) or not isinstance(eid_v, int) or not base:
            return False, "夹具准备失败 did=%s eid=%s base=%s" % (did, eid_v, base)
        n0 = cnt(st, "nodes")
        forged = []
        for key, val in (("v", 2), ("actor", "assistant"), ("channel", "chat")):
            d = dict(base)
            d[key] = val
            forged.append(insert_event(st, run1, None, "user_confirm", "shadow", 0.0,
                                       json.dumps(d, ensure_ascii=False)))
        return forged_verdict(st, did, forged, n0)
    finally:
        st.close()


def c_04e():
    st, state, did, run1, eid_v, base = c04_base("c04e")
    try:
        if not isinstance(did, int) or not isinstance(eid_v, int) or not base:
            return False, "夹具准备失败 did=%s eid=%s base=%s" % (did, eid_v, base)
        n0 = cnt(st, "nodes")
        forged = []
        for key, val in (("content", "改过的内容"), ("run_id", run1 + 500), ("node_id", 777)):
            d = dict(base)
            d[key] = val
            forged.append(insert_event(st, run1, None, "user_confirm", "shadow", 0.0,
                                       json.dumps(d, ensure_ascii=False)))
        return forged_verdict(st, did, forged, n0)
    finally:
        st.close()


def c_04f():
    st, state, did, run1, eid_v, base = c04_base("c04f")
    try:
        if not isinstance(did, int) or not isinstance(eid_v, int) or not base:
            return False, "夹具准备失败 did=%s eid=%s base=%s" % (did, eid_v, base)
        n0 = cnt(st, "nodes")
        d = dict(base)
        d["sig"] = "中文签名"
        forged = insert_event(st, run1, None, "user_confirm", "shadow", 0.0,
                              json.dumps(d, ensure_ascii=False))
        return forged_verdict(st, did, [forged], n0)
    finally:
        st.close()


def c_05():
    st, state, _ = with_app("c05")
    try:
        did, run1, fx, pr = one_candidate(st, title="自确认候选", trigger="自确认 触发",
                                          proposed_by="user")
        if not isinstance(did, int):
            return False, "候选准备失败: %s" % (pr,)
        eid = confirm(st, run1, state.token, "确认自确认")
        n0 = cnt(st, "nodes")
        r = st.promote_candidate(did, user_confirm_event_id=eid)
        d = st.get_draft(did)
        cons = len(consumed_rows(st, eid))
        ok1 = (r.get("ok") is False and d["status"] == "candidate" and cons == 0
               and cnt(st, "nodes") == n0)
        did2, run2, fx2, p2 = one_candidate(st, title="他人提案候选", trigger="他人提案 触发")
        r2 = st.promote_candidate(did2, user_confirm_event_id=eid)
        d2 = st.get_draft(did2)
        ok = (ok1 and isinstance(did2, int) and r2.get("ok") is True
              and d2["status"] == "approved" and cnt(st, "nodes") == n0 + 1)
        return ok, ("self_confirm=%s/%s status=%s consumed=%d | reuse_on_other=%s/%s status2=%s"
                    % (r.get("ok"), r.get("reason"), d["status"], cons,
                       r2.get("ok"), r2.get("reason"), d2["status"] if isinstance(did2, int) else None))
    finally:
        st.close()


def c_06a():
    db = db_file("c06a")
    st = pe.Store(str(db))
    try:
        st.set_node_creation(True)
        did, run1, fx, pr = one_candidate(st, title="无入口候选", trigger="无入口 触发")
        if not isinstance(did, int):
            return False, "候选准备失败: %s" % (pr,)
        n_rej0 = cnt(st, "events", "WHERE kind='user_confirm_rejected'")
        exc_name, exc_msg = "", ""
        try:
            st.record_user_confirm(run1, content="确认无入口", app_token=None)
        except Exception as exc:
            exc_name, exc_msg = type(exc).__name__, str(exc)
        row = st.conn.execute(
            "SELECT id FROM events WHERE kind='user_confirm_rejected' ORDER BY id DESC LIMIT 1").fetchone()
        dd = ev_detail(st, int(row["id"])) if row is not None else {}
        ok = (exc_name == "ConfirmError" and exc_msg == "no_app_entry"
              and dd.get("reason") == "no_app_entry"
              and cnt(st, "events", "WHERE kind='user_confirm_rejected'") == n_rej0 + 1
              and cnt(st, "events", "WHERE kind='user_confirm'") == 0
              and st.get_draft(did)["status"] == "candidate"
              and len(consumed_rows(st)) == 0)
        return ok, "exc=%s/%s detail=%s" % (exc_name, exc_msg, dd)
    finally:
        st.close()


def c_06b():
    st, state, _ = with_app("c06b")
    try:
        did, run1, fx, pr = one_candidate(st, title="错令牌候选", trigger="错令牌 触发")
        if not isinstance(did, int):
            return False, "候选准备失败: %s" % (pr,)
        cases = (
            ("wrong_token", {"app_token": "错令牌"}, "bad_app_token"),
            ("none_token", {"app_token": None}, "bad_app_token"),
            ("bad_channel", {"channel": "chat", "app_token": state.token}, "untrusted_channel"),
        )
        outs = []
        all_good = True
        for name, kw, want in cases:
            n_rej0 = cnt(st, "events", "WHERE kind='user_confirm_rejected'")
            exc_name, exc_msg = "", ""
            try:
                st.record_user_confirm(run1, content="确认" + name, **kw)
            except Exception as exc:
                exc_name, exc_msg = type(exc).__name__, str(exc)
            row = st.conn.execute(
                "SELECT id FROM events WHERE kind='user_confirm_rejected' ORDER BY id DESC LIMIT 1").fetchone()
            dd = ev_detail(st, int(row["id"])) if row is not None else {}
            new_rej = cnt(st, "events", "WHERE kind='user_confirm_rejected'") == n_rej0 + 1
            good = (exc_name == "ConfirmError" and exc_msg == want
                    and dd.get("reason") == want and new_rej)
            all_good = all_good and good
            outs.append((name, exc_name, exc_msg, dd.get("reason"), new_rej))
        ok = (all_good and cnt(st, "events", "WHERE kind='user_confirm'") == 0
              and st.get_draft(did)["status"] == "candidate"
              and len(consumed_rows(st)) == 0)
        return ok, "outs=%s" % (outs,)
    finally:
        st.close()


def c_07():
    info = race_once("c07")
    st = pe.Store(info["db"])
    try:
        st.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        integ = str(st.conn.execute("PRAGMA integrity_check").fetchone()[0])
        statuses = [r[0] for r in st.conn.execute("SELECT DISTINCT status FROM drafts").fetchall()]
        dup_titles = [tuple(r) for r in st.conn.execute(
            "SELECT title, COUNT(*) c FROM nodes GROUP BY title HAVING c > 1").fetchall()]
        orphans = int(st.conn.execute(
            "SELECT COUNT(*) FROM node_versions v WHERE NOT EXISTS"
            " (SELECT 1 FROM nodes n WHERE n.id = v.node_id)").fetchone()[0])
        seen = {}
        for r in st.conn.execute(
                "SELECT detail FROM events WHERE kind='user_confirm_consumed'").fetchall():
            try:
                d = json.loads(r["detail"] or "{}")
            except ValueError:
                d = {}
            k = d.get("confirm_event_id") if isinstance(d, dict) else None
            seen[k] = seen.get(k, 0) + 1
        cons_dups = [k for k, v in seen.items() if v > 1]
        half = [tuple(r) for r in st.conn.execute(
            "SELECT id, status, node_id FROM drafts WHERE status='approved' AND node_id IS NULL").fetchall()]
        ok = (integ == "ok" and info["ok_true"] == 1 and info["ok_false"] == 1
              and all(s in LEGAL_DRAFT_STATUS for s in statuses)
              and not dup_titles and orphans == 0 and not cons_dups and not half
              and info["draft_status"] == "approved"
              and isinstance(info["draft_node_id"], int)
              and seen.get(info["eid"]) == 1)
        return ok, ("integrity=%s statuses=%s dup_titles=%s orphans=%d cons_dups=%s half=%s consumed_map=%s"
                    % (integ, statuses, dup_titles, orphans, cons_dups, half, seen))
    finally:
        st.close()


def c_08():
    runs = []
    bad = []
    for i in (1, 2, 3):
        info = race_once("c08_%d" % i)
        runs.append({
            "run": i, "ok_true": info["ok_true"], "ok_false": info["ok_false"],
            "consumed": info["consumed"], "nodes": [info["nodes_before"], info["nodes_after"]],
            "status": info["draft_status"], "integrity": info["integrity"],
            "results": info["results"],
        })
        if not (info["ok_true"] == 1 and info["ok_false"] == 1 and info["consumed"] == 1
                and info["nodes_after"] == info["nodes_before"] + 1
                and info["draft_status"] == "approved" and info["integrity"] == "ok"):
            bad.append(i)
    ok = not bad
    return ok, ("ok_true=%s consumed=%s nodes=%s status=%s integrity=%s bad_runs=%s"
                % ([r["ok_true"] for r in runs], [r["consumed"] for r in runs],
                   [r["nodes"] for r in runs], [r["status"] for r in runs],
                   [r["integrity"] for r in runs], bad))


CHECKS = [
    ("C-01 同一 eid 对同一 draft 连续两次 promote：首次成功、再次被拒，consumed 恰 1 行，新节点恰 1 个", c_01),
    ("C-01b 一次性：已消费 eid 用在新候选被拒、换新 eid 同一候选转正成功", c_01b),
    ("C-02a 跨入口 promote→merge：同一 eid 第二次被拒（confirm_required），consumed 仍 1", c_02a),
    ("C-02b 跨入口 merge→promote：同一 eid 第二次被拒，consumed 仍 1", c_02b),
    ("C-03 双连接并发抢同一 eid：恰一个成功，consumed==1，nodes+1，draft 无半截状态", c_03),
    ("C-04a 伪造面①：eid 不存在不得消费", c_04a),
    ("C-04b 伪造面②：eid 是别类事件（route_reuse_candidate_listed）不得消费", c_04b),
    ("C-04c 伪造面③：事件 scope 非 SHADOW 不得消费", c_04c),
    ("C-04d 伪造面④：detail v!=1 / actor!=user / channel!=user_ui 不得消费", c_04d),
    ("C-04e 伪造面⑤：改 detail content/run_id/node_id 使 HMAC 不匹配不得消费", c_04e),
    ("C-04f 伪造面⑤b：detail sig 为非 ASCII 字符串按签名不匹配拒绝，不得抛未捕获异常", c_04f),
    ("C-05 自确认拒绝：proposed_by=user 的候选即便 eid 合法也被拒且不消费，同一 eid 可用于他人候选", c_05),
    ("C-06a 无 App 入口：record_user_confirm 抛 ConfirmError(no_app_entry) 并留 rejected 事件", c_06a),
    ("C-06b 错令牌/空令牌/错渠道：分别 bad_app_token/bad_app_token/untrusted_channel 并留 rejected 事件", c_06b),
    ("C-07 并发不脏事务：integrity_check==ok、drafts 状态合法、nodes 无重名、node_versions 无孤儿、consumed 无重复", c_07),
    ("C-08 单写者可复现：并发夹具连跑 3 次，每次成功数==1", c_08),
]


def main() -> int:
    global TMP
    TMP = tempfile.mkdtemp(prefix="confirm_concurrency_")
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
