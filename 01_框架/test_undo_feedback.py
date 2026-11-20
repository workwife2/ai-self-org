# -*- coding: utf-8 -*-
"""G1-P0-05 反馈可撤销：错反馈能精确回退，且全过程可审计。

约束：
  撤销 = 新增 undo 事件，不删原事件、不改 runs 以外的历史行；
  权重（节点信息素 + 边权 + 计数器）必须逐项回到反馈前；
  重复撤销幂等；中途异常整条事务回滚。

用法：python test_undo_feedback.py
"""
import json
import os
import subprocess
import sys
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import tempfile
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE = os.path.join(HERE, "pheromone_engine.py")
sys.path.insert(0, HERE)

import pheromone_engine as m  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))


def cli(db, *args):
    p = subprocess.run([sys.executable, ENGINE, "--db", db] + [str(a) for a in args],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=120)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def seed(st, n=3):
    ids = []
    for i in range(n):
        ids.append(st.add_node(f"节点{i}", f"关键词{i} 测试 路径", "", ""))
    return ids


def snap(st, ids):
    keep = ",".join("?" * len(ids))
    rows = st.conn.execute(
        f"SELECT id, pheromone, reward_sum, times_ok, times_bad FROM nodes"
        f" WHERE id IN ({keep}) ORDER BY id", ids).fetchall()
    nodes = {r["id"]: (r["pheromone"], r["reward_sum"], r["times_ok"], r["times_bad"])
             for r in rows}
    edges = {(r["src"], r["dst"]): r["weight"] for r in st.conn.execute(
        "SELECT src, dst, weight FROM edges").fetchall()}
    return nodes, edges


def make_run(st, path, q="测试查询"):
    rid = st.log_run(q, path, [1.0] * len(path), len(path), 0.25, 0, 1)
    st.add_run_step(rid, 1, node_ids=path)
    st.set_run_outcome(rid, "success", "user")
    return rid


