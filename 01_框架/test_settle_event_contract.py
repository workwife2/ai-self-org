# -*- coding: utf-8 -*-
"""G1-P0-02 回填接线契约：settle 必须与事件写入同生共死。

旧行为（红）：
  settle 只 UPDATE tool_calls，不写 events；events 无 call_id；UPDATE 先 commit，
  随后若写事件失败，工具状态已落库，两者不一致；回填真失败时退出码为 1。

新契约（绿）：
  1. 回填成功 → events 恰增 1 行，kind=tool_settled，权重 0（加权归 feedback_auto）
  2. 新事件 call_id = 该 call，run_id/node_id 与 tool_calls 逐位一致
  3. 事件写入抛错 → tool_calls 原样不动（同一事务，整体回滚）
  4. 回填一条真实失败（ok=0）退出码为 0；只有入参非法才返回 2
  5. schema_version=7，events 有 call_id 列；旧事件迁移后 call_id 为 NULL
  6. 已回填的 call 仍拒绝重复回填，数据不被覆盖

用法：python test_settle_event_contract.py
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


def fresh(tmp, name):
    return m.Store(os.path.join(tmp, name))


def make_run(st, n=3):
    ids = [st.add_node(f"节点{i}", f"触发{i}", body=f"正文{i}") for i in range(n)]
    rid = st.log_run("测试查询", ids, [0.5, 0.4, 0.3][:n], n, 0.0, False)
    return ids, rid


def settle(st, call, ok, detail):
    """调 Store 层方法；不存在时如实记失败，不抛到顶层。"""
    fn = getattr(st, "settle_tool_call", None)
    if fn is None:
        raise AttributeError("Store.settle_tool_call 不存在")
    return fn(call, ok, detail)


def main():
    tmp = tempfile.mkdtemp(prefix="g1_")
    try:
        # ---- A: 回填成功必须留下可回溯的事件 ----
        st = fresh(tmp, "ok.db")
        ids, rid = make_run(st)
        st.log_tool_call(rid, ids[0], "read_file", False, "read_file", status="pending")
        call = st.conn.execute("SELECT MAX(id) c FROM tool_calls").fetchone()["c"]
        before = len(st.list_events())
        try:
            settle(st, call, 1, "读到 120 行，含三处 TODO")
            err = ""
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
        after = len(st.list_events())
        check("A1 回填后事件恰增 1 行", after - before == 1, f"delta={after - before} err={err}")

        ev = [e for e in st.list_events() if e["kind"] == "tool_settled"]
        check("A2 事件 kind=tool_settled", len(ev) == 1, f"n={len(ev)}")
        if ev:
            e = ev[0]
            check("A3 事件 call_id 指回该 call", e.get("call_id") == call,
                  f"call_id={e.get('call_id')!r} 期望 {call}")
            row = st.conn.execute("SELECT run_id, node_id FROM tool_calls WHERE id=?",
                                  (call,)).fetchone()
            check("A4 run_id/node_id 与 tool_calls 一致",
                  e["run_id"] == row["run_id"] and e["node_id"] == row["node_id"],
                  f"事件({e['run_id']},{e['node_id']}) 工具({row['run_id']},{row['node_id']})")
            check("A5 事件权重 0（加权归 feedback_auto，不得重复计权）",
                  abs(e["weight"]) < 1e-12, f"weight={e['weight']}")
        check("A6 回填不改权重表（节点信息素仍为初值）",
              all(abs(n["pheromone"] - 1.0) < 1e-12 for n in st.all_nodes()),
              "存在信息素已偏离 1.0 的节点")
        st.close()

        # ---- B: 写事件抛错 -> 工具状态必须原样不动 ----
        st = fresh(tmp, "rollback.db")
        ids, rid = make_run(st)
        st.log_tool_call(rid, ids[1], "safe_run", False, "safe_run", status="pending")
        call = st.conn.execute("SELECT MAX(id) c FROM tool_calls").fetchone()["c"]
        real_add = m.Store.add_event
        m.Store.add_event = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("模拟写事件失败"))
        raised = ""
        try:
            settle(st, call, 1, "不该落库")
        except Exception as e:  # noqa: BLE001
            raised = type(e).__name__
        finally:
            m.Store.add_event = real_add
        row = st.conn.execute("SELECT ok, status, detail FROM tool_calls WHERE id=?", (call,)).fetchone()
        check("B1 写事件失败时抛错可见", raised == "RuntimeError",
              f"raised={raised or '无（异常被吞）'}")
        check("B2 整体回滚：status 仍是 pending",
              row["status"] == "pending", f"status={row['status']!r}")
        check("B3 整体回滚：ok 仍为 0", row["ok"] == 0, f"ok={row['ok']}")
        check("B4 整体回滚后无残留事件", len(st.list_events()) == 0,
              f"events={len(st.list_events())}")
        st.close()

        # ---- C: 退出码语义 ----
        st = fresh(tmp, "cli.db")
        ids, rid = make_run(st)
        st.log_tool_call(rid, ids[0], "read_file", False, "read_file", status="pending")
        call = st.conn.execute("SELECT MAX(id) c FROM tool_calls").fetchone()["c"]
        st.close()
        path = os.path.join(tmp, "cli.db")
        rc_fail = m.main(["--db", path, "settle", "--call", str(call),
                          "--ok", "0", "--detail", "真实失败：文件不存在"])
        check("C1 回填一条真实失败，退出码为 0", rc_fail == 0, f"exit={rc_fail}")
        rc_dup = m.main(["--db", path, "settle", "--call", str(call),
                         "--ok", "1", "--detail", "重复回填"])
        check("C2 已回填的 call 拒绝重复回填（退出码 2）", rc_dup == 2, f"exit={rc_dup}")
        st = m.Store(path)
        row = st.conn.execute("SELECT detail FROM tool_calls WHERE id=?", (call,)).fetchone()
        check("C3 重复回填不覆盖原结果",
              "真实失败" in str(row["detail"]) and "重复回填" not in str(row["detail"]),
              f"detail={str(row['detail'])[:60]}")
        st.close()

        # ---- D: schema 与旧库迁移 ----
        st = fresh(tmp, "schema.db")
        cols = {r["name"] for r in st.conn.execute("PRAGMA table_info(events)").fetchall()}
        check("D1 events 有 call_id 列", "call_id" in cols, f"cols={sorted(cols)}")
        check("D2 schema_version 与代码常量一致",
              st.schema_version() == m.SCHEMA_VERSION, f"ver={st.schema_version()}")
        st.close()

        legacy = os.path.join(tmp, "legacy.db")
        con = sqlite3.connect(legacy)
        con.executescript(
            "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER,"
            " node_id INTEGER, kind TEXT NOT NULL, scope TEXT NOT NULL,"
            " weight REAL NOT NULL DEFAULT 0.0, detail TEXT NOT NULL DEFAULT '',"
            " created_at REAL NOT NULL);"
            "INSERT INTO events(run_id,node_id,kind,scope,weight,detail,created_at)"
            " VALUES (1,1,'tool_ok','implicit',1.0,'旧事件',0.0);"
            "PRAGMA user_version=5;")
        con.commit()
        con.close()
        st = m.Store(legacy)
        old = st.conn.execute("SELECT call_id FROM events WHERE kind='tool_ok'").fetchone()
        check("D3 旧事件迁移后 call_id 为 NULL（不伪造归因）",
              old is not None and old["call_id"] is None, f"call_id={old['call_id']!r}")
        check("D4 迁移后完整性检查仍为 ok", st.integrity_check() == "ok")
        check("D5 迁移后版本升到代码常量",
              st.schema_version() == m.SCHEMA_VERSION, f"ver={st.schema_version()}")
        st.close()
    finally:
        pass
    print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
