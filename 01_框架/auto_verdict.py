# -*- coding: utf-8 -*-
"""自动判定器 —— 把「现象」翻成「结局」，接在 record_task_outcome 上面。

为什么需要这一层
----------------
程序能自己看见的是现象：命令退出码、产物在不在、工具调用成没成。
程序看不见的是判断：这一趟算不算做成了。两者经常对不上——
全绿但结论错，产物生成了但内容是空的。所以判定必须是独立一步，
而且必须写清「凭什么是这么判」，这就是 evidence。

三级判据，从硬到软
------------------
1. 硬失败：有反证就直接判 failed，不因为别处看着还行就翻转。
2. 硬成功：退出码 0 且声明的产物全部存在且非空（或工具调用全成功）。
3. 只有软信号：判 unknown，不动任何权重，只留一条记录。

为什么允许 unknown：猜出来的奖励比不奖励更坏，它会把搭便车
固化进信息素。判不出来就说判不出来，这是本模块的核心纪律。

边级信号（节点之间互为结局）
--------------------------
一次 run 的结局是全局的、低频的、可能判错的。
边上「接没接上」是局部的、高频的、可观测的：
下游节点后来有没有真的被用到。这一层不需要判断，只需要看事实。
两层分工：边级管日常微调，全局管方向校正。

用法
----
    python auto_verdict.py --db 库.db --run 12 --exit-code 0 \
        --artifact 产物.md --apply

不带 --apply 只出判定，库里一个字都不写。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# 判定的三档
SUCCESS, FAILED, UNKNOWN = "success", "failed", "unknown"


def _check_artifacts(paths, min_bytes: int = 1) -> dict:
    """核对声明的产物：存在、非空。返回分类结果，不做判断。"""
    present, missing, empty = [], [], []
    for raw in paths or []:
        p = Path(raw).expanduser()
        if not p.exists():
            missing.append({"path": str(p), "reason": "不存在"})
        elif p.is_file() and p.stat().st_size < min_bytes:
            empty.append({"path": str(p), "reason": f"文件小于 {min_bytes} 字节"})
        else:
            present.append(str(p))
    return {"present": present, "missing": missing, "empty": empty}


def _tool_call_facts(store, run_id: int) -> dict:
    """读这次 run 的工具调用状态。状态是唯一事实来源，detail 只作审计。"""
    rows = store.conn.execute(
        "SELECT id, node_id, tool, status FROM tool_calls WHERE run_id=?"
        " ORDER BY id", (run_id,)).fetchall()
    calls = [dict(r) for r in rows]
    bad = [c for c in calls if c["status"] in ("failed", "denied", "expired")]
    good = [c for c in calls if c["status"] == "success"]
    return {"total": len(calls), "bad": bad, "good": good, "calls": calls}


def judge(store, run_id: int, *, exit_code=None, artifacts=(),
          min_bytes: int = 1) -> dict:
    """给出判定，不写库。

    返回 dict：
      outcome      success / failed / unknown
      verified_by  fact（靠可观测事实）/ tool（靠工具状态）/ none
      evidence     一句人话，写清凭什么是这么判
      edge_signals 边级观测结果（不受全局判定影响，单独看）
    """
    run = store.get_run(run_id)
    if not run:
        raise LookupError(f"run#{run_id} 不存在")

    art = _check_artifacts(artifacts, min_bytes)
    tc = _tool_call_facts(store, run_id)
    reasons = []

    # ---- 第一级：硬失败 ----
    if exit_code is not None and int(exit_code) != 0:
        reasons.append(f"退出码 {int(exit_code)}≠0")
    if art["missing"]:
        names = ",".join(Path(m["path"]).name for m in art["missing"][:3])
        reasons.append(f"声明产物缺失：{names}")
    if art["empty"]:
        names = ",".join(Path(m["path"]).name for m in art["empty"][:3])
        reasons.append(f"声明产物为空：{names}")
    if tc["bad"]:
        names = ",".join(f"{b['tool']}({b['status']})" for b in tc["bad"][:3])
        reasons.append(f"工具调用未成功：{names}")
    if reasons:
        return {
            "run_id": run_id,
            "outcome": FAILED,
            "verified_by": "fact" if (exit_code is not None or artifacts) else "tool",
            "evidence": "判定失败：" + "；".join(reasons),
            "edge_signals": edge_signals(store, run_id),
            "facts": {"artifacts": art, "tool_calls": tc["total"],
                      "exit_code": exit_code},
        }

    # ---- 第二级：硬成功 ----
    ok_by_exit = exit_code is not None and int(exit_code) == 0
    ok_by_art = bool(artifacts) and not art["missing"] and not art["empty"]
    ok_by_calls = tc["total"] > 0 and len(tc["good"]) == tc["total"]
    if ok_by_exit and ok_by_art:
        ev = (f"判定成功：退出码 0，{len(art['present'])} 个声明产物全部存在且非空")
        return {
            "run_id": run_id, "outcome": SUCCESS, "verified_by": "fact",
            "evidence": ev, "edge_signals": edge_signals(store, run_id),
            "facts": {"artifacts": art, "tool_calls": tc["total"],
                      "exit_code": exit_code},
        }
    if ok_by_calls and (ok_by_exit or ok_by_art):
        ev = (f"判定成功：{tc['total']} 次工具调用全部成功"
              + ("，退出码 0" if ok_by_exit else "")
              + (f"，{len(art['present'])} 个产物已核" if ok_by_art else ""))
        return {
            "run_id": run_id, "outcome": SUCCESS, "verified_by": "tool",
            "evidence": ev, "edge_signals": edge_signals(store, run_id),
            "facts": {"artifacts": art, "tool_calls": tc["total"],
                      "exit_code": exit_code},
        }

    # ---- 第三级：软信号，不猜 ----
    soft = []
    if ok_by_exit:
        soft.append("退出码 0")
    if ok_by_art:
        soft.append("产物已核")
    if ok_by_calls:
        soft.append("工具调用全成功")
    detail = ("只有单侧信号：" + "、".join(soft)) if soft else "没有任何可判证据"
    return {
        "run_id": run_id, "outcome": UNKNOWN, "verified_by": "none",
        "evidence": f"判不出来，保持未知不动权重（{detail}）",
        "edge_signals": edge_signals(store, run_id),
        "facts": {"artifacts": art, "tool_calls": tc["total"],
                  "exit_code": exit_code},
    }


def edge_signals(store, run_id: int) -> list:
    """边级观测：这条路径上每一段，下游后来真的被用上了没有。

    只看事实，不做判断：
      reached=True   下游节点在这次 run 之后的某次 run 里出现过
      reached=False  之后没再出现过（可能是还没被用到，也可能是根本没接上）
      unknown        路径只有一个节点，没有边
    """
    run = store.get_run(run_id)
    if not run:
        return []
    try:
        path = [int(x) for x in json.loads(run.get("path") or "[]")]
    except (ValueError, TypeError):
        return []
    if len(path) < 2:
        return []
    later = store.conn.execute(
        "SELECT id, path, created_at FROM runs WHERE id>? ORDER BY id",
        (run_id,)).fetchall()
    later_paths = []
    for row in later:
        try:
            later_paths.append(set(int(x) for x in json.loads(row["path"] or "[]")))
        except (ValueError, TypeError):
            continue
    out = []
    for a, b in zip(path, path[1:]):
        reached = any(b in s for s in later_paths)
        out.append({
            "from": a, "to": b, "reached": reached,
            "evidence": (f"节点 {b} 在 run#{run_id} 之后的运行里被用到"
                         if reached else
                         f"节点 {b} 在 run#{run_id} 之后再没被用到"),
        })
    return out


def apply_verdict(engine, verdict: dict, used_ids=None, source="tool") -> dict:
    """把判定落进库：一次完成结果落定、检查点、加权、事件。

    unknown 也落——它让「这一趟跑了但判不出来」有据可查，
    但不碰任何权重。
    """
    outcome = verdict["outcome"]
    if outcome == UNKNOWN:
        # 只记结果，不动权重。落定前必须有检查点，否则「做过什么」无从取证。
        if not engine.store.list_run_steps(verdict["run_id"]):
            engine.store.add_run_step(
                verdict["run_id"], 1,
                input_summary="自动判定",
                output_summary=verdict["evidence"][:400],
                validation="unknown")
        res = engine.store.set_run_outcome(
            verdict["run_id"], UNKNOWN, "none",
            reason=verdict["evidence"])
        if not res.get("event_id"):
            # 结果本来就是 unknown：set_run_outcome 视为无变化不记事件，
            # 但「这一趟跑了、判不出来」必须留下痕迹，否则无从统计判定覆盖率。
            engine.store.add_event(
                verdict["run_id"], None, "verdict_unknown", "run_outcome", 0.0,
                verdict["evidence"], commit=True, limit=2000)
        return res

    run = engine.store.get_run(verdict["run_id"])
    path = [int(x) for x in json.loads(run.get("path") or "[]")]
    used = used_ids if used_ids is not None else path
    return engine.record_task_outcome(
        verdict["run_id"], outcome, verdict["verified_by"],
        evidence=verdict["evidence"], used_ids=used, source=source)


def _open_store(db_path: str):
    """按库打开引擎。库不存在就是错，不新建空库糊弄。"""
    if not os.path.exists(db_path):
        raise SystemExit(f"库不存在：{db_path}")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import pheromone_engine as pe
    return pe.Engine(pe.Store(db_path))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="自动判定一次 run 的结局")
    ap.add_argument("--db", required=True, help="库路径")
    ap.add_argument("--run", type=int, required=True, help="run 编号")
    ap.add_argument("--exit-code", type=int, default=None, help="执行命令的退出码")
    ap.add_argument("--artifact", action="append", default=[],
                    help="声明的产物路径，可写多次")
    ap.add_argument("--min-bytes", type=int, default=1, help="产物最小字节数")
    ap.add_argument("--used", default="", help="实际用到的节点，逗号分隔；默认整条路径")
    ap.add_argument("--apply", action="store_true", help="真的写库；不带只出判定")
    args = ap.parse_args(argv)

    engine = _open_store(args.db)
    v = judge(engine.store, args.run, exit_code=args.exit_code,
              artifacts=args.artifact, min_bytes=args.min_bytes)
    print(json.dumps(v, ensure_ascii=False, indent=2))

    if not args.apply:
        print("\n[未写库] 加 --apply 才落库", file=sys.stderr)
        return 0

    used = ([int(x) for x in args.used.split(",") if x.strip()]
            if args.used else None)
    try:
        res = apply_verdict(engine, v, used_ids=used)
    except Exception as exc:
        print(f"\n[落库失败] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print("\n[已落库]", json.dumps(res, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
