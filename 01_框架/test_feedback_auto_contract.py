# -*- coding: utf-8 -*-
"""G0-P0-01 隐式反馈契约：未结算的工具不得记为失败。

三种工具状态必须可区分：
  pending        —— 从未执行：记 tool_skipped，权重 0，不得算失败
  success ok=1   —— 真成功：记 tool_ok，权重为正
  failed  ok=0   —— 真失败：记 tool_fail，权重为负

另两条硬约束：
  证据不完整（仍存在 PENDING）时不得 mark_run_fed，否则真实反馈再也进不来
  返回的事件计数必须等于实际写入行数

用法：python test_feedback_auto_contract.py
"""
import os
import sqlite3
import sys
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import pheromone_engine as m  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))


def make_run(st, n=3, used=None):
    ids = [st.add_node(f"节点{i}", f"触发{i}", body=f"正文{i}") for i in range(n)]
    rid = st.log_run("测试查询", ids, [0.5, 0.4, 0.3][:n], n, 0.0, False)
    st.add_run_step(rid, 1, node_ids=ids)
    st.set_run_outcome(rid, "success", "user")
    if used is not None:
        st.mark_run_fed(rid, 0.0, "unspecified", used_ids=used)
        st.conn.execute("UPDATE runs SET fed=0 WHERE id=?", (rid,))
        st.conn.commit()
    return ids, rid


def events_of(st, rid):
    return [e for e in st.list_events() if e["run_id"] == rid]


def kinds(st, rid, kind):
    return [e for e in events_of(st, rid) if e["kind"] == kind]


def fresh(tmp, name):
    return m.Store(os.path.join(tmp, name))


def main():
    tmp = tempfile.mkdtemp(prefix="g0_")
    try:
        # ---- A: 全是 PENDING，不得算失败，也不得锁 run ----
        st = fresh(tmp, "pending.db")
        ids, rid = make_run(st)
        st.log_tool_call(rid, ids[0], "read_file", False, "read_file", status="pending")
        st.log_tool_call(rid, ids[1], "safe_run", False, "safe_run", status="pending")
        res = m.Engine(st).feedback_auto(rid)
        fails = kinds(st, rid, "tool_fail")
        skips = kinds(st, rid, "tool_skipped")
        check("A1 PENDING 不产生 tool_fail", len(fails) == 0,
              f"tool_fail={[(e['node_id'], e['weight']) for e in fails]}")
        check("A2 PENDING 记为 tool_skipped 且权重 0",
              len(skips) == 2 and all(abs(e["weight"]) < 1e-12 for e in skips),
              f"tool_skipped={[(e['node_id'], e['weight']) for e in skips]}")
        fed = st.get_run(rid)["fed"]
        check("A3 证据不足不锁 run(fed 仍为 0)", fed == 0, f"fed={fed}")
        human = m.Engine(st).record_feedback(rid, 1.0, used_all=True)
        check("A4 锁未被吃掉，人工反馈仍可进入", human is True)
        check("A5 返回值标明证据不足", res.get("locked") is False,
              f"locked={res.get('locked')!r}")
        st.close()

        # ---- B: 真实成功记正（回归保护）----
        st = fresh(tmp, "ok.db")
        ids, rid = make_run(st)
        st.log_tool_call(rid, ids[0], "read_file", True, "读到 120 行", status="success")
        m.Engine(st).feedback_auto(rid)
        oks = kinds(st, rid, "tool_ok")
        check("B1 真实成功记 tool_ok", len(oks) == 1,
              f"tool_ok={[(e['node_id'], e['weight']) for e in oks]}")
        check("B2 成功权重为正", all(e["weight"] > 0 for e in oks))
        check("B3 无 pending 时不得出现 tool_skipped", len(kinds(st, rid, "tool_skipped")) == 0)
        check("B4 无 pending 时不得出现 tool_fail", len(kinds(st, rid, "tool_fail")) == 0)
        st.close()

        # ---- C: 真实失败记负（回归保护）----
        st = fresh(tmp, "fail.db")
        ids, rid = make_run(st)
        st.log_tool_call(rid, ids[1], "safe_run", False, "退出码 1，报错", status="failed")
        m.Engine(st).feedback_auto(rid)
        fails = kinds(st, rid, "tool_fail")
        check("C1 真实失败记 tool_fail", len(fails) == 1,
              f"tool_fail={[(e['node_id'], e['weight']) for e in fails]}")
        check("C2 失败权重为负", all(e["weight"] < 0 for e in fails))
        check("C3 真实失败不得记成 tool_ok", len(kinds(st, rid, "tool_ok")) == 0)
        st.close()

        # ---- D: 混合三类同 run，只有真失败的算失败 ----
        st = fresh(tmp, "mixed.db")
        ids, rid = make_run(st)
        st.log_tool_call(rid, ids[0], "read_file", False, "read_file", status="pending")
        st.log_tool_call(rid, ids[1], "safe_run", True, "执行成功", status="success")
        st.log_tool_call(rid, ids[2], "shell", False, "退出码 2", status="failed")
        before = len(events_of(st, rid))
        res = m.Engine(st).feedback_auto(rid)
        after = len(events_of(st, rid))
        fails = kinds(st, rid, "tool_fail")
        check("D1 混合场景 tool_fail 只来自真失败的一条", len(fails) == 1,
              f"tool_fail={[(e['node_id'], e['weight']) for e in fails]}")
        check("D2 混合场景 tool_ok 一条", len(kinds(st, rid, "tool_ok")) == 1)
        check("D3 混合场景 tool_skipped 一条", len(kinds(st, rid, "tool_skipped")) == 1)
        check("D4 存在 pending 时不锁 run", st.get_run(rid)["fed"] == 0)
        check("D5 返回事件数与实际写入一致",
              res.get("events") == after - before,
              f"reported={res.get('events')} actual={after - before}")
        st.close()
    finally:
        pass
    print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
