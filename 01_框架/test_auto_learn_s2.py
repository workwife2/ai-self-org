# -*- coding: utf-8 -*-
"""票 04 专项：出口 S2 冷启动候选 + 同身份记票 + 两票自动转正 + 复转复用节点。

A/B/C/E/F 走真实 task_runner.read_task 入口，总开关用 store.set_auto_learn(True) 开；
G1/G3 是底层夹具（store.log_run / add_run_step 造重复节点路径），不算真实入口验收。
本文件只覆盖出口 S2，不碰票 05 失败降权。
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
        return json.dumps(v, ensure_ascii=False, default=str)[:500]
    except Exception:
        return str(v)[:500]


def new_ws(name, n_nodes=6, files=("sample.txt", "other.txt")):
    d = Path(tempfile.mkdtemp(prefix="al_s2_")) / name
    d.mkdir(parents=True, exist_ok=True)
    db = d / "workspace.db"
    ids = fx.build_sample_db(db, n_nodes=n_nodes)
    box = d / "沙箱"
    box.mkdir(exist_ok=True)
    for fn in files:
        (box / fn).write_text("S2 样本第一行\n第二行\n", encoding="utf-8")
    return db, ids, box


def conn_of(db):
    c = sqlite3.connect(str(db))
    c.row_factory = sqlite3.Row
    return c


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


def drafts_of(db, kind="auto_path_v1"):
    c = conn_of(db)
    try:
        rows = c.execute("SELECT * FROM drafts ORDER BY id").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["_origin"] = json.loads(d.get("origin") or "{}")
            except (ValueError, TypeError):
                d["_origin"] = {}
            if kind is None or d["_origin"].get("kind") == kind:
                out.append(d)
        return out
    finally:
        c.close()


def node_count(db):
    c = conn_of(db)
    try:
        return int(c.execute("SELECT COUNT(*) FROM nodes").fetchone()[0])
    finally:
        c.close()


def run_row(db, run_id):
    c = conn_of(db)
    try:
        r = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return dict(r) if r else None
    finally:
        c.close()


def card_of_run(db, run_id):
    c = conn_of(db)
    try:
        r = c.execute("SELECT task_card_id FROM task_card_runs WHERE run_id=?",
                      (run_id,)).fetchone()
        return int(r["task_card_id"]) if r else None
    finally:
        c.close()


def make_reader(st, ids, box, node_id):
    st.conn.execute("UPDATE nodes SET tool='safe_read_file', status='active' WHERE id=?",
                    (node_id,))
    st.conn.commit()
    return lambda: tr.read_task(st, (box / "sample.txt").resolve(), node_id=node_id)


def support_events_for(db, draft_id):
    out = []
    for e in events_of(db, "candidate_support"):
        if e["_detail"].get("draft_id") == draft_id:
            out.append(e)
    return out


def t1_cold_start():
    """A：干净隔离库 + 总开关，第 1 次同类任务后出现 auto_path_v1 候选（1 票）。"""
    out = []
    db, ids, box = new_ws("t1")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        res = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
    finally:
        st.close()
    ds = drafts_of(db)
    d = ds[0] if ds else None
    origin = d["_origin"] if d else {}
    sup = support_events_for(db, d["id"]) if d else []
    out.append((
        "A1 第 1 次同类任务后 drafts 出现 1 条 origin.kind=auto_path_v1 候选（status=candidate）",
        res.get("ok") == 1 and len(ds) == 1 and d["status"] == "candidate",
        "drafts=%s" % brief([(x["id"], x["status"], x["_origin"]) for x in ds]),
    ))
    out.append((
        "A2 候选 origin.path == [ids[0]]（本次 run_steps 展开），fp_sha 非空，run_id/step_id/task_card_id 齐全",
        origin.get("path") == [ids[0]] and isinstance(origin.get("fp_sha"), str)
        and len(origin.get("fp_sha") or "") == 64
        and origin.get("run_id") == res.get("run_id")
        and isinstance(origin.get("step_id"), int)
        and origin.get("task_card_id") == card_of_run(db, res.get("run_id")),
        "origin=%s" % brief(origin),
    ))
    out.append((
        "A3 候选字段齐全：tool=safe_read_file、title/trigger/body 非空、proposed_by=auto_learn",
        d is not None and d["tool"] == "safe_read_file"
        and bool((d["title"] or "").strip()) and bool((d["trigger"] or "").strip())
        and bool((d["body"] or "").strip())
        and origin.get("proposed_by") == "auto_learn" and origin.get("actor") == "auto_learn"
        and origin.get("verified_by") == "tool" and bool(origin.get("evidence")),
        "draft=%s" % brief({k: d[k] for k in ("title", "trigger", "body", "tool")}) if d else "none",
    ))
    out.append((
        "A4 首票：candidate_support 事件 1 条，validation=success、evidence 非空、verified_by=tool",
        len(sup) == 1 and sup[0]["_detail"].get("validation") == "success"
        and bool(sup[0]["_detail"].get("evidence"))
        and sup[0]["_detail"].get("verified_by") == "tool",
        "supports=%s" % brief([x["_detail"] for x in sup]),
    ))
    out.append((
        "A5 只有 1 票不转正：无 auto_learn_promoted 事件、drafts.node_id 为空、无新节点",
        len(events_of(db, "auto_learn_promoted")) == 0
        and d is not None and d["node_id"] is None and node_count(db) == 6,
        "promoted=%d node_id=%s nodes=%d" % (
            len(events_of(db, "auto_learn_promoted")),
            d["node_id"] if d else None, node_count(db)),
    ))
    return out


def t2_two_cards_promote():
    """B：第 2 次同类任务（另一张任务卡）后自动转正，无手工 promote_candidate。"""
    out = []
    db, ids, box = new_ws("t2")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        r1 = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
        r2 = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
    finally:
        st.close()
    ds = drafts_of(db)
    d = ds[0] if ds else None
    sup = support_events_for(db, d["id"]) if d else []
    prom = events_of(db, "auto_learn_promoted")
    cards = {card_of_run(db, r1["run_id"]), card_of_run(db, r2["run_id"])}
    out.append((
        "B1 两张不同任务卡（不同 run）后，同一条候选（仍 1 条）自动转正：status=approved、node_id 非空",
        len(ds) == 1 and d is not None and d["status"] == "approved"
        and isinstance(d["node_id"], int) and len(cards) == 2,
        "drafts=%s cards=%s" % (brief([(x["id"], x["status"], x["node_id"]) for x in ds]), cards),
    ))
    node = None
    if d is not None and isinstance(d["node_id"], int):
        c = conn_of(db)
        try:
            rr = c.execute("SELECT id, status, tool FROM nodes WHERE id=?",
                           (d["node_id"],)).fetchone()
            node = dict(rr) if rr else None
        finally:
            c.close()
    out.append((
        "B2 转正按现有规则建新节点：nodes 行数 6→7，新节点 active、tool=safe_read_file",
        node is not None and node["status"] == "active" and node["tool"] == "safe_read_file"
        and node_count(db) == 7,
        "node=%s nodes=%d" % (brief(node), node_count(db)),
    ))
    out.append((
        "B3 写 auto_learn_promoted 事件 1 条：draft_id/node_id/run_ids(2)/task_card_ids(2)/supports=2/fp_sha/path/reused_node=false",
        len(prom) == 1 and d is not None
        and prom[0]["_detail"].get("draft_id") == d["id"]
        and prom[0]["_detail"].get("node_id") == d["node_id"]
        and sorted(prom[0]["_detail"].get("run_ids") or []) == sorted([r1["run_id"], r2["run_id"]])
        and sorted(prom[0]["_detail"].get("task_card_ids") or []) == sorted(cards)
        and prom[0]["_detail"].get("supports") == 2
        and prom[0]["_detail"].get("fp_sha") == d["_origin"].get("fp_sha")
        and prom[0]["_detail"].get("path") == [ids[0]]
        and prom[0]["_detail"].get("reused_node") is False,
        "prom=%s" % brief([x["_detail"] for x in prom]),
    ))
    out.append((
        "B4 两张卡各 1 票：candidate_support 共 2 条，run_id 不同",
        len(sup) == 2 and len({x["_detail"].get("run_id") for x in sup}) == 2,
        "supports=%s" % brief([x["_detail"] for x in sup]),
    ))
    out.append((
        "B5 成功回写事件 auto_learn_sample 存在（带 task_card_id/run_id/draft_id/node_id/supports/evidence）",
        any(e["_detail"].get("draft_id") == (d["id"] if d else None)
            and e["_detail"].get("run_id") == r2["run_id"]
            and e["_detail"].get("task_card_id") == card_of_run(db, r2["run_id"])
            and e["_detail"].get("node_id") == (d["node_id"] if d else None)
            and e["_detail"].get("supports") == 2
            and bool(e["_detail"].get("evidence"))
            for e in events_of(db, "auto_learn_sample")),
        "samples=%s" % brief([x["_detail"] for x in events_of(db, "auto_learn_sample")]),
    ))
    return out


def t3_same_card_no_second_vote():
    """C：同一张任务卡两次成功（不同 run）→ 只有 1 票，不转正。

    真实 read_task 每次都新建任务卡，跑不出"同卡第二次"；这里用底层夹具：
    两次 run 都挂同一张 task_card，再走出口接缝 _seam_after_feedback。
    """
    out = []
    db, ids, box = new_ws("t3")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        st.set_path_reuse(True)
        st.set_node_creation(True)
        card = st.create_task_card(goal="只读任务：sample.txt")
        st.attach_task_fingerprint(card, objects=[], env={}, preconditions=[],
                                   redlines=[], inputs=[], outputs=[])
        st.conn.execute("UPDATE nodes SET tool='safe_read_file', status='active' WHERE id=?",
                        (ids[0],))
        st.conn.commit()
        rids = []
        for _ in range(2):
            rid = st.log_run("只读任务：sample.txt", [ids[0]], [], 0, 0.0, 1)
            st.link_task_card_run(card, rid)
            st.add_run_step(rid, 1, node_ids=[ids[0]], output_summary="ok",
                            validation="success")
            st.set_run_outcome(rid, "success", "fact", duration_ms=1, corrections=0)
            st.conn.commit()
            tr._seam_after_feedback(st, rid, True, "ok")
            rids.append(rid)
        r1, r2 = {"run_id": rids[0]}, {"run_id": rids[1]}
        first_card = card
    finally:
        st.close()
    ds = drafts_of(db)
    d = ds[0] if ds else None
    sup = support_events_for(db, d["id"]) if d else []
    out.append((
        "C0 夹具：两次 run 挂同一张 task_card、run_id 不同",
        first_card is not None and card_of_run(db, r2["run_id"]) == first_card
        and card_of_run(db, r1["run_id"]) == first_card
        and r1["run_id"] != r2["run_id"],
        "card=%s runs=%s" % (first_card, [r1["run_id"], r2["run_id"]]),
    ))
    out.append((
        "C1 同 task_card 第 2 次成功不补票：candidate_support 仍 1 条，status 仍 candidate，无新节点",
        d is not None and len(sup) == 1 and d["status"] == "candidate"
        and d["node_id"] is None and node_count(db) == 6,
        "supports=%d status=%s nodes=%d" % (
            len(sup), d["status"] if d else None, node_count(db)),
    ))
    out.append((
        "C2 同 task_card 不转正：无 auto_learn_promoted 事件",
        len(events_of(db, "auto_learn_promoted")) == 0,
        "promoted=%d" % len(events_of(db, "auto_learn_promoted")),
    ))
    return out


def t4_switch_off():
    """D：总开关关 → 不建候选、不记票、不转正（原行为）。"""
    out = []
    db, ids, box = new_ws("t4")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(False)
        res = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
    finally:
        st.close()
    out.append((
        "D1 总开关关：任务成功但 drafts 无 auto_path_v1 候选、无 candidate_support、无 auto_learn_promoted",
        res.get("ok") == 1 and len(drafts_of(db)) == 0
        and len(events_of(db, "candidate_support")) == 0
        and len(events_of(db, "auto_learn_promoted")) == 0,
        "drafts=%d supports=%d promoted=%d" % (
            len(drafts_of(db)), len(events_of(db, "candidate_support")),
            len(events_of(db, "auto_learn_promoted"))),
    ))
    return out


def t5_failed_task():
    """E：任务失败 → 出口 S2 不建候选、不给票、不转正。"""
    out = []
    db, ids, box = new_ws("t5")
    (box / "bad.txt").write_bytes(b"\xff\xfe\x00bad")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        res = tr.read_task(st, (box / "bad.txt").resolve(), node_id=ids[0])
    finally:
        st.close()
    out.append((
        "E1 任务失败（非 UTF-8）：ok=0，drafts 无 auto_path_v1 候选、无 candidate_support、无 promoted",
        res.get("ok") == 0 and len(drafts_of(db)) == 0
        and len(events_of(db, "candidate_support")) == 0
        and len(events_of(db, "auto_learn_promoted")) == 0,
        "ok=%s drafts=%d supports=%d" % (
            res.get("ok"), len(drafts_of(db)), len(events_of(db, "candidate_support"))),
    ))
    return out


def t6_other_file_other_identity():
    """F：不同任务（other.txt）→ 不同 fp_sha，生成独立候选、互不加票。"""
    out = []
    db, ids, box = new_ws("t6")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        r1 = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
        r2 = tr.read_task(st, (box / "other.txt").resolve(), node_id=ids[0])
    finally:
        st.close()
    ds = drafts_of(db)
    fps = {d["_origin"].get("fp_sha") for d in ds}
    out.append((
        "F1 不同文件（不同 fp_sha）→ 两条独立候选，各 1 票，互不加票，均未转正",
        len(ds) == 2 and len(fps) == 2
        and all(d["status"] == "candidate" and d["node_id"] is None for d in ds)
        and all(len(support_events_for(db, d["id"])) == 1 for d in ds)
        and len(events_of(db, "auto_learn_promoted")) == 0,
        "drafts=%s" % brief([(d["id"], d["status"], d["_origin"].get("fp_sha")[:8],
                               len(support_events_for(db, d["id"]))) for d in ds]),
    ))
    return out


def t7_demoted_baseline():
    """E2：降级基线后同身份 candidate 才补票；基线前的旧票不计。"""
    out = []
    db, ids, box = new_ws("t7")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        r1 = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
    finally:
        st.close()
    ds = drafts_of(db)
    d = ds[0] if ds else None
    if d is None:
        return [("E2 前置：第 1 次任务应生成候选", False, "drafts=0")]
    c = conn_of(db)
    try:
        c.execute("UPDATE drafts SET status='candidate' WHERE id=?", (d["id"],))
        c.execute(
            "INSERT INTO events(run_id, node_id, call_id, kind, scope, weight, detail, created_at)"
            " VALUES (?, NULL, NULL, 'auto_learn_demoted', 'shadow', 0.0, ?, ?)",
            (r1["run_id"], json.dumps({"v": 1, "draft_id": d["id"],
                                       "reason": "test_baseline"}, ensure_ascii=False),
             time.time()))
        c.commit()
    finally:
        c.close()
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        r2 = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
    finally:
        st.close()
    sup = support_events_for(db, d["id"])
    d2 = drafts_of(db)[0]
    out.append((
        "E2 降级基线后的新任务卡补 1 票：candidate_support 2 条，status 仍 candidate（旧票不计、新票只 1 张卡）",
        len(sup) == 2 and d2["status"] == "candidate" and d2["node_id"] is None
        and len(events_of(db, "auto_learn_promoted")) == 0,
        "supports=%d status=%s promoted=%d" % (
            len(sup), d2["status"], len(events_of(db, "auto_learn_promoted"))),
    ))
    return out


def t8_g1_fixture():
    """G1（底层夹具，不算真实入口验收）：同 fp_sha 不同 origin.path → 两条独立候选、互不加票。"""
    out = []
    db, ids, box = new_ws("t8")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        st.set_path_reuse(True)
        st.set_node_creation(True)
        card = st.create_task_card(goal="只读任务：sample.txt")
        made = st.attach_task_fingerprint(card, objects=[], env={}, preconditions=[],
                                          redlines=[], inputs=[], outputs=[])
        fp_sha = made["fp_sha"]
        for nid in (ids[0], ids[1]):
            st.conn.execute("UPDATE nodes SET tool='safe_read_file', status='active' WHERE id=?",
                            (nid,))
        st.conn.commit()
        r1 = st.log_run("只读任务：sample.txt", [ids[0]], [], 0, 0.0, 1)
        st.link_task_card_run(card, r1)
        st.add_run_step(r1, 1, node_ids=[ids[0]], output_summary="ok", validation="success")
        st.set_run_outcome(r1, "success", "fact", duration_ms=1, corrections=0)
        r2 = st.log_run("只读任务：sample.txt", [ids[1]], [], 0, 0.0, 1)
        st.link_task_card_run(card, r2)
        st.add_run_step(r2, 1, node_ids=[ids[1]], output_summary="ok", validation="success")
        st.set_run_outcome(r2, "success", "fact", duration_ms=1, corrections=0)
        st.conn.commit()
        res1 = tr._seam_after_feedback(st, r1, True, "ok")
        res2 = tr._seam_after_feedback(st, r2, True, "ok")
    finally:
        st.close()
    ds = drafts_of(db)
    fps = {d["_origin"].get("fp_sha") for d in ds}
    paths = sorted(tuple(d["_origin"].get("path") or []) for d in ds)
    out.append((
        "G1 同 fp_sha 不同 path → 两条独立候选（path=[ids[0]] 与 [ids[1]]），各 1 票，互不加票",
        len(ds) == 2 and fps == {fp_sha} and paths == [(ids[0],), (ids[1],)]
        and all(len(support_events_for(db, d["id"])) == 1 for d in ds),
        "drafts=%s" % brief([(d["id"], d["_origin"].get("path"),
                               len(support_events_for(db, d["id"]))) for d in ds]),
    ))
    return out


def t9_g3_fixture():
    """G3（底层夹具，不算真实入口验收）：origin.path 按 step_index 展开，不去重不重排。"""
    out = []
    db, ids, box = new_ws("t9")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        st.set_path_reuse(True)
        st.set_node_creation(True)
        card = st.create_task_card(goal="只读任务：sample.txt")
        st.attach_task_fingerprint(card, objects=[], env={}, preconditions=[],
                                   redlines=[], inputs=[], outputs=[])
        for nid in (ids[0], ids[1]):
            st.conn.execute("UPDATE nodes SET tool='safe_read_file', status='active' WHERE id=?",
                            (nid,))
        st.conn.commit()
        r1 = st.log_run("只读任务：sample.txt", [ids[0], ids[1]], [], 0, 0.0, 1)
        st.link_task_card_run(card, r1)
        st.add_run_step(r1, 1, node_ids=[ids[1]], output_summary="ok", validation="success")
        st.add_run_step(r1, 2, node_ids=[ids[0]], output_summary="ok", validation="success")
        st.add_run_step(r1, 3, node_ids=[ids[1]], output_summary="ok", validation="success")
        st.set_run_outcome(r1, "success", "fact", duration_ms=1, corrections=0)
        st.conn.commit()
        tr._seam_after_feedback(st, r1, True, "ok")
    finally:
        st.close()
    ds = drafts_of(db)
    out.append((
        "G3 重复节点路径原样保留：step_index 展开 node_ids 得 [ids[1], ids[0], ids[1]]，不去重不重排",
        len(ds) == 1 and ds[0]["_origin"].get("path") == [ids[1], ids[0], ids[1]],
        "paths=%s" % brief([d["_origin"].get("path") for d in ds]),
    ))
    return out


GROUPS = [t1_cold_start, t2_two_cards_promote, t3_same_card_no_second_vote,
          t4_switch_off, t5_failed_task, t6_other_file_other_identity,
          t7_demoted_baseline, t8_g1_fixture, t9_g3_fixture]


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
