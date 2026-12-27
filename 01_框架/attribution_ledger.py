# -*- coding: utf-8 -*-
"""归属账本：局部反馈归属的校验、写入、撤销与汇总（影子记账，只记账不更新权重）。"""

from __future__ import annotations

import json
import re
import sqlite3
import time

from switch_gate import SWITCH_ATTRIBUTION_SHADOW, switch_on
from auto_learn import effective_on

SCOPE_SHADOW = "shadow"
RUN_VERIFIED_BY = ("user", "tool", "fact", "none")
RUN_STEP_VALIDATIONS = ("success", "partial", "failed", "unknown")
ATTRIBUTION_POLICY = "used_only_v1"
ATTRIBUTION_STATES = ("used", "unused", "failed", "unknown")
_ATTR_REF_RE = re.compile(r"(run_step|tool_call):(\d+)")
_ATTR_FACT_RE = re.compile(r"fact:([^\s,;]+)")
_ATTR_USER_TOKENS = ("user_confirm", "user_reject")


def _attr_evidence_tokens(evidence: str) -> dict:
    return {"refs": _ATTR_REF_RE.findall(evidence),
            "facts": _ATTR_FACT_RE.findall(evidence),
            "users": [t for t in _ATTR_USER_TOKENS if t in evidence]}


def _attr_steps(st, run_id) -> dict:
    rows = st.conn.execute(
        "SELECT id, node_ids FROM run_steps WHERE run_id=?", (run_id,)).fetchall()
    return {int(r["id"]): json.loads(r["node_ids"] or "[]") for r in rows}


def _attr_reject_event(st, run_id, node_id, reason: str) -> None:
    rid = run_id if isinstance(run_id, int) and not isinstance(run_id, bool) else None
    nid = node_id if isinstance(node_id, int) and not isinstance(node_id, bool) else None
    st.add_event(
        rid, nid, "attribution_rejected", SCOPE_SHADOW, 0.0,
        json.dumps({"v": 1, "reason": reason}, ensure_ascii=False, separators=(",", ":")),
        commit=True)


def _attr_active_id(st, run_id, step_id, node_id, policy):
    row = st.conn.execute(
        "SELECT id FROM attribution_ledger WHERE run_id=?"
        " AND COALESCE(step_id,-1)=? AND node_id=? AND policy=? AND voided=0",
        (run_id, -1 if step_id is None else step_id, node_id, policy)).fetchone()
    return int(row["id"]) if row else None


def _attr_next_revision(st, run_id, step_id, node_id, policy) -> int:
    row = st.conn.execute(
        "SELECT COALESCE(MAX(revision),0) FROM attribution_ledger"
        " WHERE run_id=? AND COALESCE(step_id,-1)=? AND node_id=? AND policy=?",
        (run_id, -1 if step_id is None else step_id, node_id, policy)).fetchone()
    return int(row[0]) + 1


def _attr_state_credit(local_outcome: str):
    if local_outcome == "success":
        return "used", 1.0, "used_only_v1:used+success"
    if local_outcome == "partial":
        return "used", 0.0, "used_only_v1:used+partial"
    if local_outcome == "failed":
        return "failed", 0.0, "used_only_v1:failed"
    return "unknown", 0.0, "used_only_v1:unknown"


def _attr_validate_evidence(st, run_id, verified_by: str, evidence) -> None:
    if not isinstance(evidence, str) or not evidence.strip():
        raise ValueError("需要证据：evidence 不能为空")
    toks = _attr_evidence_tokens(evidence)
    if not (toks["refs"] or toks["facts"] or toks["users"]):
        raise ValueError("evidence 里没有任何合法 token")
    if verified_by == "user" and not toks["users"]:
        raise ValueError("verified_by=user 需要 user_confirm 或 user_reject")
    if verified_by == "fact" and not (toks["facts"] or toks["refs"]):
        raise ValueError("verified_by=fact 需要 fact:<引用> 或 run_step/tool_call 引用")
    for kind, sid in toks["refs"]:
        table = "run_steps" if kind == "run_step" else "tool_calls"
        row = st.conn.execute(
            f"SELECT id FROM {table} WHERE id=? AND run_id=?",
            (int(sid), run_id)).fetchone()
        if row is None:
            raise ValueError(f"{kind}:#{sid} 不存在或不属于 run#{run_id}")


