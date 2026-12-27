# -*- coding: utf-8 -*-
from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata

from switch_gate import SWITCH_PATH_REUSE, switch_on
from auto_learn import effective_on

SPEC_VERSION = "route_reuse_v1"
ROUTE_REUSE_WEAK_FLOOR = 0.30
ROUTE_REUSE_TEXT_HINT_KEY = "merge_threshold"
ROUTE_REUSE_SWITCH_KEY = SWITCH_PATH_REUSE
REUSE_KINDS = ("route_reuse_switch", "route_reuse_blocked",
               "route_reuse_candidate_listed", "route_reuse_refused",
               "route_reuse_no_hit", "route_reuse_replay_planned")
READ_ONLY_ACTIONS_V1 = frozenset()
SHADOW = "shadow"
ENV_KEYS = ("os", "cwd", "runtime", "network")


def _norm_text(v) -> str:
    s = unicodedata.normalize("NFKC", str(v)).strip()
    return re.sub(r"\s+", " ", s).lower()


def _dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _norm_json_value(v):
    if isinstance(v, str):
        return _norm_text(v)
    if v is None or isinstance(v, (bool, int, float)):
        return v
    if isinstance(v, (list, tuple)):
        return [_norm_json_value(x) for x in v]
    if isinstance(v, dict):
        return {_norm_text(k): _norm_json_value(val) for k, val in v.items()}
    raise ValueError(f"不支持的取值类型：{type(v).__name__}")


def _norm_objects(objects) -> list:
    if objects is None:
        return []
    if not isinstance(objects, (list, tuple)):
        raise ValueError("objects 必须是数组")
    out = []
    for item in objects:
        if not isinstance(item, dict):
            raise ValueError("objects 的每一项必须是对象")
        t = item.get("type")
        n = item.get("name")
        if not isinstance(t, str) or not isinstance(n, str):
            raise ValueError("objects 项必须提供字符串 type 与 name")
        tn, nn = _norm_text(t), _norm_text(n)
        if not tn or not nn:
            raise ValueError("objects 的 type/name 不能为空")
        out.append({"type": tn, "name": nn})
    out.sort(key=lambda o: (o["type"], o["name"]))
    return out


def _norm_env(env) -> dict:
    out = {k: None for k in ENV_KEYS}
    if env is None:
        return out
    if not isinstance(env, dict):
        raise ValueError("env 必须是对象")
    for k in ENV_KEYS:
        v = env.get(k)
        if v is None:
            out[k] = None
        elif isinstance(v, str):
            out[k] = _norm_text(v) or None
        else:
            raise ValueError("env 的值必须是字符串或 null")
    return out


def _norm_key(v):
    if v is None:
        return None
    if not isinstance(v, str):
        raise ValueError("key 必须是字符串或 null")
    k = _norm_text(v)
    return k or None


def _norm_preconditions(items) -> list:
    if items is None:
        return []
    if not isinstance(items, (list, tuple)):
        raise ValueError("preconditions 必须是数组")
    out = []
    for it in items:
        if not isinstance(it, dict):
            raise ValueError("preconditions 项必须是对象")
        if "kind" not in it:
            raise ValueError("preconditions 项缺少 kind")
        kind = it.get("kind")
        if kind not in ("must", "must_not"):
            raise ValueError("preconditions 的 kind 只能是 must 或 must_not")
        p = {"key": _norm_key(it.get("key")), "kind": kind,
             "value": _norm_json_value(it.get("value"))}
        if "text" in it and it.get("text") is not None:
            if not isinstance(it.get("text"), str):
                raise ValueError("preconditions 的 text 必须是字符串")
            p["text"] = _norm_text(it.get("text"))
        out.append(p)
    return out


def _norm_redlines(items) -> list:
    if items is None:
        return []
    if not isinstance(items, (list, tuple)):
        raise ValueError("redlines 必须是数组")
    out = []
    for it in items:
        if not isinstance(it, dict):
            raise ValueError("redlines 项必须是对象")
        text = it.get("text")
        if not isinstance(text, str) or not _norm_text(text):
            raise ValueError("redlines 项必须带非空 text")
        kind = it.get("kind")
        if not isinstance(kind, str) or not _norm_text(kind):
            raise ValueError("redlines 项必须带非空 kind")
        out.append({"key": _norm_key(it.get("key")), "kind": _norm_text(kind),
                    "text": _norm_text(text)})
    return out


