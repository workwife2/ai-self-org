# -*- coding: utf-8 -*-
"""票 03 专项：入口 S1 自动查询已验证经验 + 按选中路径真执行（单节点精确路径）。

全部走真实 task_runner.read_task 入口；总开关用 store.set_auto_learn(True) 开。
本文件只覆盖入口 S1，不碰出口 S2（不要求自动转正/记票）。

来源 A = find_similar_paths 的普通 run 候选（source 必须是 find_similar_paths）；
来源 B = 直查 approved 的 auto_path_v1 草稿（无普通 run 候选时）。
"""
from __future__ import annotations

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

import pheromone_engine as pe  # noqa: E402
import task_runner as tr  # noqa: E402
import test_fixtures as fx  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    ok = bool(cond)
    print(("PASS " if ok else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))
    (PASS if ok else FAIL).append(name)
    return ok


def brief(v):
    try:
        return json.dumps(v, ensure_ascii=False, default=str)[:400]
    except Exception:
        return str(v)[:400]


def new_ws(name, n_nodes=6, files=("sample.txt", "other.txt")):
    d = Path(tempfile.mkdtemp(prefix="al_s1_")) / name
    d.mkdir(parents=True, exist_ok=True)
    db = d / "workspace.db"
    ids = fx.build_sample_db(db, n_nodes=n_nodes)
    box = d / "沙箱"
    box.mkdir(exist_ok=True)
    for fn in files:
        (box / fn).write_text("S1 样本第一行\n第二行\n", encoding="utf-8")
    return db, ids, box


def conn_of(db):
    c = sqlite3.connect(str(db))
    c.row_factory = sqlite3.Row
    return c


def run_row(db, run_id):
    c = conn_of(db)
    try:
        r = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return dict(r) if r else None
    finally:
        c.close()


def calls_of(db, run_id):
    c = conn_of(db)
    try:
        return [dict(r) for r in c.execute(
            "SELECT id, node_id, tool, status FROM tool_calls WHERE run_id=? ORDER BY id",
            (run_id,)).fetchall()]
    finally:
        c.close()


def steps_of(db, run_id):
    c = conn_of(db)
    try:
        return [dict(r) for r in c.execute(
            "SELECT id, step_index, node_ids, tool_call_ids, validation FROM run_steps"
            " WHERE run_id=? ORDER BY step_index", (run_id,)).fetchall()]
    finally:
        c.close()


