# -*- coding: utf-8 -*-
"""P1-01 工具状态机契约：显式 status 字段替代 detail 文本前缀。

旧行为（红）：
  tool_calls 无 status 列；状态靠 detail 前缀（PENDING::/SETTLED::）隐含；
  ok 字段被塞进 "pending" 字符串；settle 检查 detail 前缀。

新契约（绿）：
  1. schema_version=7，tool_calls 有 status 列，默认 'pending'
  2. TOOL_STATUSES 六状态枚举：pending/running/success/failed/denied/expired
  3. log_tool_call 写 status，detail 纯审计文本，不带前缀
  4. settle 按 status 判断：仅 pending 可回填；回填后 status=success/failed，detail 不带前缀
  5. 旧库迁移：detail 前缀 -> status + 剥离前缀，幂等
  6. feedback_auto 的 _state 读 status（pending -> 证据不完整）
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


def main():
    tmp = tempfile.mkdtemp(prefix="p101_")

    # ---- A: schema 与常量 ----
    check("A1 schema_version == 12", m.SCHEMA_VERSION == 12, str(m.SCHEMA_VERSION))
    check("A2 TOOL_STATUSES 六状态",
          tuple(getattr(m, "TOOL_STATUSES", ())) ==
          ("pending", "running", "success", "failed", "denied", "expired"),
          str(getattr(m, "TOOL_STATUSES", None)))

    st = m.Store(os.path.join(tmp, "a.db"))
    cols = {r["name"] for r in st.conn.execute("PRAGMA table_info(tool_calls)").fetchall()}
    check("A3 tool_calls 有 status 列", "status" in cols, str(cols))
    check("A4 新库 schema_version 与常量一致",
          st.schema_version() == m.SCHEMA_VERSION, str(st.schema_version()))

    # ---- B: log_tool_call 写 status，detail 无前缀 ----
    nid = st.add_node("工具节点", "触发", body="正文")
    st.log_tool_call(None, nid, "read_file", False, "读文件需求", status="pending")
    row = st.conn.execute("SELECT * FROM tool_calls ORDER BY id DESC LIMIT 1").fetchone()
    check("B1 log 写 status=pending", row["status"] == "pending", str(row["status"]))
    check("B2 detail 无前缀", not str(row["detail"]).startswith("PENDING::"),
          str(row["detail"]))

    # ---- C: settle 按 status ----
    call = row["id"]
    st.settle_tool_call(call, 1, "读到 120 行")
    row2 = st.conn.execute("SELECT * FROM tool_calls WHERE id=?", (call,)).fetchone()
    check("C1 settle 后 status=success", row2["status"] == "success", str(row2["status"]))
    check("C2 settle 后 detail 无前缀", not str(row2["detail"]).startswith("SETTLED::"),
          str(row2["detail"]))
    try:
        st.settle_tool_call(call, 0, "重复回填")
        check("C3 已回填拒绝重复", False, "未抛 ValueError")
    except ValueError:
        check("C3 已回填拒绝重复", True)
    st.close()

    # ---- D: 旧库迁移 ----
    old_db = os.path.join(tmp, "old.db")
    conn = sqlite3.connect(old_db)
    conn.execute(
        "CREATE TABLE tool_calls (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " run_id INTEGER, node_id INTEGER NOT NULL, tool TEXT NOT NULL,"
        " ok INTEGER NOT NULL, detail TEXT, created_at REAL NOT NULL)")
    conn.execute(
        "INSERT INTO tool_calls(run_id,node_id,tool,ok,detail,created_at)"
        " VALUES (?,?,?,?,?,?)", (None, 1, "t_pending", 0, "PENDING::需求A", 1.0))
    conn.execute(
        "INSERT INTO tool_calls(run_id,node_id,tool,ok,detail,created_at)"
        " VALUES (?,?,?,?,?,?)", (None, 1, "t_ok", 1, "SETTLED::成功摘要", 1.0))
    conn.execute(
        "INSERT INTO tool_calls(run_id,node_id,tool,ok,detail,created_at)"
        " VALUES (?,?,?,?,?,?)", (None, 1, "t_fail", 0, "SETTLED::失败摘要", 1.0))
    conn.commit()
    conn.close()

    st2 = m.Store(old_db)
    rows = {r["tool"]: r for r in st2.conn.execute(
        "SELECT tool, ok, status, detail FROM tool_calls").fetchall()}
    check("D1 迁移 PENDING::->pending", rows["t_pending"]["status"] == "pending",
          str(rows["t_pending"]["status"]))
    check("D2 迁移 SETTLED::ok=1->success", rows["t_ok"]["status"] == "success",
          str(rows["t_ok"]["status"]))
    check("D3 迁移 SETTLED::ok=0->failed", rows["t_fail"]["status"] == "failed",
          str(rows["t_fail"]["status"]))
    check("D4 迁移剥离前缀",
          rows["t_pending"]["detail"] == "需求A" and rows["t_ok"]["detail"] == "成功摘要",
          f"{rows['t_pending']['detail']!r} / {rows['t_ok']['detail']!r}")
    st2.close()

    st3 = m.Store(old_db)
    rows3 = {r["tool"]: r["status"] for r in st3.conn.execute(
        "SELECT tool, status FROM tool_calls").fetchall()}
    check("D5 迁移幂等（重开 status 不变）",
          rows3["t_pending"] == "pending" and rows3["t_ok"] == "success",
          str(rows3))
    st3.close()

    # ---- E: denied / expired 终态必须显式且可与事件互相追溯 ----
    st4 = m.Store(os.path.join(tmp, "terminal.db"))
    nid4 = st4.add_node("终态节点", "终态测试", body="x")
    c_deny = st4.log_tool_call(None, nid4, "read_file", False,
                               "待权限判断", status="pending")
    deny = st4.deny_tool_call(c_deny, "路径越界")
    check("E1 denied 终态", st4.conn.execute(
        "SELECT status FROM tool_calls WHERE id=?", (c_deny,)).fetchone()[0]
        == "denied", str(deny))
    check("E2 denied 事件可回溯", st4.conn.execute(
        "SELECT call_id FROM events WHERE kind='tool_denied'").fetchone()[0]
        == c_deny)

    c_exp = st4.log_tool_call(None, nid4, "read_file", False,
                              "待执行", status="pending")
    st4.start_tool_call(c_exp)
    expired = st4.expire_tool_call(c_exp, "执行超时")
    check("E3 expired 终态", st4.conn.execute(
        "SELECT status FROM tool_calls WHERE id=?", (c_exp,)).fetchone()[0]
        == "expired", str(expired))
    check("E4 expired 事件可回溯", st4.conn.execute(
        "SELECT call_id FROM events WHERE kind='tool_expired'").fetchone()[0]
        == c_exp)
    st4.close()

    print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