def _norm_str_list(items, field) -> list:
    if items is None:
        return []
    if not isinstance(items, (list, tuple)):
        raise ValueError(f"{field} 必须是数组")
    out = []
    for x in items:
        if not isinstance(x, str):
            raise ValueError(f"{field} 的每一项必须是字符串")
        nx = _norm_text(x)
        if not nx:
            raise ValueError(f"{field} 的每一项不能为空")
        out.append(nx)
    return out


def _build_fp(goal, objects, env, preconditions, redlines, inputs, outputs):
    if not isinstance(goal, str):
        raise ValueError("goal 必须是字符串")
    g = _norm_text(goal)
    if not g:
        raise ValueError("goal 不能为空")
    fp = {
        "v": 1,
        "goal": g,
        "objects": _norm_objects(objects),
        "env": _norm_env(env),
        "preconditions": _norm_preconditions(preconditions),
        "redlines": _norm_redlines(redlines),
        "inputs": _norm_str_list(inputs, "inputs"),
        "outputs": _norm_str_list(outputs, "outputs"),
    }
    raw = _dumps(fp)
    sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return fp, raw, sha


def _validate_fp_obj(fp) -> bool:
    if not isinstance(fp, dict):
        return False
    if fp.get("v") != 1:
        return False
    keys = {"v", "goal", "objects", "env", "preconditions", "redlines", "inputs", "outputs"}
    if set(fp.keys()) != keys:
        return False
    if not isinstance(fp.get("goal"), str) or not _norm_text(fp["goal"]):
        return False
    if not isinstance(fp.get("objects"), list):
        return False
    for o in fp["objects"]:
        if not isinstance(o, dict):
            return False
        if not isinstance(o.get("type"), str) or not isinstance(o.get("name"), str):
            return False
    env = fp.get("env")
    if not isinstance(env, dict) or set(env.keys()) != set(ENV_KEYS):
        return False
    for k in ENV_KEYS:
        if env.get(k) is not None and not isinstance(env.get(k), str):
            return False
    pres = fp.get("preconditions")
    if not isinstance(pres, list):
        return False
    for p in pres:
        if not isinstance(p, dict):
            return False
        if p.get("kind") not in ("must", "must_not"):
            return False
        if "key" not in p or "value" not in p:
            return False
    reds = fp.get("redlines")
    if not isinstance(reds, list):
        return False
    for r in reds:
        if not isinstance(r, dict):
            return False
        if not isinstance(r.get("kind"), str) or not isinstance(r.get("text"), str):
            return False
        if not _norm_text(r.get("text")):
            return False
        if "key" not in r:
            return False
    for f in ("inputs", "outputs"):
        val = fp.get(f)
        if not isinstance(val, list) or any(not isinstance(x, str) for x in val):
            return False
    return True


def _parse_fp(raw):
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        fp = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not _validate_fp_obj(fp):
        return None
    return fp


def _eff_key(item):
    k = item.get("key")
    if k is not None:
        return k
    t = item.get("text")
    if isinstance(t, str) and t:
        return t
    return None


def _index_items(items) -> dict:
    out = {}
    for it in items:
        k = _eff_key(it)
        if k is not None and k not in out:
            out[k] = it
    return out


def _opposite(a, b) -> bool:
    return (a == "must" and b == "must_not") or (a == "must_not" and b == "must")


def _has_conflict(items_a, items_b) -> bool:
    ia, ib = _index_items(items_a), _index_items(items_b)
    for k in sorted(set(ia) & set(ib)):
        if _opposite(ia[k].get("kind"), ib[k].get("kind")):
            return True
    for x in items_a:
        if x.get("key") is None and x.get("text"):
            for y in items_b:
                if x.get("text") == y.get("text") and _opposite(x.get("kind"), y.get("kind")):
                    return True
    for y in items_b:
        if y.get("key") is None and y.get("text"):
            for x in items_a:
                if y.get("text") == x.get("text") and _opposite(y.get("kind"), x.get("kind")):
                    return True
    return False


