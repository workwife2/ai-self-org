# -*- coding: utf-8 -*-
from __future__ import annotations

import json

import attribution_ledger
from path_reuse import READ_ONLY_ACTIONS_V1, SHADOW, _dumps, _norm_text, _parse_fp
from switch_gate import SWITCH_PATH_COMPRESS, switch_on
from auto_learn import effective_on

SPEC_VERSION = "route_compress_v1"
COMPRESS_SWITCH_KEY = SWITCH_PATH_COMPRESS
COMPRESS_VOTES_NEEDED = 2
COMPRESS_KINDS = ("route_compress_switch", "route_compress_blocked",
                  "route_compress_candidate_listed", "route_compress_refused",
                  "route_compress_no_hit", "route_compress_planned")
COMPRESS_COST_DIMS = ("node_count", "step_count", "duration_ms", "tool_calls",
                      "fix_count", "risk_count", "need_confirm_count")
COMPRESS_VERIFIED_BY = ("user", "tool", "fact")
COMPRESS_STEP_VALIDATIONS = ("success", "partial", "unknown")
COMPRESS_POLICY = {"version": SPEC_VERSION, "votes_needed": COMPRESS_VOTES_NEEDED,
                   "require_verified_by": ["user", "tool", "fact"]}
COMPRESS_PLAN_ITEMS = {"before": 2, "after": 1, "reduced": True}
COMPRESS_NOTE = "只减少计划项；真实执行 7 维不劣于原路径（允许全相等）；不宣称真实耗时/步骤更少"
COMPRESS_TITLE = "表示层宏动作压缩"


def _c_is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _c_json_list(raw) -> list:
    try:
        out = json.loads(raw or "[]")
    except (ValueError, TypeError):
        return []
    return out if isinstance(out, list) else []


def _c_single_node(step):
    nodes = _c_json_list(step.get("node_ids"))
    if len(nodes) != 1:
        return None
    n = nodes[0]
    return n if _c_is_int(n) else None


def _c_adjacent(s1, s2) -> bool:
    a = s1.get("step_index")
    b = s2.get("step_index")
    if not _c_is_int(a) or not _c_is_int(b):
        return False
    return int(b) - int(a) == 1


def _c_redlines_missing(raw) -> bool:
    if raw is None:
        return True
    if isinstance(raw, str) and not raw.strip():
        return True
    return False


