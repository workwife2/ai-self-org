#!/usr/bin/env python3
"""MCP SDK integration test. Run in the MCP virtual environment."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FW = ROOT / "01_框架"
if not (FW / "mcp_server.py").exists():
    FW = HERE
if str(FW) not in sys.path:
    sys.path.insert(0, str(FW))

try:
    from mcp import Client, StdioServerParameters
except ModuleNotFoundError:
    print(
        "MCP SDK 未安装。请使用 .venv-mcp 并执行："
        "python -m pip install -r requirements-mcp.lock.txt"
    )
    raise SystemExit(2)
import pheromone_engine as pe
import test_fixtures as fx


PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))


def call_result(result) -> tuple[bool, object]:
    return bool(getattr(result, "is_error", False)), getattr(
        result, "structured_content", None)


def params(db: Path, *flags: str) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=[str(FW / "mcp_server.py"), "--db", str(db), *flags],
        cwd=str(ROOT),
        encoding="utf-8",
        encoding_error_handler="strict",
    )


async def exercise_enabled(db: Path, node_id: int) -> dict:
    result: dict = {}
    async with Client(params(
            db, "--allow-context-read", "--allow-feedback",
            "--allow-file-read", "--seed", "7")) as client:
        listed = await client.list_tools()
        names = sorted(t.name for t in listed.tools)
        result["tools"] = names
        check("工具发现包含七个工具",
              names == sorted([
                  "knowledge_route", "knowledge_read", "record_feedback",
                  "record_task_outcome", "task_read_file", "get_run", "health",
              ]), str(names))
        try:
            missing_arg = await client.call_tool("knowledge_route", {})
            arg_error = bool(missing_arg.is_error)
        except Exception:
            arg_error = True
        check("缺少必填参数被拒绝", arg_error)

        try:
            unknown = await client.call_tool("unknown_tool", {})
            unknown_error = bool(unknown.is_error)
        except Exception:
            unknown_error = True
        check("未知工具被拒绝", unknown_error)

        is_error, health = call_result(await client.call_tool("health", {}))
        check("health 可调用", not is_error and health["integrity"] == "ok",
              str(health))
        check("health 权限正确", health["permissions"]["context_read"] is True
              and health["permissions"]["feedback"] is True
              and health["permissions"]["file_read"] is True, str(health))
        check("learning_write 未开启时报告为关闭",
              health["permissions"]["learning_write"] is False, str(health))

        is_error, routed = call_result(await client.call_tool(
            "knowledge_route", {"query": "文件整理", "k": 3}))
        check("knowledge_route 可调用",
              not is_error and routed["status"] == "matched", str(routed))
        run_id = routed["run_id"]
        ids = [x["node_id"] for x in routed["candidates"]]
        check("knowledge_route 返回候选", bool(ids), str(ids))

        is_error, read = call_result(await client.call_tool(
            "knowledge_read", {"run_id": run_id, "node_ids": ids[:1]}))
        check("knowledge_read 可调用", not is_error and bool(read["items"]),
              str(read)[:300])
        check("knowledge_read 返回正文", bool(read["items"][0]["body"]))

        # 未开 learning_write：裸 route run 的 outcome 仍是 unknown，
        # record_feedback 必须被 F2_FEEDBACK_OUTCOME_UNSETTLED 拒（红测语义）。
        is_error, feedback = call_result(await client.call_tool(
            "record_feedback",
            {"run_id": run_id, "score": 0.8, "used_ids": ids[:1],
             "source": "mcp"},
        ))
        check("未落定时 record_feedback 被 F2 拒绝", is_error, str(feedback)[:200])
        is_error, _ = call_result(await client.call_tool(
            "record_feedback",
            {"run_id": run_id, "score": 1.0, "used_ids": [999999],
             "source": "mcp"},
        ))
        check("反馈拒绝不在路径中的 used_id", is_error)

        is_error, _ = call_result(await client.call_tool(
            "knowledge_read", {"run_id": run_id, "node_ids": []}))
        check("空 node_ids 被拒绝", is_error)

        is_error, _ = call_result(await client.call_tool(
            "get_run", {"run_id": 999999}))
        check("不存在的 run 被拒绝", is_error)

        is_error, task = call_result(await client.call_tool(
            "task_read_file",
            {"relative_path": "sample.txt", "node_id": node_id, "max_bytes": 1024},
        ))
        check("task_read_file 真实执行成功",
              not is_error and task["status"] == "success", str(task))
        check("task_read_file 事件可回溯",
              task["event_id"] and task["run_id"] and task["call_id"], str(task))

        is_error, denied = call_result(await client.call_tool(
            "task_read_file",
            {"relative_path": "../outside.txt", "node_id": node_id,
             "max_bytes": 1024},
        ))
        check("越界请求记为 denied",
              not is_error and denied["status"] == "denied", str(denied))
        is_error, _ = call_result(await client.call_tool(
            "task_read_file",
            {"relative_path": "sample.txt", "node_id": node_id,
             "max_bytes": 10_000_001},
        ))
        check("超大读取上限被拒绝", is_error)

        is_error, trace = call_result(await client.call_tool(
            "get_run", {"run_id": task["run_id"]}))
        check("get_run 返回工具与事件",
              not is_error and trace["tool_calls"] and trace["events"], str(trace)[:300])
        steps = (trace or {}).get("steps") or []
        check("get_run 返回检查点轨迹",
              bool(steps) and all(s["step_index"] >= 1 for s in steps),
              str(steps)[:200])
        check("检查点绑定本次工具调用",
              any(task["call_id"] in json.loads(s["tool_call_ids"] or "[]")
                  for s in steps),
              str([s["tool_call_ids"] for s in steps]))
        result["task_run_id"] = task["run_id"]
        return result


async def exercise_learning_write(db: Path, node_id: int) -> None:
    """--allow-learning-write 打开后的真实闭环：落定→加权→撤销。"""
    async with Client(params(
            db, "--allow-context-read", "--allow-feedback",
            "--allow-learning-write", "--seed", "7")) as client:
        is_error, health = call_result(await client.call_tool("health", {}))
        check("learning_write 开启后报告为开启",
              not is_error and health["permissions"]["learning_write"] is True,
              str(health))

        is_error, routed = call_result(await client.call_tool(
            "knowledge_route", {"query": "文件整理", "k": 3}))
        check("学习链 knowledge_route 可调用",
              not is_error and routed["status"] == "matched", str(routed))
        run_id = routed["run_id"]
        ids = [x["node_id"] for x in routed["candidates"]]
        is_error, read = call_result(await client.call_tool(
            "knowledge_read", {"run_id": run_id, "node_ids": ids[:1]}))
        check("学习链 knowledge_read 可调用",
              not is_error and bool(read["items"]), str(read)[:200])

        is_error, _ = call_result(await client.call_tool(
            "record_task_outcome",
            {"run_id": run_id, "outcome": "success", "verified_by": "user",
             "evidence": "试点：用户确认任务完成", "used_ids": [999999]}))
        check("record_task_outcome 拒绝路径外 used_id", is_error)

        is_error, _ = call_result(await client.call_tool(
            "record_task_outcome",
            {"run_id": run_id, "outcome": "success", "verified_by": "user",
             "evidence": "", "used_ids": ids[:1]}))
        check("record_task_outcome 拒绝空 evidence", is_error)

        is_error, settled = call_result(await client.call_tool(
            "record_task_outcome",
            {"run_id": run_id, "outcome": "success", "verified_by": "user",
             "evidence": "试点：用户确认任务完成", "used_ids": ids[:1]}))
        check("record_task_outcome 落定成功",
              not is_error and settled["outcome"] == "success"
              and settled["feedback_applied"] is True, str(settled)[:300])
        before = settled["before_weights"]
        after = settled["after_weights"]
        bn = (before or {}).get("nodes") or {}
        an = (after or {}).get("nodes") or {}
        changed = [k for k in bn if k in an
                   and abs(float(an[k][0]) - float(bn[k][0])) > 1e-12]
        check("信息素权重确实变化", bool(bn) and bool(changed),
              f"{bn} -> {an}")
        check("落定留痕 event_ids", bool(settled["event_ids"]),
              str(settled["event_ids"]))

        is_error, trace = call_result(await client.call_tool(
            "get_run", {"run_id": run_id}))
        check("outcome 已落库可查",
              not is_error and trace["run"]["outcome"] == "success", str(trace)[:300])
        check("自动追加最终检查点",
              bool(trace["steps"])
              and trace["steps"][-1]["validation"] == "success",
              str(trace["steps"])[-200:])

        is_error, _ = call_result(await client.call_tool(
            "record_task_outcome",
            {"run_id": run_id, "outcome": "failed", "verified_by": "user",
             "evidence": "重复落定", "used_ids": ids[:1]}))
        check("同一 run 拒绝重复落定", is_error)


async def exercise_read_only(db: Path) -> None:
    async with Client(params(db)) as client:
        is_error, health = call_result(await client.call_tool("health", {}))
        check("默认 health 可调用", not is_error, str(health))
        check("默认 feedback 关闭",
              health["permissions"]["feedback"] is False, str(health))
        check("默认 file_read 关闭",
              health["permissions"]["file_read"] is False, str(health))
        check("默认 context_read 关闭",
              health["permissions"]["context_read"] is False, str(health))
        is_error, routed = call_result(await client.call_tool(
            "knowledge_route", {"query": "文件整理", "k": 1}))
        run_id = routed["run_id"]
        ids = [x["node_id"] for x in routed["candidates"]]
        is_error, payload = call_result(await client.call_tool(
            "knowledge_read", {"run_id": run_id, "node_ids": ids[:1]}))
        check("未授权正文读取返回错误", is_error, str(payload))
        is_error, payload = call_result(await client.call_tool(
            "record_feedback", {"run_id": 1, "score": 1.0, "used_ids": []}))
        check("未授权 feedback 返回错误", is_error, str(payload))
        is_error, payload = call_result(await client.call_tool(
            "task_read_file", {"relative_path": "x.txt", "node_id": 1}))
        check("未授权文件读取返回错误", is_error, str(payload))
        is_error, payload = call_result(await client.call_tool(
            "record_task_outcome",
            {"run_id": run_id, "outcome": "success", "verified_by": "user",
             "evidence": "未授权", "used_ids": ids[:1]}))
        check("未开启 learning_write 时 record_task_outcome 被拒",
              is_error, str(payload))


async def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="mcp_test_"))
    db = tmp / "workspace.db"
    ids = fx.build_sample_db(db, n_nodes=12)
    sandbox = tmp / "沙箱"
    sandbox.mkdir()
    (sandbox / "sample.txt").write_text(
        "MCP 真实读取\n第二行\n", encoding="utf-8")
    (tmp / "outside.txt").write_text("越界", encoding="utf-8")

    try:
        await exercise_enabled(db, ids[0])
        await exercise_learning_write(db, ids[0])
        await exercise_read_only(db)
    finally:
        print(f"\n临时工作区: {tmp}")
    print(f"通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：")
        for item in FAIL:
            print(f"  - {item}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
