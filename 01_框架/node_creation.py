# -*- coding: utf-8 -*-
"""节点自创：从真实 run_step 提候选、受信用户确认、转正、合并、低效退役与重开。"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import sys
import time

from attribution_ledger import SCOPE_SHADOW, ATTRIBUTION_POLICY, _attr_validate_evidence

DAY14 = 14 * 86400
LOW_EFF_POLICY = "low_efficiency_v1"
SWITCH_KEY = "node_creation_enabled"
SHADOW = SCOPE_SHADOW

_APP_TOKENS: dict = {}


class ConfirmError(PermissionError):
    """受信确认入口的拒绝信号：只写 shadow 审计事件，不改业务表。"""


def _key(db_path) -> str:
    return os.path.normcase(os.path.abspath(str(db_path)))


def register_app_token(db_path, token) -> None:
    _APP_TOKENS[_key(db_path)] = str(token)


def _dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _loads(text) -> dict:
    try:
        d = json.loads(text or "{}")
        return d if isinstance(d, dict) else {}
    except (ValueError, TypeError):
        return {}


def _norm_ws(s) -> str:
    return " ".join(str(s or "").split())


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _confirm_sig(token, run_id, node_id, content) -> str:
    msg = "v1|%s|%s|%s" % (run_id, node_id, content)
    return hmac.new(str(token).encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()


class NodeCreationMixin:
    def _nc_key(self) -> str:
        return _key(self.path)

    def _nc_on(self) -> bool:
        return self.get_param(SWITCH_KEY) >= 0.5

    def _nc_blocked(self) -> dict:
        self.add_event(None, None, "node_creation_blocked", SHADOW, 0.0,
                       _dumps({"v": 1, "reason": "node_creation_disabled"}))
        return {"ok": False, "reason": "node_creation_disabled"}

    def _nc_reject(self, kind: str, run_id=None, node_id=None, **extra) -> dict:
        detail = {"v": 1}
        detail.update(extra)
        self.add_event(run_id if _is_int(run_id) else None,
                       node_id if _is_int(node_id) else None,
                       kind, SHADOW, 0.0, _dumps(detail))
        return {"ok": False, "reason": extra.get("reason", kind)}

    def _nc_consumed_ids(self) -> set:
        ids = set()
        for r in self.conn.execute(
                "SELECT detail FROM events WHERE kind='user_confirm_consumed'").fetchall():
            v = _loads(r["detail"]).get("confirm_event_id")
            if _is_int(v):
                ids.add(int(v))
        return ids

    def _nc_claim_confirm(self, eid, purpose: str, **refs) -> bool:
        if not _is_int(eid):
            return False
        try:
            if self.conn.in_transaction:
                self.conn.commit()
            self.conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error:
            return False
        try:
            rows = self.conn.execute(
                "SELECT detail FROM events WHERE kind='user_confirm_consumed'").fetchall()
            if any(_loads(r["detail"]).get("confirm_event_id") == int(eid) for r in rows):
                self.conn.rollback()
                return False
            conf = self.conn.execute(
                "SELECT run_id, node_id FROM events WHERE id=?", (int(eid),)).fetchone()
            detail = {"v": 1, "confirm_event_id": int(eid), "purpose": purpose}
            detail.update(refs)
            self.conn.execute(
                "INSERT INTO events(run_id, node_id, call_id, kind, scope, weight, detail,"
                " created_at) VALUES (?, ?, NULL, 'user_confirm_consumed', ?, 0.0, ?, ?)",
                (conf["run_id"] if conf is not None else None,
                 conf["node_id"] if conf is not None else None,
                 SHADOW, _dumps(detail)[:400], time.time()))
            self.conn.commit()
            return True
        except sqlite3.Error:
            try:
                self.conn.rollback()
            except sqlite3.Error:
                pass
            return False

    def _nc_sim(self, docs: dict, query: str) -> dict:
        if not docs:
            return {}
        mod = sys.modules.get(type(self).__module__)
        if mod is None:
            return {}
        try:
            sims = mod.TextIndex(docs).similarity(query)
        except Exception:
            return {}
        return {int(k): float(v) for k, v in (sims or {}).items()}

    def set_node_creation(self, enabled) -> dict:
        on = bool(enabled)
        self.set_param(SWITCH_KEY, 1.0 if on else 0.0)
        self.add_event(None, None, "node_creation_switch", SHADOW, 0.0,
                       _dumps({"v": 1, "enabled": on, "actor": "user"}))
        return {"ok": True, "enabled": on}

    def _nc_support_event(self, draft_id, run_id, step_id, verified_by, evidence, cost_ms,
                          proposed_by) -> int:
        return self.add_event(
            run_id, None, "candidate_support", SHADOW, 0.0,
            _dumps({"v": 1, "draft_id": int(draft_id), "run_id": int(run_id),
                    "step_id": int(step_id), "validation": "success",
                    "evidence": evidence, "cost": cost_ms, "verified_by": verified_by,
                    "proposed_by": proposed_by, "actor": proposed_by}))

    def propose_from_step(self, run_id, step_id, title, trigger, proposed_by, body="", tool=""):
        if not self._nc_on():
            return self._nc_blocked()
        if not isinstance(proposed_by, str) or not proposed_by.strip():
            return {"ok": False, "reason": "proposed_by_required"}
        proposed_by = proposed_by.strip()
        title = title.strip() if isinstance(title, str) else ""
        trigger = trigger.strip() if isinstance(trigger, str) else ""
        body = body if isinstance(body, str) else ""
        tool = tool if isinstance(tool, str) else ""
        if not title or not trigger:
            return {"ok": False, "reason": "title_trigger_required"}
        if not _is_int(run_id) or not _is_int(step_id):
            return {"ok": False, "reason": "run_step_invalid"}
        row = self.conn.execute(
            "SELECT * FROM run_steps WHERE id=? AND run_id=?", (step_id, run_id)).fetchone()
        if row is None:
            return {"ok": False, "reason": "run_step_mismatch"}
        if row["validation"] != "success":
            return {"ok": False, "reason": "step_not_success"}
        try:
            node_ids = json.loads(row["node_ids"] or "[]")
        except ValueError:
            node_ids = []
        if node_ids:
            return {"ok": False, "reason": "step_has_nodes"}
        try:
            call_ids = json.loads(row["tool_call_ids"] or "[]")
        except ValueError:
            call_ids = []
        ev = row["evidence"] if isinstance(row["evidence"], str) else ""
        if not call_ids and not ev.strip():
            return {"ok": False, "reason": "no_execution_trace"}
        if call_ids:
            vb = "tool"
        elif "fact:" in ev:
            vb = "fact"
        elif "user_confirm" in ev or "user_reject" in ev:
            vb = "user"
        else:
            vb = "tool"
        cost_ms = row["duration_ms"]
        q = "%s %s" % (title, trigger)
        thr = self.get_param("merge_threshold")

        cand = {}
        stale = {}
        for d in self.conn.execute("SELECT id, title, trigger, status FROM drafts ORDER BY id").fetchall():
            text = "%s %s" % (d["title"], d["trigger"])
            if d["status"] == "stale":
                stale[int(d["id"])] = text
            elif d["status"] == "candidate":
                cand[int(d["id"])] = text
        node_docs = {int(n["id"]): "%s %s" % (n["title"], n["trigger"])
                     for n in self.active_nodes()}
        stale_sims = self._nc_sim(stale, q)
        best_stale, sim_stale = None, 0.0
        if stale_sims:
            best_stale, sim_stale = max(stale_sims.items(), key=lambda kv: kv[1])
            if sim_stale < thr:
                best_stale = None
        if best_stale is not None:
            self.conn.execute("UPDATE drafts SET status='candidate' WHERE id=?", (best_stale,))
            self.conn.commit()
            self._nc_support_event(best_stale, run_id, step_id, vb, ev, cost_ms, proposed_by)
            return {"ok": True, "draft_id": best_stale, "action": "revived",
                    "similarity": round(sim_stale, 4)}

        node_sims = self._nc_sim(node_docs, q)
        best_n, sim_n = None, 0.0
        if node_sims:
            best_n, sim_n = max(node_sims.items(), key=lambda kv: kv[1])
            if sim_n < thr:
                best_n = None
        cand_sims = self._nc_sim(cand, q)
        best_d, sim_d = None, 0.0
        if cand_sims:
            best_d, sim_d = max(cand_sims.items(), key=lambda kv: kv[1])
            if sim_d < thr:
                best_d = None

        dup = None
        dup_sim = 0.0
        if best_n is not None:
            dup, dup_sim = best_n, sim_n
        if best_d is not None and (dup is None or sim_d > dup_sim):
            dup, dup_sim = best_d, sim_d

        origin = {"v": 1, "kind": "run_step", "run_id": run_id, "step_id": step_id,
                  "evidence": ev, "cost_ms": cost_ms, "cost_tool_calls": None,
                  "verified_by": vb, "proposed_by": proposed_by, "actor": proposed_by}
        if dup is not None:
            origin["possible_duplicate_of"] = "#%d" % int(dup)
        cur = self.conn.execute(
            "INSERT INTO drafts(title, trigger, body, tool, origin, sim, merge_target, status,"
            " created_at) VALUES (?, ?, ?, ?, ?, ?, NULL, 'candidate', ?)",
            (title, trigger, body, tool, _dumps(origin), float(dup_sim), time.time()))
        did = int(cur.lastrowid)
        self.conn.commit()
        if dup is not None:
            self.add_event(run_id, None, "possible_duplicate", SHADOW, 0.0,
                           _dumps({"v": 1, "draft_id": did, "duplicate_of": "#%d" % int(dup),
                                   "similarity": round(float(dup_sim), 4)}))
        self._nc_support_event(did, run_id, step_id, vb, ev, cost_ms, proposed_by)
        return {"ok": True, "draft_id": did, "action": "new",
                "possible_duplicate_of": ("#%d" % int(dup)) if dup is not None else None}

    def _nc_draft_fields(self, d) -> dict:
        origin = _loads(d.get("origin"))
        run_id, step_id = origin.get("run_id"), origin.get("step_id")
        inp = out = ""
        if _is_int(run_id) and _is_int(step_id):
            row = self.conn.execute(
                "SELECT input_summary, output_summary FROM run_steps WHERE id=? AND run_id=?",
                (step_id, run_id)).fetchone()
            if row is not None:
                inp = row["input_summary"] or ""
                out = row["output_summary"] or ""
        return {"tool": (d.get("tool") or "").strip(), "input": inp.strip(),
                "output": out.strip(), "trigger": _norm_ws(d.get("trigger")),
                "evidence": origin.get("evidence"), "verified_by": origin.get("verified_by"),
                "run_id": run_id}

    def _nc_node_fields(self, n) -> dict:
        return {"tool": (n.get("tool") or "").strip(), "input": "", "output": "",
                "trigger": _norm_ws(n.get("trigger")), "evidence": None,
                "verified_by": None, "run_id": None}

    def _nc_evidence_state(self, view):
        ev = view.get("evidence")
        if ev is None or ev == "" or ev == []:
            return None
        run_id = view.get("run_id")
        vb = view.get("verified_by")
        if not _is_int(run_id) or vb not in ("user", "tool", "fact"):
            return False
        text = ev if isinstance(ev, str) else json.dumps(ev, ensure_ascii=False)
        try:
            _attr_validate_evidence(self, run_id, vb, text)
        except Exception:
            return False
        return True

    def _nc_cmp_field(self, key: str, a, b) -> str:
        if key == "evidence":
            va = self._nc_evidence_state(a)
            vb = self._nc_evidence_state(b)
            if va is None or vb is None:
                return "unknown"
            return "match" if (va and vb) else "mismatch"
        if not a or not b:
            return "unknown"
        return "match" if a == b else "mismatch"

    def _nc_target(self, draft, target_id):
        if not _is_int(target_id):
            return None, None
        node = self.get_node(target_id)
        tgt = self.get_draft(target_id)
        origin = _loads(draft.get("origin"))
        dup = str(origin.get("possible_duplicate_of") or "")
        if node is not None and dup in ("#%d" % target_id, str(target_id)):
            return "node", node
        if tgt is not None:
            return "draft", tgt
        if node is not None:
            return "node", node
        return None, None

    def check_merge(self, draft_id, target_id):
        draft = self.get_draft(draft_id) if _is_int(draft_id) else None
        if draft is None:
            return {"ok": False, "reason": "draft_missing", "fields": {},
                    "mismatched": [], "need_user_confirm": True}
        kind, target = self._nc_target(draft, target_id)
        if target is None:
            return {"ok": False, "reason": "target_missing", "fields": {},
                    "mismatched": [], "need_user_confirm": True}
        a = self._nc_draft_fields(draft)
        b = self._nc_draft_fields(target) if kind == "draft" else self._nc_node_fields(target)
        fields = {}
        for k in ("tool", "input", "output", "trigger"):
            fields[k] = self._nc_cmp_field(k, a.get(k), b.get(k))
        fields["evidence"] = self._nc_cmp_field("evidence", a, b)
        mismatched = [k for k, v in fields.items() if v == "mismatch"]
        ok = all(v == "match" for v in fields.values())
        return {"ok": ok, "fields": fields, "mismatched": mismatched,
                "need_user_confirm": not ok, "target_kind": kind, "target_id": target_id}

    def _nc_confirm(self, eid, draft=None):
        if not _is_int(eid):
            return False, None
        key = self._nc_key()
        if int(eid) in self._nc_consumed_ids():
            return False, None
        row = self.conn.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone()
        if row is None or row["kind"] != "user_confirm" or row["scope"] != SHADOW:
            return False, None
        detail = _loads(row["detail"])
        if (detail.get("v") != 1 or detail.get("actor") != "user"
                or detail.get("channel") != "user_ui"):
            return False, None
        token = _APP_TOKENS.get(key)
        if not token:
            return False, None
        want = _confirm_sig(token, detail.get("run_id"), detail.get("node_id"), detail.get("content"))
        if not hmac.compare_digest(str(detail.get("sig") or ""), want):
            return False, None
        if draft is not None:
            origin = _loads(draft.get("origin"))
            if str(origin.get("proposed_by") or "") == "user":
                return False, None
        return True, detail

    def record_user_confirm(self, run_id, node_id=None, content=None, *, channel="user_ui",
                            app_token=None):
        key = self._nc_key()
        token = _APP_TOKENS.get(key)
        reason = None
        if not token:
            reason = "no_app_entry"
        elif not isinstance(app_token, str) or not app_token or not hmac.compare_digest(app_token, token):
            reason = "bad_app_token"
        elif channel != "user_ui":
            reason = "untrusted_channel"
        if reason:
            self.add_event(run_id if _is_int(run_id) else None,
                           node_id if _is_int(node_id) else None,
                           "user_confirm_rejected", SHADOW, 0.0,
                           _dumps({"v": 1, "reason": reason}))
            raise ConfirmError(reason)
        text = "" if content is None else str(content)
        nid = node_id if _is_int(node_id) else None
        detail = {"v": 1, "actor": "user", "channel": "user_ui", "confirmed_by": "user",
                  "run_id": run_id, "node_id": nid, "content": text,
                  "sig": _confirm_sig(token, run_id, nid, text)}
        return self.add_event(run_id, nid, "user_confirm", SHADOW, 0.0, _dumps(detail))

    def _nc_support_runs(self, draft_id) -> set:
        runs = set()
        rows = self.conn.execute(
            "SELECT run_id, detail FROM events WHERE kind='candidate_support' ORDER BY id").fetchall()
        for r in rows:
            d = _loads(r["detail"])
            if d.get("draft_id") != draft_id:
                continue
            if d.get("validation") != "success" or not d.get("evidence"):
                continue
            if d.get("verified_by") not in ("tool", "fact", "user"):
                continue
            rid = d.get("run_id", r["run_id"])
            if _is_int(rid):
                runs.add(rid)
        return runs

    def promote_candidate(self, draft_id, user_confirm_event_id=None):
        if not self._nc_on():
            return self._nc_blocked()
        draft = self.get_draft(draft_id) if _is_int(draft_id) else None
        if draft is None:
            return self._nc_reject("draft_transition_rejected", reason="draft_missing",
                                   draft_id=draft_id)
        if draft["status"] != "candidate":
            return self._nc_reject("draft_transition_rejected", reason="not_candidate",
                                   draft_id=draft_id, status=draft["status"])
        if not (draft.get("body") or "").strip() and not (draft.get("tool") or "").strip():
            return self._nc_reject("promotion_blocked", reason="empty_body_and_tool",
                                   draft_id=draft_id)
        runs = self._nc_support_runs(draft_id)
        condition = None
        if len(runs) >= 2:
            condition = "X"
        else:
            okc, _ = self._nc_confirm(user_confirm_event_id, draft)
            if okc and len(runs) >= 1 and self._nc_claim_confirm(
                    user_confirm_event_id, "promote", draft_id=draft_id):
                condition = "Y"
        if condition is None:
            self.add_event(None, None, "promotion_blocked", SHADOW, 0.0,
                           _dumps({"v": 1, "draft_id": draft_id, "supports": len(runs)}))
            return {"ok": False, "reason": "need_more_support", "supports": len(runs)}
        p = self.params()
        nodes = self.active_nodes()
        mean_tau = (sum(n["pheromone"] for n in nodes) / len(nodes)) if nodes else p.get("tau_init", 1.0)
        tau = mean_tau * p.get("new_node_ratio", 0.6)
        nid = self.add_node(draft["title"], draft["trigger"], draft["body"], draft["tool"],
                            pheromone=tau)
        self.snapshot(nid, reason="promoted_from_draft_%d" % draft_id)
        self.set_draft_status(draft_id, "approved", node_id=nid, action="created",
                              reason="promoted_from_draft_%d" % draft_id)
        self.add_event(None, nid, "node_promoted", SHADOW, 0.0,
                       _dumps({"v": 1, "draft_id": draft_id, "node_id": nid,
                               "run_ids": sorted(runs), "supports": len(runs),
                               "condition": condition}))
        return {"ok": True, "node_id": nid, "draft_id": draft_id,
                "condition": condition, "supports": len(runs)}

    def merge_decision(self, draft_id, target_id, user_confirm_event_id=None):
        if not self._nc_on():
            return self._nc_blocked()
        draft = self.get_draft(draft_id) if _is_int(draft_id) else None
        if draft is None:
            return self._nc_reject("draft_transition_rejected", reason="draft_missing",
                                   draft_id=draft_id)
        if draft["status"] != "candidate":
            return self._nc_reject("draft_transition_rejected", reason="not_candidate",
                                   draft_id=draft_id, status=draft["status"])
        if user_confirm_event_id is not None and not _is_int(user_confirm_event_id):
            return self._nc_reject("draft_transition_rejected", reason="bad_confirm",
                                   draft_id=draft_id)
        kind, target = self._nc_target(draft, target_id)
        if target is None:
            return self._nc_reject("draft_transition_rejected", reason="target_missing",
                                   draft_id=draft_id)
        if kind == "draft" and int(target["id"]) == int(draft["id"]):
            return self._nc_reject("draft_transition_rejected", reason="self_merge",
                                   draft_id=draft_id)
        chk = self.check_merge(draft_id, target_id)
        if chk["mismatched"]:
            return self._nc_reject("draft_transition_rejected", reason="field_mismatch",
                                   draft_id=draft_id, mismatched=chk["mismatched"])
        proof = None
        if not chk["ok"]:
            okc, proof = self._nc_confirm(user_confirm_event_id, draft)
            if not okc:
                return self._nc_reject("draft_transition_rejected", reason="confirm_required",
                                       draft_id=draft_id)
            tid = int(target["id"])
            if not self._nc_claim_confirm(user_confirm_event_id, "merge",
                                          draft_id=draft_id, target_id=tid):
                return self._nc_reject("draft_transition_rejected", reason="confirm_required",
                                       draft_id=draft_id)
        tid = int(target["id"])
        reason = "duplicate_of:#%d" % tid
        if kind == "draft":
            self.conn.execute(
                "UPDATE drafts SET status='merged', merge_target=?, reason=?, decided_at=?"
                " WHERE id=?", (tid, reason, time.time(), draft_id))
            self.conn.commit()
            self.add_event(None, None, "draft_merged", SHADOW, 0.0,
                           _dumps({"v": 1, "draft_id": draft_id, "target_id": tid,
                                   "target_kind": "draft", "reason": reason}))
        else:
            self.merge_nodes(tid, {"id": draft_id, "title": draft["title"],
                                   "trigger": draft["trigger"], "body": draft["body"],
                                   "tool": draft["tool"]},
                             bonus=0.5, reason="merge_decision_%d" % draft_id)
            self.conn.execute(
                "INSERT INTO merge_conflicts(target_id, field, kept, dropped, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (tid, "draft_merge", "node#%d" % tid, "draft#%d" % draft_id, time.time()))
            self.conn.execute(
                "UPDATE drafts SET status='merged', merge_target=?, node_id=?, reason=?,"
                " decided_at=? WHERE id=?",
                (tid, tid, reason, time.time(), draft_id))
            self.conn.commit()
            self.add_event(None, tid, "draft_merged", SHADOW, 0.0,
                           _dumps({"v": 1, "draft_id": draft_id, "target_id": tid,
                                   "target_kind": "node", "reason": reason}))
        return {"ok": True, "draft_id": draft_id, "merge_target": tid, "kind": kind}

    def expire_candidates(self, now=None):
        t = time.time() if now is None else float(now)
        rows = self.conn.execute(
            "SELECT id, created_at FROM drafts WHERE status='candidate' ORDER BY id").fetchall()
        expired = []
        for d in rows:
            did = int(d["id"])
            last = float(d["created_at"] or 0.0)
            for e in self.conn.execute(
                    "SELECT detail, created_at FROM events WHERE kind='candidate_support'"
                    " ORDER BY id").fetchall():
                if _loads(e["detail"]).get("draft_id") == did:
                    last = max(last, float(e["created_at"] or 0.0))
            if t - last >= DAY14:
                self.conn.execute("UPDATE drafts SET status='stale' WHERE id=?", (did,))
                self.conn.commit()
                self.add_event(None, None, "candidate_expired", SHADOW, 0.0,
                               _dumps({"v": 1, "draft_id": did, "last_support_at": last}))
                expired.append(did)
        return expired

    def _nc_ledger_stats(self, node_id) -> dict:
        rows = self.conn.execute(
            "SELECT run_id, state FROM attribution_ledger WHERE node_id=? AND voided=0"
            " AND policy=? AND state IN ('used','failed')",
            (node_id, ATTRIBUTION_POLICY)).fetchall()
        per = {}
        for r in rows:
            per.setdefault(int(r["run_id"]), set()).add(r["state"])
        success = sum(1 for s in per.values() if "failed" not in s)
        return {"node_id": node_id, "policy": ATTRIBUTION_POLICY, "n": len(per),
                "success": success, "failed": len(per) - success}

    def check_low_efficiency(self, node_id):
        if not _is_int(node_id) or self.get_node(node_id) is None:
            return []
        stats = self._nc_ledger_stats(node_id)
        low = stats["n"] >= 10 and stats["success"] * 3 <= stats["n"]
        warned = False
        if low:
            row = self.conn.execute(
                "SELECT detail FROM events WHERE kind='low_efficiency_warning' AND node_id=?"
                " ORDER BY id DESC LIMIT 1", (node_id,)).fetchone()
            prev = _loads(row["detail"]) if row is not None else {}
            same = (prev.get("v") == 1 and prev.get("policy") == ATTRIBUTION_POLICY
                    and prev.get("n") == stats["n"] and prev.get("success") == stats["success"]
                    and prev.get("failed") == stats["failed"])
            if not same:
                self.add_event(None, node_id, "low_efficiency_warning", SHADOW, 0.0,
                               _dumps({"v": 1, "policy": ATTRIBUTION_POLICY, "n": stats["n"],
                                       "success": stats["success"],
                                       "failed": stats["failed"]}))
                warned = True
        out = dict(stats)
        out["warned"] = warned
        out["low"] = low
        return [out]

    def retire_node(self, node_id, policy, user_confirm_event_id):
        if not self._nc_on():
            return self._nc_blocked()
        node = self.get_node(node_id) if _is_int(node_id) else None
        if node is None or node.get("status") != "active":
            return self._nc_reject("node_retire_rejected", node_id=node_id,
                                   reason="node_not_active")
        if policy != LOW_EFF_POLICY:
            return self._nc_reject("node_retire_rejected", node_id=node_id,
                                   reason="policy_not_allowed")
        stats = self._nc_ledger_stats(node_id)
        if stats["n"] < 10 or stats["success"] * 3 > stats["n"]:
            return self._nc_reject("node_retire_rejected", node_id=node_id,
                                   reason="not_low_efficiency", n=stats["n"])
        okc, detail = self._nc_confirm(user_confirm_event_id)
        if not okc:
            return self._nc_reject("node_retire_rejected", node_id=node_id,
                                   reason="confirm_required")
        runs = {int(r[0]) for r in self.conn.execute(
            "SELECT DISTINCT run_id FROM attribution_ledger WHERE node_id=? AND voided=0",
            (node_id,)).fetchall()}
        if detail.get("node_id") != node_id and detail.get("run_id") not in runs:
            return self._nc_reject("node_retire_rejected", node_id=node_id,
                                   reason="confirm_not_for_node")
        if not self._nc_claim_confirm(user_confirm_event_id, "retire", node_id=node_id):
            return self._nc_reject("node_retire_rejected", node_id=node_id,
                                   reason="confirm_required")
        reason = {"v": 1, "policy": LOW_EFF_POLICY, "n": stats["n"],
                  "success": stats["success"], "failed": stats["failed"],
                  "confirmed_by": "user", "user_confirm_event_id": int(user_confirm_event_id)}
        self.conn.execute(
            "UPDATE nodes SET status='retired', retired_at=?, retire_reason=? WHERE id=?",
            (time.time(), _dumps(reason), node_id))
        self.conn.commit()
        self.add_event(None, node_id, "node_retired", SHADOW, 0.0,
                       _dumps({"v": 1, "node_id": node_id, "policy": LOW_EFF_POLICY,
                               "n": stats["n"], "success": stats["success"],
                               "failed": stats["failed"],
                               "user_confirm_event_id": int(user_confirm_event_id)}))
        out = {"n": stats["n"], "success": stats["success"], "failed": stats["failed"],
               "policy": LOW_EFF_POLICY}
        return {"ok": True, "node_id": node_id, "stats": out}

    def reopen_node(self, node_id, run_id, step_id, user_confirm_event_id=None):
        if not self._nc_on():
            return self._nc_blocked()
        node = self.get_node(node_id) if _is_int(node_id) else None
        if node is None or node.get("status") != "retired":
            return self._nc_reject("node_reopen_rejected", node_id=node_id,
                                   reason="node_not_retired")
        retired_at = float(node.get("retired_at") or 0.0)
        step_ok = False
        ev_text = None
        if _is_int(run_id) and _is_int(step_id):
            row = self.conn.execute(
                "SELECT * FROM run_steps WHERE id=? AND run_id=?", (step_id, run_id)).fetchone()
            if row is not None and row["validation"] == "success":
                try:
                    ids = json.loads(row["node_ids"] or "[]")
                except ValueError:
                    ids = []
                if node_id in ids and float(row["created_at"] or 0.0) > retired_at:
                    step_ok = True
                    ev_text = row["evidence"]
        if not step_ok:
            return self._nc_reject("node_reopen_rejected", node_id=node_id,
                                   reason="support_step_invalid")
        self.add_event(run_id, node_id, "node_support", SHADOW, 0.0,
                       _dumps({"v": 1, "node_id": node_id, "run_id": run_id,
                               "step_id": step_id, "validation": "success",
                               "evidence": ev_text}))
        runs = set()
        for r in self.conn.execute(
                "SELECT run_id, detail, created_at FROM events WHERE kind='node_support'"
                " AND node_id=? ORDER BY id", (node_id,)).fetchall():
            if float(r["created_at"] or 0.0) <= retired_at:
                continue
            d = _loads(r["detail"])
            if d.get("validation") != "success":
                continue
            rid = d.get("run_id", r["run_id"])
            if _is_int(rid):
                runs.add(rid)
        condition = None
        if len(runs) >= 2:
            condition = "X"
        else:
            okc, _ = self._nc_confirm(user_confirm_event_id)
            if okc and len(runs) >= 1 and self._nc_claim_confirm(
                    user_confirm_event_id, "reopen", node_id=node_id):
                condition = "Y"
        if condition is None:
            self.add_event(None, node_id, "node_reopen_rejected", SHADOW, 0.0,
                           _dumps({"v": 1, "node_id": node_id, "supports": len(runs),
                                   "reason": "need_more_support"}))
            return {"ok": False, "reason": "need_more_support", "supports": len(runs)}
        new_v = int(node.get("version") or 1) + 1
        self.conn.execute(
            "UPDATE nodes SET status='active', retired_at=NULL, retire_reason='', version=?"
            " WHERE id=?", (new_v, node_id))
        self.conn.commit()
        self.snapshot(node_id, reason="reopened_v%d_%s" % (new_v, condition))
        self.add_event(run_id, node_id, "node_reopened", SHADOW, 0.0,
                       _dumps({"v": 1, "node_id": node_id, "run_id": run_id,
                               "supports": len(runs), "condition": condition}))
        return {"ok": True, "node_id": node_id, "version": new_v, "condition": condition}
