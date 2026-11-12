# -*- coding: utf-8 -*-
"""P2-02 检查点轨迹：run_steps 表 + add_run_step/list_run_steps + 结果一致性。

旧行为（红）：
  schema 9，没有 run_steps 表，无法复盘一次任务按什么顺序做了什么；
  检查点无处落库，工具调用成功被当成整个任务成功。

新契约（绿）：
  schema 10；run_steps 表，(run_id, step_index) 唯一；
  检查点按 step_index 排序，node_ids/tool_call_ids 必须属于该 run；
  validation 枚举合法，failed/partial 必须带 error，unknown 不自动成功；
  重复提交相同检查点幂等，不同内容拒绝覆盖；
  summary 超长截断，正文哨兵不进入摘要；
  结果未知时可追加检查点，结果落定后检查点不改变最终结果；
  unknown -> 最终结果至少 1 个检查点；
  CLI show --run 与 MCP get_run 返回有序 steps。

全部在临时库上跑，不碰个人主库。
"""
import asyncio
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import pheromone_engine as m  # noqa: E402

PASS, FAIL = [], []
CLEAN = os.path.join(ROOT, "05_运行数据", "clean_sample.db")
ENGINE = os.path.join(HERE, "pheromone_engine.py")
MCP_SERVER = os.path.join(HERE, "mcp_server.py")

SUMMARY_MAX = 200
BODY_SENTINEL = "P202_BODY_SENTINEL_4f7a"


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))


