# -*- coding: utf-8 -*-
"""票 05 专项：失败降权（四列更新保留 node_id）+ 旧票基线失效 + 降级后同身份两票复转。

全部走真实 task_runner.read_task 入口，总开关用 store.set_auto_learn(True) 开。
"""
from __future__ import annotations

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

import pheromone_engine as pe  # noqa: E402
import task_runner as tr  # noqa: E402
import test_fixtures as fx  # noqa: E402
import test_auto_learn_s2 as s2  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    ok = bool(cond)
    print(("PASS " if ok else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))
    (PASS if ok else FAIL).append(name)
    return ok


def brief(v):
    try:
        return json.dumps(v, ensure_ascii=False, default=str)[:600]
    except Exception:
        return str(v)[:600]


def new_ws(name):
    d = Path(tempfile.mkdtemp(prefix="al_s5_")) / name
    d.mkdir(parents=True, exist_ok=True)
    db = d / "workspace.db"
    ids = fx.build_sample_db(db, n_nodes=6)
    box = d / "沙箱"
    box.mkdir(exist_ok=True)
    (box / "sample.txt").write_text("S5 样本第一行\n第二行\n", encoding="utf-8")
    st = pe.Store(str(db))
    try:
        for nid in ids[:2]:
            st.conn.execute("UPDATE nodes SET tool='safe_read_file', status='active' WHERE id=?",
                            (nid,))
        st.conn.commit()
    finally:
        st.close()
    return db, ids, box


def promote_via_two_tasks(db, ids, box):
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        r1 = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
        r2 = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
    finally:
        st.close()
    return r1, r2


def read_node(st, ids, box, node_id):
    return tr.read_task(st, (box / "sample.txt").resolve(), node_id=node_id)


def t1_demote_on_adopted_failure():
    out = []
    db, ids, box = new_ws("t1")
    r1, r2 = promote_via_two_tasks(db, ids, box)
    ds = s2.drafts_of(db)
    d = ds[0] if ds else None
    if d is None or d["status"] != "approved":
        return [("F1 前置：两次成功任务后应有 1 条 approved 候选", False,
                 "drafts=%s" % brief([(x["id"], x["status"]) for x in ds]))]
    nid = d["node_id"]
    nodes_before = s2.node_count(db)
    sup_before = len(s2.support_events_for(db, d["id"]))
    (box / "sample.txt").write_bytes(b"\xff\xfe\x00bad")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        r3 = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
    finally:
        st.close()
    d2 = s2.drafts_of(db)[0]
    out.append((
        "F1 采用后失败 → drafts.status='candidate'、node_id 保持原值非 NULL、action/reason/decided_at 变了",
        r3.get("ok") == 0 and d2["status"] == "candidate" and d2["node_id"] == nid
        and d2["action"] == "demoted" and str(d2["reason"]).startswith("auto_learn_demoted")
        and d2["decided_at"] is not None,
        "status=%s node_id=%s action=%s reason=%s" % (
            d2["status"], d2["node_id"], d2["action"], d2["reason"]),
    ))
    out.append((
        "F2 nodes 行数与状态不变（不新建、不删、仍 active）",
        s2.node_count(db) == nodes_before and (st_node := pe.Store(str(db)).get_node(nid)) is not None
        and st_node["status"] == "active",
        "nodes=%d->%d" % (nodes_before, s2.node_count(db)),
    ))
    dem = s2.events_of(db, "auto_learn_demoted")
    out.append((
        "F3 写 auto_learn_demoted 事件 1 条：draft_id/run_id/node_id/fp_sha/path 齐全",
        len(dem) == 1 and dem[0]["_detail"].get("draft_id") == d2["id"]
        and dem[0]["_detail"].get("run_id") == r3.get("run_id")
        and dem[0]["_detail"].get("node_id") == nid
        and dem[0]["_detail"].get("fp_sha") == d2["_origin"].get("fp_sha")
        and dem[0]["_detail"].get("path") == [ids[0]],
        "demoted=%s" % brief([e["_detail"] for e in dem]),
    ))
    out.append((
        "F4 本次失败不加票：candidate_support 条数不变",
        len(s2.support_events_for(db, d2["id"])) == sup_before,
        "supports=%d->%d" % (sup_before, len(s2.support_events_for(db, d2["id"]))),
    ))
    return out


