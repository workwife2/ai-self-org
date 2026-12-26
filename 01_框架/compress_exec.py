from __future__ import annotations

import hashlib
import json
import time

import path_compress as pc
from path_reuse import SHADOW

EXEC_SPEC_VERSION = "compress_exec_v1"
EXECUTED_KIND = "route_compress_executed"
REFUSED_KIND = "route_compress_exec_refused"
CONSUMED_PURPOSE = "compress_exec"
SUMMARY_MAX = 400
EVENT_LIMIT = 4000


def _dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def plan_digest(plan: dict) -> str:
    payload = {
        "source_run_id": plan["source_run_id"],
        "task_card_id": plan["task_card_id"],
        "node_pair": [int(x) for x in plan["node_pair"]],
        "policy": dict(pc.COMPRESS_POLICY),
        "expand": plan["macro_step"]["expand"],
        "spec_version": EXEC_SPEC_VERSION,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _x_finalize(store, new_run_id: int, digest: str):
    return None


def _refuse(store, reason: str, *, digest=None, **extra) -> dict:
    detail = {"v": 1, "spec_version": pc.SPEC_VERSION,
              "exec_spec_version": EXEC_SPEC_VERSION, "reason": reason,
              "plan_digest": digest}
    detail.update(extra)
    det = _dumps(detail)
    store.add_event(None, None, REFUSED_KIND, SHADOW, 0.0, det, True,
                    max(400, len(det)))
    return {"ok": False, "reason": reason, "spec_version": pc.SPEC_VERSION,
            "exec_spec_version": EXEC_SPEC_VERSION, "plan_digest": digest}


def _check_confirm(store, plan: dict, digest: str, user_confirm_event_id):
    src = plan["source_run_id"]
    card = plan["task_card_id"]
    macro = plan["macro_step"]
    need_count = int(plan.get("need_confirm_count") or 0)
    need_confirm = bool(macro.get("need_confirm") is True or need_count > 0
                        or any(a.get("need_confirm") is True
                               for a in (macro.get("actions") or [])))
    if not need_confirm:
        return None, None
    ctx = {"recomputed_plan_digest": digest, "source_run_id": src,
           "task_card_id": card}
    if not _is_int(user_confirm_event_id):
        return None, _refuse(store, "confirm_required", digest=digest,
                             eid=None, **ctx)
    eid = int(user_confirm_event_id)
    ctx["eid"] = eid
    if eid in store._nc_consumed_ids():
        return None, _refuse(store, "plan_already_executed", digest=digest, **ctx)
    ok_c, detail = store._nc_confirm(eid)
    if not ok_c:
        return None, _refuse(store, "bad_confirm", digest=digest, **ctx)
    claimed = detail.get("plan_digest")
    if not isinstance(claimed, str) or not claimed.strip():
        return None, _refuse(store, "plan_digest_missing", digest=claimed, **ctx)
    if claimed != digest:
        return None, _refuse(store, "plan_digest_mismatch", digest=claimed, **ctx)
    return eid, None


def _cost_of(plan: dict, node_ids, step_count: int, elapsed_ms: int,
             tool_call_count: int) -> dict:
    orig = dict(plan["cost"]["original"])
    compressed = {
        "node_count": len(set(int(x) for x in node_ids)),
        "step_count": int(step_count),
        "duration_ms": int(elapsed_ms),
        "tool_calls": int(tool_call_count),
        "fix_count": 0,
        "risk_count": 0,
        "need_confirm_count": int(plan.get("need_confirm_count") or 0),
    }
    dims = [d for d in pc.COMPRESS_COST_DIMS
            if _is_int(orig.get(d)) and _is_int(compressed.get(d))]
    not_worse = len(dims) == len(pc.COMPRESS_COST_DIMS) and all(
        compressed[d] <= orig[d] for d in dims)
    return {"original": orig, "compressed": compressed, "not_worse": bool(not_worse)}


def _execute(store, plan: dict, digest: str, eid) -> dict:
    expand = list(plan["macro_step"].get("expand") or [])
    src = int(plan["source_run_id"])
    card = int(plan["task_card_id"])
    ctx = {"recomputed_plan_digest": digest, "source_run_id": src,
           "task_card_id": card, "eid": eid}
    if not expand:
        return _refuse(store, "expand_empty", digest=digest, **ctx)
    if not store._nc_begin():
        return _refuse(store, "begin_failed", digest=digest, **ctx)
    started = time.time()
    try:
        conn = store.conn
        src_row = conn.execute("SELECT query FROM runs WHERE id=?", (src,)).fetchone()
        query = str(src_row["query"]) if src_row is not None else ""
        node_ids = [int(e["node_id"]) for e in expand]
        cur = conn.execute(
            "INSERT INTO runs(query, path, scores, candidates, epsilon, cold,"
            " evidence, pool, best_similarity, outcome, verified_by, created_at)"
            " VALUES (?, ?, ?, ?, 0.0, 0, '[]', '[]', 0.0, 'unknown', 'none', ?)",
            (query, json.dumps(node_ids), json.dumps([1.0] * len(node_ids)),
             len(node_ids), started))
        new_run_id = int(cur.lastrowid)
        all_cids = []
        step_rows = []
        all_success = True
        for idx, e in enumerate(expand, 1):
            nid = int(e["node_id"])
            src_ids = [int(x) for x in (e.get("tool_call_ids") or [])]
            tools = list(e.get("tools") or [])
            new_cids = []
            for j, sid in enumerate(src_ids):
                tname = tools[j] if j < len(tools) else "unknown"
                if not isinstance(tname, str) or not tname.strip():
                    tname = "unknown"
                cur = conn.execute(
                    "INSERT INTO tool_calls(run_id, node_id, tool, ok, status,"
                    " detail, created_at) VALUES (?, ?, ?, 1, 'success', ?, ?)",
                    (new_run_id, nid, tname,
                     _dumps({"v": 1, "exec_spec_version": EXEC_SPEC_VERSION,
                             "plan_digest": digest, "source_tool_call_id": sid}),
                     started))
                new_cids.append(int(cur.lastrowid))
            val = e.get("validation")
            if val == "success":
                nval, nerr = "success", ""
            else:
                nval = "failed"
                nerr = "源步骤 validation=%s，压缩执行不记为成功" % (val,)
                all_success = False
            evidence = {"v": 1, "exec_spec_version": EXEC_SPEC_VERSION,
                        "plan_digest": digest, "source_run_id": src,
                        "source_step_row_id": int(e["step_row_id"]),
                        "source_tool_call_ids": src_ids}
            conn.execute(
                "INSERT INTO run_steps(run_id, step_index, node_ids, tool_call_ids,"
                " input_summary, output_summary, validation, error, created_at,"
                " evidence, duration_ms, fix_count, risk_flag)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)",
                (new_run_id, idx, json.dumps([nid]), json.dumps(sorted(new_cids)),
                 str(e.get("input_summary") or "")[:SUMMARY_MAX],
                 str(e.get("output_summary") or "")[:SUMMARY_MAX],
                 nval, nerr, started, _dumps(evidence)))
            all_cids.extend(new_cids)
            step_rows.append({"step_index": idx, "node_id": nid,
                              "tool_call_ids": list(new_cids)})
        outcome = "success" if all_success else "failed"
        verified_by = "user" if eid is not None else "tool"
        conn.execute("UPDATE runs SET outcome=?, verified_by=? WHERE id=?",
                     (outcome, verified_by, new_run_id))
        conn.execute(
            "INSERT INTO task_card_runs(task_card_id, run_id, created_at)"
            " VALUES (?, ?, ?)", (card, new_run_id, started))
        if eid is not None:
            conf = conn.execute("SELECT run_id, node_id FROM events WHERE id=?",
                                (eid,)).fetchone()
            c_run = src
            c_node = None
            if conf is not None:
                if _is_int(conf["run_id"]):
                    c_run = int(conf["run_id"])
                if _is_int(conf["node_id"]):
                    c_node = int(conf["node_id"])
            store.add_event(
                c_run, c_node, "user_confirm_consumed", SHADOW, 0.0,
                _dumps({"v": 1, "confirm_event_id": eid,
                        "purpose": CONSUMED_PURPOSE, "plan_digest": digest,
                        "new_run_id": new_run_id, "source_run_id": src,
                        "spec_version": EXEC_SPEC_VERSION}),
                False, EVENT_LIMIT)
        elapsed_ms = max(0, int(round((time.time() - started) * 1000)))
        cost = _cost_of(plan, node_ids, len(step_rows), elapsed_ms, len(all_cids))
        _x_finalize(store, new_run_id, digest)
        store.add_event(
            new_run_id, None, EXECUTED_KIND, SHADOW, 0.0,
            _dumps({"v": 1, "spec_version": pc.SPEC_VERSION,
                    "exec_spec_version": EXEC_SPEC_VERSION,
                    "plan_digest": digest, "source_run_id": src,
                    "task_card_id": card, "new_run_id": new_run_id,
                    "node_pair": [int(x) for x in plan["node_pair"]],
                    "outcome": outcome, "verified_by": verified_by,
                    "plan_items": dict(plan["plan_items"]), "cost": cost,
                    "confirm_event_id": eid}),
            False, EVENT_LIMIT)
        conn.commit()
    except Exception:
        store._nc_rollback()
        return _refuse(store, "exec_failed", digest=digest, **ctx)
    return {"ok": True, "spec_version": pc.SPEC_VERSION,
            "exec_spec_version": EXEC_SPEC_VERSION, "plan_digest": digest,
            "source_run_id": src, "task_card_id": card, "new_run_id": new_run_id,
            "node_pair": [int(x) for x in plan["node_pair"]],
            "steps": step_rows, "tool_call_ids": list(all_cids),
            "outcome": outcome, "verified_by": verified_by,
            "plan_items": dict(plan["plan_items"]), "cost": cost,
            "note": pc.COMPRESS_NOTE,
            "need_confirm_count": int(plan.get("need_confirm_count") or 0),
            "confirm_event_id": eid}


def execute(store, source_run_id, task_card_id=None, *,
            user_confirm_event_id=None) -> dict:
    if not store._rc_on():
        return store._rc_blocked()
    if task_card_id is None:
        raise ValueError("task_card_id 必填")
    plan = store.plan_compressed_path(source_run_id, task_card_id)
    if plan.get("ok") is not True:
        return _refuse(store, str(plan.get("reason") or "plan_refused"),
                       source_run_id=source_run_id, task_card_id=task_card_id)
    digest = plan_digest(plan)
    eid, rejected = _check_confirm(store, plan, digest, user_confirm_event_id)
    if rejected is not None:
        return rejected
    return _execute(store, plan, digest, eid)


class CompressExecMixin:
    def record_compress_plan_confirm(self, run_id, plan_digest, *, node_id=None,
                                     content=None, channel="user_ui", app_token=None):
        return self._nc_record_confirm(run_id, node_id, content, channel, app_token,
                                       plan_digest=plan_digest)

    def execute_compressed_path(self, source_run_id, task_card_id=None, *,
                                user_confirm_event_id=None) -> dict:
        return execute(self, source_run_id, task_card_id,
                       user_confirm_event_id=user_confirm_event_id)
