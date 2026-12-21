#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1-03 契约：业务执行入口真跑状态机，边界一律不伪装成功。

红（P1-02 结束时）：
  start_tool_call 只有测试调用，业务代码里没有调用点；
  clean_sample 仍是 0 runs / 0 events / 0 tool_calls；
  越界、空文件、超限、编码错、执行中断这些边界没有任何覆盖。

绿（本轮）：
  CLI `task read` -> task_runner -> pending -> running -> settled；
  每个边界要么留一条 failed 事件，要么在写库之前就被拒绝；
  事件 detail 只有字节数、行数、sha256 前 12 位，不含正文；
  请求被拒（越界/相对路径/节点不存在）库一行都不写。
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest.mock as mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import pheromone_engine as m  # noqa: E402
import task_runner as tr  # noqa: E402
import test_fixtures as fx  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))


def counts(db: Path) -> tuple:
    conn = sqlite3.connect(str(db))
    try:
        return tuple(conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                     for t in ("runs", "tool_calls", "events"))
    finally:
        conn.close()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="p103_"))
    db = tmp / "work.db"
    ids = fx.build_sample_db(db, n_nodes=5)
    node = ids[0]
    sandbox = tmp / "沙箱"
    sandbox.mkdir()
    sentinel = "P103_BODY_SENTINEL_9f2c"
    target = sandbox / "sample.txt"
    target.write_text("第一行\n第二行\n" + sentinel + "\n", encoding="utf-8")

    st = m.Store(str(db))

    # ---- 1. 成功路径：业务入口真的把三段状态机走完 --------------------
    base = counts(db)
    res = tr.read_task(st, target, node_id=node)
    check("成功路径 ok=1", res["ok"] == 1, str(res["detail"]))
    check("返回 run/call/node/event 四件套",
          all(res.get(k) for k in ("run_id", "call_id", "node_id", "event_id")))
    after = counts(db)
    # 引擎当前成功路径落 3 条事件：tool_settled + run_outcome + feedback_applied（权重生效留痕）
    check("success 时 events 恰增 3（工具回填 + 结果落定 + 权重生效）", after[2] - base[2] == 3,
          f"{base[2]} -> {after[2]}")
    _kinds = [r[0] for r in st.conn.execute("SELECT kind FROM events ORDER BY id")]
    check("成功路径三条事件 kind 与顺序正确",
          _kinds == ["tool_settled", "run_outcome", "feedback_applied"], str(_kinds))
    check("success 时 tool_calls 恰增 1", after[1] - base[1] == 1)
    row = st.conn.execute("SELECT status, ok FROM tool_calls WHERE id=?",
                          (res["call_id"],)).fetchone()
    check("call 终态 success", row["status"] == "success" and row["ok"] == 1)
    ev = st.conn.execute("SELECT * FROM events WHERE id=?", (res["event_id"],)).fetchone()
    check("事件 kind=tool_settled", ev["kind"] == "tool_settled", ev["kind"])
    check("事件可回溯 run/node/call",
          (ev["run_id"], ev["node_id"], ev["call_id"])
          == (res["run_id"], res["node_id"], res["call_id"]))
    check("detail 只记摘要不记正文",
          sentinel not in res["detail"] and sentinel not in ev["detail"])
    check("detail 带 sha256 前缀", "sha256=" in res["detail"])
    check("detail 带真实字节数", "字节" in res["detail"] and "行" in res["detail"])

    # 成功路径必须留下可复盘的检查点与落定结果
    steps1 = st.list_run_steps(res["run_id"])
    run1 = st.get_run(res["run_id"])
    check("成功路径落 1 个检查点", len(steps1) == 1, f"steps={len(steps1)}")
    check("成功路径落定 success/tool",
          (run1.get("outcome"), run1.get("verified_by")) == ("success", "tool"),
          f"outcome={run1.get('outcome')} by={run1.get('verified_by')}")
    check("检查点绑定本次 call 与节点",
          bool(steps1) and json.loads(steps1[0]["tool_call_ids"]) == [res["call_id"]]
          and json.loads(steps1[0]["node_ids"]) == [node],
          str(steps1[0]["tool_call_ids"]) if steps1 else "无检查点")

    # ---- 2. 目标合法但读不成：一律 failed，不伪装成功 -----------------
    missing = sandbox / "nope.txt"
    r = tr.read_task(st, missing, node_id=node)
    check("文件不存在 -> failed", r["ok"] == 0 and "不存在" in r["detail"], r["detail"])
    sf = st.list_run_steps(r["run_id"])
    rf = st.get_run(r["run_id"])
    check("失败路径也落 1 个 failed 检查点",
          len(sf) == 1 and sf[0]["validation"] == "failed" and bool(sf[0]["error"]),
          str(sf[:1]))
    check("失败路径落定 failed/tool",
          (rf.get("outcome"), rf.get("verified_by")) == ("failed", "tool"),
          f"outcome={rf.get('outcome')} by={rf.get('verified_by')}")

    empty = sandbox / "empty.txt"
    empty.write_bytes(b"")
    r = tr.read_task(st, empty, node_id=node)
    check("空文件 -> failed", r["ok"] == 0 and "空文件" in r["detail"], r["detail"])

    big = sandbox / "big.txt"
    big.write_text("a" * 4096, encoding="utf-8")
    r = tr.read_task(st, big, node_id=node, max_bytes=1024)
    check("超过上限 -> failed 且报字节数与上限",
          r["ok"] == 0 and "超过上限" in r["detail"] and "4096" in r["detail"],
          r["detail"])

    r = tr.read_task(st, sandbox, node_id=node)
    check("目录当文件 -> failed", r["ok"] == 0 and "目录" in r["detail"], r["detail"])

    gbk = sandbox / "gbk.txt"
    gbk.write_bytes("中文内容".encode("gbk"))
    r = tr.read_task(st, gbk, node_id=node)
    check("非 UTF-8 -> failed 不静默替换",
          r["ok"] == 0 and "UTF-8" in r["detail"], r["detail"])

    perm = sandbox / "perm.txt"
    perm.write_text("x", encoding="utf-8")

    def denied(self):
        raise PermissionError(13, "Access is denied")

    with mock.patch.object(Path, "read_bytes", denied):
        r = tr.read_task(st, perm, node_id=node)
    check("无权限 -> failed 且报无权限（打桩：Windows 造不出稳定权限场景）",
          r["ok"] == 0 and "无权限" in r["detail"], r["detail"])

    fail_ev = st.conn.execute(
        "SELECT count(*) FROM events WHERE call_id=?", (r["call_id"],)).fetchone()[0]
    check("失败也留一条事件，不是只改状态", fail_ev == 1)

    # ---- 3. 请求本身不合法：写库之前就拒绝，库一行不变 ----------------
    outside = tmp / "outside.txt"
    outside.write_text("越界文件", encoding="utf-8")
    before = counts(db)
    try:
        tr.resolve_target(str(outside), tr.default_roots(db))
        check("沙箱之外被拒", False)
    except tr.TaskRejected as exc:
        check("沙箱之外被拒", "越界" in str(exc), str(exc))
    check("越界拒绝不写库", counts(db) == before, f"{before} -> {counts(db)}")

    # MCP/API 请求入口必须把被拒绝的请求留成 denied，而不是静默丢弃
    denied = tr.read_task_request(
        st, str(outside), tr.default_roots(db), node_id=node)
    check("API 越界请求记录为 denied",
          denied.get("status") == "denied" and denied.get("ok") == 0,
          str(denied))
    dcall = st.conn.execute(
        "SELECT status FROM tool_calls WHERE id=?", (denied["call_id"],)).fetchone()
    check("denied 状态已落库", dcall["status"] == "denied", str(dcall["status"]))
    dev = st.conn.execute(
        "SELECT kind FROM events WHERE call_id=?", (denied["call_id"],)).fetchone()
    check("denied 有事件", dev["kind"] == "tool_denied", str(dev["kind"]))
    dsteps = st.list_run_steps(denied["run_id"])
    drun = st.get_run(denied["run_id"])
    check("denied 也落 failed 检查点",
          len(dsteps) == 1 and dsteps[0]["validation"] == "failed"
          and bool(dsteps[0]["error"]), str(dsteps[:1]))
    check("denied 落定 failed/tool",
          (drun.get("outcome"), drun.get("verified_by")) == ("failed", "tool"),
          f"outcome={drun.get('outcome')} by={drun.get('verified_by')}")

    try:
        tr.resolve_target("relative.txt", tr.default_roots(db))
        check("相对路径被拒", False)
    except tr.TaskRejected as exc:
        check("相对路径被拒", "绝对路径" in str(exc), str(exc))

    try:
        tr.resolve_target(str(sandbox / ".." / "outside.txt"), tr.default_roots(db))
        check(".. 绕不过越界检查", False)
    except tr.TaskRejected:
        check(".. 绕不过越界检查", True)

    try:
        tr.resolve_target(r"C:\Users\Public\Desktop", tr.default_roots(db))
        check("个人目录默认不可读", False)
    except tr.TaskRejected:
        check("个人目录默认不可读", True)

    try:
        before_missing_node = counts(db)
        tr.read_task(st, target, node_id=99999)
        check("节点不存在 -> 拒绝且不写库", False)
    except tr.TaskRejected:
        check("节点不存在 -> 拒绝且不写库", counts(db) == before_missing_node)

    # ---- 4. 状态机不变量：重复回填、乱序流转都要拒 -------------------
    try:
        st.settle_tool_call(res["call_id"], 1, "重复回填")
        check("重复回填被拒", False)
    except ValueError:
        check("重复回填被拒", True)

    try:
        st.start_tool_call(res["call_id"])
        check("success 不能再 start", False)
    except ValueError:
        check("success 不能再 start", True)

    # ---- 5. running 中断：如实收口为 failed，不丢记录 -----------------
    orphan = st.log_tool_call(res["run_id"], node, "safe_read_file", 0,
                              "模拟执行中进程被杀", status="pending")
    st.start_tool_call(orphan)
    st.conn.execute("UPDATE tool_calls SET created_at=? WHERE id=?",
                    (time.time() - 3600, orphan))
    st.conn.commit()
    recovered = tr.recover_stale(st, older_than=300)
    check("中断的 running 被收口", any(d["call_id"] == orphan for d in recovered))
    orow = st.conn.execute("SELECT status FROM tool_calls WHERE id=?", (orphan,)).fetchone()
    check("中断记录终态 expired", orow["status"] == "expired")
    oev = st.conn.execute("SELECT detail FROM events WHERE call_id=?", (orphan,)).fetchone()
    check("中断事件写明原因", "执行中断" in oev[0], oev[0])
    check("恢复不碰已 success 的记录",
          st.conn.execute("SELECT status FROM tool_calls WHERE id=?",
                          (res["call_id"],)).fetchone()["status"] == "success")
    run_after = st.get_run(res["run_id"])
    steps_after = st.list_run_steps(res["run_id"])
    check("中断收口追加 failed 检查点并绑定该 call",
          len(steps_after) == 2 and steps_after[-1]["validation"] == "failed"
          and orphan in json.loads(steps_after[-1]["tool_call_ids"]),
          f"steps={len(steps_after)}")
    check("中断收口不改已定结果",
          run_after.get("outcome") == "success", f"outcome={run_after.get('outcome')}")

    # ---- 6. CLI 契约：退出码与输出是给人看的证据 ---------------------
    py = sys.executable
    cli = str(HERE / "pheromone_engine.py")

    def run_cli(*argv):
        return subprocess.run([py, cli, "task", *argv, "--db", str(db)],
                              cwd=str(HERE), capture_output=True, text=True,
                              encoding="utf-8", errors="replace")

    p = run_cli("read", "--file", str(target), "--node", str(node))
    check("CLI read 成功退出码 0", p.returncode == 0, (p.stderr or "")[-160:])
    check("CLI read 输出 run/call/event", "event#" in p.stdout and "call#" in p.stdout)

    p = run_cli("read", "--file", str(outside), "--node", str(node))
    check("CLI 越界退出码 2", p.returncode == 2, str(p.returncode))
    check("CLI 越界明说库未改动", "库未改动" in p.stdout, p.stdout[-120:])

    p = run_cli("calls", "--call", str(res["call_id"]))
    check("CLI calls 能回溯到 tool_settled", p.returncode == 0 and "tool_settled" in p.stdout)
    check("CLI calls 打印 run 与 node", "run#" in p.stdout and "node#" in p.stdout)

    p = run_cli("recover", "--older-than", "999999")
    check("CLI recover 无中断时退出 0", p.returncode == 0)

    p = subprocess.run([py, cli, "check", "--db", str(db)], cwd=str(HERE),
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    check("check 明说六状态已实现", "pending/running/success/failed/denied/expired 已实现" in p.stdout,
          p.stdout[-200:])

    # ---- 7. 隔离：这条链路只动传进来的库 -----------------------------
    check("默认允许根只有库同级沙箱",
          [x.name for x in tr.default_roots(db)] == ["沙箱"])
    check("工作库完整性 ok", fx.integrity_ok(db) is True)

    st.close()
    print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