class PathCompressMixin:
    def _rc_on(self) -> bool:
        return effective_on(self, COMPRESS_SWITCH_KEY)

    def set_path_compress(self, enabled: bool) -> dict:
        if not isinstance(enabled, bool):
            raise ValueError("enabled 必须是 bool")
        on = bool(enabled)
        self.conn.execute(
            "INSERT INTO params(k, v) VALUES (?, ?) "
            "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (COMPRESS_SWITCH_KEY, 1.0 if on else 0.0))
        self.conn.commit()
        self._rc_event("route_compress_switch", {"enabled": on})
        return {"ok": True, "enabled": on, "spec_version": SPEC_VERSION}

    def _rc_policy(self) -> dict:
        return {"version": SPEC_VERSION, "votes_needed": COMPRESS_VOTES_NEEDED,
                "require_verified_by": ["user", "tool", "fact"]}

    def _rc_event(self, kind: str, detail: dict | None = None) -> dict:
        payload = {"v": 1, "spec_version": SPEC_VERSION}
        if detail:
            payload.update(detail)
        det = _dumps(payload)
        self.add_event(None, None, kind, SHADOW, 0.0, det, True, max(400, len(det)))
        return payload

    def _rc_blocked(self) -> dict:
        self._rc_event("route_compress_blocked", {"reason": "route_compress_disabled"})
        return {"ok": False, "reason": "route_compress_disabled",
                "spec_version": SPEC_VERSION}

    def _rc_refuse(self, reason: str, *, task_card_id=None, node_pair=None, votes=0,
                   run_ids=None, source_run_id=None) -> dict:
        detail = {"task_card_id": task_card_id, "node_pair": node_pair,
                  "votes": int(votes or 0), "needed": COMPRESS_VOTES_NEEDED,
                  "run_ids": list(run_ids or []), "policy": self._rc_policy(),
                  "reason": reason}
        if source_run_id is not None:
            detail["source_run_id"] = source_run_id
        self._rc_event("route_compress_refused", detail)
        return {"ok": False, "reason": reason, "spec_version": SPEC_VERSION}

    def _rc_limit(self, limit) -> int:
        if limit is None:
            try:
                limit = int(self.get_param("top_k"))
            except (TypeError, ValueError):
                limit = 5
        elif isinstance(limit, bool):
            raise ValueError("limit 不能是 bool")
        else:
            try:
                limit = int(limit)
            except (TypeError, ValueError):
                raise ValueError("limit 必须是整数") from None
        return max(1, min(5, limit))

    def _rc_resolve_tools(self, run_id: int, call_ids: list):
        tools = []
        unknown = False
        for tid in call_ids:
            name = "unknown"
            if _c_is_int(tid):
                row = self.conn.execute(
                    "SELECT tool FROM tool_calls WHERE id=? AND run_id=?",
                    (int(tid), int(run_id))).fetchone()
                if row is not None and isinstance(row["tool"], str):
                    norm = _norm_text(row["tool"])
                    if norm:
                        name = norm
            if name == "unknown":
                unknown = True
            tools.append(name)
        return tools, unknown

    def _rc_run_eligible(self, outcome, verified_by, steps) -> bool:
        if outcome != "success":
            return False
        if verified_by not in COMPRESS_VERIFIED_BY:
            return False
        if not steps or len(steps) < 2:
            return False
        if all(s.get("validation") == "failed" for s in steps):
            return False
        for s in steps:
            if s.get("validation") == "failed":
                return False
            if str(s.get("error") or "").strip():
                return False
        return True

    def _rc_scan(self) -> dict:
        rows = self.conn.execute(
            "SELECT tcr.task_card_id AS task_card_id, tcr.run_id AS run_id,"
            " r.outcome AS outcome, r.verified_by AS verified_by,"
            " r.created_at AS created_at, tc.fingerprint AS fingerprint,"
            " tc.redlines AS redlines"
            " FROM task_card_runs tcr"
            " JOIN task_cards tc ON tc.id = tcr.task_card_id"
            " JOIN runs r ON r.id = tcr.run_id"
            " ORDER BY tcr.run_id ASC, tcr.task_card_id ASC").fetchall()
        seen_links = set()
        groups = {}
        for row in rows:
            card_id = int(row["task_card_id"])
            run_id = int(row["run_id"])
            if (card_id, run_id) in seen_links:
                continue
            seen_links.add((card_id, run_id))
            if _parse_fp(row["fingerprint"]) is None:
                continue
            steps = self.list_run_steps(run_id)
            steps = sorted(steps, key=lambda s: (int(s["step_index"]), int(s["id"])))
            if not self._rc_run_eligible(row["outcome"], row["verified_by"], steps):
                continue
            seen_pairs = set()
            for i in range(len(steps) - 1):
                s1, s2 = steps[i], steps[i + 1]
                if not _c_adjacent(s1, s2):
                    continue
                n1 = _c_single_node(s1)
                n2 = _c_single_node(s2)
                if n1 is None or n2 is None or n1 == n2:
                    continue
                key = (n1, n2)
                if key in seen_pairs:
                    continue
                seen_pairs.add(key)
                groups.setdefault(key, []).append({
                    "run_id": run_id, "card_id": card_id, "step1": s1, "step2": s2,
                    "created_at": float(row["created_at"] or 0.0),
                    "verified_by": row["verified_by"], "redlines": row["redlines"],
                })
        return groups

    def _rc_group_stats(self, occs: list):
        card_ids = {o["card_id"] for o in occs if o.get("card_id") is not None}
        return len(card_ids), sorted({o["run_id"] for o in occs})

    def _rc_assess(self, occs: list, rep: dict | None = None, stats: tuple | None = None):
        rep = rep or sorted(occs, key=lambda o: o["run_id"])[0]
        votes, run_ids = stats if stats is not None else self._rc_group_stats(occs)
        s1, s2 = rep["step1"], rep["step2"]
        out_raw = s1.get("output_summary") or ""
        in_raw = s2.get("input_summary") or ""
        no, ni = _norm_text(out_raw), _norm_text(in_raw)
        if not no or no != ni:
            return {"reason": "output_input_mismatch", "votes": votes, "run_ids": run_ids}
        ids1 = _c_json_list(s1.get("tool_call_ids"))
        ids2 = _c_json_list(s2.get("tool_call_ids"))
        call_ids = list(ids1) + list(ids2)
        if not call_ids:
            return {"reason": "tool_sequence_empty", "votes": votes, "run_ids": run_ids}
        tools, unknown = self._rc_resolve_tools(rep["run_id"], call_ids)
        for s in (s1, s2):
            if s.get("validation") not in COMPRESS_STEP_VALIDATIONS:
                return {"reason": "step_failed", "votes": votes, "run_ids": run_ids}
            if str(s.get("error") or "").strip():
                return {"reason": "step_failed", "votes": votes, "run_ids": run_ids}
        for s in (s1, s2):
            ev = s.get("evidence")
            try:
                attribution_ledger._attr_validate_evidence(
                    self, rep["run_id"], rep["verified_by"],
                    ev if isinstance(ev, str) else None)
            except (ValueError, TypeError):
                return {"reason": "evidence_invalid", "votes": votes, "run_ids": run_ids}
        for s in (s1, s2):
            if s.get("risk_flag") not in (None, "low"):
                return {"reason": "risk_too_high", "votes": votes, "run_ids": run_ids}
        for o in occs:
            if _c_redlines_missing(o.get("redlines")):
                return {"reason": "redline_missing", "votes": votes, "run_ids": run_ids}
        need_count = 0
        for t in tools:
            if t not in READ_ONLY_ACTIONS_V1:
                need_count += 1
        norm_equal_only = out_raw.strip() != in_raw.strip()
        need_confirm = bool(need_count > 0 or norm_equal_only or unknown)
        dur = None
        if s1.get("duration_ms") is not None and s2.get("duration_ms") is not None:
            dur = int(s1["duration_ms"]) + int(s2["duration_ms"])
        fix = None
        if s1.get("fix_count") is not None and s2.get("fix_count") is not None:
            fix = int(s1["fix_count"]) + int(s2["fix_count"])
        risk_count = sum(1 for s in (s1, s2) if s.get("risk_flag") in ("mid", "high"))
        dims = {"node_count": 2, "step_count": 2, "duration_ms": dur,
                "tool_calls": len(call_ids), "fix_count": fix,
                "risk_count": risk_count, "need_confirm_count": need_count}
        if any(dims[d] is None for d in COMPRESS_COST_DIMS):
            not_worse = None
            status = "unknown"
        else:
            compressed = dict(dims)
            not_worse = all(compressed[d] <= dims[d] for d in COMPRESS_COST_DIMS)
            status = "ok" if not_worse else "unknown"
        ordered = sorted(occs, key=lambda o: (o["run_id"],
                                              int(o["step1"]["step_index"])))
        step_pairs = []
        seen_sp = set()
        for o in ordered:
            k = (o["run_id"], int(o["step1"]["id"]), int(o["step2"]["id"]))
            if k in seen_sp:
                continue
            seen_sp.add(k)
            step_pairs.append({"run_id": o["run_id"],
                               "step_index": [int(o["step1"]["step_index"]),
                                              int(o["step2"]["step_index"])],
                               "step_row_ids": [int(o["step1"]["id"]),
                                                int(o["step2"]["id"])]})
        times = [o["created_at"] for o in occs]
        span_days = round((max(times) - min(times)) / 86400.0, 6) if times else 0.0
        candidate = {
            "node_pair": list(rep["key"]),
            "votes": votes, "needed": COMPRESS_VOTES_NEEDED,
            "run_ids": run_ids, "step_pairs": step_pairs, "span_days": span_days,
            "tool_sequence": {"tool_call_ids": call_ids, "tools": tools,
                              "unknown": unknown},
            "norm_equal_only": norm_equal_only, "need_confirm": need_confirm,
            "need_confirm_count": need_count,
            "cost": {"original": dims, "compressed": dict(dims),
                     "not_worse": not_worse},
            "plan_items": dict(COMPRESS_PLAN_ITEMS), "status": status,
        }
        return {"candidate": candidate, "dims": dims, "tools": tools,
                "call_ids": call_ids, "unknown": unknown,
                "norm_equal_only": norm_equal_only, "need_count": need_count,
                "votes": votes, "run_ids": run_ids}

    def find_shortcut_candidates(self, *, task_card_id=None, fp_sha=None,
                                 limit=None) -> dict:
        if (task_card_id is None) == (fp_sha is None):
            raise ValueError("task_card_id 与 fp_sha 必须且只能给一个")
        if not self._rc_on():
            return self._rc_blocked()
        lim = self._rc_limit(limit)
        if fp_sha is not None and not isinstance(fp_sha, str):
            raise ValueError("fp_sha 必须是字符串")
        groups = self._rc_scan()
        cands = []
        refused = []
        lows = []
        for key, occs in groups.items():
            a, b = key
            votes, run_ids = self._rc_group_stats(occs)
            rep = sorted(occs, key=lambda o: o["run_id"])[0]
            rep = dict(rep)
            rep["key"] = key
            res = self._rc_assess(occs, rep, (votes, run_ids))
            if res.get("reason"):
                refused.append({"node_pair": [a, b], "reason": res["reason"],
                                "votes": votes, "needed": COMPRESS_VOTES_NEEDED,
                                "run_ids": run_ids})
                continue
            if votes >= COMPRESS_VOTES_NEEDED:
                cand = res["candidate"]
                cand["node_pair"] = [a, b]
                cand["votes"] = votes
                cand["run_ids"] = run_ids
                cands.append(cand)
            else:
                lows.append((votes, key, run_ids))
        cands.sort(key=lambda c: (-c["votes"], c["node_pair"][0], c["node_pair"][1]))
        refused.sort(key=lambda r: (r["reason"], r["node_pair"][0], r["node_pair"][1]))
        fallback = "none" if cands and all(c["status"] == "ok" for c in cands) else "route"
        out_cands = cands[:lim]
        if refused:
            r0 = refused[0]
            self._rc_event("route_compress_refused", {
                "task_card_id": task_card_id, "node_pair": r0["node_pair"],
                "votes": r0["votes"], "needed": COMPRESS_VOTES_NEEDED,
                "run_ids": r0["run_ids"], "policy": self._rc_policy(),
                "reason": r0["reason"],
                "reasons": sorted({r["reason"] for r in refused}),
                "refused_count": len(refused)})
        elif cands:
            c0 = cands[0]
            self._rc_event("route_compress_candidate_listed", {
                "task_card_id": task_card_id, "node_pair": c0["node_pair"],
                "votes": c0["votes"], "needed": COMPRESS_VOTES_NEEDED,
                "run_ids": c0["run_ids"],
                "step_pairs": [{"run_id": sp["run_id"],
                                "step_index": sp["step_index"]}
                               for sp in c0["step_pairs"]],
                "span_days": c0["span_days"], "policy": self._rc_policy(),
                "reason": "votes_met", "listed_count": len(out_cands)})
        else:
            if lows:
                lows.sort(key=lambda x: (-x[0], x[1][0], x[1][1]))
                votes, key, run_ids = lows[0]
                npair = [key[0], key[1]]
            else:
                votes, npair, run_ids = 0, None, []
            self._rc_event("route_compress_no_hit", {
                "task_card_id": task_card_id, "node_pair": npair,
                "votes": int(votes), "needed": COMPRESS_VOTES_NEEDED,
                "run_ids": run_ids, "policy": self._rc_policy(),
                "reason": "votes_insufficient"})
        query = {"task_card_id": task_card_id, "fp_sha": fp_sha}
        return {"ok": True, "spec_version": SPEC_VERSION,
                "policy": self._rc_policy(), "query": query,
                "candidates": out_cands, "refused": refused,
                "fallback": fallback, "note": COMPRESS_NOTE}

    def plan_compressed_path(self, source_run_id, task_card_id=None) -> dict:
        if not self._rc_on():
            return self._rc_blocked()
        if task_card_id is None:
            raise ValueError("task_card_id 必填")
        card = self.conn.execute(
            "SELECT id, fingerprint, redlines FROM task_cards WHERE id=?",
            (task_card_id,)).fetchone()
        if card is None:
            return self._rc_refuse("missing_target_task_card",
                                   task_card_id=task_card_id,
                                   source_run_id=source_run_id)
        raw_fp = card["fingerprint"]
        if raw_fp is None or (isinstance(raw_fp, str) and not raw_fp.strip()):
            return self._rc_refuse("missing_target_fingerprint",
                                   task_card_id=task_card_id,
                                   source_run_id=source_run_id)
        if _parse_fp(raw_fp) is None:
            return self._rc_refuse("invalid_target_fingerprint",
                                   task_card_id=task_card_id,
                                   source_run_id=source_run_id)
        run_row = self.conn.execute(
            "SELECT id, outcome, verified_by FROM runs WHERE id=?",
            (source_run_id,)).fetchone()
        if run_row is None:
            return self._rc_refuse("source_run_missing",
                                   task_card_id=task_card_id,
                                   source_run_id=source_run_id)
        run_id = int(run_row["id"])
        steps = self.list_run_steps(run_id)
        steps = sorted(steps, key=lambda s: (int(s["step_index"]), int(s["id"])))
        if not self._rc_run_eligible(run_row["outcome"], run_row["verified_by"],
                                     steps):
            return self._rc_refuse("source_run_not_eligible",
                                   task_card_id=task_card_id,
                                   source_run_id=run_id)
        pairs = []
        for i in range(len(steps) - 1):
            s1, s2 = steps[i], steps[i + 1]
            if not _c_adjacent(s1, s2):
                continue
            n1 = _c_single_node(s1)
            n2 = _c_single_node(s2)
            if n1 is None or n2 is None or n1 == n2:
                continue
            pairs.append(((n1, n2), s1, s2))
        if not pairs:
            return self._rc_refuse("no_shortcut_in_source",
                                   task_card_id=task_card_id,
                                   source_run_id=run_id)
        key, s1, s2 = pairs[0]
        groups = self._rc_scan()
        occs = groups.get(key) or []
        votes, run_ids = self._rc_group_stats(occs)
        if votes < COMPRESS_VOTES_NEEDED:
            return self._rc_refuse("votes_insufficient",
                                   task_card_id=task_card_id,
                                   node_pair=[key[0], key[1]], votes=votes,
                                   run_ids=run_ids, source_run_id=run_id)
        rep = {"run_id": run_id, "card_id": None, "step1": s1, "step2": s2,
               "created_at": 0.0, "verified_by": run_row["verified_by"],
               "redlines": None, "key": key}
        res = self._rc_assess(occs, rep, (votes, run_ids))
        if res.get("reason"):
            return self._rc_refuse(res["reason"], task_card_id=task_card_id,
                                   node_pair=[key[0], key[1]], votes=votes,
                                   run_ids=run_ids, source_run_id=run_id)
        target_redlines = card["redlines"]
        if _c_redlines_missing(target_redlines):
            return self._rc_refuse("redline_missing", task_card_id=task_card_id,
                                   node_pair=[key[0], key[1]], votes=votes,
                                   run_ids=run_ids, source_run_id=run_id)
        res = dict(res)
        cand = res["candidate"]
        cost = cand["cost"]
        if cost["not_worse"] is None:
            return self._rc_refuse("cost_unknown", task_card_id=task_card_id,
                                   node_pair=[key[0], key[1]], votes=votes,
                                   run_ids=run_ids, source_run_id=run_id)
        ids1 = _c_json_list(s1.get("tool_call_ids"))
        ids2 = _c_json_list(s2.get("tool_call_ids"))
        all_ids = list(ids1) + list(ids2)
        all_tools = list(res["tools"])
        tools1 = all_tools[:len(ids1)]
        tools2 = all_tools[len(ids1):]
        actions = [{"tool_call_id": tid, "tool": tname,
                    "need_confirm": tname not in READ_ONLY_ACTIONS_V1}
                   for tid, tname in zip(all_ids, all_tools)]
        need_count = sum(1 for a in actions if a["need_confirm"])
        expand = []
        for s, nid, cids, tnames in ((s1, key[0], ids1, tools1),
                                      (s2, key[1], ids2, tools2)):
            expand.append({
                "step_index": int(s["step_index"]), "step_row_id": int(s["id"]),
                "node_id": int(nid), "tool_call_ids": list(cids),
                "tools": list(tnames), "validation": s.get("validation"),
                "output_summary": s.get("output_summary") or "",
                "input_summary": s.get("input_summary") or "",
            })
        need_flag = bool(need_count > 0 or res.get("norm_equal_only")
                         or res.get("unknown"))
        macro_step = {"node_ids": [int(key[0]), int(key[1])], "side_effect": True,
                      "expand": expand, "actions": actions,
                      "need_confirm": need_flag}
        plan_items = dict(COMPRESS_PLAN_ITEMS)
        self._rc_event("route_compress_planned", {
            "task_card_id": task_card_id, "source_run_id": run_id,
            "node_pair": [int(key[0]), int(key[1])], "votes": votes,
            "needed": COMPRESS_VOTES_NEEDED, "run_ids": run_ids,
            "policy": self._rc_policy(), "cost": cost,
            "plan_items": dict(plan_items), "need_confirm_count": need_count,
            "executed": False, "reason": "ok", "span_days": cand["span_days"],
            "step_pairs": [{"run_id": sp["run_id"],
                            "step_index": sp["step_index"]}
                           for sp in cand["step_pairs"]]})
        return {"ok": True, "spec_version": SPEC_VERSION, "executed": False,
                "title": COMPRESS_TITLE, "source_run_id": run_id,
                "task_card_id": task_card_id,
                "node_pair": [int(key[0]), int(key[1])], "votes": votes,
                "needed": COMPRESS_VOTES_NEEDED, "run_ids": run_ids,
                "macro_step": macro_step, "cost": cost,
                "plan_items": dict(plan_items), "redlines": target_redlines,
                "need_confirm_count": need_count, "fallback": "none",
                "note": COMPRESS_NOTE}