def t2_old_votes_invalid():
    out = []
    db, ids, box = new_ws("t2")
    r1, r2 = promote_via_two_tasks(db, ids, box)
    d = s2.drafts_of(db)[0]
    (box / "sample.txt").write_bytes(b"\xff\xfe\x00bad")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
    finally:
        st.close()
    (box / "sample.txt").write_text("S5 样本第一行\n第二行\n", encoding="utf-8")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        r3 = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
    finally:
        st.close()
    sup = tr._s2_supports(pe.Store(str(db)), d["id"])
    d2 = s2.drafts_of(db)[0]
    out.append((
        "F5 降级后仅 1 张新卡成功仍 candidate（旧票不算）：supports=1、无 auto_learn_promoted 新增",
        d2["status"] == "candidate" and sup["supports"] == 1 and sup["distinct_cards"] == 1
        and len(s2.events_of(db, "auto_learn_promoted")) == 1,
        "status=%s supports=%s cards=%s promoted=%d" % (
            d2["status"], sup["supports"], sup["distinct_cards"],
            len(s2.events_of(db, "auto_learn_promoted"))),
    ))
    return out


def t3_repromote_reuse_node():
    out = []
    db, ids, box = new_ws("t3")
    r1, r2 = promote_via_two_tasks(db, ids, box)
    d = s2.drafts_of(db)[0]
    nid = d["node_id"]
    nodes_before = s2.node_count(db)
    (box / "sample.txt").write_bytes(b"\xff\xfe\x00bad")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
    finally:
        st.close()
    (box / "sample.txt").write_text("S5 样本第一行\n第二行\n", encoding="utf-8")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
        tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
    finally:
        st.close()
    d2 = s2.drafts_of(db)[0]
    prom = s2.events_of(db, "auto_learn_promoted")
    out.append((
        "F6 第 2 张新卡成功 → 复转 approved，drafts.node_id 与降级前同一个、nodes 行数不增",
        d2["status"] == "approved" and d2["node_id"] == nid
        and s2.node_count(db) == nodes_before and len(prom) == 2
        and prom[-1]["_detail"].get("reused_node") is True
        and prom[-1]["_detail"].get("reused_node_id") == nid,
        "status=%s node_id=%s nodes=%d promoted=%d last=%s" % (
            d2["status"], d2["node_id"], s2.node_count(db), len(prom),
            brief(prom[-1]["_detail"]) if prom else ""),
    ))
    return out


def t4_other_path_other_identity():
    out = []
    db, ids, box = new_ws("t4")
    r1, r2 = promote_via_two_tasks(db, ids, box)
    d = s2.drafts_of(db)[0]
    (box / "sample.txt").write_bytes(b"\xff\xfe\x00bad")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
    finally:
        st.close()
    (box / "sample.txt").write_text("S5 样本第一行\n第二行\n", encoding="utf-8")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        for nid in (ids[1], ids[1]):
            st.conn.execute("UPDATE nodes SET tool='safe_read_file', status='active' WHERE id=?",
                            (nid,))
        st.conn.commit()
        tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[1])
        tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[1])
    finally:
        st.close()
    ds = s2.drafts_of(db)
    d0 = [x for x in ds if x["id"] == d["id"]][0]
    others = [x for x in ds if x["id"] != d["id"]]
    sup0 = tr._s2_supports(pe.Store(str(db)), d["id"])
    out.append((
        "F7 降级后同 fp_sha 不同路径成功 2 次 → 另建独立候选（path=[ids[1]]），该 draft 仍 candidate 且票数不增",
        d0["status"] == "candidate" and sup0["supports"] == 0
        and len(others) == 1 and others[0]["_origin"].get("path") == [ids[1]]
        and others[0]["_origin"].get("fp_sha") == d0["_origin"].get("fp_sha"),
        "d0=%s others=%s sup0=%s" % (
            brief((d0["id"], d0["status"])),
            brief([(x["id"], x["_origin"].get("path")) for x in others]),
            brief(sup0)),
    ))
    return out


def t5_no_adopt_no_demote():
    out = []
    db, ids, box = new_ws("t5")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        r1 = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
    finally:
        st.close()
    (box / "sample.txt").write_bytes(b"\xff\xfe\x00bad")
    st = pe.Store(str(db))
    try:
        st.set_auto_learn(True)
        r2 = tr.read_task(st, (box / "sample.txt").resolve(), node_id=ids[0])
    finally:
        st.close()
    out.append((
        "F8 没走 auto_adopt 的失败任务 → 不降级、不写 auto_learn_demoted、候选仍 candidate 且票数不变",
        r2.get("ok") == 0 and len(s2.events_of(db, "auto_learn_demoted")) == 0
        and s2.drafts_of(db)[0]["status"] == "candidate"
        and len(s2.support_events_for(db, s2.drafts_of(db)[0]["id"])) == 1,
        "demoted=%d status=%s" % (
            len(s2.events_of(db, "auto_learn_demoted")),
            s2.drafts_of(db)[0]["status"]),
    ))
    return out


GROUPS = [t1_demote_on_adopted_failure, t2_old_votes_invalid, t3_repromote_reuse_node,
          t4_other_path_other_identity, t5_no_adopt_no_demote]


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