def main():
    tmp = tempfile.mkdtemp(prefix="undo_")
    try:
        # ---- 1 API 存在 ----
        st = m.Store(os.path.join(tmp, "a.db"))
        eng = m.Engine(st)
        check("API：Engine.undo_feedback 存在", hasattr(eng, "undo_feedback"))

        ids = seed(st)
        rid = make_run(st, ids)
        before = snap(st, ids)
        eng.record_feedback(rid, 1.0, used_ids=ids, source="user")
        fed = snap(st, ids)
        check("前置：反馈确实改了权重", fed[0] != before[0],
              f"{[round(fed[0][i][0], 4) for i in ids]}")
        events_before = [e["id"] for e in st.list_events(rid)]

        # ---- 2 撤销：权重逐节点精确复原 ----
        r = eng.undo_feedback(rid)
        check("撤销：返回 ok", bool(r.get("ok")), f"{r}")
        after = snap(st, ids)
        check("撤销：节点信息素逐节点精确相等",
              all(after[0][i][0] == before[0][i][0] for i in ids),
              f"{[(before[0][i][0], after[0][i][0]) for i in ids]}")
        check("撤销：reward_sum / times_ok / times_bad 也复原",
              all(after[0][i][1:] == before[0][i][1:] for i in ids))
        check("撤销：边权逐条复原", after[1] == before[1],
              f"before={before[1]} after={after[1]}")

        # ---- 3 撤销写独立事件，原事件一条不删 ----
        evs = st.list_events(rid)
        kinds = [e["kind"] for e in evs]
        check("审计：写入独立 undo 事件", "undo" in kinds, f"{kinds}")
        check("审计：原事件一条没删", set(events_before) <= {e["id"] for e in evs})
        undo_ev = [e for e in evs if e["kind"] == "undo"][-1]
        det = json.loads(undo_ev["detail"])
        check("审计：undo 事件记得撤的是什么",
              det.get("cancelled_score") == 1.0 and det.get("restored_nodes") == len(ids),
              f"{det}")

        # ---- 4 重复撤销幂等 ----
        r2 = eng.undo_feedback(rid)
        after2 = snap(st, ids)
        check("幂等：第二次撤销仍返回 ok", bool(r2.get("ok")), f"{r2}")
        check("幂等：第二次撤销复用已有记录", bool(r2.get("already")), f"{r2}")
        check("幂等：权重不再变化", after2 == after)
        n_undo = len([e for e in st.list_events(rid) if e["kind"] == "undo"])
        check("幂等：不重复写 undo 事件", n_undo == 1, f"n={n_undo}")

        # ---- 5 撤销后 run 复位，可以重新反馈 ----
        run = st.get_run(rid)
        check("复位：fed 归 0", run["fed"] == 0, f"fed={run['fed']}")
        check("复位：score 清空", run["score"] is None, f"score={run['score']}")
        ok = eng.record_feedback(rid, 0.0, used_ids=ids, source="user")
        check("复位：可以重新喂正确反馈", ok is True)
        refed = snap(st, ids)
        check("复位：新反馈按负向生效",
              all(refed[0][i][0] < before[0][i][0] for i in ids),
              f"{[round(refed[0][i][0], 4) for i in ids]}")

        # ---- 6 边界：未反馈 / 不存在的 run ----
        rid_nf = make_run(st, ids, q="没喂过")
        rnf = eng.undo_feedback(rid_nf)
        check("边界：未反馈的 run 撤销返回 ok=False", rnf.get("ok") is False, f"{rnf}")
        check("边界：未反馈的 run 权重不动",
              snap(st, ids)[0][ids[0]][0] == refed[0][ids[0]][0])
        rnone = eng.undo_feedback(999999)
        check("边界：不存在的 run 撤销返回 ok=False", rnone.get("ok") is False, f"{rnone}")
        st.close()

        # ---- 7 只影响本 run 的节点 ----
        st7 = m.Store(os.path.join(tmp, "scope.db"))
        ids7 = seed(st7, 4)
        eng7 = m.Engine(st7)
        rid7 = make_run(st7, ids7)
        eng7.record_feedback(rid7, 1.0, used_ids=ids7, source="user")
        other = st7.add_node("旁观节点", "无关 内容", "", "")
        other_tau = st7.get_node(other)["pheromone"]
        eng7.undo_feedback(rid7)
        check("范围：路径外节点不受影响",
              st7.get_node(other)["pheromone"] == other_tau)
        st7.close()

        # ---- 8 中途异常整条事务回滚 ----
        st8 = m.Store(os.path.join(tmp, "txn.db"))
        ids8 = seed(st8, 2)
        eng8 = m.Engine(st8)
        rid8 = make_run(st8, ids8)
        eng8.record_feedback(rid8, 1.0, used_ids=ids8, source="user")
        dirty = snap(st8, ids8)
        with mock.patch.object(st8, "add_event", side_effect=RuntimeError("boom")):
            raised = False
            try:
                eng8.undo_feedback(rid8)
            except RuntimeError:
                raised = True
        check("回滚：异常向上抛出（不静默成功）", raised)
        check("回滚：权重保持反馈后的样子", snap(st8, ids8) == dirty)
        check("回滚：run 仍是已反馈", st8.get_run(rid8)["fed"] == 1)
        check("回滚：没留下 undo 事件",
              "undo" not in [e["kind"] for e in st8.list_events(rid8)])
        st8.close()

        # ---- 9 CLI ----
        db9 = os.path.join(tmp, "cli.db")
        st9 = m.Store(db9)
        ids9 = seed(st9, 2)
        st9.close()
        c0, o0 = cli(db9, "route", "测试 关键词")
        rid9 = 1
        st9b = m.Store(db9)
        p9 = json.loads(st9b.get_run(rid9)["path"])
        st9b.add_run_step(rid9, 1, node_ids=p9)
        st9b.set_run_outcome(rid9, "success", "user")
        st9b.close()
        c1, o1 = cli(db9, "feedback", "--run", rid9, "--score", "1.0", "--used", "all")
        check("CLI 前置：反馈成功", c1 == 0, o1.strip()[:80])
        c2, o2 = cli(db9, "undo-feedback", "--run", rid9)
        check("CLI：undo-feedback 退出码 0", c2 == 0, o2.strip()[:100])
        check("CLI：输出说明撤销了什么", "已撤销" in o2, o2.strip()[:100])
        c3, o3 = cli(db9, "undo-feedback", "--run", rid9)
        check("CLI：重复撤销退出码 0（幂等）", c3 == 0, o3.strip()[:100])
        c4, o4 = cli(db9, "undo-feedback", "--run", 999)
        check("CLI：不存在的 run 退出码 1", c4 == 1, o4.strip()[:100])
        c5, o5 = cli(db9, "events", "--run", rid9)
        check("CLI：events 能同时查到原始与 undo 事件",
              "undo" in o5 and c5 == 0, o5.strip()[:120])
        st9.close()
    finally:
        print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
        if FAIL:
            print("失败项：" + "；".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
