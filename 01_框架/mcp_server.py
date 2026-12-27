#!/usr/bin/env python3
"""MCP stdio adapter for the self-organizing knowledge router.

The core engine stays standard-library only. This adapter is the only module
that imports the official MCP SDK and is installed from requirements-mcp.txt.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import pheromone_engine as pe
import task_runner as tr
from switch_gate import SWITCH_KEYS, switch_on
from auto_learn import auto_learn_on, effective_learning_write

try:
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
except ModuleNotFoundError as exc:
    print(
        "MCP SDK 未安装。请使用独立虚拟环境执行："
        "python -m pip install -r requirements-mcp.lock.txt",
        file=sys.stderr,
    )
    raise SystemExit(2) from exc

try:
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass


def _fail(code: str, message: str) -> None:
    raise ToolError(f"{code}: {message}")


def _read_only_health(db_path: Path) -> dict[str, Any]:
    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        counts = {}
        for table in ("nodes", "edges", "runs", "tool_calls", "events"):
            counts[table] = int(
                conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            )
        return {"schema_version": version, "integrity": integrity, "counts": counts}
    finally:
        conn.close()


def _shadow_write_gate(db_path: Path, allow_learning_write: bool) -> dict[str, Any]:
    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT k, v FROM params").fetchall()
    except sqlite3.DatabaseError:
        rows = []
    finally:
        conn.close()
    values = {str(r["k"]): r["v"] for r in rows}
    auto_on = switch_on(values.get("auto_learn_enabled", 0.0))
    switches = {}
    for key in SWITCH_KEYS:
        raw = values.get(key)
        if raw is None:
            raw = pe.DEFAULT_PARAMS.get(key, 0.0)
        switches[key] = switch_on(raw) or auto_on
    any_on = any(switches.values())
    learning_write = bool(allow_learning_write) or auto_on
    return {
        "switches": switches,
        "any_switch_on": any_on,
        "auto_learn_enabled": auto_on,
        "learning_write": learning_write,
        "allowed": learning_write,
        "blocked": bool(any_on and not learning_write),
    }


def validate_workspace(db_path: Path) -> dict[str, Any]:
    if not db_path.exists():
        _fail("WORKSPACE_NOT_FOUND", f"数据库不存在：{db_path}")
    try:
        health = _read_only_health(db_path)
    except sqlite3.DatabaseError as exc:
        _fail("WORKSPACE_INVALID", str(exc))
    if health["schema_version"] != pe.SCHEMA_VERSION:
        _fail(
            "SCHEMA_MISMATCH",
            f"需要 schema {pe.SCHEMA_VERSION}，当前 {health['schema_version']}",
        )
    if health["integrity"] != "ok":
        _fail("INTEGRITY_FAILED", health["integrity"])
    return health


def _node_public(node: dict, score: float = 0.0,
                 evidence: dict | None = None) -> dict[str, Any]:
    return {
        "node_id": int(node["id"]),
        "title": node["title"],
        "score": round(float(score), 6),
        "tool": node.get("tool") or "",
        "evidence": evidence or {},
    }


def create_server(db_path: Path, *, allow_context_read: bool = False,
                  allow_feedback: bool = False,
                  allow_file_read: bool = False,
                  allow_learning_write: bool = False,
                  seed: int | None = None) -> MCPServer:
    db_path = db_path.resolve()
    validate_workspace(db_path)
    server = MCPServer(
        "self-organizing-skills",
        instructions=(
            "Use knowledge_route first. Read only selected node content with "
            "knowledge_read. Record feedback only with explicit used node ids. "
            "File access is limited to the workspace sandbox when enabled."
        ),
    )

    def store() -> pe.Store:
        return pe.Store(db_path)

    @server.tool(
        name="knowledge_route",
        description="Route a task to local knowledge nodes and return a run id.",
        structured_output=True,
    )
    def knowledge_route(query: str, k: int = 5) -> dict[str, Any]:
        if not query.strip():
            _fail("INVALID_QUERY", "query 不能为空")
        if k < 1 or k > 20:
            _fail("INVALID_K", "k 必须在 1..20")
        st = store()
        try:
            result = pe.Engine(st, seed=seed).route(query, k=k)
            run = st.get_run(result.run_id) if result.run_id else None
            evidence = {}
            if run:
                evidence = {
                    int(e["id"]): e
                    for e in json.loads(run.get("evidence") or "[]")
                }
            return {
                "run_id": result.run_id,
                "status": result.status,
                "cold": result.cold,
                "candidates": [
                    _node_public(n, score, evidence.get(int(n["id"])))
                    for n, score in zip(result.nodes, result.scores)
                ],
            }
        finally:
            st.close()

    @server.tool(
        name="knowledge_read",
        description="Read selected node bodies and source metadata for one run.",
        structured_output=True,
    )
    def knowledge_read(run_id: int, node_ids: list[int],
                       max_chars: int = 4000) -> dict[str, Any]:
        if not allow_context_read:
            _fail("PERMISSION_DENIED", "服务未启用正文读取权限")
        if not node_ids:
            _fail("INVALID_NODE_IDS", "node_ids 不能为空")
        if max_chars < 1 or max_chars > 20000:
            _fail("INVALID_MAX_CHARS", "max_chars 必须在 1..20000")
        st = store()
        try:
            run = st.get_run(run_id)
            if not run:
                _fail("RUN_NOT_FOUND", f"run#{run_id} 不存在")
            path = set(json.loads(run.get("path") or "[]"))
            selected = [int(x) for x in node_ids]
            outside = sorted(set(selected) - path)
            if outside:
                _fail("NODE_NOT_IN_RUN", f"节点不在该路径中：{outside}")
            items = []
            try:
                for nid in selected:
                    node = st.get_node(nid)
                    if not node or node["status"] != "active":
                        _fail("NODE_NOT_FOUND", f"节点 #{nid} 不可用")
                    body = node["body"] or ""
                    returned = body[:max_chars]
                    st.add_event(
                        run_id, nid, "context_read", pe.SCOPE_MCP, 0.0,
                        f"读取 {len(returned)}/{len(body)} 字", commit=False)
                    items.append({
                        "node_id": nid,
                        "title": node["title"],
                        "body": returned,
                        "truncated": len(body) > len(returned),
                        "source": {
                            "type": "local_database",
                            "node_version": int(node.get("version") or 1),
                            "created_at": node.get("created_at"),
                            "freshness": "unknown",
                        },
                    })
                st.conn.commit()
            except Exception:
                st.conn.rollback()
                raise
            return {"run_id": run_id, "items": items}
        finally:
            st.close()

    @server.tool(
        name="record_feedback",
        description="Record explicit feedback for nodes that were actually used.",
        structured_output=True,
    )
    def record_feedback(run_id: int, score: float, used_ids: list[int],
                        source: str = pe.SCOPE_MCP) -> dict[str, Any]:
        if not allow_feedback:
            print(f"[f2-reject] permission_denied source={source} run={run_id}",
                  file=sys.stderr)
            _fail("PERMISSION_DENIED", "服务未启用 feedback 权限")
        if source not in (pe.SCOPE_MCP, pe.SCOPE_USER, pe.SCOPE_TOOL):
            print(f"[f2-reject] invalid_source source={source} run={run_id}",
                  file=sys.stderr)
            _fail("INVALID_SOURCE", "只允许 mcp/user/tool")
        st = store()
        try:
            run = st.get_run(run_id)
            if not run:
                st.add_event(
                    None, None, "feedback_rejected", source, 0.0,
                    json.dumps({"v": 1, "score": score, "source": source,
                                "requested_run_id": run_id,
                                "reason": "run_not_found"},
                               ensure_ascii=False, separators=(",", ":")),
                    limit=2000)
                _fail("RUN_NOT_FOUND", f"run#{run_id} 不存在")
            path = {int(x) for x in json.loads(run.get("path") or "[]")}
            outside = sorted(set(int(x) for x in used_ids) - path)
            if outside:
                st.add_event(
                    run_id, None, "feedback_rejected", source, 0.0,
                    json.dumps({"v": 1, "score": score, "source": source,
                                "requested_run_id": run_id,
                                "reason": "node_not_in_run"},
                               ensure_ascii=False, separators=(",", ":")),
                    limit=2000)
                _fail("NODE_NOT_IN_RUN", f"used_ids 不在该路径中：{outside}")
            try:
                ok = pe.Engine(st).record_feedback(
                    run_id, score, used_ids=[int(x) for x in used_ids],
                    source=source, strict=True)
            except pe.FeedbackGuardError as exc:
                print(f"[f2-reject] {exc.code} run={run_id}", file=sys.stderr)
                _fail(exc.code, str(exc))
            if not ok:
                _fail("FEEDBACK_REJECTED", "run 不存在或已经反馈")
            return {"ok": True, "run_id": run_id,
                    "used_node_ids": sorted(int(x) for x in used_ids),
                    "score": float(score), "source": source}
        finally:
            st.close()

    @server.tool(
        name="record_task_outcome",
        description=(
            "Record the final outcome of a run and, for success/failed, apply "
            "pheromone feedback in one transaction. Requires --allow-learning-write."
        ),
        structured_output=True,
    )
    def record_task_outcome(run_id: int, outcome: str, verified_by: str,
                            evidence: str = "",
                            used_ids: list[int] | None = None,
                            duration_ms: int | None = None,
                            corrections: int | None = None) -> dict[str, Any]:
        st = store()
        try:
            if not effective_learning_write(st, allow_learning_write):
                _fail("PERMISSION_DENIED",
                      "服务未启用学习写入权限（--allow-learning-write）")
            try:
                return pe.Engine(st, seed=seed).record_task_outcome(
                    run_id, outcome, verified_by, evidence=evidence,
                    used_ids=used_ids, duration_ms=duration_ms,
                    corrections=corrections, source=pe.SCOPE_MCP)
            except LookupError as exc:
                _fail("RUN_NOT_FOUND", str(exc))
            except ValueError as exc:
                _fail("INVALID_ARGUMENT", str(exc))
            except pe.FeedbackGuardError as exc:
                _fail(exc.code, str(exc))
        finally:
            st.close()

    @server.tool(
        name="task_read_file",
        description="Read one UTF-8 file inside the workspace sandbox.",
        structured_output=True,
    )
    def task_read_file(relative_path: str, node_id: int,
                       max_bytes: int = tr.DEFAULT_MAX_BYTES) -> dict[str, Any]:
        if not allow_file_read:
            _fail("PERMISSION_DENIED", "服务未启用文件读取权限")
        if not relative_path or Path(relative_path).is_absolute():
            _fail("INVALID_PATH", "relative_path 必须是非空相对路径")
        if max_bytes < 1 or max_bytes > 10_000_000:
            _fail("INVALID_MAX_BYTES", "max_bytes 必须在 1..10000000")
        root = db_path.parent / "沙箱"
        raw = root / relative_path
        st = store()
        try:
            try:
                result = tr.read_task_request(
                    st, str(raw), [root], node_id=node_id, max_bytes=max_bytes,
                    learning_write=effective_learning_write(st, allow_learning_write))
            except tr.TaskRejected as exc:
                _fail("TASK_REJECTED", str(exc))
            return result
        finally:
            st.close()

    @server.tool(
        name="get_run",
        description="Return one run with its tool calls and event trace.",
        structured_output=True,
    )
    def get_run(run_id: int) -> dict[str, Any]:
        st = store()
        try:
            run = st.get_run(run_id)
            if not run:
                _fail("RUN_NOT_FOUND", f"run#{run_id} 不存在")
            calls = [
                dict(r) for r in st.conn.execute(
                    "SELECT id, node_id, tool, ok, status, detail, created_at"
                    " FROM tool_calls WHERE run_id=? ORDER BY id", (run_id,))
            ]
            events = st.list_events(run_id)
            steps = st.list_run_steps(run_id)
            return {
                "run": {
                    "id": run["id"],
                    "query": run["query"],
                    "status": run.get("status"),
                    "path": json.loads(run.get("path") or "[]"),
                    "scores": json.loads(run.get("scores") or "[]"),
                    "fed": bool(run.get("fed")),
                    "feedback_scope": run.get("feedback_scope") or "",
                    "used_ids": json.loads(run.get("used_ids") or "[]"),
                    "outcome": run.get("outcome"),
                    "verified_by": run.get("verified_by"),
                    "duration_ms": run.get("duration_ms"),
                    "corrections": run.get("corrections"),
                    "created_at": run.get("created_at"),
                },
                "tool_calls": calls,
                "events": events,
                "steps": steps,
            }
        finally:
            st.close()

    @server.tool(
        name="health",
        description="Return schema, integrity and workspace counts.",
        structured_output=True,
    )
    def health() -> dict[str, Any]:
        info = _read_only_health(db_path)
        gate = _shadow_write_gate(db_path, allow_learning_write)
        return {
            **info,
            "workspace": str(db_path.parent),
            "permissions": {
                "context_read": allow_context_read,
                "feedback": allow_feedback,
                "file_read": allow_file_read,
                "learning_write": gate["learning_write"],
                "auto_learn": gate["auto_learn_enabled"],
                "default_profile": "metadata_and_audit_only",
            },
            "tool_statuses": list(pe.TOOL_STATUSES),
            "shadow_write_gate": _shadow_write_gate(db_path, allow_learning_write),
        }

    return server


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Self-organizing skills MCP server")
    parser.add_argument("--db", required=True, help="existing workspace database")
    parser.add_argument("--allow-context-read", action="store_true")
    parser.add_argument("--allow-feedback", action="store_true")
    parser.add_argument("--allow-file-read", action="store_true")
    parser.add_argument("--allow-learning-write", action="store_true",
                        help="允许 record_task_outcome 落定结果并更新信息素权重，并允许开关开启时的影子/候选/计划账本写入")
    parser.add_argument("--seed", type=int, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        server = create_server(
            Path(args.db),
            allow_context_read=args.allow_context_read,
            allow_feedback=args.allow_feedback,
            allow_file_read=args.allow_file_read,
            allow_learning_write=args.allow_learning_write,
            seed=args.seed,
        )
    except ToolError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"MCP stdio server starting for {Path(args.db).resolve()}", file=sys.stderr)
    server.run("stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
