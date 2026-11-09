#!/usr/bin/env python3
"""Use the real clean sample through MCP without modifying it."""
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SAMPLE = ROOT / "05_运行数据" / "clean_sample.db"
SERVER = ROOT / "01_框架" / "mcp_server.py"

try:
    from mcp import Client, StdioServerParameters
except ModuleNotFoundError:
    print("MCP SDK 未安装；请在 .venv-mcp 中安装 requirements-mcp.lock.txt")
    raise SystemExit(2)


PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def counts(path: Path) -> dict:
    conn = sqlite3.connect(str(path))
    try:
        return {
            "runs": conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
            "tool_calls": conn.execute("SELECT COUNT(*) FROM tool_calls").fetchone()[0],
            "events": conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],
        }
    finally:
        conn.close()


def payload(result):
    return getattr(result, "structured_content", None)


async def run() -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="mcp_real_"))
    db = tmp / "workspace.db"
    shutil.copyfile(SAMPLE, db)
    sandbox = tmp / "沙箱"
    sandbox.mkdir()
    (sandbox / "worked.txt").write_text(
        "这是一次真实的本地数据闭环测试。\n内容只保存在临时工作区。\n",
        encoding="utf-8",
    )
    source_hash = digest(SAMPLE)
    source_counts = counts(SAMPLE)
    workspace_before = counts(db)

    server = StdioServerParameters(
        command=sys.executable,
        args=[
            str(SERVER), "--db", str(db),
            "--allow-context-read", "--allow-feedback",
            "--allow-file-read", "--seed", "7",
        ],
        cwd=str(ROOT),
        encoding="utf-8",
        encoding_error_handler="strict",
    )
    async with Client(server) as client:
        route_result = await client.call_tool(
            "knowledge_route",
            {"query": "信息素参数 eta rho 基线", "k": 3},
        )
        routed = payload(route_result)
        check("真实样本路由成功",
              not route_result.is_error and routed["status"] == "matched",
              json.dumps(routed, ensure_ascii=False)[:400])
        ids = [x["node_id"] for x in routed["candidates"]]
        check("真实样本返回候选", bool(ids), str(ids))
        run_id = routed["run_id"]

        read_result = await client.call_tool(
            "knowledge_read",
            {"run_id": run_id, "node_ids": ids[:1], "max_chars": 1000},
        )
        read = payload(read_result)
        check("读取真实样本正文",
              not read_result.is_error and bool(read["items"][0]["body"]),
              json.dumps(read, ensure_ascii=False)[:400])

        feedback_result = await client.call_tool(
            "record_feedback",
            {"run_id": run_id, "score": 1.0, "used_ids": ids[:1],
             "source": "mcp"},
        )
        check("写入本地反馈",
              not feedback_result.is_error
              and payload(feedback_result)["ok"] is True,
              str(payload(feedback_result)))

        task_result = await client.call_tool(
            "task_read_file",
            {"relative_path": "worked.txt", "node_id": ids[0],
             "max_bytes": 4096},
        )
        task = payload(task_result)
        check("真实本地文件任务成功",
              not task_result.is_error and task["status"] == "success",
              json.dumps(task, ensure_ascii=False))

        trace_result = await client.call_tool(
            "get_run", {"run_id": task["run_id"]})
        trace = payload(trace_result)
        check("任务可回溯",
              not trace_result.is_error and bool(trace["tool_calls"])
              and bool(trace["events"]),
              json.dumps(trace, ensure_ascii=False)[:400])

        health_result = await client.call_tool("health", {})
        health = payload(health_result)
        check("闭环后数据库完整", health["integrity"] == "ok", str(health))

    after_counts = counts(db)
    check("工作库产生运行记录",
          after_counts["runs"] > workspace_before["runs"], str(after_counts))
    check("工作库产生工具调用",
          after_counts["tool_calls"] > workspace_before["tool_calls"],
          str(after_counts))
    check("工作库产生事件",
          after_counts["events"] > workspace_before["events"], str(after_counts))
    check("原始干净样本未被修改",
          digest(SAMPLE) == source_hash and counts(SAMPLE) == source_counts,
          f"hash={source_hash[:12]}")

    report = {
        "workspace": str(db),
        "source_sample": str(SAMPLE),
        "source_hash": source_hash,
        "source_counts": source_counts,
        "workspace_counts_before": workspace_before,
        "workspace_counts_after": after_counts,
        "route": routed,
        "read_items": len(read["items"]),
        "task": task,
        "checks": {"pass": len(PASS), "fail": len(FAIL)},
    }
    print("\nREPORT=" + json.dumps(report, ensure_ascii=False))
    return report


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except Exception as exc:
        print(f"FAIL | MCP 真实数据闭环异常: {type(exc).__name__}: {exc}")
        raise
    raise SystemExit(0 if not FAIL else 1)