def events_of(db, kind):
    c = conn_of(db)
    try:
        rows = c.execute("SELECT * FROM events WHERE kind=? ORDER BY id", (kind,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["_detail"] = json.loads(d.get("detail") or "{}")
            except (ValueError, TypeError):
                d["_detail"] = {}
            out.append(d)
        return out
    finally:
        c.close()


def seed_path(db, ids, box, anchor_id, path, *, tool="safe_read_file", goal="只读任务：sample.txt",
              decided_at=None, run_created_at=None, draft_status="approved",
              origin_kind="auto_path_v1", fp_sha_override=None,
              anchor_status=None, path_override=None):
    """底层夹具：造一条已转正的路径经验（来源 B 的 approved auto_path_v1 草稿）。

    返回 (draft_id, fp_sha, anchor_node_id)。
    """
    st = pe.Store(str(db))
    try:
        st.set_path_reuse(True)
        st.set_node_creation(True)
        card = st.create_task_card(goal=goal)
        made = st.attach_task_fingerprint(card, objects=[], env={}, preconditions=[],
                                          redlines=[], inputs=[], outputs=[])
        fp_sha = made.get("fp_sha")
        anchor_node = int(path[0])
        st.conn.execute("UPDATE nodes SET tool=?, status='active' WHERE id=?",
                        (tool, anchor_node))
        st.conn.commit()
        nid = anchor_node
        run_id = st.log_run(goal, [nid], [], 0, 0.0, 1)
        st.add_run_step(run_id, 1, node_ids=[nid], output_summary="ok",
                        validation="success")
        st.set_run_outcome(run_id, "success", "fact", duration_ms=1, corrections=0)
        st.conn.commit()
        if run_created_at is not None:
            st.conn.execute("UPDATE runs SET created_at=? WHERE id=?",
                            (float(run_created_at), run_id))
        origin = {"kind": origin_kind, "fp_sha": fp_sha if fp_sha_override is None else fp_sha_override,
                  "path": list(path) if path_override is None else path_override,
                  "run_id": run_id, "step_id": 1, "task_card_id": card}
        now = time.time() if decided_at is None else float(decided_at)
        draft_id = st.add_draft("自动路径经验", "t", "b", tool,
                                json.dumps(origin, ensure_ascii=False), sim=1.0)
        st.conn.execute(
            "UPDATE drafts SET status=?, action='auto_learn_promoted', reason='',"
            " node_id=?, created_at=?, decided_at=? WHERE id=?",
            (draft_status, int(nid), now, now, draft_id))
        st.conn.commit()
        if anchor_status is not None:
            st.conn.execute("UPDATE nodes SET status=? WHERE id=?",
                            (anchor_status, int(nid)))
        st.conn.commit()
        return draft_id, fp_sha, int(nid)
    finally:
        st.close()


def adopt_of(res):
    b = res.get("before") if isinstance(res.get("before"), dict) else {}
    a = b.get("auto_adopt")
    return a if isinstance(a, dict) else {}


def t1_source_b():
    """T1–T5 来源 B：无普通 run 候选，仅 approved auto_path_v1 草稿 → 真执行 origin.path。"""
    out = []
    db, ids, box = new_ws("t1")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        draft_id, fp_sha, anchor = seed_path(db, ids, box, ids[2], [ids[1]])
        res = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
        adopt = adopt_of(res)
        run = run_row(db, res["run_id"])
        calls = calls_of(db, res["run_id"])
        steps = steps_of(db, res["run_id"])
        adopted_events = events_of(db, "auto_learn_adopted")
    finally:
        st.close()
    path = adopt.get("path")
    out.append((
        "T1 来源 B：before.auto_adopt.adopted=true 且 path==origin.path([ids[1]])，source=approved_draft",
        res.get("ok") == 1 and adopt.get("adopted") is True and path == [ids[1]]
        and adopt.get("source") == "approved_draft",
        "adopt=%s" % brief(adopt),
    ))
    out.append((
        "T2 runs.path == P（不是 [node_id]），且 tool_calls.node_id 逐条等于 P",
        run is not None and json.loads(run.get("path") or "[]") == [ids[1]]
        and [c["node_id"] for c in calls] == [ids[1]],
        "runs.path=%s calls=%s" % (
            json.loads(run.get("path") or "[]") if run else None,
            [c["node_id"] for c in calls]),
    ))
    seq = [json.loads(s.get("node_ids") or "[]") for s in steps]
    out.append((
        "T3 run_steps 的 node_ids 顺序覆盖 P（len(P) 条）",
        [n for sub in seq for n in sub] == [ids[1]] and len(steps) >= 1,
        "steps=%s" % seq,
    ))
    out.append((
        "T4 auto_adopt 来源四项齐全：source_draft_id/source_node_id/source_run_id/path",
        adopt.get("source_draft_id") == draft_id
        and adopt.get("source_node_id") == anchor
        and adopt.get("source_run_id") is not None
        and path == [ids[1]],
        "adopt=%s draft=%s anchor=%s" % (brief(adopt), draft_id, anchor),
    ))
    out.append((
        "T5 事件 auto_learn_adopted 存在且带 path/source/source_draft_id/source_node_id",
        len(adopted_events) >= 1
        and adopted_events[-1]["_detail"].get("path") == [ids[1]]
        and adopted_events[-1]["_detail"].get("source_draft_id") == draft_id
        and adopted_events[-1]["_detail"].get("source_node_id") == anchor,
        "events=%d" % len(adopted_events),
    ))
    return out


def t1b_source_a():
    """T1a–T1c 来源 A：有普通 run 候选时，source 必须是 find_similar_paths。"""
    out = []
    db, ids, box = new_ws("t1a")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        st.set_path_reuse(True)
        st.set_node_creation(True)
        card = st.create_task_card(goal="只读任务：sample.txt")
        made = st.attach_task_fingerprint(card, objects=[], env={}, preconditions=[],
                                          redlines=[], inputs=[], outputs=[])
        st.conn.execute("UPDATE nodes SET tool='safe_read_file', status='active' WHERE id=?",
                        (ids[1],))
        st.conn.commit()
        run_id = st.log_run("只读任务：sample.txt", [ids[1]], [], 0, 0.0, 1)
        st.link_task_card_run(card, run_id)
        st.add_run_step(run_id, 1, node_ids=[ids[1]], output_summary="ok",
                        validation="success")
        st.set_run_outcome(run_id, "success", "fact", duration_ms=1, corrections=0)
        st.conn.commit()
        did = st.add_draft("来源A锚点", "t", "b", "safe_read_file", json.dumps({
            "kind": "anchor_only", "path": [ids[1]],
            "run_id": run_id, "step_id": 1, "task_card_id": card}, ensure_ascii=False), sim=1.0)
        st.conn.execute(
            "UPDATE drafts SET status='approved', action='auto_learn_promoted',"
            " node_id=?, decided_at=? WHERE id=?", (int(ids[1]), time.time(), did))
        st.conn.commit()
        res = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[1])
        adopt = adopt_of(res)
        run = run_row(db, res["run_id"])
    finally:
        st.close()
    out.append((
        "T1a 来源 A：有普通 run 候选 → adopted=true，path==[ids[1]]，runs.path==[ids[1]]，source=find_similar_paths",
        res.get("ok") == 1 and adopt.get("adopted") is True and adopt.get("path") == [ids[1]]
        and adopt.get("source") == "find_similar_paths"
        and json.loads(run.get("path") or "[]") == [ids[1]],
        "adopt=%s path=%s" % (brief(adopt),
                              json.loads(run.get("path") or "[]") if run else None),
    ))
    out.append((
        "T1b 来源 A 的 source 必须是 find_similar_paths（不能用 approved_draft 冒充来源 B）",
        adopt.get("source") == "find_similar_paths",
        "source=%s" % adopt.get("source"),
    ))
    out.append((
        "T1c 来源 A 的 source_run_id 是那条普通 run 的 id",
        adopt.get("source_run_id") == run_id,
        "source_run_id=%s run_id=%s" % (adopt.get("source_run_id"), run_id),
    ))
    return out


def t2_fallbacks():
    """T6–T10 回退：无候选 / 不同指纹 / 多节点 / 非 safe_read_file / 节点非 active。"""
    out = []
    db, ids, box = new_ws("t2")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        res_none = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
        adopt_none = adopt_of(res_none)
        run_none = run_row(db, res_none["run_id"])
        out.append((
            "T6 无任何已验证经验 → auto_adopt.adopted=false，回原路径 [node_id]",
            res_none.get("ok") == 1 and adopt_none.get("adopted") is not True
            and json.loads(run_none.get("path") or "[]") == [ids[0]],
            "adopt=%s path=%s" % (brief(adopt_none),
                                  json.loads(run_none.get("path") or "[]") if run_none else None),
        ))
    finally:
        st.close()

    db2, ids2, box2 = new_ws("t2b")
    st2 = pe.Store(str(db2))
    try:
        st2.set_auto_learn(True)
        seed_path(db2, ids2, box2, ids2[2], [ids2[1]], goal="只读任务：other.txt")
        res_mis = tr.read_task(st2, (box2 / "sample.txt").resolve(), node_id=ids2[0])
        adopt_mis = adopt_of(res_mis)
        run_mis = run_row(db2, res_mis["run_id"])
        out.append((
            "T7 不同指纹（经验是 other.txt，任务是 sample.txt）→ 不采用，回原路径",
            res_mis.get("ok") == 1 and adopt_mis.get("adopted") is not True
            and json.loads(run_mis.get("path") or "[]") == [ids2[0]],
            "adopt=%s path=%s" % (brief(adopt_mis),
                                  json.loads(run_mis.get("path") or "[]") if run_mis else None),
        ))
    finally:
        st2.close()

    db3, ids3, box3 = new_ws("t2c")
    st3 = pe.Store(str(db3))
    try:
        st3.set_auto_learn(True)
        seed_path(db3, ids3, box3, ids3[2], [ids3[1], ids3[2]])
        for nid in (ids3[1], ids3[2]):
            st3.conn.execute("UPDATE nodes SET tool='safe_read_file', status='active' WHERE id=?",
                             (nid,))
        st3.conn.commit()
        _c3 = st3.create_task_card(goal="只读任务：sample.txt")
        _m3 = st3.attach_task_fingerprint(_c3, objects=[], env={}, preconditions=[],
                                          redlines=[], inputs=[], outputs=[])
        _r3 = st3.log_run("只读任务：sample.txt", [ids3[1], ids3[2]], [], 0, 0.0, 1)
        st3.link_task_card_run(_c3, _r3)
        st3.add_run_step(_r3, 1, node_ids=[ids3[1]], output_summary="ok", validation="success")
        st3.add_run_step(_r3, 2, node_ids=[ids3[2]], output_summary="ok", validation="success")
        st3.set_run_outcome(_r3, "success", "fact", duration_ms=1, corrections=0)
        for nid in (ids3[1], ids3[2]):
            _d3 = st3.add_draft("来源A锚点", "t", "b", "safe_read_file", json.dumps({
                "kind": "anchor_only", "path": [nid], "run_id": _r3, "step_id": 1,
                "task_card_id": _c3}, ensure_ascii=False), sim=1.0)
            st3.conn.execute(
                "UPDATE drafts SET status='approved', action='auto_learn_promoted',"
                " node_id=?, decided_at=? WHERE id=?", (int(nid), time.time(), _d3))
        st3.conn.commit()
        _dbg = st3.find_similar_paths(task_card_id=_c3)
        res_multi = tr.read_task(st3, (box3 / "sample.txt").resolve(), node_id=ids3[0])
        adopt_multi = adopt_of(res_multi)
        run_multi = run_row(db3, res_multi["run_id"])
        fb = events_of(db3, "auto_learn_fallback")
        out.append((
            "T8 多节点路径（len(P)=2）→ 本轮不支持，回原路径且记 auto_learn_fallback(multi_node_unsupported)",
            res_multi.get("ok") == 1 and adopt_multi.get("adopted") is not True
            and json.loads(run_multi.get("path") or "[]") == [ids3[0]]
            and any(e["_detail"].get("reason") == "multi_node_unsupported" for e in fb),
            "adopt=%s reasons=%s dbg=%s" % (brief(adopt_multi),
                                     [e["_detail"].get("reason") for e in fb],
                                     brief(_dbg)),
        ))
    finally:
        st3.close()

    db4, ids4, box4 = new_ws("t2d")
    st4 = pe.Store(str(db4))
    try:
        st4.set_auto_learn(True)
        seed_path(db4, ids4, box4, ids4[2], [ids4[1]], tool="delete_file")
        res_tool = tr.read_task(st4, (box4 / "sample.txt").resolve(), node_id=ids4[0])
        adopt_tool = adopt_of(res_tool)
        run_tool = run_row(db4, res_tool["run_id"])
        out.append((
            "T9 节点工具不是 safe_read_file → 不采用，回原路径",
            res_tool.get("ok") == 1 and adopt_tool.get("adopted") is not True
            and json.loads(run_tool.get("path") or "[]") == [ids4[0]],
            "adopt=%s path=%s" % (brief(adopt_tool),
                                  json.loads(run_tool.get("path") or "[]") if run_tool else None),
        ))
    finally:
        st4.close()

    db5, ids5, box5 = new_ws("t2e")
    st5 = pe.Store(str(db5))
    try:
        st5.set_auto_learn(True)
        seed_path(db5, ids5, box5, ids5[2], [ids5[1]])
        st5.conn.execute("UPDATE nodes SET status='retired' WHERE id=?", (ids5[1],))
        st5.conn.commit()
        res_ret = tr.read_task(st5, (box5 / "sample.txt").resolve(), node_id=ids5[0])
        adopt_ret = adopt_of(res_ret)
        run_ret = run_row(db5, res_ret["run_id"])
        out.append((
            "T10 经验节点非 active → 不采用，回原路径",
            res_ret.get("ok") == 1 and adopt_ret.get("adopted") is not True
            and json.loads(run_ret.get("path") or "[]") == [ids5[0]],
            "adopt=%s path=%s" % (brief(adopt_ret),
                                  json.loads(run_ret.get("path") or "[]") if run_ret else None),
        ))
    finally:
        st5.close()
    return out


def t3_need_confirm():
    """T11 真实构造 need_confirm=true 的来源 A 候选：只透传，控制器不拒选。"""
    out = []
    db, ids, box = new_ws("t3")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        st.set_path_reuse(True)
        st.set_node_creation(True)
        goal_old = "只读任务：sample.txt 读取第一行"
        card = st.create_task_card(goal=goal_old)
        st.attach_task_fingerprint(card, objects=[], env={}, preconditions=[],
                                   redlines=[], inputs=[], outputs=[])
        st.conn.execute("UPDATE nodes SET tool='safe_read_file', status='active' WHERE id=?",
                        (ids[1],))
        st.conn.commit()
        run_id = st.log_run(goal_old, [ids[1]], [], 0, 0.0, 1)
        st.link_task_card_run(card, run_id)
        st.add_run_step(run_id, 1, node_ids=[ids[1]], output_summary="ok",
                        validation="success")
        st.set_run_outcome(run_id, "success", "fact", duration_ms=1, corrections=0)
        did = st.add_draft("来源A锚点", "t", "b", "safe_read_file", json.dumps({
            "kind": "anchor_only", "path": [ids[1]],
            "run_id": run_id, "step_id": 1, "task_card_id": card}, ensure_ascii=False), sim=1.0)
        st.conn.execute(
            "UPDATE drafts SET status='approved', action='auto_learn_promoted',"
            " node_id=?, decided_at=? WHERE id=?", (int(ids[1]), time.time(), did))
        fp_raw = st.conn.execute("SELECT fingerprint FROM task_cards WHERE id=?",
                                 (card,)).fetchone()["fingerprint"]
        fp_obj = json.loads(fp_raw)
        fp_obj["goal"] = "只读任务:sample.txt 读取"
        st.conn.execute("UPDATE task_cards SET goal=?, fingerprint=? WHERE id=?",
                        ("只读任务：sample.txt 读取",
                         json.dumps(fp_obj, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")), card))
        st.conn.commit()
        res = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
        adopt = adopt_of(res)
        run = run_row(db, res["run_id"])
        calls = calls_of(db, res["run_id"])
        reuse = (res.get("before") or {}).get("reuse") or {}
        cands = reuse.get("candidates") if isinstance(reuse, dict) else None
        cand_need = cands[0].get("need_confirm") if cands else None
        cand_level = cands[0].get("level") if cands else None
    finally:
        st.close()
    out.append((
        "T11 候选真实为 need_confirm=true（_judge_pair 非 exact 分支）",
        cand_need is True and cand_level in ("structural", "weak"),
        "level=%s need_confirm=%s" % (cand_level, cand_need),
    ))
    out.append((
        "T11 auto_adopt.need_confirm is True，adopted=true，仍按 P 执行（runs.path/tool_calls）",
        adopt.get("adopted") is True and adopt.get("need_confirm") is True
        and adopt.get("path") == [ids[1]]
        and json.loads(run.get("path") or "[]") == [ids[1]]
        and [c["node_id"] for c in calls] == [ids[1]],
        "adopt=%s path=%s calls=%s" % (
            brief(adopt), json.loads(run.get("path") or "[]") if run else None,
            [c["node_id"] for c in calls]),
    ))
    return out


def t11b_source_b_multi_node():
    """T11b 只有来源 B 的多节点 approved auto_path 草稿 → 回 fallback multi_node_unsupported。"""
    out = []
    db, ids, box = new_ws("t11b")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        for nid in (ids[1], ids[2]):
            st.conn.execute("UPDATE nodes SET tool='safe_read_file', status='active' WHERE id=?",
                            (nid,))
        st.conn.commit()
        draft_id, fp_sha, anchor = seed_path(db, ids, box, ids[2], [ids[1], ids[2]])
        res = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
        adopt = adopt_of(res)
        run = run_row(db, res["run_id"])
        reuse = (res.get("before") or {}).get("reuse") or {}
        cands = reuse.get("candidates") if isinstance(reuse, dict) else None
        fb = events_of(db, "auto_learn_fallback")
    finally:
        st.close()
    out.append((
        "T11b 来源 B 多节点草稿不被静默跳过：回 fallback reason=multi_node_unsupported，回原路径 [node_id]",
        res.get("ok") == 1 and adopt.get("adopted") is not True
        and adopt.get("reason") == "multi_node_unsupported"
        and json.loads(run.get("path") or "[]") == [ids[0]]
        and (cands is None or cands == []),
        "adopt=%s cands=%s" % (brief(adopt), brief(cands)),
    ))
    out.append((
        "T11b auto_learn_fallback 事件带 reason=multi_node_unsupported",
        len(fb) >= 1 and fb[-1]["_detail"].get("reason") == "multi_node_unsupported",
        "events=%s" % brief([e["_detail"] for e in fb[-2:]]),
    ))
    return out


def _seed_source_a_run(st, card, nid, run_id_path, created_at):
    """来源 A 夹具：一条带卡成功 run + 锚点草稿（kind=anchor_only，不命中来源 B）。"""
    rid = st.log_run("只读任务：sample.txt", list(run_id_path), [], 0, 0.0, 1)
    st.link_task_card_run(card, rid)
    st.add_run_step(rid, 1, node_ids=list(run_id_path), output_summary="ok",
                    validation="success")
    st.set_run_outcome(rid, "success", "fact", duration_ms=1, corrections=0)
    st.conn.execute("UPDATE runs SET created_at=? WHERE id=?", (float(created_at), rid))
    did = st.add_draft("来源A锚点", "t", "b", "safe_read_file", json.dumps({
        "kind": "anchor_only", "path": list(run_id_path),
        "run_id": rid, "step_id": 1, "task_card_id": card}, ensure_ascii=False), sim=1.0)
    st.conn.execute(
        "UPDATE drafts SET status='approved', action='auto_learn_promoted',"
        " node_id=?, decided_at=? WHERE id=?", (int(run_id_path[0]), time.time(), did))
    st.conn.commit()
    return rid, did


def t12_cross_source_order():
    """T20–T23 跨来源 A+B 统一选序：score 降序 → 各自时间字段降序 → id 降序。"""
    out = []
    # T20 score 不同：B(1.0) 胜 A(0.7058...)，即使 A 的 created_at 更晚
    db, ids, box = new_ws("t12a")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        st.set_path_reuse(True)
        st.set_node_creation(True)
        base = time.time() - 1000
        for nid in (ids[1], ids[2]):
            st.conn.execute("UPDATE nodes SET tool='safe_read_file', status='active' WHERE id=?",
                            (nid,))
        st.conn.commit()
        card = st.create_task_card(goal="只读任务：sample.txt 读取第一行")
        st.attach_task_fingerprint(card, objects=[], env={}, preconditions=[],
                                   redlines=[], inputs=[], outputs=[])
        _fp = json.loads(st.conn.execute("SELECT fingerprint FROM task_cards WHERE id=?",
                                          (card,)).fetchone()["fingerprint"])
        _fp["goal"] = "只读任务：sample.txt 读取"
        st.conn.execute("UPDATE task_cards SET goal=?, fingerprint=? WHERE id=?",
                        ("只读任务：sample.txt", json.dumps(_fp, ensure_ascii=False,
                                                            sort_keys=True,
                                                            separators=(",", ":")), card))
        st.conn.commit()
        ra, _da = _seed_source_a_run(st, card, ids[1], [ids[1]], base + 500)
        db_id, fp_sha, _a = seed_path(db, ids, box, ids[2], [ids[2]], goal="只读任务：sample.txt", decided_at=base + 100)
        res = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
        adopt = adopt_of(res)
        reuse = (res.get("before") or {}).get("reuse") or {}
        cands = reuse.get("candidates") if isinstance(reuse, dict) else None
    finally:
        st.close()
    out.append((
        "T20 跨来源 score 不同：A(0.705882) 与 B(1.0) 同池，B 胜（source=approved_draft, path=[ids[2]]）",
        adopt.get("adopted") is True and adopt.get("source") == "approved_draft"
        and adopt.get("path") == [ids[2]] and adopt.get("source_draft_id") == db_id
        and isinstance(cands, list) and len(cands) >= 1,
        "adopt=%s cands=%d" % (brief(adopt), len(cands) if isinstance(cands, list) else -1),
    ))

    # T21 score 相同、时间不同：A 的 runs.created_at 更晚 → A 胜
    db, ids, box = new_ws("t12b")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        st.set_path_reuse(True)
        st.set_node_creation(True)
        base = time.time() - 1000
        for nid in (ids[1], ids[2]):
            st.conn.execute("UPDATE nodes SET tool='safe_read_file', status='active' WHERE id=?",
                            (nid,))
        st.conn.commit()
        card = st.create_task_card(goal="只读任务：sample.txt 读取第一行")
        st.attach_task_fingerprint(card, objects=[], env={}, preconditions=[],
                                   redlines=[], inputs=[], outputs=[])
        _fp = json.loads(st.conn.execute("SELECT fingerprint FROM task_cards WHERE id=?",
                                          (card,)).fetchone()["fingerprint"])
        _fp["goal"] = "只读任务：sample.txt 读取"
        st.conn.execute("UPDATE task_cards SET goal=?, fingerprint=? WHERE id=?",
                        ("只读任务：sample.txt", json.dumps(_fp, ensure_ascii=False,
                                                            sort_keys=True,
                                                            separators=(",", ":")), card))
        st.conn.commit()
        ra, _da = _seed_source_a_run(st, card, ids[1], [ids[1]], base + 500)
        db_id, fp_sha, _a = seed_path(db, ids, box, ids[2], [ids[2]], goal="只读任务：sample.txt 读取", decided_at=base + 100)
        res = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
        adopt = adopt_of(res)
    finally:
        st.close()
    out.append((
        "T21 跨来源 score 相同（0.705882 对 0.705882）：按各自时间字段，A 的 runs.created_at 更晚 → A 胜",
        adopt.get("adopted") is True and adopt.get("source") == "find_similar_paths"
        and adopt.get("path") == [ids[1]] and adopt.get("source_run_id") == ra,
        "adopt=%s ra=%s db=%s" % (brief(adopt), ra, db_id),
    ))

    # T22 score 相同、时间相同 → id 降序：B 的 draft.id 更大 → B 胜
    db, ids, box = new_ws("t12c")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        st.set_path_reuse(True)
        st.set_node_creation(True)
        base = time.time() - 1000
        for nid in (ids[1], ids[2]):
            st.conn.execute("UPDATE nodes SET tool='safe_read_file', status='active' WHERE id=?",
                            (nid,))
        st.conn.commit()
        card = st.create_task_card(goal="只读任务：sample.txt 读取第一行")
        st.attach_task_fingerprint(card, objects=[], env={}, preconditions=[],
                                   redlines=[], inputs=[], outputs=[])
        _fp = json.loads(st.conn.execute("SELECT fingerprint FROM task_cards WHERE id=?",
                                          (card,)).fetchone()["fingerprint"])
        _fp["goal"] = "只读任务：sample.txt 读取"
        st.conn.execute("UPDATE task_cards SET goal=?, fingerprint=? WHERE id=?",
                        ("只读任务：sample.txt", json.dumps(_fp, ensure_ascii=False,
                                                            sort_keys=True,
                                                            separators=(",", ":")), card))
        st.conn.commit()
        ra, _da = _seed_source_a_run(st, card, ids[1], [ids[1]], base + 300)
        db_id, fp_sha, _a = seed_path(db, ids, box, ids[2], [ids[2]], goal="只读任务：sample.txt", decided_at=base + 300)
        res = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
        adopt = adopt_of(res)
    finally:
        st.close()
    out.append((
        "T22 跨来源 score 相同、时间相同 → 按 id 降序：B 的 draft.id 更大 → B 胜",
        adopt.get("adopted") is True and adopt.get("source") == "approved_draft"
        and adopt.get("source_draft_id") == db_id and adopt.get("path") == [ids[2]],
        "adopt=%s ra=%s db=%s" % (brief(adopt), ra, db_id),
    ))

    # T23 score 相同、时间不同：B 的 decided_at 更晚 → B 胜（A 的 run_id 更大也不影响）
    db, ids, box = new_ws("t12d")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        st.set_path_reuse(True)
        st.set_node_creation(True)
        base = time.time() - 1000
        for nid in (ids[1], ids[2]):
            st.conn.execute("UPDATE nodes SET tool='safe_read_file', status='active' WHERE id=?",
                            (nid,))
        st.conn.commit()
        card = st.create_task_card(goal="只读任务：sample.txt 读取第一行")
        st.attach_task_fingerprint(card, objects=[], env={}, preconditions=[],
                                   redlines=[], inputs=[], outputs=[])
        _fp = json.loads(st.conn.execute("SELECT fingerprint FROM task_cards WHERE id=?",
                                          (card,)).fetchone()["fingerprint"])
        _fp["goal"] = "只读任务：sample.txt 读取"
        st.conn.execute("UPDATE task_cards SET goal=?, fingerprint=? WHERE id=?",
                        ("只读任务：sample.txt", json.dumps(_fp, ensure_ascii=False,
                                                            sort_keys=True,
                                                            separators=(",", ":")), card))
        st.conn.commit()
        ra, _da = _seed_source_a_run(st, card, ids[1], [ids[1]], base + 100)
        db_id, fp_sha, _a = seed_path(db, ids, box, ids[2], [ids[2]], goal="只读任务：sample.txt", decided_at=base + 500)
        res = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
        adopt = adopt_of(res)
    finally:
        st.close()
    out.append((
        "T23 跨来源 score 相同：B 的 drafts.decided_at 更晚 → B 胜（不因 A 优先/run_id 更大而选 A）",
        adopt.get("adopted") is True and adopt.get("source") == "approved_draft"
        and adopt.get("source_draft_id") == db_id and adopt.get("path") == [ids[2]],
        "adopt=%s ra=%s db=%s" % (brief(adopt), ra, db_id),
    ))
    return out


def t4_query_error():
    """T12 入口查询抛异常 → 回原路径，不抛出去。"""
    out = []
    db, ids, box = new_ws("t4")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        seed_path(db, ids, box, ids[2], [ids[1]])
        orig = st.find_similar_paths

        def boom(*a, **k):
            raise RuntimeError("simulated query failure")

        st.find_similar_paths = boom
        res = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
        adopt = adopt_of(res)
        run = run_row(db, res["run_id"])
        st.find_similar_paths = orig
    finally:
        st.close()
    out.append((
        "T12 入口查询抛异常 → 任务仍成功、回原路径 [node_id]、adopted=false",
        res.get("ok") == 1 and adopt.get("adopted") is not True
        and json.loads(run.get("path") or "[]") == [ids[0]],
        "adopt=%s path=%s" % (brief(adopt),
                              json.loads(run.get("path") or "[]") if run else None),
    ))
    return out


def t5_switch_off():
    """T13 总开关关 → 不查不采用（原行为）。"""
    out = []
    db, ids, box = new_ws("t5")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(False)
        seed_path(db, ids, box, ids[2], [ids[1]])
        res = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
        adopt = adopt_of(res)
        run = run_row(db, res["run_id"])
    finally:
        st.close()
    out.append((
        "T13 总开关关 → auto_adopt 不存在或 adopted=false，runs.path == [node_id]",
        res.get("ok") == 1 and adopt.get("adopted") is not True
        and json.loads(run.get("path") or "[]") == [ids[0]],
        "adopt=%s path=%s" % (brief(adopt),
                              json.loads(run.get("path") or "[]") if run else None),
    ))
    return out


def t6_source_b_only():
    """T14 独立测试：无普通 run 候选、仅 approved auto_path 草稿 → 来源 B 采用。"""
    out = []
    db, ids, box = new_ws("t6")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        draft_id, fp_sha, anchor = seed_path(db, ids, box, ids[2], [ids[1]])
        res = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
        adopt = adopt_of(res)
        run = run_row(db, res["run_id"])
        reuse = (res.get("before") or {}).get("reuse") or {}
        cands = reuse.get("candidates") if isinstance(reuse, dict) else None
    finally:
        st.close()
    out.append((
        "T14 来源 B 独立：find_similar_paths 无候选（candidates 为空），仍从 approved auto_path 草稿采用",
        res.get("ok") == 1 and adopt.get("adopted") is True
        and adopt.get("source") == "approved_draft"
        and adopt.get("path") == [ids[1]]
        and json.loads(run.get("path") or "[]") == [ids[1]]
        and (cands is None or cands == []),
        "adopt=%s cands=%s" % (brief(adopt), brief(cands)),
    ))
    return out


def t7_pending_draft():
    """T15 草稿未批准 → 来源 B 不采用。"""
    out = []
    db, ids, box = new_ws("t7")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        seed_path(db, ids, box, ids[2], [ids[1]], draft_status="pending")
        res = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
        adopt = adopt_of(res)
        run = run_row(db, res["run_id"])
    finally:
        st.close()
    out.append((
        "T15 来源 B 草稿未批准（status=pending）→ 不采用，回原路径 [node_id]",
        res.get("ok") == 1 and adopt.get("adopted") is not True
        and json.loads(run.get("path") or "[]") == [ids[0]],
        "adopt=%s path=%s" % (brief(adopt),
                              json.loads(run.get("path") or "[]") if run else None),
    ))
    return out


def t8_old_switch_on_total_off():
    """T16 回归：旧 path_reuse_enabled 开、总开关关 → 只建议不改执行（恢复 HEAD 行为）。"""
    out = []
    db, ids, box = new_ws("t8")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(False)
        st.set_path_reuse(True)
        st.set_node_creation(True)
        st.set_path_compress(True)
        st.set_attribution_shadow(True)
        card = st.create_task_card(goal="只读任务：sample.txt")
        made = st.attach_task_fingerprint(card, objects=[], env={}, preconditions=[],
                                          redlines=[], inputs=[], outputs=[])
        st.conn.execute("UPDATE nodes SET tool='safe_read_file', status='active' WHERE id=?",
                        (ids[1],))
        st.conn.commit()
        run_id = st.log_run("只读任务：sample.txt", [ids[1]], [], 0, 0.0, 1)
        st.link_task_card_run(card, run_id)
        st.add_run_step(run_id, 1, node_ids=[ids[1]], output_summary="ok",
                        validation="success")
        st.set_run_outcome(run_id, "success", "fact", duration_ms=1, corrections=0)
        did = st.add_draft("普通经验", "t", "b", "safe_read_file",
                           json.dumps({"kind": "auto_path_v1", "fp_sha": made["fp_sha"],
                                       "path": [ids[1]], "run_id": run_id, "step_id": 1,
                                       "task_card_id": card}, ensure_ascii=False), sim=1.0)
        st.conn.execute(
            "UPDATE drafts SET status='approved', action='auto_learn_promoted',"
            " node_id=?, decided_at=? WHERE id=?", (int(ids[1]), time.time(), did))
        st.conn.commit()
        res = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
        adopt = adopt_of(res)
        run = run_row(db, res["run_id"])
        reuse = (res.get("before") or {}).get("reuse") or {}
        cands = reuse.get("candidates") if isinstance(reuse, dict) else None
    finally:
        st.close()
    out.append((
        "T16 旧 path_reuse_enabled 开、总开关关 → auto_adopt 不启用（adopted 非 true），runs.path == [node_id]",
        res.get("ok") == 1 and adopt.get("adopted") is not True
        and json.loads(run.get("path") or "[]") == [ids[0]],
        "adopt=%s path=%s" % (brief(adopt),
                              json.loads(run.get("path") or "[]") if run else None),
    ))
    out.append((
        "T17 旧开关开、总开关关 → 仍只做建议（reuse 候选仍在，但不改执行）",
        isinstance(reuse, dict) and isinstance(cands, list) and len(cands) >= 1,
        "cands=%s" % brief(cands),
    ))
    return out


def t9_order_created_at():
    """T18 选序：评分相同 → 最近成功（runs.created_at 降序）→ run_id 降序。"""
    out = []
    db, ids, box = new_ws("t9")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        st.set_path_reuse(True)
        st.set_node_creation(True)
        card = st.create_task_card(goal="只读任务：sample.txt")
        made = st.attach_task_fingerprint(card, objects=[], env={}, preconditions=[],
                                          redlines=[], inputs=[], outputs=[])
        for nid in (ids[1], ids[2]):
            st.conn.execute("UPDATE nodes SET tool='safe_read_file', status='active' WHERE id=?",
                            (nid,))
        st.conn.commit()
        # 两条同指纹普通 run：run A 用 ids[1]（created_at 更晚），run B 用 ids[2]（run_id 更大但更早）
        base = time.time() - 1000
        r1 = st.log_run("只读任务：sample.txt", [ids[1]], [], 0, 0.0, 1)
        st.link_task_card_run(card, r1)
        st.add_run_step(r1, 1, node_ids=[ids[1]], output_summary="ok", validation="success")
        st.set_run_outcome(r1, "success", "fact", duration_ms=1, corrections=0)
        r2 = st.log_run("只读任务：sample.txt", [ids[2]], [], 0, 0.0, 1)
        st.link_task_card_run(card, r2)
        st.add_run_step(r2, 1, node_ids=[ids[2]], output_summary="ok", validation="success")
        st.set_run_outcome(r2, "success", "fact", duration_ms=1, corrections=0)
        # r1 更晚成功，r2 run_id 更大但更早
        st.conn.execute("UPDATE runs SET created_at=? WHERE id=?", (base + 500, r1))
        st.conn.execute("UPDATE runs SET created_at=? WHERE id=?", (base + 100, r2))
        for nid, rid in ((ids[1], r1), (ids[2], r2)):
            did = st.add_draft("来源A锚点", "t", "b", "safe_read_file", json.dumps({
                "kind": "anchor_only", "path": [nid],
                "run_id": rid, "step_id": 1, "task_card_id": card}, ensure_ascii=False), sim=1.0)
            st.conn.execute(
                "UPDATE drafts SET status='approved', action='auto_learn_promoted',"
                " node_id=?, decided_at=? WHERE id=?", (int(nid), time.time(), did))
        st.conn.commit()
        res = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
        adopt = adopt_of(res)
    finally:
        st.close()
    out.append((
        "T18 同分同指纹：按 runs.created_at 更晚的（r1, ids[1]）选，不是按 run_id 更大的 r2",
        adopt.get("adopted") is True and adopt.get("path") == [ids[1]]
        and adopt.get("source_run_id") == r1,
        "adopt=%s r1=%s r2=%s" % (brief(adopt), r1, r2),
    ))
    return out


def t10_order_decided_at():
    """T19 来源 B 选序：decided_at 降序 → drafts.id 降序。"""
    out = []
    db, ids, box = new_ws("t10")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        base = time.time() - 1000
        # 两条同指纹同路径草稿：d1 更早决定（id 更小），d2 更晚决定（id 更大）
        d1, fp_sha, anchor = seed_path(db, ids, box, ids[2], [ids[1]], decided_at=base + 100)
        d2, _fp, _a = seed_path(db, ids, box, ids[2], [ids[1]], decided_at=base + 500)
        res = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
        adopt = adopt_of(res)
    finally:
        st.close()
    out.append((
        "T19 来源 B 选序：decided_at 更晚的草稿（d2）被选",
        adopt.get("adopted") is True and adopt.get("source_draft_id") == d2,
        "adopt=%s d1=%s d2=%s" % (brief(adopt), d1, d2),
    ))
    return out


GROUPS = [t1_source_b, t1b_source_a, t2_fallbacks, t3_need_confirm, t4_query_error,
          t5_switch_off, t6_source_b_only, t7_pending_draft, t8_old_switch_on_total_off,
          t9_order_created_at, t10_order_decided_at, t11b_source_b_multi_node,
          t12_cross_source_order]


def main():
    for fn in GROUPS:
        try:
            results = fn()
        except Exception as exc:
            results = [("%s 执行异常" % fn.__name__, False,
                        "%s: %s" % (type(exc).__name__, str(exc)[:300]))]
        for name, ok, detail in results:
            check(name, ok, detail)
    print("通过 %d 项 / 失败 %d 项" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