def raises(fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        return type(exc).__name__, str(exc)
    return None, ""


def new_run(st, query="夹具查询：日志排查"):
    return st.log_run(query, [1], [0.1], 1, 0.0, False)


def run_cli(args, cwd=HERE, timeout=300):
    p = subprocess.run([sys.executable, ENGINE] + args, cwd=cwd, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=timeout)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def call_mcp_get_run(db, run_id):
    """通过 MCP stdio 调 get_run，返回 (is_error, payload)；SDK 不可用返回 (True, None)。"""
    try:
        from mcp import Client, StdioServerParameters
    except ModuleNotFoundError:
        return True, None

    async def _run():
        server = StdioServerParameters(
            command=sys.executable, args=[MCP_SERVER, "--db", db],
            cwd=HERE, encoding="utf-8", encoding_error_handler="strict")
        async with Client(server) as client:
            result = await client.call_tool("get_run", {"run_id": run_id})
            return result.is_error, getattr(result, "structured_content", None)

    return asyncio.run(_run())


def main():
    tmp = tempfile.mkdtemp(prefix="run_steps_")
    try:
        db = os.path.join(tmp, "base.db")
        st = m.Store(db)
        add_run_step = getattr(st, "add_run_step", None)
        list_run_steps = getattr(st, "list_run_steps", None)
        api_ready = add_run_step is not None and list_run_steps is not None

        def api_missing(name):
            if api_ready:
                return False
            check(name, False, "add_run_step/list_run_steps 未实现")
            return True

        def expect_error(name, exc_type, fn):
            if api_missing(name):
                return
            kind, _ = raises(fn)
            check(name, kind == exc_type, kind or "未抛异常")

        # 1 schema 9 -> 10
        check("1 schema 版本升到 10", st.schema_version() == 10,
              f"v={st.schema_version()}")

        # 2 新库有 run_steps 表
        tables = {r["name"] for r in st.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        check("2 新库有 run_steps 表", "run_steps" in tables,
              "无 run_steps 表" if "run_steps" not in tables else "有")

        # 3 旧库迁移保留数据并升到 10
        db9 = os.path.join(tmp, "v9.db")
        st9 = m.Store(db9)
        old_id = st9.log_run("旧库查询：接口联调", [1, 2], [0.3, 0.2], 2, 0.0, False)
        old_row = st9.get_run(old_id)
        st9.close()
        stm = m.Store(db9)
        mig_row = stm.get_run(old_id)
        t_after = {r["name"] for r in stm.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        check("3 旧库迁移保留数据并升到 10",
              stm.schema_version() == 10 and "run_steps" in t_after
              and mig_row["query"] == old_row["query"] and mig_row["path"] == old_row["path"],
              f"v={stm.schema_version()} 表={'有' if 'run_steps' in t_after else '无'}")
        stm.close()

        # 4 检查点按 step_index 排序
        if not api_missing("4 检查点按 step_index 排序"):
            rid4 = new_run(st)
            add_run_step(rid4, 2, input_summary="第二步", validation="unknown")
            add_run_step(rid4, 1, input_summary="第一步", validation="unknown")
            idx = [s["step_index"] for s in list_run_steps(rid4)]
            check("4 检查点按 step_index 排序", idx == [1, 2], str(idx))

        # 5 同一 run 的 step_index 唯一（DB UNIQUE 约束）
        if not api_missing("5 同一 run 的 step_index 唯一"):
            rid5 = new_run(st)
            add_run_step(rid5, 1, validation="unknown")
            try:
                st.conn.execute(
                    "INSERT INTO run_steps(run_id, step_index, validation, created_at)"
                    " VALUES (?,?,?,?)", (rid5, 1, "unknown", time.time()))
                st.conn.commit()
                check("5 同一 run 的 step_index 唯一", False, "UNIQUE 约束未生效")
            except sqlite3.IntegrityError:
                check("5 同一 run 的 step_index 唯一", True, "UNIQUE 约束生效")

        # 6 run 不存在时拒绝
        expect_error("6 run 不存在时拒绝", "LookupError",
                     lambda: add_run_step(999999, 1, validation="unknown"))

        # 7 node_ids 不属于该 run 时拒绝
        expect_error("7 node_ids 不属于该 run 时拒绝", "ValueError",
                     lambda: add_run_step(new_run(st), 1, node_ids=[999], validation="unknown"))

        # 8 tool_call_ids 不属于该 run 时拒绝
        if not api_missing("8 tool_call_ids 不属于该 run 时拒绝"):
            rid8 = new_run(st)
            call_id = st.log_tool_call(rid8, 1, "tool", False, "详情", "pending")
            rid8b = new_run(st)
            kind, _ = raises(lambda: add_run_step(rid8b, 1, tool_call_ids=[call_id], validation="unknown"))
            check("8 tool_call_ids 不属于该 run 时拒绝", kind == "ValueError", kind or "未抛异常")

        # 9 validation 枚举非法时拒绝
        expect_error("9 validation 枚举非法时拒绝", "ValueError",
                     lambda: add_run_step(new_run(st), 1, validation="weird"))

        # 10 failed 步骤没有 error 时拒绝
        expect_error("10 failed 步骤没有 error 时拒绝", "ValueError",
                     lambda: add_run_step(new_run(st), 1, validation="failed", error=""))

        # 11 unknown 步骤不自动成功
        if not api_missing("11 unknown 步骤不自动成功"):
            rid11 = new_run(st)
            add_run_step(rid11, 1, validation="unknown")
            r11 = st.get_run(rid11)
            check("11 unknown 步骤不自动成功", r11.get("outcome") == "unknown",
                  f"outcome={r11.get('outcome')}")

        # 12 重复提交完全相同的检查点幂等
        if not api_missing("12 重复提交完全相同的检查点幂等"):
            rid12 = new_run(st)
            a = add_run_step(rid12, 1, input_summary="读文档", validation="unknown")
            b = add_run_step(rid12, 1, input_summary="读文档", validation="unknown")
            n = st.conn.execute("SELECT COUNT(*) FROM run_steps WHERE run_id=?", (rid12,)).fetchone()[0]
            check("12 重复提交完全相同的检查点幂等", a == b and n == 1, f"a={a} b={b} n={n}")

        # 13 同一个 step_index 提交不同内容时拒绝覆盖
        if not api_missing("13 同一个 step_index 提交不同内容时拒绝覆盖"):
            rid13 = new_run(st)
            add_run_step(rid13, 1, input_summary="A", validation="unknown")
            kind, _ = raises(lambda: add_run_step(rid13, 1, input_summary="B", validation="unknown"))
            n = st.conn.execute("SELECT COUNT(*) FROM run_steps WHERE run_id=?", (rid13,)).fetchone()[0]
            check("13 同一个 step_index 提交不同内容时拒绝覆盖", kind == "ValueError" and n == 1,
                  f"kind={kind} n={n}")

        # 14 summary 超长时明确截断
        if not api_missing("14 summary 超长时明确截断"):
            rid14 = new_run(st)
            long_sum = "步" * 500
            add_run_step(rid14, 1, input_summary=long_sum, validation="unknown")
            row = st.conn.execute(
                "SELECT input_summary FROM run_steps WHERE run_id=? AND step_index=1",
                (rid14,)).fetchone()
            check("14 summary 超长时明确截断", row is not None
                  and row["input_summary"] == long_sum[:SUMMARY_MAX],
                  f"len={len(row['input_summary']) if row else '-'}")

        # 15 正文哨兵不能自动进入输入/输出摘要
        if not api_missing("15 正文哨兵不能自动进入输入/输出摘要"):
            node_id = st.add_node("含正文哨兵节点", "触发器", body="正文全文" + BODY_SENTINEL + "更多正文", tool="")
            rid15 = st.log_run("查询哨兵", [node_id], [0.5], 1, 0.0, False)
            add_run_step(rid15, 1, node_ids=[node_id], validation="unknown")
            row = st.conn.execute(
                "SELECT input_summary, output_summary FROM run_steps WHERE run_id=? AND step_index=1",
                (rid15,)).fetchone()
            clean = row is not None and BODY_SENTINEL not in (row["input_summary"] or "") \
                and BODY_SENTINEL not in (row["output_summary"] or "")
            check("15 正文哨兵不能自动进入输入/输出摘要", clean,
                  f"in={row['input_summary'] if row else '-'}")

        # 16 结果未知时检查点仍可追加
        if not api_missing("16 结果未知时检查点仍可追加"):
            rid16 = new_run(st)
            add_run_step(rid16, 1, validation="unknown")
            add_run_step(rid16, 2, validation="failed", error="某步失败")
            n = st.conn.execute("SELECT COUNT(*) FROM run_steps WHERE run_id=?", (rid16,)).fetchone()[0]
            check("16 结果未知时检查点仍可追加", n == 2, f"n={n}")

        # 17 结果落定后新检查点不得改变最终结果
        if not api_missing("17 结果落定后新检查点不得改变最终结果"):
            rid17 = new_run(st)
            add_run_step(rid17, 1, validation="success")
            st.set_run_outcome(rid17, "success", "user")
            add_run_step(rid17, 2, validation="failed", error="后续又失败")
            r17 = st.get_run(rid17)
            check("17 结果落定后新检查点不得改变最终结果", r17.get("outcome") == "success",
                  f"outcome={r17.get('outcome')}")

        # 18 CLI show 能显示步骤
        db_cli = os.path.join(tmp, "cli.db")
        st_cli = m.Store(db_cli)
        rid18 = st_cli.log_run("CLI 展示查询", [1], [0.5], 1, 0.0, False)
        cli_add = getattr(st_cli, "add_run_step", None)
        if cli_add is not None:
            cli_add(rid18, 1, input_summary="读取文档", validation="success")
            cli_add(rid18, 2, input_summary="执行脚本", validation="failed", error="超时")
        st_cli.close()
        code, out = run_cli(["--db", db_cli, "show", "--run", str(rid18)])
        check("18 CLI show 能显示步骤", code == 0 and "检查点" in out,
              f"exit={code} out={out.strip()[:120]}")

        # 19 MCP get_run 返回 steps
        db_mcp = os.path.join(tmp, "mcp.db")
        st_mcp = m.Store(db_mcp)
        rid19 = st_mcp.log_run("MCP 步骤查询", [1], [0.5], 1, 0.0, False)
        mcp_add = getattr(st_mcp, "add_run_step", None)
        if mcp_add is not None:
            mcp_add(rid19, 1, input_summary="读取", validation="success")
        st_mcp.close()
        is_err, payload = call_mcp_get_run(db_mcp, rid19)
        has_steps = (not is_err) and isinstance(payload, dict) and "steps" in payload
        keys = list(payload.keys()) if isinstance(payload, dict) else type(payload).__name__
        check("19 MCP get_run 返回 steps", has_steps, f"err={is_err} keys={keys}")

        # 20 clean sample 迁移后仍为 0 runs / 0 events / 0 tool_calls
        if not os.path.exists(CLEAN):
            check("20 clean sample 迁移后仍为 0 runs/0 events/0 tool_calls", False, f"缺少 {CLEAN}")
        else:
            db_clean = os.path.join(tmp, "clean_mig.db")
            shutil.copyfile(CLEAN, db_clean)
            st_clean = m.Store(db_clean)
            c = {}
            for t in ("runs", "events", "tool_calls"):
                c[t] = st_clean.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            st_clean.close()
            check("20 clean sample 迁移后仍为 0 runs/0 events/0 tool_calls",
                  c == {"runs": 0, "events": 0, "tool_calls": 0}, str(c))

    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