def _attr_validate(st, run_id, node_id, local_outcome, verified_by, evidence,
                   step_id, policy, cost_ms, cost_tool_calls) -> None:
    if policy != ATTRIBUTION_POLICY:
        raise ValueError(f"policy 只允许 {ATTRIBUTION_POLICY}，收到 {policy!r}")
    if local_outcome not in RUN_STEP_VALIDATIONS:
        raise ValueError(f"未知 local_outcome {local_outcome!r}")
    if verified_by not in RUN_VERIFIED_BY:
        raise ValueError(f"未知 verified_by {verified_by!r}")
    if local_outcome == "unknown":
        if verified_by != "none":
            raise ValueError("unknown 只能配 verified_by=none")
    else:
        if verified_by == "none":
            raise ValueError(f"{local_outcome} 不能配 verified_by=none")
        _attr_validate_evidence(st, run_id, verified_by, evidence)
    for val, name in ((cost_ms, "cost_ms"), (cost_tool_calls, "cost_tool_calls")):
        if val is not None and (isinstance(val, bool) or not isinstance(val, int)
                                or val < 0):
            raise ValueError(f"{name} 必须是 >=0 的整数或 None，收到 {val!r}")
    if isinstance(run_id, bool) or not isinstance(run_id, int):
        raise ValueError(f"run_id 非法：{run_id!r}")
    if st.get_run(run_id) is None:
        raise ValueError(f"run#{run_id} 不存在")
    if isinstance(node_id, bool) or not isinstance(node_id, int):
        raise ValueError(f"node_id 非法：{node_id!r}")
    steps = _attr_steps(st, run_id)
    if step_id is None:
        if not any(node_id in ids for ids in steps.values()):
            raise ValueError(
                f"node#{node_id} 不在 run#{run_id} 任何 run_steps.node_ids 里")
        return
    if isinstance(step_id, bool) or not isinstance(step_id, int):
        raise ValueError(f"step_id 非法：{step_id!r}")
    if step_id not in steps:
        raise ValueError(f"step#{step_id} 不是 run#{run_id} 的 run_steps.id")
    if node_id not in steps[step_id]:
        raise ValueError(f"node#{node_id} 不在 step#{step_id} 的 node_ids 里")


def _attr_insert(st, run_id, step_id, node_id, policy, state, local_outcome,
                 verified_by, evidence, credit, reason, cost_ms,
                 cost_tool_calls) -> dict:
    existing = _attr_active_id(st, run_id, step_id, node_id, policy)
    if existing is not None:
        return {"status": "already", "id": existing}
    revision = _attr_next_revision(st, run_id, step_id, node_id, policy)
    cur = st.conn.execute(
        "INSERT INTO attribution_ledger(run_id, step_id, node_id, policy, state,"
        " local_outcome, verified_by, evidence, candidate_credit, credit_reason,"
        " cost_ms, cost_tool_calls, applied, revision, voided, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,?,0,?)",
        (run_id, step_id, node_id, policy, state, local_outcome, verified_by,
         evidence, credit, reason, cost_ms, cost_tool_calls, revision, time.time()))
    lid = int(cur.lastrowid)
    st.add_event(
        run_id, node_id, "attribution_recorded", SCOPE_SHADOW, float(credit),
        json.dumps({"v": 1, "ledger_id": lid, "state": state,
                    "candidate_credit": float(credit), "credit_reason": reason,
                    "policy": policy, "revision": revision, "step_id": step_id},
                   ensure_ascii=False, separators=(",", ":")),
        commit=True)
    return {"status": "written", "id": lid, "state": state,
            "candidate_credit": float(credit), "revision": revision}


def set_shadow(st, enabled: bool) -> None:
    if not isinstance(enabled, bool):
        raise ValueError(f"enabled 必须是 bool，收到 {enabled!r}")
    st.set_param(SWITCH_ATTRIBUTION_SHADOW, 1.0 if enabled else 0.0)


def record(st, run_id, node_id, local_outcome, verified_by,
           evidence=None, step_id=None, policy=ATTRIBUTION_POLICY,
           cost_ms=None, cost_tool_calls=None) -> dict:
    if not effective_on(st, SWITCH_ATTRIBUTION_SHADOW):
        return {"status": "shadow_off"}
    try:
        _attr_validate(st, run_id, node_id, local_outcome, verified_by,
                       evidence, step_id, policy, cost_ms, cost_tool_calls)
        state, credit, reason = _attr_state_credit(local_outcome)
        return _attr_insert(st, run_id, step_id, node_id, policy, state,
                            local_outcome, verified_by, evidence, credit,
                            reason, cost_ms, cost_tool_calls)
    except sqlite3.IntegrityError:
        st.conn.rollback()
        existing = _attr_active_id(st, run_id, step_id, node_id, policy)
        if existing is not None:
            return {"status": "already", "id": existing}
        raise
    except ValueError as exc:
        st.conn.rollback()
        _attr_reject_event(st, run_id, node_id, str(exc))
        raise