def _precondition_mismatches(a, b) -> list:
    ia, ib = _index_items(a), _index_items(b)
    mism = []
    for k in sorted(set(ia) | set(ib)):
        if k not in ia or k not in ib:
            mism.append(k)
            continue
        x, y = ia[k], ib[k]
        if x.get("kind") != y.get("kind"):
            mism.append(k)
        elif _dumps(x.get("value")) != _dumps(y.get("value")):
            mism.append(k)
    if not mism and _dumps(a) != _dumps(b):
        mism.append("preconditions")
    return mism


def _grams(text) -> set:
    t = "".join(ch for ch in str(text or "").lower() if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
    if len(t) < 2:
        return {t} if t else set()
    return {t[i:i + 2] for i in range(len(t) - 1)}


def _text_sim(a, b) -> float:
    if a == b:
        return 1.0
    ga, gb = _grams(a), _grams(b)
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / len(ga | gb)


def _pre_diff(a, b, mism_keys) -> list:
    ia, ib = _index_items(a), _index_items(b)
    out = []
    for k in sorted(set(ia) | set(ib)):
        if k in mism_keys:
            st = "mismatch"
        elif k not in ia or k not in ib:
            st = "missing"
        else:
            st = "same"
        out.append({"key": k, "status": st})
    return out


def _line_diff(a, b) -> list:
    ia, ib = _index_items(a), _index_items(b)
    out = []
    for k in sorted(set(ia) | set(ib)):
        if k not in ia or k not in ib:
            st = "missing"
        elif _dumps(ia[k]) == _dumps(ib[k]):
            st = "same"
        else:
            st = "changed"
        out.append({"key": k, "status": st})
    return out


def _judge_pair(qfp, cfp, threshold) -> dict:
    if _has_conflict(qfp.get("redlines", []), cfp.get("redlines", [])):
        return {"refused": "redline_conflict"}
    if _has_conflict(qfp.get("preconditions", []), cfp.get("preconditions", [])):
        return {"refused": "precondition_conflict"}
    qobj = {(o["type"], o["name"]) for o in qfp.get("objects", [])}
    cobj = {(o["type"], o["name"]) for o in cfp.get("objects", [])}
    if (qobj or cobj) and not (qobj & cobj):
        return {"skip": True}
    goal_eq = qfp.get("goal") == cfp.get("goal")
    goal_sim = 1.0 if goal_eq else _text_sim(qfp.get("goal", ""), cfp.get("goal", ""))
    if not goal_eq and goal_sim < threshold:
        return {"skip": True}
    objects_eq = qfp.get("objects") == cfp.get("objects")
    env_eq = qfp.get("env") == cfp.get("env")
    pre_eq = _dumps(qfp.get("preconditions", [])) == _dumps(cfp.get("preconditions", []))
    red_eq = _dumps(qfp.get("redlines", [])) == _dumps(cfp.get("redlines", []))
    in_eq = qfp.get("inputs") == cfp.get("inputs")
    out_eq = qfp.get("outputs") == cfp.get("outputs")
    mism_keys = _precondition_mismatches(qfp.get("preconditions", []), cfp.get("preconditions", []))
    conflicts = [{"kind": "precondition_mismatch", "key": k, "need_confirm": True}
                 for k in mism_keys]
    all_eq = goal_eq and objects_eq and env_eq and pre_eq and red_eq and in_eq and out_eq
    if all_eq and not conflicts:
        level = "exact"
        score = 1.0
        need_confirm = False
    else:
        obj_score = 1.0 if objects_eq else 0.5
        score = (0.40 * goal_sim + 0.20 * obj_score
                 + 0.10 * (1.0 if env_eq else 0.0)
                 + 0.10 * (1.0 if (pre_eq and not conflicts) else 0.0)
                 + 0.05 * (1.0 if red_eq else 0.0)
                 + 0.075 * (1.0 if in_eq else 0.0)
                 + 0.075 * (1.0 if out_eq else 0.0))
        score = round(score, 6)
        if score >= threshold:
            level = "structural"
        elif score >= ROUTE_REUSE_WEAK_FLOOR:
            level = "weak"
        else:
            return {"skip": True}
        need_confirm = True
    diff = {
        "goal": "same" if goal_eq else "changed",
        "objects": "same" if objects_eq else "changed",
        "env": "same" if env_eq else "changed",
        "inputs": "same" if in_eq else "changed",
        "outputs": "same" if out_eq else "changed",
        "preconditions": _pre_diff(qfp.get("preconditions", []),
                                   cfp.get("preconditions", []), mism_keys),
        "redlines": _line_diff(qfp.get("redlines", []), cfp.get("redlines", [])),
    }
    return {"level": level, "score": score, "need_confirm": need_confirm,
            "conflicts": conflicts, "diff": diff}


class PathReuseMixin:
    def _rr_on(self) -> bool:
        return effective_on(self, ROUTE_REUSE_SWITCH_KEY)

    def _rr_event(self, kind, detail) -> dict:
        payload = {"v": 1, "spec_version": SPEC_VERSION}
        payload.update(detail or {})
        self.add_event(None, None, kind, SHADOW, 0.0, _dumps(payload))
        return payload

    def _rr_blocked(self) -> dict:
        self._rr_event("route_reuse_blocked", {"reason": "route_reuse_disabled"})
        return {"ok": False, "reason": "route_reuse_disabled", "spec_version": SPEC_VERSION}

    def _rr_refused(self, reason: str) -> dict:
        self._rr_event("route_reuse_refused", {"reason": reason})
        return {"ok": False, "reason": reason, "spec_version": SPEC_VERSION}

    def _rr_case_eligibility(self, run_id, outcome) -> dict:
        if outcome != "success":
            return {"eligible": False, "status": "outcome_not_success", "steps": None}
        steps = self.list_run_steps(run_id)
        if not steps:
            return {"eligible": False, "status": "trace_missing", "steps": []}
        if all(s.get("validation") == "failed" for s in steps):
            return {"eligible": False, "status": "trace_contradiction", "steps": steps}
        return {"eligible": True, "status": "ok", "steps": steps}

    def _rr_governance(self, run_id, steps) -> dict:
        nids = set()
        for s in steps or []:
            try:
                raw = json.loads(s.get("node_ids") or "[]")
            except (ValueError, TypeError):
                raw = []
            if not isinstance(raw, list):
                raw = []
            for x in raw:
                if isinstance(x, int) and not isinstance(x, bool):
                    nids.add(x)
        rrow = self.conn.execute(
            "SELECT path FROM runs WHERE id=?", (run_id,)).fetchone()
        if rrow is not None:
            try:
                rpath = json.loads(rrow["path"] or "[]")
            except (ValueError, TypeError):
                rpath = []
            if isinstance(rpath, list):
                for x in rpath:
                    if isinstance(x, int) and not isinstance(x, bool):
                        nids.add(x)
        if not nids:
            return {"verified": False, "status": "no_nodes", "nodes": []}
        out = []
        bad = []
        for nid in sorted(nids):
            nrow = self.conn.execute(
                "SELECT id, status FROM nodes WHERE id=?", (nid,)).fetchone()
            if nrow is None:
                out.append({"node_id": nid, "status": "missing", "approved": False})
                bad.append("node_missing")
                continue
            st = nrow["status"]
            arow = self.conn.execute(
                "SELECT id FROM drafts WHERE node_id=? AND status='approved'"
                " ORDER BY id LIMIT 1", (nid,)).fetchone()
            approved = arow is not None
            out.append({"node_id": nid, "status": st, "approved": approved})
            if st != "active":
                bad.append("node_" + str(st))
            elif not approved:
                bad.append("not_promoted")
        if not bad:
            return {"verified": True, "status": "approved", "nodes": out}
        status = bad[0]
        return {"verified": False, "status": status, "nodes": out}

    def _rr_limit(self, limit) -> int:
        if limit is None:
            limit = int(self.get_param("top_k"))
        elif isinstance(limit, bool):
            raise ValueError("limit 不能是 bool")
        else:
            try:
                limit = int(limit)
            except (TypeError, ValueError):
                raise ValueError("limit 必须是整数") from None
        return max(1, min(5, limit))

    def set_path_reuse(self, enabled: bool) -> dict:
        if not isinstance(enabled, bool):
            raise ValueError("enabled 必须是 bool")
        on = bool(enabled)
        self.conn.execute(
            "INSERT INTO params(k, v) VALUES (?, ?) "
            "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (ROUTE_REUSE_SWITCH_KEY, 1.0 if on else 0.0))
        self.conn.commit()
        self._rr_event("route_reuse_switch", {"enabled": on})
        return {"ok": True, "enabled": on, "spec_version": SPEC_VERSION}

    def create_task_fingerprint(self, goal, objects=None, env=None, preconditions=None,
                                redlines=None, inputs=None, outputs=None, traits=None) -> dict:
        if not self._rr_on():
            return self._rr_blocked()
        if self.conn.in_transaction:
            self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            traits_json = self._json_str_list(traits, "traits")
            fp, raw, sha = _build_fp(goal, objects, env, preconditions, redlines,
                                     inputs, outputs)
            reds_json = json.dumps([r["text"] for r in fp["redlines"]],
                                   ensure_ascii=False)
            cur = self.conn.execute(
                "INSERT INTO task_cards(goal, redlines, traits, fingerprint, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (fp["goal"], reds_json, traits_json, raw, time.time()))
            cid = int(cur.lastrowid)
            self.conn.commit()
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise
        return {"ok": True, "task_card_id": cid, "fp_sha": sha,
                "spec_version": SPEC_VERSION}

    def attach_task_fingerprint(self, card_id, objects=None, env=None, preconditions=None,
                                redlines=None, inputs=None, outputs=None) -> dict:
        if not (self._rr_on() or self._rc_on()):
            return {"ok": False, "reason": "switches_off"}
        row = self.conn.execute(
            "SELECT id, goal FROM task_cards WHERE id=?", (card_id,)).fetchone()
        if row is None:
            return {"ok": False, "reason": "task_card_missing"}
        fp, raw, sha = _build_fp(row["goal"], objects, env, preconditions, redlines,
                                 inputs, outputs)
        reds_json = json.dumps([r["text"] for r in fp["redlines"]], ensure_ascii=False)
        self.conn.execute(
            "UPDATE task_cards SET fingerprint=?, redlines=? WHERE id=?",
            (raw, reds_json, int(card_id)))
        self.conn.commit()
        return {"ok": True, "task_card_id": int(card_id), "fp_sha": sha,
                "spec_version": SPEC_VERSION}

    def find_similar_paths(self, *, task_card_id=None, fp_sha=None, limit=None) -> dict:
        if (task_card_id is None) == (fp_sha is None):
            raise ValueError("task_card_id 与 fp_sha 必须且只能给一个")
        if not self._rr_on():
            return self._rr_blocked()
        lim = self._rr_limit(limit)
        threshold = float(self.get_param(ROUTE_REUSE_TEXT_HINT_KEY))
        qfp = None
        q_card_id = None
        if task_card_id is not None:
            row = self.conn.execute(
                "SELECT * FROM task_cards WHERE id=?", (task_card_id,)).fetchone()
            q_card_id = task_card_id
            if row is not None:
                qfp = _parse_fp(row["fingerprint"])
        else:
            if not isinstance(fp_sha, str):
                raise ValueError("fp_sha 必须是字符串")
            for row in self.conn.execute(
                    "SELECT fingerprint FROM task_cards WHERE fingerprint IS NOT NULL"
                    " ORDER BY id").fetchall():
                raw = row["fingerprint"]
                if hashlib.sha256(raw.encode("utf-8")).hexdigest() == fp_sha:
                    parsed = _parse_fp(raw)
                    if parsed is not None:
                        qfp = parsed
                        break
        candidates = []
        refused = []
        rows = self.conn.execute(
            "SELECT tcr.task_card_id AS task_card_id, tcr.run_id AS run_id,"
            " r.outcome AS outcome, r.verified_by AS verified_by, r.path AS path,"
            " tc.fingerprint AS fingerprint"
            " FROM task_card_runs tcr"
            " JOIN task_cards tc ON tc.id = tcr.task_card_id"
            " JOIN runs r ON r.id = tcr.run_id"
            " ORDER BY tcr.run_id ASC").fetchall()
        for row in rows:
            cid = int(row["task_card_id"])
            run_id = int(row["run_id"])
            if q_card_id is not None and cid == int(q_card_id):
                continue
            if qfp is None:
                continue
            cfp = _parse_fp(row["fingerprint"])
            if cfp is None:
                continue
            verdict = _judge_pair(qfp, cfp, threshold)
            if verdict.get("refused"):
                refused.append({"run_id": run_id, "reason": verdict["refused"]})
                continue
            if verdict.get("skip"):
                continue
            elig = self._rr_case_eligibility(run_id, row["outcome"])
            if elig["status"] == "outcome_not_success":
                continue
            if not elig["eligible"]:
                refused.append({"run_id": run_id, "reason": elig["status"]})
                continue
            gov = self._rr_governance(run_id, elig["steps"])
            if not gov["verified"]:
                refused.append({"run_id": run_id, "reason": "governance_" + gov["status"]})
                continue
            candidates.append(self._rr_candidate(row, cid, run_id, elig["steps"], verdict, gov))
        candidates.sort(key=lambda c: (-float(c["score"]), int(c["run_id"])))
        candidates = candidates[:lim]
        if refused:
            reasons = []
            for x in refused:
                if x["reason"] not in reasons:
                    reasons.append(x["reason"])
            self._rr_event("route_reuse_refused", {"reasons": reasons})
        elif candidates:
            self._rr_event("route_reuse_candidate_listed",
                           {"count": len(candidates),
                            "levels": [c["level"] for c in candidates]})
        else:
            self._rr_event("route_reuse_no_hit", {})
        return {
            "spec_version": SPEC_VERSION,
            "query": {"task_card_id": task_card_id if task_card_id is not None else None,
                      "fp_sha": fp_sha if fp_sha is not None else None},
            "candidates": candidates,
            "refused": refused,
            "fallback": "route" if not candidates else "none",
            "notes": [],
        }

    def _rr_candidate(self, row, cid, run_id, steps, verdict, gov=None) -> dict:
        try:
            path = json.loads(row["path"] or "[]")
        except (ValueError, TypeError):
            path = []
        if not isinstance(path, list):
            path = []
        trace = []
        trace_nodes = []
        for s in steps:
            try:
                nids = json.loads(s.get("node_ids") or "[]")
            except (ValueError, TypeError):
                nids = []
            if not isinstance(nids, list):
                nids = []
            nids = [int(x) for x in nids
                    if isinstance(x, int) and not isinstance(x, bool)]
            trace.append({"step_index": int(s["step_index"]), "node_ids": nids,
                          "validation": s.get("validation") or "unknown"})
            trace_nodes.extend(nids)
        path_ids = [int(x) for x in path
                    if isinstance(x, int) and not isinstance(x, bool)]
        side = []
        seen = set()
        for nid in trace_nodes:
            if nid in seen:
                continue
            seen.add(nid)
            nrow = self.conn.execute(
                "SELECT tool FROM nodes WHERE id=?", (nid,)).fetchone()
            tool = ""
            if nrow is not None and nrow["tool"]:
                tool = _norm_text(nrow["tool"])
            action = tool or "unknown"
            side.append({"node_id": nid, "action": action,
                         "need_confirm": action not in READ_ONLY_ACTIONS_V1})
        vb = row["verified_by"]
        if vb in ("", "none"):
            vb = None
        return {
            "level": verdict["level"],
            "score": float(verdict["score"]),
            "need_confirm": bool(verdict["need_confirm"]),
            "run_id": run_id,
            "task_card_id": cid,
            "outcome": row["outcome"],
            "verified_by": vb,
            "recommended_path": path,
            "actual_trace": trace,
            "path_vs_trace_diff": {
                "in_path_not_in_trace": sorted(set(path_ids) - set(trace_nodes)),
                "in_trace_not_in_path": sorted(set(trace_nodes) - set(path_ids)),
            },
            "diff": verdict["diff"],
            "conflicts": verdict["conflicts"],
            "side_effects": side,
            "governance": gov or {"verified": False, "status": "unknown", "nodes": []},
        }

    def plan_replay(self, source_run_id, task_card_id) -> dict:
        if not self._rr_on():
            return self._rr_blocked()
        if task_card_id is None:
            raise ValueError("task_card_id 必填")
        card_row = self.conn.execute(
            "SELECT * FROM task_cards WHERE id=?", (task_card_id,)).fetchone()
        if card_row is None:
            return self._rr_refused("missing_target_task_card")
        raw_fp = card_row["fingerprint"]
        if raw_fp is None or (isinstance(raw_fp, str) and not raw_fp.strip()):
            return self._rr_refused("missing_target_fingerprint")
        target_fp = _parse_fp(raw_fp)
        if target_fp is None:
            return self._rr_refused("invalid_target_fingerprint")
        run_row = self.conn.execute(
            "SELECT * FROM runs WHERE id=?", (source_run_id,)).fetchone()
        if run_row is None:
            return self._rr_refused("route_reuse_not_eligible")
        elig = self._rr_case_eligibility(source_run_id, run_row["outcome"])
        if not elig["eligible"]:
            return self._rr_refused("route_reuse_not_eligible")
        steps = elig["steps"]
        gov = self._rr_governance(source_run_id, steps)
        if not gov["verified"]:
            return self._rr_refused("governance_" + gov["status"])
        try:
            path = json.loads(run_row["path"] or "[]")
        except (ValueError, TypeError):
            path = []
        if not isinstance(path, list) or not path:
            return self._rr_refused("route_reuse_not_eligible")
        link = self.get_task_card_run(source_run_id)
        if link is None:
            return self._rr_refused("route_reuse_not_eligible")
        src_card = self.conn.execute(
            "SELECT * FROM task_cards WHERE id=?", (link["task_card_id"],)).fetchone()
        src_fp = _parse_fp(src_card["fingerprint"]) if src_card is not None else None
        if src_fp is None:
            return self._rr_refused("route_reuse_not_eligible")
        threshold = float(self.get_param(ROUTE_REUSE_TEXT_HINT_KEY))
        verdict = _judge_pair(target_fp, src_fp, threshold)
        if (verdict.get("refused") or verdict.get("skip")
                or verdict.get("level") not in ("exact", "structural")):
            return self._rr_refused("route_reuse_not_eligible")
        level = verdict["level"]
        plan_steps = []
        for s in steps:
            try:
                tids = json.loads(s.get("tool_call_ids") or "[]")
            except (ValueError, TypeError):
                tids = []
            if not isinstance(tids, list):
                tids = []
            actions = []
            for tid in tids:
                tool_name = "unknown"
                if isinstance(tid, int) and not isinstance(tid, bool):
                    trow = self.conn.execute(
                        "SELECT tool FROM tool_calls WHERE id=?", (tid,)).fetchone()
                    if (trow is not None and isinstance(trow["tool"], str)
                            and trow["tool"].strip()):
                        tool_name = _norm_text(trow["tool"])
                actions.append({"tool_call_id": tid, "tool": tool_name,
                                "need_confirm": tool_name not in READ_ONLY_ACTIONS_V1})
            if not actions:
                actions = [{"tool_call_id": None, "tool": "unknown",
                            "need_confirm": True}]
            resolved = [a["tool"] for a in actions if a["tool"] != "unknown"]
            if not resolved:
                step_action = "unknown"
            elif len(resolved) == 1:
                step_action = resolved[0]
            else:
                step_action = resolved
            try:
                nids = json.loads(s.get("node_ids") or "[]")
            except (ValueError, TypeError):
                nids = []
            if not isinstance(nids, list):
                nids = []
            nids = [x for x in nids if isinstance(x, int) and not isinstance(x, bool)]
            if len(nids) == 1:
                node_id_val = nids[0]
            elif nids:
                node_id_val = nids
            else:
                node_id_val = None
            plan_steps.append({
                "step_index": int(s["step_index"]),
                "node_id": node_id_val,
                "actions": actions,
                "action": step_action,
                "side_effect": "unknown",
                "need_confirm": bool(any(a["need_confirm"] for a in actions)),
            })
        plan = {
            "spec_version": SPEC_VERSION,
            "source_run_id": int(source_run_id),
            "task_card_id": int(task_card_id),
            "level": level,
            "steps": plan_steps,
            "need_confirm": any(bool(x["need_confirm"]) for x in plan_steps),
            "executed": False,
            "governance": gov,
        }
        self._rr_event("route_reuse_replay_planned", {
            "steps": len(plan_steps),
            "need_confirm_count": sum(1 for x in plan_steps if x["need_confirm"]),
        })
        return {"ok": True, "plan": plan, "spec_version": SPEC_VERSION}
