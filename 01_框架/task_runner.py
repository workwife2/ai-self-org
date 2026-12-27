# -*- coding: utf-8 -*-
"""P1-03B：真实业务执行入口。

和 test_* 里的契约测试不同，这条链路由 CLI 的 `task` 子命令驱动，
本身就是业务代码：它调用 Store 的三段状态机
pending -> running -> settled，把一次真实的只读文件读取留成事件。

安全边界（硬编码，不靠调用方自觉）：
- 目标必须是绝对路径，且 resolve() 后落在允许根内；
- 默认只允许库同级的 沙箱 目录，别的目录要显式 --allow-root；
- 不读个人目录、不联网、不写源码，单次只读一个文件；
- 事件 detail 只写字节数、行数、sha256 前 12 位，不写正文。

状态机未实现的态：denied / expired。越界请求是直接拒绝、不入库，
不用这两个态冒充"被拒绝"。这一点在 check 输出里也要如实标注。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Iterable, Optional

from switch_gate import (
    SWITCH_ATTRIBUTION_SHADOW,
    SWITCH_KEYS,
    SWITCH_NODE_CREATION,
    SWITCH_PATH_COMPRESS,
    SWITCH_PATH_REUSE,
    switch_on,
)
from auto_learn import auto_learn_on, effective_learning_write, effective_on

TOOL_NAME = "safe_read_file"
S1_SUPPORTED_TOOL = "safe_read_file"
DEFAULT_MAX_BYTES = 1 << 20
DEFAULT_STALE_SECONDS = 300


class TaskRejected(Exception):
    """请求本身不合法或目标不满足读取条件。"""


def _record_step(store, run_id: int, *, validation: str, detail: str,
                 node_id: Optional[int] = None,
                 call_id: Optional[int] = None) -> int:
    """追加检查点：step_index 接着已有的往后排，失败必须带原因。"""
    index = len(store.list_run_steps(run_id)) + 1
    return store.add_run_step(
        run_id, index,
        node_ids=[node_id] if node_id else None,
        tool_call_ids=[call_id] if call_id else None,
        output_summary=detail,
        validation=validation,
        error=detail if validation in ("failed", "partial") else "")


AUTO_FEEDBACK = os.environ.get("ALITA_AUTO_FEEDBACK", "1") != "0"


def _auto_feedback(store, run_id: int, ok: bool, detail: str) -> Optional[dict]:
    """落定之后补一次反馈：成功加权、失败减权。

    现象已经在 detail 里写清了（字节数、sha256、失败原因），这里只做搬运。
    判定器或引擎不可用时记一条 auto_feedback_error 就退回，绝不因为
    奖励这一环出错而让一次已经成功的读取变成失败。
    """
    if not AUTO_FEEDBACK:
        return None
    try:
        import auto_verdict as av
        import pheromone_engine as pe
    except Exception as exc:  # 精简包或独立跑测试时可能没有这两个模块
        try:
            store.add_event(run_id, None, "auto_feedback_skipped",
                            "unspecified", 0.0,
                            f"模块不可用：{type(exc).__name__}"[:200],
                            commit=True, limit=2000)
        except Exception:
            pass
        return None
    try:
        verdict = {"run_id": run_id,
                   "outcome": "success" if ok else "failed",
                   "verified_by": "fact",
                   "evidence": detail}
        return av.apply_verdict(pe.Engine(store), verdict, source="tool")
    except Exception as exc:
        try:
            store.add_event(run_id, None, "auto_feedback_error", "unspecified",
                            0.0, (f"{type(exc).__name__}: {exc}")[:300],
                            commit=True, limit=2000)
        except Exception:
            pass
        return None


def _seam_on(store) -> dict:
    out = {}
    for name in SWITCH_KEYS:
        out[name] = effective_on(store, name)
    return out


def _seam_after_feedback(store, run_id: int, ok: bool, detail: str, *,
                         learning_write: bool = True) -> dict:
    """任务结束的唯一接缝：归属账本记影子账，无节点成功步骤提候选证据。

    开关都在各接口内部自己读：attribution_shadow 关时 record 返回 shadow_off，
    node_creation 关时 propose_from_step 返回 blocked；这里一律只记不执行。
    """
    out = {"attribution": [], "candidate": [], "errors": []}
    flags = _seam_on(store)
    out["flags"] = flags
    if not (flags[SWITCH_ATTRIBUTION_SHADOW] or flags[SWITCH_NODE_CREATION]):
        out["skipped"] = "switches_off"
        if (not ok) and auto_learn_on(store):
            try:
                out["s5"] = _s5_after_failure(store, run_id)
            except Exception as exc:
                out["errors"].append("s5:" + type(exc).__name__)
        return out
    if not effective_learning_write(store, learning_write):
        out["skipped"] = "learning_write_off"
        if (not ok) and auto_learn_on(store):
            try:
                out["s5"] = _s5_after_failure(store, run_id)
            except Exception as exc:
                out["errors"].append("s5:" + type(exc).__name__)
        return out
    try:
        import attribution_ledger as al
    except Exception as exc:
        out["errors"].append("attribution_import:" + type(exc).__name__)
        al = None
    try:
        steps = store.list_run_steps(run_id)
    except Exception as exc:
        out["errors"].append("steps:" + type(exc).__name__)
        return out
    wanted = "success" if ok else "failed"
    for s in steps:
        if s.get("validation") != wanted:
            continue
        try:
            nids = json.loads(s.get("node_ids") or "[]") or []
        except (ValueError, TypeError):
            nids = []
        if not isinstance(nids, list):
            nids = []
        for nid in nids:
            if not isinstance(nid, int) or isinstance(nid, bool) or al is None:
                continue
            try:
                rec = al.record(store, run_id, nid, wanted, "fact",
                                evidence="run_step:%d" % int(s["id"]),
                                step_id=int(s["id"]))
                out["attribution"].append(
                    {"node_id": nid, "step_id": int(s["id"]), **rec})
            except Exception as exc:
                out["errors"].append("attribution:" + type(exc).__name__)
        if nids or not ok:
            continue
        try:
            tool_name = ""
            tids = json.loads(s.get("tool_call_ids") or "[]") or []
            if tids:
                trow = store.conn.execute(
                    "SELECT tool FROM tool_calls WHERE id=? AND run_id=?",
                    (tids[0], run_id)).fetchone()
                if trow is not None and isinstance(trow["tool"], str):
                    tool_name = trow["tool"].strip()
            cand = store.propose_from_step(
                run_id, int(s["id"]),
                title="自动候选 run#%d step#%d" % (run_id, int(s["id"])),
                trigger=(s.get("output_summary") or detail or "任务")[:80],
                proposed_by="task_runner",
                body=(s.get("output_summary") or detail or "任务结果")[:200],
                tool=tool_name)
            out["candidate"].append({"step_id": int(s["id"]), **cand})
        except Exception as exc:
            out["errors"].append("candidate:" + type(exc).__name__)
    if ok and auto_learn_on(store):
        try:
            out["s2"] = _s2_after_success(store, run_id, detail)
        except Exception as exc:
            out["errors"].append("s2:" + type(exc).__name__)
            try:
                store.add_event(run_id, None, "auto_learn_error", "shadow", 0.0,
                                json.dumps({"v": 1, "stage": "s2",
                                            "error": type(exc).__name__,
                                            "message": str(exc)[:200]},
                                           ensure_ascii=False))
            except Exception:
                pass
    if (not ok) and auto_learn_on(store):
        try:
            out["s5"] = _s5_after_failure(store, run_id)
        except Exception as exc:
            out["errors"].append("s5:" + type(exc).__name__)
            try:
                store.add_event(run_id, None, "auto_learn_error", "shadow", 0.0,
                                json.dumps({"v": 1, "stage": "s5",
                                            "error": type(exc).__name__,
                                            "message": str(exc)[:200]},
                                           ensure_ascii=False))
            except Exception:
                pass
    return out


def _s5_after_failure(store, run_id: int) -> dict:
    """票05 失败降权：仅当本次确实走 auto_adopt 且失败，四列降回 candidate 并保留 node_id。"""
    out = {"action": None, "draft_id": None}
    row = store.conn.execute(
        "SELECT id, detail FROM events WHERE kind='auto_learn_adopted'"
        " AND run_id=? ORDER BY id DESC LIMIT 1", (int(run_id),)).fetchone()
    if row is None:
        out["action"] = "no_adopt"
        return out
    try:
        ad = json.loads(row["detail"] or "{}")
    except (ValueError, TypeError):
        ad = {}
    if not isinstance(ad, dict):
        ad = {}
    draft_id = ad.get("source_draft_id")
    if isinstance(draft_id, bool) or not isinstance(draft_id, int):
        out["action"] = "no_draft"
        return out
    draft = store.get_draft(draft_id)
    if not draft:
        out["action"] = "draft_missing"
        return out
    out["draft_id"] = draft_id
    if draft.get("status") != "approved":
        out["action"] = "status_" + str(draft.get("status"))
        return out
    node_id = draft.get("node_id")
    if node_id is None:
        out["action"] = "no_node_id"
        return out
    origin = {}
    try:
        origin = json.loads(draft.get("origin") or "{}")
    except (ValueError, TypeError):
        origin = {}
    if not isinstance(origin, dict):
        origin = {}
    now = time.time()
    store.conn.execute(
        "UPDATE drafts SET status='candidate', action='demoted', reason=?,"
        " decided_at=? WHERE id=?",
        ("auto_learn_demoted:%d" % int(run_id), now, draft_id))
    store.conn.commit()
    store.add_event(int(run_id), int(node_id), "auto_learn_demoted", "shadow", 0.0,
                    json.dumps({"v": 1, "draft_id": draft_id,
                                "run_id": int(run_id), "node_id": int(node_id),
                                "fp_sha": origin.get("fp_sha"),
                                "path": origin.get("path")},
                               ensure_ascii=False, sort_keys=True))
    out["action"] = "demoted"
    out["node_id"] = int(node_id)
    return out


def _s2_origin_path(store, run_id: int) -> list:
    """按 step_index 逐行展开 run_steps.node_ids：不去重、不重排。"""
    path = []
    for s in store.list_run_steps(run_id):
        try:
            nids = json.loads(s.get("node_ids") or "[]") or []
        except (ValueError, TypeError):
            nids = []
        if not isinstance(nids, list):
            continue
        for nid in nids:
            if isinstance(nid, int) and not isinstance(nid, bool):
                path.append(nid)
    return path


def _s2_find_draft(store, fp_sha: str, origin_path: list):
    rows = store.conn.execute(
        "SELECT id, origin FROM drafts ORDER BY id").fetchall()
    for r in rows:
        try:
            origin = json.loads(r["origin"] or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(origin, dict):
            continue
        if origin.get("kind") != "auto_path_v1":
            continue
        if origin.get("fp_sha") != fp_sha:
            continue
        if origin.get("path") != origin_path:
            continue
        return int(r["id"])
    return None


def _s2_demote_baseline(store, draft_id: int) -> int:
    base = 0
    rows = store.conn.execute(
        "SELECT id, detail FROM events WHERE kind='auto_learn_demoted' ORDER BY id").fetchall()
    for r in rows:
        try:
            d = json.loads(r["detail"] or "{}")
        except (ValueError, TypeError):
            continue
        if isinstance(d, dict) and d.get("draft_id") == draft_id:
            base = int(r["id"])
    return base


def _s2_supports(store, draft_id: int) -> dict:
    base = _s2_demote_baseline(store, draft_id)
    runs, cards = [], []
    rows = store.conn.execute(
        "SELECT id, run_id, detail FROM events WHERE kind='candidate_support'"
        " AND id > ? ORDER BY id", (base,)).fetchall()
    for r in rows:
        try:
            d = json.loads(r["detail"] or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(d, dict) or d.get("draft_id") != draft_id:
            continue
        if d.get("validation") != "success" or not d.get("evidence"):
            continue
        if d.get("verified_by") not in ("tool", "fact", "user"):
            continue
        rid = d.get("run_id", r["run_id"])
        if isinstance(rid, bool) or not isinstance(rid, int):
            continue
        if rid not in runs:
            runs.append(rid)
        tr = store.get_task_card_run(rid)
        if tr is not None:
            cid = int(tr["task_card_id"])
            if cid not in cards:
                cards.append(cid)
    return {"run_ids": runs, "task_card_ids": cards,
            "supports": len(runs), "distinct_cards": len(cards), "baseline": base}


def _s2_after_success(store, run_id: int, detail: str) -> dict:
    """出口 S2：成功任务自动取料、建候选给首票、同身份补票、两票自动转正。"""
    out = {"action": None, "draft_id": None}
    run = store.get_run(run_id) or {}
    goal = (run.get("query") or "").strip() or "只读任务"
    card = store.get_task_card_run(run_id)
    card_id = int(card["task_card_id"]) if card is not None else None
    fp_sha = ""
    if card_id is not None:
        made = store.attach_task_fingerprint(
            card_id, objects=[], env={}, preconditions=[], redlines=[],
            inputs=[], outputs=[])
        if made.get("ok"):
            fp_sha = made.get("fp_sha") or ""
    origin_path = _s2_origin_path(store, run_id)
    if not fp_sha or not origin_path:
        out["action"] = "skipped"
        out["reason"] = "no_fp_or_path"
        return out
    steps = store.list_run_steps(run_id)
    last_step = steps[-1] if steps else None
    step_id = int(last_step["id"]) if last_step else 0
    tool_name = TOOL_NAME
    if last_step is not None:
        try:
            tids = json.loads(last_step.get("tool_call_ids") or "[]") or []
        except (ValueError, TypeError):
            tids = []
        if tids:
            trow = store.conn.execute(
                "SELECT tool FROM tool_calls WHERE id=? AND run_id=?",
                (tids[0], run_id)).fetchone()
            if trow is not None and isinstance(trow["tool"], str) and trow["tool"].strip():
                tool_name = trow["tool"].strip()
    evidence = "run_step:%d" % step_id
    draft_id = _s2_find_draft(store, fp_sha, origin_path)
    if draft_id is None:
        origin = {"v": 1, "kind": "auto_path_v1", "fp_sha": fp_sha,
                  "path": list(origin_path), "run_id": int(run_id),
                  "step_id": step_id, "task_card_id": card_id,
                  "evidence": evidence, "cost_ms": None, "verified_by": "tool",
                  "proposed_by": "auto_learn", "actor": "auto_learn"}
        body = (detail or "任务结果")[:200]
        cur = store.conn.execute(
            "INSERT INTO drafts(title, trigger, body, tool, origin, sim, merge_target,"
            " status, created_at) VALUES (?, ?, ?, ?, ?, ?, NULL, 'candidate', ?)",
            (goal[:80], goal, body, tool_name,
             json.dumps(origin, ensure_ascii=False), 0.0, time.time()))
        draft_id = int(cur.lastrowid)
        store.conn.commit()
        store._nc_support_event(draft_id, run_id, step_id, "tool", evidence, None,
                                "auto_learn")
        out["action"] = "created"
    else:
        draft = store.get_draft(draft_id)
        status = draft["status"] if draft else None
        if status == "candidate":
            already = False
            if card_id is not None:
                for r in store.conn.execute(
                        "SELECT run_id, detail FROM events WHERE kind='candidate_support'"
                        " ORDER BY id").fetchall():
                    try:
                        d = json.loads(r["detail"] or "{}")
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(d, dict) or d.get("draft_id") != draft_id:
                        continue
                    rid = d.get("run_id", r["run_id"])
                    if not isinstance(rid, int) or isinstance(rid, bool):
                        continue
                    tr = store.get_task_card_run(rid)
                    if tr is not None and int(tr["task_card_id"]) == card_id:
                        already = True
                        break
            if not already:
                store._nc_support_event(draft_id, run_id, step_id, "tool", evidence,
                                        None, "auto_learn")
                out["action"] = "supported"
            else:
                out["action"] = "same_card_no_vote"
        elif status == "approved":
            out["action"] = "approved_no_vote"
        else:
            out["action"] = "status_" + str(status)
    out["draft_id"] = draft_id
    sup = _s2_supports(store, draft_id)
    draft = store.get_draft(draft_id) or {}
    if draft.get("status") == "candidate" and sup["supports"] >= 2 and sup["distinct_cards"] >= 2:
        if draft.get("node_id") is None:
            res = store.promote_candidate(draft_id)
            if res.get("ok") is True:
                node_id = res.get("node_id")
                store.add_event(run_id, node_id, "auto_learn_promoted", "shadow", 0.0,
                                json.dumps({"v": 1, "draft_id": draft_id,
                                            "node_id": node_id,
                                            "run_ids": sup["run_ids"],
                                            "task_card_ids": sup["task_card_ids"],
                                            "supports": sup["supports"],
                                            "fp_sha": fp_sha, "path": origin_path,
                                            "reused_node": False},
                                           ensure_ascii=False))
                out["action"] = "promoted"
                out["node_id"] = node_id
            else:
                out["action"] = "promote_failed:" + str(res.get("reason"))
        else:
            node_id = int(draft["node_id"])
            store.conn.execute(
                "UPDATE drafts SET status='approved', action='restored',"
                " reason='auto_learn_repromoted', decided_at=? WHERE id=?",
                (time.time(), draft_id))
            store.conn.commit()
            store.add_event(run_id, node_id, "auto_learn_promoted", "shadow", 0.0,
                            json.dumps({"v": 1, "draft_id": draft_id,
                                        "node_id": node_id,
                                        "reused_node_id": node_id,
                                        "reused_node": True,
                                        "run_ids": sup["run_ids"],
                                        "task_card_ids": sup["task_card_ids"],
                                        "supports": sup["supports"],
                                        "fp_sha": fp_sha, "path": origin_path},
                                       ensure_ascii=False))
            out["action"] = "repromoted"
            out["node_id"] = node_id
    final = store.get_draft(draft_id) or {}
    store.add_event(run_id, final.get("node_id"), "auto_learn_sample", "shadow", 0.0,
                    json.dumps({"v": 1, "task_card_id": card_id, "run_id": int(run_id),
                                "draft_id": draft_id, "node_id": final.get("node_id"),
                                "supports": sup["supports"], "evidence": evidence,
                                "fp_sha": fp_sha, "path": origin_path},
                               ensure_ascii=False))
    out["supports"] = sup["supports"]
    return out


def _s1_fallback(store, reason: str, detail: dict) -> dict:
    """入口 S1 回退：记一条 auto_learn_fallback 事件，返回 adopted=False 的结果。"""
    payload = {"v": 1, "reason": reason}
    payload.update(detail or {})
    try:
        store.add_event(None, None, "auto_learn_fallback", "shadow", 0.0,
                        json.dumps(payload, ensure_ascii=False, sort_keys=True))
    except Exception:
        pass
    out = {"adopted": False, "reason": reason}
    out.update(detail or {})
    return out


def _s1_node_ok(store, nid):
    """单节点可执行判定：节点存在、active、工具 safe_read_file。返回 (ok, reason)。"""
    if isinstance(nid, bool) or not isinstance(nid, int):
        return False, "bad_node_id"
    node = store.get_node(nid)
    if not node:
        return False, "node_missing"
    if node.get("status") != "active":
        return False, "node_not_active"
    tool = (node.get("tool") or "").strip()
    if tool != S1_SUPPORTED_TOOL:
        return False, "tool_unsupported"
    return True, ""


def _s1_run_created(store, run_id):
    try:
        row = store.conn.execute(
            "SELECT created_at FROM runs WHERE id=?", (int(run_id),)).fetchone()
        return float(row["created_at"]) if row is not None else 0.0
    except Exception:
        return 0.0


def _s1_candidates_a(store, reuse: dict) -> list:
    """来源 A：find_similar_paths 的普通 run 候选，转成统一候选项。"""
    out = []
    if not isinstance(reuse, dict):
        return out
    raw = reuse.get("candidates")
    if not isinstance(raw, list):
        return out
    for c in raw:
        if not isinstance(c, dict):
            continue
        gov = c.get("governance") if isinstance(c.get("governance"), dict) else {}
        path = c.get("recommended_path")
        if gov.get("verified") is not True:
            continue
        if not isinstance(path, list) or not path:
            continue
        try:
            path_ids = [int(x) for x in path]
        except (TypeError, ValueError):
            continue
        run_id = int(c.get("run_id") or 0)
        out.append({
            "score": float(c.get("score") or 0.0),
            "time": _s1_run_created(store, run_id),
            "id": run_id,
            "path": path_ids,
            "source": "find_similar_paths",
            "source_run_id": run_id,
            "source_task_card_id": c.get("task_card_id"),
            "source_draft_id": None,
            "source_node_id": None,
            "need_confirm": bool(c.get("need_confirm")),
        })
    return out


def _s1_candidates_b(store, fp_sha) -> list:
    """来源 B：直查 approved 的 auto_path_v1 草稿，转成统一候选项。"""
    out = []
    if not isinstance(fp_sha, str) or not fp_sha:
        return out
    try:
        rows = store.conn.execute(
            "SELECT id, node_id, origin, decided_at FROM drafts"
            " WHERE status='approved' ORDER BY id").fetchall()
    except Exception:
        return out
    for r in rows:
        try:
            origin = json.loads(r["origin"] or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(origin, dict):
            continue
        if origin.get("kind") != "auto_path_v1":
            continue
        if origin.get("fp_sha") != fp_sha:
            continue
        path = origin.get("path")
        if not isinstance(path, list) or not path:
            continue
        try:
            path_ids = [int(x) for x in path]
        except (TypeError, ValueError):
            continue
        anchor = r["node_id"]
        if anchor is None:
            continue
        arow = store.get_node(int(anchor))
        if not arow or arow.get("status") != "active":
            continue
        out.append({
            "score": 1.0,
            "time": float(r["decided_at"] or 0.0),
            "id": int(r["id"]),
            "path": path_ids,
            "source": "approved_draft",
            "source_run_id": origin.get("run_id"),
            "source_task_card_id": origin.get("task_card_id"),
            "source_draft_id": int(r["id"]),
            "source_node_id": int(anchor),
            "need_confirm": bool(origin.get("need_confirm")),
        })
    return out


def _s1_select(store, reuse: dict, fp_sha=None) -> dict:
    """入口 S1：来源 A 与来源 B 候选合并去重后统一选序。

    选序：score 降序 → 时间降序（A 用 runs.created_at，B 用 drafts.decided_at）
    → id 降序（A 用 run_id，B 用 draft.id）。取第一条合格候选；没有就回原路径。
    """
    pool = []
    seen = set()
    for c in _s1_candidates_a(store, reuse) + _s1_candidates_b(store, fp_sha):
        key = (tuple(c["path"]), c["source"], c["id"])
        if key in seen:
            continue
        seen.add(key)
        pool.append(c)
    if not pool:
        return _s1_fallback(store, "no_candidate", {})
    pool.sort(key=lambda c: (-c["score"], -c["time"], -c["id"]))
    rejected = []
    for c in pool:
        if len(c["path"]) != 1:
            rejected.append("multi_node_unsupported")
            continue
        ok, why = _s1_node_ok(store, c["path"][0])
        if not ok:
            rejected.append(why)
            continue
        return {
            "adopted": True,
            "path": c["path"],
            "source": c["source"],
            "source_run_id": c["source_run_id"],
            "source_task_card_id": c["source_task_card_id"],
            "source_draft_id": c["source_draft_id"],
            "source_node_id": c["source_node_id"],
            "need_confirm": c["need_confirm"],
            "score": c["score"],
        }
    reason = rejected[0] if rejected else "no_candidate"
    return _s1_fallback(store, reason, {"rejected": rejected})


def _seam_before_run(store, node_id: int, query: str, *,
                     learning_write: bool = True) -> dict:
    """任务开始的唯一接缝：四开关全关时直接跳过，不写一行；
    ④/⑤ 任一开才建卡挂指纹（attach 不依赖④开关），只查候选/折叠计划，不改路由。

    总开关开时，入口 S1 在 reuse 候选里按冻结选序挑一个单节点 safe_read_file 路径，
    写进 out["auto_adopt"]，由 read_task 按它真执行；否则回原路径。
    """
    out = {"reuse": None, "compress": None, "errors": []}
    flags = _seam_on(store)
    out["flags"] = flags
    if not (flags[SWITCH_PATH_REUSE] or flags[SWITCH_PATH_COMPRESS]):
        out["skipped"] = "switches_off"
        return out
    if not effective_learning_write(store, learning_write):
        out["skipped"] = "learning_write_off"
        return out
    try:
        card_id = store.create_task_card(goal=query)
        out["task_card_id"] = card_id
        made = store.attach_task_fingerprint(
            card_id, objects=[], env={}, preconditions=[], redlines=[],
            inputs=[], outputs=[])
        if not made.get("ok"):
            out["errors"].append("fingerprint:" + str(made.get("reason")))
            return out
        if flags[SWITCH_PATH_REUSE]:
            out["reuse"] = store.find_similar_paths(task_card_id=card_id)
        if auto_learn_on(store):
            try:
                adopt = _s1_select(store, out.get("reuse") or {}, made.get("fp_sha"))
            except Exception as exc:
                adopt = _s1_fallback(store, "select_error",
                                     {"error": type(exc).__name__})
            out["auto_adopt"] = adopt
        if flags[SWITCH_PATH_COMPRESS]:
            out["compress"] = store.find_shortcut_candidates(task_card_id=card_id)
    except Exception as exc:
        out["errors"].append(type(exc).__name__ + ":" + str(exc)[:120])
    return out


def _s1_attach_source(store, adopt: dict, run_id: int) -> None:
    """把 auto_adopt 的来源补全（source_draft_id / source_node_id）并记 adopted 事件。"""
    if not adopt.get("adopted"):
        return
    nid = adopt["path"][0]
    src_run = adopt.get("source_run_id")
    draft_id = adopt.get("source_draft_id")
    anchor = adopt.get("source_node_id")
    if draft_id is None and adopt.get("source") == "find_similar_paths":
        try:
            rows = store.conn.execute(
                "SELECT id, node_id, origin FROM drafts WHERE status='approved'"
                " ORDER BY id").fetchall()
            for r in rows:
                try:
                    origin = json.loads(r["origin"] or "{}")
                except (ValueError, TypeError):
                    continue
                if not isinstance(origin, dict):
                    continue
                if origin.get("run_id") == src_run and origin.get("path") == adopt["path"]:
                    draft_id = int(r["id"])
                    anchor = r["node_id"]
                    break
        except Exception:
            pass
    adopt["source_draft_id"] = draft_id
    adopt["source_node_id"] = anchor
    try:
        store.add_event(run_id, nid, "auto_learn_adopted", "shadow", 0.0,
                        json.dumps({"v": 1, "path": adopt["path"],
                                    "source": adopt.get("source"),
                                    "source_run_id": src_run,
                                    "source_draft_id": draft_id,
                                    "source_node_id": anchor,
                                    "need_confirm": adopt.get("need_confirm")},
                                   ensure_ascii=False, sort_keys=True))
    except Exception:
        pass


def _settle_run(store, run_id: int, ok: bool, detail: str, *,
                node_id: Optional[int] = None,
                call_id: Optional[int] = None,
                duration_ms: Optional[int] = None,
                feedback: bool = True,
                learning_write: bool = True) -> dict:
    """先记检查点再落定：没检查点不许落定，已落定的 run 不改判。

    feedback=True 时落定后接一次自动判定并加权，这一步失败不影响落定本身。
    """
    validation = "success" if ok else "failed"
    _record_step(store, run_id, validation=validation, detail=detail,
                 node_id=node_id, call_id=call_id)
    run = store.get_run(run_id) or {}
    if (run.get("outcome") or "unknown") == "unknown":
        res = store.set_run_outcome(
            run_id, validation, "tool",
            duration_ms=duration_ms, corrections=0)
    else:
        res = {"changed": False, "outcome": run.get("outcome"),
               "verified_by": run.get("verified_by")}
    if feedback:
        if effective_learning_write(store, learning_write):
            fed = _auto_feedback(store, run_id, ok, detail)
            if isinstance(res, dict) and fed is not None:
                res = dict(res)
                res["feedback"] = {"applied": bool(fed.get("feedback_applied")),
                                   "score": fed.get("score")}
        elif isinstance(res, dict):
            res = dict(res)
            res["feedback"] = {"applied": False, "skipped": "learning_write_off"}
        seam = _seam_after_feedback(store, run_id, ok, detail,
                                    learning_write=learning_write)
        if isinstance(res, dict):
            res = dict(res)
            res["seam"] = seam
    return res


def default_roots(db_path: os.PathLike | str) -> list[Path]:
    """库同级 沙箱 目录：工作库在哪，允许根就在哪，不跨库共享。"""
    return [Path(db_path).resolve().parent / "沙箱"]


def resolve_target(raw: str, roots: Iterable[os.PathLike | str]) -> Path:
    """解析目标并做越界检查。

    判定用 resolve() 后的真实路径，`..` 与符号链接都会被展开，
    所以 `沙箱/../..` 这类写法绕不过去。
    """
    if not raw:
        raise TaskRejected("缺少 --file")
    p = Path(raw).expanduser()
    if not p.is_absolute():
        raise TaskRejected(f"必须是绝对路径：{raw}")
    try:
        real = p.resolve(strict=False)
    except OSError as exc:
        raise TaskRejected(f"路径无法解析：{raw}（{exc}）") from exc

    roots_real = []
    for root in roots:
        try:
            roots_real.append(Path(root).expanduser().resolve(strict=False))
        except OSError:
            continue
    for root in roots_real:
        if real == root or root in real.parents:
            return real
    allowed = "、".join(str(r) for r in roots_real) or "（无）"
    raise TaskRejected(f"路径越界，只允许读 {allowed}；请求的是 {real}")


def _describe_os_error(exc: OSError, path: Path) -> str:
    if isinstance(exc, FileNotFoundError):
        return f"文件不存在：{path}"
    if isinstance(exc, IsADirectoryError):
        return f"目标是目录不是文件：{path}"
    if isinstance(exc, PermissionError):
        return f"无权限读取：{path}"
    return f"{type(exc).__name__}：{exc}"


def _read_text(path: Path, max_bytes: int) -> tuple[str, dict]:
    """安全只读：先判空与超限，再按 UTF-8 严格解码。

    超限不截断读取——截断会让"读到了"这句话变假，直接判失败。
    编码错误同样不 replace，避免把坏字节当成正文写进事件。
    """
    if path.is_dir():
        raise TaskRejected(f"目标是目录不是文件：{path}")
    size = path.stat().st_size
    if size == 0:
        raise TaskRejected("空文件（0 字节），按契约判失败：没有可读内容")
    if size > max_bytes:
        raise TaskRejected(
            f"文件 {size} 字节超过上限 {max_bytes} 字节，拒绝整读")
    data = path.read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TaskRejected(
            f"不是 UTF-8 编码（{exc.reason} @ byte {exc.start}）") from exc
    lines = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
    return text, {"bytes": len(data), "lines": lines, "chars": len(text)}


def read_task(store, target: Path, *, node_id: int,
              max_bytes: int = DEFAULT_MAX_BYTES,
              learning_write: bool = True) -> dict:
    """跑一次真实的只读任务，返回可回溯的执行结果。

    目标不合法（越界/相对路径/节点不存在）直接抛 TaskRejected，
    库一行都不写；目标合法但读不成（不存在/无权限/空/超限/编码）
    照常进状态机，落一条 failed 事件。
    """
    if not store.get_node(node_id):
        raise TaskRejected(f"node#{node_id} 不存在，不能登记工具调用")

    before = _seam_before_run(store, node_id, f"只读任务：{target.name}",
                              learning_write=learning_write)
    adopt = before.get("auto_adopt") if isinstance(before.get("auto_adopt"), dict) else {}
    exec_path = adopt["path"] if adopt.get("adopted") is True else [node_id]
    exec_node = exec_path[0] if adopt.get("adopted") is True else node_id
    run_id = store.log_run(
        query=f"只读任务：{target.name}",
        path=list(exec_path),
        scores=[],
        candidates=0,
        epsilon=0.0,
        cold=1,
    )
    if before.get("task_card_id"):
        try:
            store.link_task_card_run(before["task_card_id"], run_id)
        except Exception as exc:
            before["errors"].append("link:" + type(exc).__name__)
    if adopt.get("adopted") is True:
        _s1_attach_source(store, adopt, run_id)
    call_id = store.log_tool_call(
        run_id, exec_path[0], TOOL_NAME, False,
        f"待执行：读取 {target}", status="pending")
    store.start_tool_call(call_id)
    started = time.monotonic()

    base = {"run_id": run_id, "call_id": call_id, "node_id": node_id,
            "target": str(target), "before": before}
    try:
        _text, facts = _read_text(target, max_bytes)
    except TaskRejected as exc:
        detail = f"读取失败：{exc}"
        settled = store.settle_tool_call(call_id, 0, detail)
        _settle_run(store, run_id, False, settled["detail"], node_id=exec_node,
                    call_id=call_id, learning_write=learning_write,
                    duration_ms=int((time.monotonic() - started) * 1000))
        return {**base, "ok": 0, "detail": settled["detail"],
                "event_id": settled["event_id"], "fed": (store.get_run(run_id) or {}).get("fed")}
    except OSError as exc:
        detail = f"读取失败：{_describe_os_error(exc, target)}"
        settled = store.settle_tool_call(call_id, 0, detail)
        _settle_run(store, run_id, False, settled["detail"], node_id=exec_node,
                    call_id=call_id, learning_write=learning_write,
                    duration_ms=int((time.monotonic() - started) * 1000))
        return {**base, "ok": 0, "detail": settled["detail"],
                "event_id": settled["event_id"], "fed": (store.get_run(run_id) or {}).get("fed")}

    digest = hashlib.sha256(_text.encode("utf-8")).hexdigest()[:12]
    detail = (f"读取成功：{target.name} {facts['bytes']} 字节 "
              f"{facts['lines']} 行 sha256={digest}")
    settled = store.settle_tool_call(call_id, 1, detail)
    seam = _settle_run(store, run_id, True, settled["detail"], node_id=exec_node,
                       call_id=call_id, learning_write=learning_write,
                       duration_ms=int((time.monotonic() - started) * 1000))
    return {**base, "ok": 1, "detail": settled["detail"],
            "event_id": settled["event_id"], "fed": (store.get_run(run_id) or {}).get("fed"),
            "seam": (seam or {}).get("seam")}


def read_task_request(store, raw_target: str, roots: Iterable[os.PathLike | str],
                      *, node_id: int, max_bytes: int = DEFAULT_MAX_BYTES,
                      learning_write: bool = True) -> dict:
    """MCP/API 入口：先登记请求，再把越界请求如实记为 denied。

    与 read_task 的差别：read_task 接受已解析路径；本函数接收原始请求，
    因而可以把“请求本身被拒绝”留成可审计事件。
    """
    if not store.get_node(node_id):
        raise TaskRejected(f"node#{node_id} 不存在，不能登记工具调用")

    before = _seam_before_run(
        store, node_id, f"只读任务请求：{Path(raw_target).name or raw_target}",
        learning_write=learning_write)
    adopt = before.get("auto_adopt") if isinstance(before.get("auto_adopt"), dict) else {}
    exec_path = adopt["path"] if adopt.get("adopted") is True else [node_id]
    run_id = store.log_run(
        query=f"只读任务请求：{Path(raw_target).name or raw_target}",
        path=list(exec_path), scores=[], candidates=0, epsilon=0.0, cold=1,
    )
    if before.get("task_card_id"):
        try:
            store.link_task_card_run(before["task_card_id"], run_id)
        except Exception as exc:
            before["errors"].append("link:" + type(exc).__name__)
    if adopt.get("adopted") is True:
        _s1_attach_source(store, adopt, run_id)
    call_id = store.log_tool_call(
        run_id, exec_path[0], TOOL_NAME, False,
        f"待执行：读取请求 {raw_target}", status="pending")
    base = {"run_id": run_id, "call_id": call_id, "node_id": node_id,
            "target": str(raw_target), "before": before}
    try:
        target = resolve_target(raw_target, roots)
    except TaskRejected as exc:
        ended = store.deny_tool_call(call_id, f"请求被拒绝：{exc}")
        _settle_run(store, run_id, False, ended["detail"], node_id=node_id,
                    call_id=call_id, duration_ms=0, learning_write=learning_write)
        return {**base, "ok": 0, "status": "denied",
                "detail": ended["detail"], "event_id": ended["event_id"], "fed": (store.get_run(run_id) or {}).get("fed")}

    store.start_tool_call(call_id)
    started = time.monotonic()
    try:
        _text, facts = _read_text(target, max_bytes)
    except TaskRejected as exc:
        detail = f"读取失败：{exc}"
        settled = store.settle_tool_call(call_id, 0, detail)
        _settle_run(store, run_id, False, settled["detail"], node_id=node_id,
                    call_id=call_id, learning_write=learning_write,
                    duration_ms=int((time.monotonic() - started) * 1000))
        return {**base, "ok": 0, "status": "failed",
                "detail": settled["detail"], "event_id": settled["event_id"], "fed": (store.get_run(run_id) or {}).get("fed")}
    except OSError as exc:
        detail = f"读取失败：{_describe_os_error(exc, target)}"
        settled = store.settle_tool_call(call_id, 0, detail)
        _settle_run(store, run_id, False, settled["detail"], node_id=node_id,
                    call_id=call_id, learning_write=learning_write,
                    duration_ms=int((time.monotonic() - started) * 1000))
        return {**base, "ok": 0, "status": "failed",
                "detail": settled["detail"], "event_id": settled["event_id"], "fed": (store.get_run(run_id) or {}).get("fed")}

    digest = hashlib.sha256(_text.encode("utf-8")).hexdigest()[:12]
    detail = (f"读取成功：{target.name} {facts['bytes']} 字节 "
              f"{facts['lines']} 行 sha256={digest}")
    settled = store.settle_tool_call(call_id, 1, detail)
    _settle_run(store, run_id, True, settled["detail"], node_id=node_id,
                call_id=call_id, learning_write=learning_write,
                duration_ms=int((time.monotonic() - started) * 1000))
    return {**base, "ok": 1, "status": "success",
            "detail": settled["detail"], "event_id": settled["event_id"], "fed": (store.get_run(run_id) or {}).get("fed")}


def recover_stale(store, older_than: int = DEFAULT_STALE_SECONDS) -> list:
    """收口执行中断：running 超过阈值还没回填的，记为 expired。

    不伪造成功，也不删掉那条 call——它留着，能看出这次执行断在哪里。
    """
    cutoff = time.time() - max(1, int(older_than))
    rows = [dict(r) for r in store.conn.execute(
        "SELECT * FROM tool_calls WHERE status='running' AND created_at < ?"
        " ORDER BY id", (cutoff,)).fetchall()]
    done = []
    for row in rows:
        detail = (f"执行中断：running 超过 {int(older_than)}s 无回填，"
                  f"按 expired 收口（tool={row['tool']}）")
        settled = store.expire_tool_call(row["id"], detail)
        if row["run_id"]:
            # 中断也是可复盘的一步：只绑 call，不猜节点；已落定的 run 不改判。
            _settle_run(store, row["run_id"], False, settled["detail"],
                        call_id=row["id"], duration_ms=0, feedback=False)
        done.append({"call_id": row["id"], "run_id": row["run_id"],
                     "node_id": row["node_id"], "event_id": settled["event_id"],
                     "detail": settled["detail"]})
    return done


def trace_call(store, call_id: int) -> Optional[dict]:
    """把一条 call 回溯到 run / node / 事件，用于验收取证。"""
    row = store.conn.execute(
        "SELECT * FROM tool_calls WHERE id=?", (call_id,)).fetchone()
    if not row:
        return None
    call = dict(row)
    events = [dict(r) for r in store.conn.execute(
        "SELECT id, kind, scope, detail, run_id, node_id, call_id"
        " FROM events WHERE call_id=? ORDER BY id", (call_id,)).fetchall()]
    run = store.get_run(call["run_id"]) if call["run_id"] else None
    node = store.get_node(call["node_id"])
    return {
        "call": call,
        "events": events,
        "run": {"id": run["id"], "query": run["query"]} if run else None,
        "node": {"id": node["id"], "title": node["title"]} if node else None,
    }