def record_unused(st, run_id, node_id, policy=ATTRIBUTION_POLICY) -> dict:
    if not effective_on(st, SWITCH_ATTRIBUTION_SHADOW):
        return {"status": "shadow_off"}
    try:
        if policy != ATTRIBUTION_POLICY:
            raise ValueError(f"policy 只允许 {ATTRIBUTION_POLICY}，收到 {policy!r}")
        if isinstance(run_id, bool) or not isinstance(run_id, int):
            raise ValueError(f"run_id 非法：{run_id!r}")
        run = st.get_run(run_id)
        if run is None:
            raise ValueError(f"run#{run_id} 不存在")
        if isinstance(node_id, bool) or not isinstance(node_id, int):
            raise ValueError(f"node_id 非法：{node_id!r}")
        path = json.loads(run["path"] or "[]")
        if node_id not in path:
            raise ValueError(f"node#{node_id} 不在 run#{run_id} 的 path 里")
        steps = _attr_steps(st, run_id)
        if any(node_id in ids for ids in steps.values()):
            raise ValueError(
                f"node#{node_id} 在 run#{run_id} 的 run_steps 里，不算搭便车")
        return _attr_insert(st, run_id, None, node_id, policy, "unused",
                            "unknown", "none", None, 0.0,
                            "used_only_v1:rider", None, None)
    except sqlite3.IntegrityError:
        st.conn.rollback()
        existing = _attr_active_id(st, run_id, None, node_id, policy)
        if existing is not None:
            return {"status": "already", "id": existing}
        raise
    except ValueError as exc:
        st.conn.rollback()
        _attr_reject_event(st, run_id, node_id, str(exc))
        raise


def undo(st, ledger_id, source_event_id=None) -> dict:
    if not effective_on(st, SWITCH_ATTRIBUTION_SHADOW):
        return {"status": "shadow_off"}
    row = st.conn.execute(
        "SELECT * FROM attribution_ledger WHERE id=?", (ledger_id,)).fetchone()
    if row is None:
        raise ValueError(f"attribution#{ledger_id} 不存在")
    if isinstance(source_event_id, bool) or not isinstance(source_event_id, int):
        raise ValueError("source_event_id 必须是 attribution_recorded 事件 id")
    ev = st.conn.execute(
        "SELECT * FROM events WHERE id=?", (source_event_id,)).fetchone()
    if ev is None or ev["kind"] != "attribution_recorded" \
            or ev["run_id"] != row["run_id"]:
        raise ValueError("source_event_id 不是该行的 attribution_recorded 事件")
    lid = int(row["id"])
    if int(row["voided"]) == 1:
        return {"status": "already", "id": lid}
    st.conn.execute(
        "UPDATE attribution_ledger SET voided=1 WHERE id=?", (lid,))
    st.add_event(
        int(row["run_id"]), int(row["node_id"]), "attribution_undone",
        SCOPE_SHADOW, 0.0,
        json.dumps({"v": 1, "ledger_id": lid,
                    "source_event_id": int(source_event_id)},
                   ensure_ascii=False, separators=(",", ":")),
        commit=True)
    return {"status": "voided", "id": lid}


def list_rows(st, run_id=None, include_voided: bool = False) -> list:
    sql = "SELECT * FROM attribution_ledger WHERE 1=1"
    args = []
    if run_id is not None:
        sql += " AND run_id=?"
        args.append(run_id)
    if not include_voided:
        sql += " AND voided=0"
    sql += " ORDER BY id"
    return [dict(r) for r in st.conn.execute(sql, tuple(args)).fetchall()]


def summary(st, run_id=None) -> dict:
    rows = list_rows(st, run_id, include_voided=True)
    active = [r for r in rows if int(r["voided"]) == 0]
    counts = {s: 0 for s in ATTRIBUTION_STATES}
    for r in active:
        if r["state"] in counts:
            counts[r["state"]] += 1
    total = len(active)
    unknown_rows = counts["unknown"]
    return {
        "total_active": total,
        "effect_denominator": counts["used"] + counts["unused"] + counts["failed"],
        "unknown_rows": unknown_rows,
        "unknown_coverage": (unknown_rows / total) if total else None,
        "state_counts": counts,
        "voided_rows": len(rows) - total,
    }
