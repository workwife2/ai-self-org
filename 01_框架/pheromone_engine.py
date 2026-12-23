#!/usr/bin/env python3
"""Pheromone node engine: self-organizing, feedback-driven node routing.

- 选择层不调用任何大模型, token 成本 O(k) 而非 O(N)
- 节点 = 短标题 + 触发短语 + 惰性正文 + 可选工具句柄
- 路由 = 相似度召回候选池 + 蚂蚁随机游走 + 信息素加权
- 学习 = 反馈强化 + 蒸发(负反馈) + 上下限截断
- 自增生 = 事件驱动建节点 + 相似合并 + 低效淘汰
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
import schema_migrate
from schema_migrate import SchemaError, ensure_schema

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

DB_PATH = Path(__file__).with_name("pheromone.db")

# 反馈来源与事件 scope 的唯一来源：只允许新增取值，不改旧含义
SCOPE_USER = "user"            # 用户显式打分 / 人工回灌
SCOPE_IMPLICIT = "implicit"    # --auto 从运行痕迹推
SCOPE_PICK = "pick"            # 单次点击选中
SCOPE_TOOL = "tool"            # 工具结果回填
SCOPE_AUTOLOG = "autolog"      # autolog 脚本按四维打分回填
SCOPE_MCP = "mcp"              # MCP 客户端显式反馈
SCOPE_SYNTHETIC = "synthetic"  # 合成数据 / 测试
SCOPE_UNSPECIFIED = "unspecified"
SCOPE_RUN_OUTCOME = "run_outcome"  # run 结果落定 / 改判的审计事件
SCOPE_SHADOW = "shadow"            # 归属账本旁听事件
SCOPES = (SCOPE_USER, SCOPE_IMPLICIT, SCOPE_PICK, SCOPE_TOOL, SCOPE_AUTOLOG,
          SCOPE_MCP, SCOPE_SYNTHETIC, SCOPE_UNSPECIFIED, SCOPE_RUN_OUTCOME, SCOPE_SHADOW)

# 任务结果：unknown 是"还没判"，不是"判成失败"；非 unknown 必须说明谁验的
RUN_OUTCOMES = ("success", "partial", "failed", "unknown")
RUN_VERIFIED_BY = ("user", "tool", "fact", "none")
# 检查点每步是否有效：unknown 是"还没判"，不是"判成失败"
RUN_STEP_VALIDATIONS = ("success", "partial", "failed", "unknown")
ATTRIBUTION_POLICY = "used_only_v1"
ATTRIBUTION_STATES = ("used", "unused", "failed", "unknown")
_ATTR_REF_RE = re.compile(r"(run_step|tool_call):(\d+)")
_ATTR_FACT_RE = re.compile(r"fact:([^\s,;]+)")
_ATTR_USER_TOKENS = ("user_confirm", "user_reject")
SUMMARY_MAX = 200

# F2 反馈准入守卫：拒绝只返回固定码，业务状态与 schema 一律不动
F2_OUTCOME_UNSETTLED = "F2_FEEDBACK_OUTCOME_UNSETTLED"
F2_SNAPSHOT_TABLE_MISSING = "F2_FEEDBACK_SNAPSHOT_TABLE_MISSING"
F2_USED_ID_OUTSIDE_PATH = "F2_FEEDBACK_USED_ID_OUTSIDE_PATH"
F2_ALREADY_APPLIED = "F2_FEEDBACK_ALREADY_APPLIED"


class FeedbackGuardError(RuntimeError):
    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(f"{code}: {message}" if message else code)

# 工具调用显式状态：唯一状态来源，detail 只作审计文本
TOOL_STATUSES = ("pending", "running", "success", "failed", "denied", "expired")

SCHEMA = schema_migrate.SCHEMA
SCHEMA_VERSION = schema_migrate.SCHEMA_VERSION
V11_TABLES = schema_migrate.V11_TABLES
V11_STEP_COLS = schema_migrate.V11_STEP_COLS
V11_TASK_CARDS_DDL = schema_migrate.V11_TASK_CARDS_DDL
V11_TASK_CARD_RUNS_DDL = schema_migrate.V11_TASK_CARD_RUNS_DDL
V11_TASK_CARD_RUNS_INDEX = schema_migrate.V11_TASK_CARD_RUNS_INDEX
V12_TABLE = schema_migrate.V12_TABLE
V12_INDEXES = schema_migrate.V12_INDEXES
V12_LEDGER_DDL = schema_migrate.V12_LEDGER_DDL
V12_INDEX_DDLS = schema_migrate.V12_INDEX_DDLS
RISK_FLAGS = ("low", "mid", "high")
BACKUP_TABLES = schema_migrate.BACKUP_TABLES
MIGRATIONS = schema_migrate.MIGRATIONS

DEFAULT_PARAMS = {
    "rho": 0.08,
    "eta": 0.25,
    "w_sim": 0.5,
    "w_vote": 0.25,
    "w_phe": 0.25,
    "tau_init": 1.0,
    "tau_min": 0.05,
    "tau_max": 12.0,
    "alpha": 1.2,
    "beta": 2.0,
    "gamma": 1.0,
    "eps": 0.25,
    "eps_min": 0.02,
    "eps_decay": 0.96,
    "ants": 14,
    "walk_len": 4,
    "cand_pool": 24,
    "top_k": 5,
    "merge_threshold": 0.72,
    "dead_threshold": 0.12,
    "dead_age_days": 7.0,
    "cold_start": 0.30,
    "neg_factor": 1.6,
    "new_node_ratio": 0.8,
    "refuse_floor": 0.0,
}


def _grams(text: str) -> set[str]:
    t = "".join(ch.lower() for ch in text if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
    if len(t) < 2:
        return {t} if t else set()
    return {t[i:i + 2] for i in range(len(t) - 1)}


class TextIndex:
    """字符二元组 TF-IDF 余弦：零依赖、零 token 的中文友好检索。"""

    def __init__(self, docs: dict[int, str]):
        self.docs = docs
        self.n = max(len(docs), 1)
        self.df: dict[str, int] = {}
        self.vec: dict[int, set[str]] = {}
        for nid, text in docs.items():
            gs = _grams(text)
            self.vec[nid] = gs
            for g in gs:
                self.df[g] = self.df.get(g, 0) + 1
        self.norm: dict[int, float] = {}
        for nid, gs in self.vec.items():
            s = sum(self._idf(g) ** 2 for g in gs)
            self.norm[nid] = math.sqrt(s) or 1.0

    def _idf(self, g: str) -> float:
        return math.log((self.n + 1) / (self.df.get(g, 0) + 1)) + 1.0

    def query_profile(self, query: str) -> dict:
        """库内/库外二元组计数。库外词不进分母，只单独记账。"""
        qg = _grams(query)
        known = sum(1 for g in qg if self.df.get(g, 0) > 0)
        return {"grams": len(qg), "known": known, "unknown": len(qg) - known,
                "known_ratio": round(known / len(qg), 4) if qg else 0.0}

    def similarity(self, query: str, known_only: bool = False) -> dict[int, float]:
        """known_only=True 时只有库内二元组进查询范数。

        库外词的 idf 取最大值，进范数会放大分母、压低库内词得分；这一档把它排除在分母外。
        默认 False，生产路由行为不变。
        """
        qg = _grams(query)
        if not qg:
            return {nid: 0.0 for nid in self.vec}
        qw = {g: self._idf(g) for g in qg}
        basis = qw
        if known_only:
            basis = {g: w for g, w in qw.items() if self.df.get(g, 0) > 0}
            if not basis:
                return {nid: 0.0 for nid in self.vec}
        qnorm = math.sqrt(sum(w * w for w in basis.values())) or 1.0
        out: dict[int, float] = {}
        for nid, gs in self.vec.items():
            dot = sum(qw[g] * self._idf(g) for g in qg if g in gs)
            out[nid] = dot / (qnorm * self.norm[nid])
        return out


def _tie_key(node: dict) -> str:
    """同分破平局：按内容定，与 id 和插入顺序无关。"""
    raw = f'{node.get("title", "")}\x00{node.get("trigger", "")}'.encode("utf-8")
    return hashlib.blake2b(raw, digest_size=8).hexdigest()


def _shuffle_counts(counts: dict[int, float], seed: int) -> dict[int, float]:
    """把票数打乱后重新贴回节点：总量不变，票与语义的对应关系被切断。"""
    keys = list(counts.keys())
    vals = list(counts.values())
    random.Random(seed).shuffle(vals)
    return dict(zip(keys, vals))


def _walk_tau(pheromone: float, p: dict, sim: float) -> float:
    """游走转移概率里的信息素因子。P2-05 只动这一处，其余公式不动。"""
    return pheromone ** p["alpha"]


def _sample(items: list[int], weights: list[float], rng: random.Random) -> int:
    total = sum(w for w in weights if w > 0 and math.isfinite(w))
    if total <= 0:
        return rng.choice(items)
    r = rng.random() * total
    acc = 0.0
    for it, w in zip(items, weights):
        if w <= 0 or not math.isfinite(w):
            continue
        acc += w
        if r <= acc:
            return it
    return items[-1]


@dataclass
class RouteResult:
    run_id: int
    nodes: list
    scores: list
    epsilon: float
    cold: bool
    candidates: int
    status: str = "matched"   # matched / insufficient / empty
    best_similarity: float = 0.0   # 本次查询在节点池中的最高文本相似度


class DBError(RuntimeError):
    """数据库打不开或不可用：由 CLI 边界统一转成 stderr + 退出码 2。"""

    def __init__(self, path: os.PathLike | str, reason: object):
        self.path = Path(path)
        self.reason = reason
        super().__init__(f"数据库无法使用：{reason}（路径：{self.path}）")


_SIDE_SUFFIXES = ("-wal", "-shm", "-journal")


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


class Store:
    """SQLite 持久层：节点、边、运行记录、工具调用、超参。"""

    def __init__(self, path: os.PathLike | str = DB_PATH):
        self.path = Path(path)
        existed = self.path.exists()
        side_before = {s: Path(str(self.path) + s).exists() for s in _SIDE_SUFFIXES}
        self.conn = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(str(self.path))
            self.conn.row_factory = sqlite3.Row
            # WAL：读写不互斥，进程被杀也不留半截事务；:memory: 会静默返回 memory
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            ensure_schema(self.conn, self.path)
            for k, v in DEFAULT_PARAMS.items():
                self.conn.execute(
                    "INSERT OR IGNORE INTO params(k, v) VALUES (?, ?)", (k, float(v))
                )
            # v4：旧默认 0.85 高于任何真实相似对（实测同义对 0.77），合并分支永不触发
            self.conn.execute(
                "UPDATE params SET v=0.72 WHERE k='merge_threshold' AND v=0.85"
            )
            # 只在版本不同时写：无条件写 PRAGMA user_version 会让每次连接都改库文件头
            if int(self.conn.execute("PRAGMA user_version").fetchone()[0]) != SCHEMA_VERSION:
                self.conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self.conn.commit()
        except SchemaError as exc:
            self._abort_open(existed, side_before)
            raise DBError(self.path, exc.reason) from None
        except DBError:
            self._abort_open(existed, side_before)
            raise
        except (sqlite3.Error, OSError) as exc:
            self._abort_open(existed, side_before)
            raise DBError(self.path, exc) from None

    def _abort_open(self, existed_before: bool, side_before: dict) -> None:
        """开库失败时收拾现场：不留半截库，不留本次新建的 -wal/-shm/-journal。"""
        if self.conn is not None:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass
            self.conn = None
        for suffix in _SIDE_SUFFIXES:
            if side_before.get(suffix):
                continue
            side = Path(str(self.path) + suffix)
            if side.exists():
                try:
                    side.unlink()
                except OSError:
                    pass
        # 只删本次新建的空壳；用户原有的坏库一字不动
        if not existed_before and self.path.is_file():
            try:
                self.path.unlink()
            except OSError:
                pass

    def schema_version(self) -> int:
        return int(self.conn.execute("PRAGMA user_version").fetchone()[0])

    def integrity_check(self) -> str:
        return str(self.conn.execute("PRAGMA integrity_check").fetchone()[0])

    def close(self) -> None:
        self.conn.close()

    def params(self) -> dict:
        rows = self.conn.execute("SELECT k, v FROM params").fetchall()
        return {r["k"]: r["v"] for r in rows}

    def get_param(self, k: str) -> float:
        row = self.conn.execute("SELECT v FROM params WHERE k=?", (k,)).fetchone()
        return float(row["v"]) if row else float(DEFAULT_PARAMS.get(k, 0.0))

    def set_param(self, k: str, v: float) -> None:
        self.conn.execute(
            "INSERT INTO params(k, v) VALUES (?, ?) "
            "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (k, float(v)),
        )
        self.conn.commit()

    def add_node(self, title: str, trigger: str, body: str = "", tool: str = "",
                 pheromone: Optional[float] = None) -> int:
        tau = self.get_param("tau_init") if pheromone is None else float(pheromone)
        cur = self.conn.execute(
            "INSERT INTO nodes(title, trigger, body, tool, pheromone, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (title, trigger, body, tool, tau, time.time()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_node(self, node_id: int) -> Optional[dict]:
        row = self.conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
        return dict(row) if row else None

    def active_nodes(self) -> list:
        rows = self.conn.execute(
            "SELECT * FROM nodes WHERE status='active' ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def all_nodes(self) -> list:
        rows = self.conn.execute("SELECT * FROM nodes ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def update_node(self, node_id: int, title: Optional[str] = None,
                    trigger: Optional[str] = None, body: Optional[str] = None,
                    tool: Optional[str] = None) -> bool:
        node = self.get_node(node_id)
        if not node:
            return False
        self.conn.execute(
            "UPDATE nodes SET title=?, trigger=?, body=?, tool=? WHERE id=?",
            (node["title"] if title is None else title,
             node["trigger"] if trigger is None else trigger,
             node["body"] if body is None else body,
             node["tool"] if tool is None else tool, node_id),
        )
        self.conn.commit()
        return True

    def remove_node(self, node_id: int, hard: bool = False,
                    reason: str = "") -> bool:
        node = self.get_node(node_id)
        if not node:
            return False
        if hard:
            self.snapshot(node_id, reason="before_hard_delete")
            self.conn.execute("DELETE FROM edges WHERE src=? OR dst=?", (node_id, node_id))
            self.conn.execute("DELETE FROM nodes WHERE id=?", (node_id,))
        else:
            self.conn.execute(
                "UPDATE nodes SET status='retired', retired_at=?, retire_reason=? WHERE id=?",
                (time.time(), reason, node_id),
            )
        self.conn.commit()
        return True

    def restore_node(self, node_id: int) -> bool:
        """把软删(retired)或淘汰(pruned)的节点恢复成 active。"""
        node = self.get_node(node_id)
        if not node or node["status"] == "active":
            return False
        self.conn.execute(
            "UPDATE nodes SET status='active', retired_at=NULL, retire_reason='' WHERE id=?",
            (node_id,),
        )
        self.conn.commit()
        return True

    def set_pheromone(self, node_id: int, tau: float, reward: float = 0.0,
                      ok: int = 0, bad: int = 0, touch: bool = True,
                      commit: bool = True) -> None:
        if touch:
            self.conn.execute(
                "UPDATE nodes SET pheromone=?, reward_sum=reward_sum+?, times_ok=times_ok+?,"
                " times_bad=times_bad+?, visits=visits+1, last_used_at=? WHERE id=?",
                (float(tau), float(reward), int(ok), int(bad), time.time(), node_id),
            )
        else:
            # 反馈只改权重，不动 last_used_at（否则淘汰逻辑会把活跃节点误判为闲置）
            self.conn.execute(
                "UPDATE nodes SET pheromone=?, reward_sum=reward_sum+?, times_ok=times_ok+?,"
                " times_bad=times_bad+? WHERE id=?",
                (float(tau), float(reward), int(ok), int(bad), node_id),
            )
        if commit:
            self.conn.commit()

    def snapshot(self, node_id: int, reason: str = "") -> None:
        """把节点当前内容存一份版本，供回溯。"""
        n = self.get_node(node_id)
        if not n:
            return
        self.conn.execute(
            "INSERT INTO node_versions(node_id, title, trigger, body, tool, reason, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (node_id, n["title"], n["trigger"], n["body"], n["tool"], reason, time.time()),
        )
        self.conn.commit()

    def list_versions(self, node_id: int) -> list:
        rows = self.conn.execute(
            "SELECT * FROM node_versions WHERE node_id=? ORDER BY id DESC", (node_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def merge_nodes(self, target_id: int, source: dict, bonus: float = 0.5,
                    reason: str = "merge") -> dict:
        """把一个同义节点的内容并进 target：trigger 取并集，正文不丢，工具冲突留痕。"""
        node = self.get_node(target_id)
        if not node:
            return {"ok": False, "reason": "target 不存在"}
        self.snapshot(target_id, reason=f"before_{reason}")

        diffs, conflicts = [], []
        trig = node["trigger"]
        src_trig = (source.get("trigger") or "").strip()
        if src_trig and src_trig not in trig:
            trig = (trig + " / " + src_trig).strip(" /")
            diffs.append(f"trigger: +{src_trig}")

        body = node["body"]
        src_body = (source.get("body") or "").strip()
        if src_body and src_body not in body:
            body = (body + f"\n\n【并入 #{source.get('id', '?')}】\n" + src_body).strip()
            diffs.append("body: 已追加")

        tool = node["tool"]
        src_tool = (source.get("tool") or "").strip()
        if src_tool and not tool:
            tool = src_tool
            diffs.append(f"tool: 采用 {src_tool}")
        elif src_tool and tool and src_tool != tool:
            conflicts.append({"field": "tool", "kept": tool, "dropped": src_tool})
            self.conn.execute(
                "INSERT INTO merge_conflicts(target_id, field, kept, dropped, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (target_id, "tool", tool, src_tool, time.time()),
            )
            body = body + f"\n\n【工具冲突，保留 {tool}，未采用 {src_tool}】"

        tau = min(self.get_param("tau_max"), node["pheromone"] + bonus)
        self.conn.execute(
            "UPDATE nodes SET trigger=?, body=?, tool=?, pheromone=?, version=version+1"
            " WHERE id=?",
            (trig, body, tool, tau, target_id),
        )
        self.conn.commit()
        return {"ok": True, "target": target_id, "diffs": diffs, "conflicts": conflicts}

    def touch_nodes(self, ids: list) -> None:
        now = time.time()
        for nid in ids:
            self.conn.execute(
                "UPDATE nodes SET visits=visits+1, last_used_at=? WHERE id=?", (now, nid))
        self.conn.commit()

    def bump_edge(self, src: int, dst: int, delta: float, commit: bool = True) -> None:
        self.conn.execute(
            "INSERT INTO edges(src, dst, weight, hits) VALUES (?, ?, ?, 1) "
            "ON CONFLICT(src, dst) DO UPDATE SET "
            "weight=MAX(0.0, weight + ?), hits=hits + 1",
            (src, dst, max(0.0, delta), delta),
        )
        if commit:
            self.conn.commit()

    def evaporate_edges(self, keep: float) -> None:
        self.conn.execute("UPDATE edges SET weight=weight * ? WHERE weight > 0", (keep,))
        self.conn.commit()

    def edge_map(self, ids: list) -> dict:
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        rows = self.conn.execute(
            f"SELECT src, dst, weight FROM edges WHERE src IN ({marks})", ids).fetchall()
        return {(r["src"], r["dst"]): float(r["weight"]) for r in rows}

    def top_edges(self, limit: int = 8) -> list:
        rows = self.conn.execute(
            "SELECT src, dst, weight, hits FROM edges ORDER BY weight DESC LIMIT ?",
            (limit,)).fetchall()
        return [dict(r) for r in rows]

    def log_run(self, query: str, path: list, scores: list, candidates: int,
                epsilon: float, cold: bool, evidence: Optional[list] = None,
                pool: Optional[list] = None, best_similarity: float = 0.0) -> int:
        cur = self.conn.execute(
            "INSERT INTO runs(query, path, scores, candidates, epsilon, cold, evidence,"
            " pool, best_similarity, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (query, json.dumps(path), json.dumps(scores), candidates,
             float(epsilon), 1 if cold else 0, json.dumps(evidence or [], ensure_ascii=False),
             json.dumps(pool or []), float(best_similarity), time.time()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_run(self, run_id: int) -> Optional[dict]:
        row = self.conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def add_run_step(self, run_id, step_index, node_ids=None, tool_call_ids=None,
                     input_summary="", output_summary="", validation="unknown",
                     error="", evidence=None, duration_ms=None, fix_count=None,
                     risk_flag=None) -> int:
        """落一个检查点：(run_id,step_index) 唯一；node/tool 须属该 run；枚举合法；failed/partial 带 error；summary 截断。"""
        row = self.conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            raise LookupError(f"run#{run_id} 不存在")
        if isinstance(step_index, bool) or not isinstance(step_index, int) or step_index < 1:
            raise ValueError(f"step_index 从 1 开始，收到 {step_index!r}")
        if validation not in RUN_STEP_VALIDATIONS:
            raise ValueError(f"未知 validation {validation!r}，只允许 {RUN_STEP_VALIDATIONS}")
        if validation in ("failed", "partial") and not (error or "").strip():
            raise ValueError(f"validation={validation} 必须带错误或未完成原因")

        def _nonneg(x, name):
            if x is None:
                return None
            if isinstance(x, bool) or not isinstance(x, int) or x < 0:
                raise ValueError(f"{name} 必须是 >=0 的整数或 None，收到 {x!r}")
            return int(x)

        dur = _nonneg(duration_ms, "duration_ms")
        fix = _nonneg(fix_count, "fix_count")
        if risk_flag is not None and risk_flag not in RISK_FLAGS:
            raise ValueError(f"risk_flag 只允许 {RISK_FLAGS} 或 None，收到 {risk_flag!r}")
        if evidence is None:
            ev = None
        elif isinstance(evidence, str):
            try:
                json.loads(evidence)
            except (ValueError, TypeError):
                raise ValueError(f"evidence 不是合法 JSON：{evidence!r}")
            ev = evidence
        elif isinstance(evidence, (dict, list)):
            ev = json.dumps(evidence, ensure_ascii=False)
        else:
            raise ValueError(
                f"evidence 只能是 None、dict/list 或合法 JSON 文本，收到 {type(evidence).__name__}")

        def _ids(x):
            if x is None:
                return []
            if isinstance(x, int) and not isinstance(x, bool):
                return [x]
            ids = list(x) if isinstance(x, (list, tuple)) else None
            if ids is None or any(isinstance(i, bool) or not isinstance(i, int) for i in ids):
                raise ValueError(f"id 列表格式非法：{x!r}")
            return [int(i) for i in ids]
        nodes, calls = _ids(node_ids), _ids(tool_call_ids)

        path = json.loads(row["path"] or "[]")
        for nid in nodes:
            if nid not in path:
                raise ValueError(f"node#{nid} 不在 run#{run_id} 的路径 {path} 中")
        if calls:
            marks = ",".join("?" * len(calls))
            owned = {r["id"] for r in self.conn.execute(
                f"SELECT id FROM tool_calls WHERE id IN ({marks}) AND run_id=?",
                tuple(calls) + (run_id,)).fetchall()}
            for cid in calls:
                if cid not in owned:
                    raise ValueError(f"call#{cid} 不属于 run#{run_id}")

        in_s = (input_summary or "").strip()[:SUMMARY_MAX]
        out_s = (output_summary or "").strip()[:SUMMARY_MAX]
        err = (error or "").strip()[:SUMMARY_MAX]
        nn, nc = json.dumps(sorted(nodes)), json.dumps(sorted(calls))
        existing = self.conn.execute(
            "SELECT * FROM run_steps WHERE run_id=? AND step_index=?", (run_id, step_index)).fetchone()
        if existing:
            same = (existing["node_ids"], existing["tool_call_ids"], existing["input_summary"],
                    existing["output_summary"], existing["validation"], existing["error"],
                    existing["evidence"], existing["duration_ms"], existing["fix_count"],
                    existing["risk_flag"]) \
                == (nn, nc, in_s, out_s, validation, err, ev, dur, fix, risk_flag)
            if same:
                return int(existing["id"])
            raise ValueError(f"run#{run_id} step#{step_index} 已存在，拒绝覆盖")
        cur = self.conn.execute(
            "INSERT INTO run_steps(run_id, step_index, node_ids, tool_call_ids,"
            " input_summary, output_summary, validation, error, created_at,"
            " evidence, duration_ms, fix_count, risk_flag)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, step_index, nn, nc, in_s, out_s, validation, err, time.time(),
             ev, dur, fix, risk_flag))
        self.conn.commit()
        return int(cur.lastrowid)

    def list_run_steps(self, run_id) -> list:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM run_steps WHERE run_id=? ORDER BY step_index", (run_id,)).fetchall()]

    def set_attribution_shadow(self, enabled: bool) -> None:
        if not isinstance(enabled, bool):
            raise ValueError(f"enabled 必须是 bool，收到 {enabled!r}")
        self.set_param("attribution_shadow", 1.0 if enabled else 0.0)

    def record_attribution(self, run_id, node_id, local_outcome, verified_by,
                           evidence=None, step_id=None, policy=ATTRIBUTION_POLICY,
                           cost_ms=None, cost_tool_calls=None) -> dict:
        if self.get_param("attribution_shadow") == 0.0:
            return {"status": "shadow_off"}
        try:
            _attr_validate(self, run_id, node_id, local_outcome, verified_by,
                                evidence, step_id, policy, cost_ms, cost_tool_calls)
            state, credit, reason = _attr_state_credit(local_outcome)
            return _attr_insert(self, run_id, step_id, node_id, policy, state,
                                     local_outcome, verified_by, evidence, credit,
                                     reason, cost_ms, cost_tool_calls)
        except sqlite3.IntegrityError:
            self.conn.rollback()
            existing = _attr_active_id(self, run_id, step_id, node_id, policy)
            if existing is not None:
                return {"status": "already", "id": existing}
            raise
        except ValueError as exc:
            self.conn.rollback()
            _attr_reject_event(self, run_id, node_id, str(exc))
            raise

    def record_unused_attribution(self, run_id, node_id,
                                  policy=ATTRIBUTION_POLICY) -> dict:
        if self.get_param("attribution_shadow") == 0.0:
            return {"status": "shadow_off"}
        try:
            if policy != ATTRIBUTION_POLICY:
                raise ValueError(f"policy 只允许 {ATTRIBUTION_POLICY}，收到 {policy!r}")
            if isinstance(run_id, bool) or not isinstance(run_id, int):
                raise ValueError(f"run_id 非法：{run_id!r}")
            run = self.get_run(run_id)
            if run is None:
                raise ValueError(f"run#{run_id} 不存在")
            if isinstance(node_id, bool) or not isinstance(node_id, int):
                raise ValueError(f"node_id 非法：{node_id!r}")
            path = json.loads(run["path"] or "[]")
            if node_id not in path:
                raise ValueError(f"node#{node_id} 不在 run#{run_id} 的 path 里")
            steps = _attr_steps(self, run_id)
            if any(node_id in ids for ids in steps.values()):
                raise ValueError(
                    f"node#{node_id} 在 run#{run_id} 的 run_steps 里，不算搭便车")
            return _attr_insert(self, run_id, None, node_id, policy, "unused",
                                     "unknown", "none", None, 0.0,
                                     "used_only_v1:rider", None, None)
        except sqlite3.IntegrityError:
            self.conn.rollback()
            existing = _attr_active_id(self, run_id, None, node_id, policy)
            if existing is not None:
                return {"status": "already", "id": existing}
            raise
        except ValueError as exc:
            self.conn.rollback()
            _attr_reject_event(self, run_id, node_id, str(exc))
            raise

    def undo_attribution(self, ledger_id, source_event_id=None) -> dict:
        if self.get_param("attribution_shadow") == 0.0:
            return {"status": "shadow_off"}
        row = self.conn.execute(
            "SELECT * FROM attribution_ledger WHERE id=?", (ledger_id,)).fetchone()
        if row is None:
            raise ValueError(f"attribution#{ledger_id} 不存在")
        if isinstance(source_event_id, bool) or not isinstance(source_event_id, int):
            raise ValueError("source_event_id 必须是 attribution_recorded 事件 id")
        ev = self.conn.execute(
            "SELECT * FROM events WHERE id=?", (source_event_id,)).fetchone()
        if ev is None or ev["kind"] != "attribution_recorded" \
                or ev["run_id"] != row["run_id"]:
            raise ValueError("source_event_id 不是该行的 attribution_recorded 事件")
        lid = int(row["id"])
        if int(row["voided"]) == 1:
            return {"status": "already", "id": lid}
        self.conn.execute(
            "UPDATE attribution_ledger SET voided=1 WHERE id=?", (lid,))
        self.add_event(
            int(row["run_id"]), int(row["node_id"]), "attribution_undone",
            SCOPE_SHADOW, 0.0,
            json.dumps({"v": 1, "ledger_id": lid,
                        "source_event_id": int(source_event_id)},
                       ensure_ascii=False, separators=(",", ":")),
            commit=True)
        return {"status": "voided", "id": lid}

    def list_attribution(self, run_id=None, include_voided: bool = False) -> list:
        sql = "SELECT * FROM attribution_ledger WHERE 1=1"
        args = []
        if run_id is not None:
            sql += " AND run_id=?"
            args.append(run_id)
        if not include_voided:
            sql += " AND voided=0"
        sql += " ORDER BY id"
        return [dict(r) for r in self.conn.execute(sql, tuple(args)).fetchall()]

    def attribution_summary(self, run_id=None) -> dict:
        rows = self.list_attribution(run_id, include_voided=True)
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

    @staticmethod
    def _json_str_list(value, field: str) -> Optional[str]:
        if value is None:
            return None
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (ValueError, TypeError):
                raise ValueError(f"{field} 不是合法 JSON：{value!r}")
        if not isinstance(value, list):
            raise ValueError(f"{field} 必须是字符串数组或 None，收到 {value!r}")
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"{field} 只能包含非空字符串，收到 {item!r}")
        return json.dumps(value, ensure_ascii=False)

    def create_task_card(self, goal: str, redlines=None, traits=None) -> int:
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError(f"goal 不能为空，收到 {goal!r}")
        rl = self._json_str_list(redlines, "redlines")
        tr = self._json_str_list(traits, "traits")
        cur = self.conn.execute(
            "INSERT INTO task_cards(goal, redlines, traits, created_at) VALUES (?, ?, ?, ?)",
            (goal.strip(), rl, tr, time.time()))
        self.conn.commit()
        return int(cur.lastrowid)

    def get_task_card(self, card_id) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM task_cards WHERE id=?", (card_id,)).fetchone()
        return dict(row) if row else None

    def list_task_cards(self) -> list:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM task_cards ORDER BY id").fetchall()]

    def link_task_card_run(self, task_card_id, run_id) -> int:
        card = self.conn.execute(
            "SELECT id FROM task_cards WHERE id=?", (task_card_id,)).fetchone()
        if card is None:
            raise LookupError(f"task_card#{task_card_id} 不存在")
        run = self.conn.execute("SELECT id FROM runs WHERE id=?", (run_id,)).fetchone()
        if run is None:
            raise LookupError(f"run#{run_id} 不存在")
        owner = self.conn.execute(
            "SELECT task_card_id FROM task_card_runs WHERE run_id=?", (run_id,)).fetchone()
        if owner is not None:
            if int(owner["task_card_id"]) == int(task_card_id):
                raise ValueError(f"任务卡#{task_card_id} 已关联 run#{run_id}")
            raise ValueError(
                f"run#{run_id} 已属于任务卡#{owner['task_card_id']}，一次 run 只能挂一张卡")
        try:
            cur = self.conn.execute(
                "INSERT INTO task_card_runs(task_card_id, run_id, created_at)"
                " VALUES (?, ?, ?)", (task_card_id, run_id, time.time()))
            self.conn.commit()
        except sqlite3.IntegrityError as exc:
            self.conn.rollback()
            raise ValueError(f"任务卡关联被唯一约束拒绝：{exc}") from None
        return int(cur.lastrowid)

    def get_task_card_run(self, run_id) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM task_card_runs WHERE run_id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def list_task_card_runs(self, task_card_id) -> list:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM task_card_runs WHERE task_card_id=? ORDER BY id",
            (task_card_id,)).fetchall()]

    def mark_run_fed(self, run_id: int, score: float, scope: str = "unspecified",
                     used_ids: Optional[list] = None, commit: bool = True) -> None:
        self.conn.execute(
            "UPDATE runs SET fed=1, score=?, feedback_scope=?, used_ids=? WHERE id=?",
            (score, scope, json.dumps(sorted(int(i) for i in used_ids or [])), run_id))
        if commit:
            self.conn.commit()

    def log_tool_call(self, run_id: Optional[int], node_id: int, tool: str,
                      ok: bool, detail: str, status: str = "pending") -> int:
        cur = self.conn.execute(
            "INSERT INTO tool_calls(run_id, node_id, tool, ok, status, detail, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (run_id, node_id, tool, 1 if ok is True else 0, status, detail[:400],
             time.time()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def start_tool_call(self, call_id: int) -> dict:
        """pending -> running：真跑之前先落标记，执行中与未开始才分得开。"""
        row = self.conn.execute(
            "SELECT * FROM tool_calls WHERE id=?", (call_id,)).fetchone()
        if not row:
            raise LookupError(f"call#{call_id} 不存在")
        if row["status"] != "pending":
            raise ValueError(f"不能开始（当前: {row['status']}）")
        self.conn.execute(
            "UPDATE tool_calls SET status='running' WHERE id=?", (call_id,))
        self.conn.commit()
        return dict(self.conn.execute(
            "SELECT * FROM tool_calls WHERE id=?", (call_id,)).fetchone())

    def settle_tool_call(self, call_id: int, ok: int, detail: str) -> dict:
        """回填工具结果与写事件同事务：任一步失败，两者都不落库。

        事件权重固定 0：加权归 feedback_auto 统一做，此处只留事实，
        避免同一次结果被计两次权重。
        """
        row = self.conn.execute(
            "SELECT * FROM tool_calls WHERE id=?", (call_id,)).fetchone()
        if not row:
            raise LookupError(f"call#{call_id} 不存在")
        if row["status"] not in ("pending", "running"):
            raise ValueError(f"不是待执行或执行中状态（当前: {row['status']}）")
        text = detail.strip()[:400]
        flag = 1 if ok else 0
        new_status = "success" if ok else "failed"
        try:
            self.conn.execute("UPDATE tool_calls SET ok=?, status=?, detail=? WHERE id=?",
                              (flag, new_status, text, call_id))
            eid = self.add_event(
                row["run_id"], row["node_id"], "tool_settled", SCOPE_TOOL, 0.0,
                f"call#{call_id} ok={flag} {detail.strip()}", commit=False,
                call_id=call_id)
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return {"event_id": eid, "call": call_id, "ok": flag, "detail": text}

    def deny_tool_call(self, call_id: int, detail: str) -> dict:
        """把 pending/running 调用结束为 denied，并与事件同事务提交。"""
        return self._terminal_tool_call(call_id, "denied", "tool_denied", detail)

    def expire_tool_call(self, call_id: int, detail: str) -> dict:
        """把 pending/running 调用结束为 expired，并与事件同事务提交。"""
        return self._terminal_tool_call(call_id, "expired", "tool_expired", detail)

    def _terminal_tool_call(self, call_id: int, status: str,
                            event_kind: str, detail: str) -> dict:
        row = self.conn.execute(
            "SELECT * FROM tool_calls WHERE id=?", (call_id,)).fetchone()
        if not row:
            raise LookupError(f"call#{call_id} 不存在")
        if row["status"] not in ("pending", "running"):
            raise ValueError(f"不能结束（当前: {row['status']}）")
        text = detail.strip()[:400]
        if not text:
            raise ValueError("结束原因不能为空")
        try:
            self.conn.execute(
                "UPDATE tool_calls SET ok=0, status=?, detail=? WHERE id=?",
                (status, text, call_id))
            eid = self.add_event(
                row["run_id"], row["node_id"], event_kind, SCOPE_TOOL, 0.0,
                f"call#{call_id} status={status} {text}", commit=False,
                call_id=call_id)
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return {"event_id": eid, "call": call_id, "ok": 0,
                "status": status, "detail": text}

    def tool_call_stats(self) -> list:
        rows = self.conn.execute(
            "SELECT tool, COUNT(*) n, SUM(ok) ok FROM tool_calls GROUP BY tool"
            " ORDER BY n DESC").fetchall()
        return [dict(r) for r in rows]

    def set_run_outcome(self, run_id: int, outcome: str, verified_by: str,
                        duration_ms: Optional[int] = None,
                        corrections: Optional[int] = None,
                        reason: str = "") -> dict:
        """落定任务结果，与审计事件同事务：任一步失败，两者都不落库。

        unknown 是"还没判"，只能配 none；非 unknown 必须说明谁验的。
        NULL 表示未知，不得伪装成 0。重复写入相同结果幂等；
        已定结果改判必须带原因，另记 run_outcome_corrected。
        事件权重固定 0：结果落定不是反馈信号，权重归 feedback_auto。
        """
        if outcome not in RUN_OUTCOMES:
            raise ValueError(f"未知 outcome {outcome!r}，只允许 {RUN_OUTCOMES}")
        if verified_by not in RUN_VERIFIED_BY:
            raise ValueError(f"未知 verified_by {verified_by!r}，只允许 {RUN_VERIFIED_BY}")
        if outcome == "unknown" and verified_by != "none":
            raise ValueError("outcome=unknown 只能配 verified_by=none")
        if outcome != "unknown" and verified_by == "none":
            raise ValueError(f"outcome={outcome} 必须给出验证来源，不能是 none")
        for name, val in (("duration_ms", duration_ms), ("corrections", corrections)):
            if val is None:
                continue
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(f"{name} 必须是整数或 None，收到 {val!r}")
            if val < 0:
                raise ValueError(f"{name} 不能为负：{val}")
        row = self.conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            raise LookupError(f"run#{run_id} 不存在")
        n_steps = self.conn.execute(
            "SELECT COUNT(*) FROM run_steps WHERE run_id=?", (run_id,)).fetchone()[0]
        cur = (row["outcome"], row["verified_by"], row["duration_ms"], row["corrections"])
        new = (outcome, verified_by, duration_ms, corrections)
        if cur == new:
            return {"changed": False, "event_id": None, "outcome": outcome,
                    "verified_by": verified_by, "checkpoint_count": n_steps}
        # 没有检查点就没有"做过什么"的证据，任何状态变更都不许落定。
        if n_steps == 0:
            raise ValueError(
                f"run#{run_id} 没有任何检查点，不能落定 {outcome}；"
                "先 add_run_step 记录做过什么")
        settled = row["outcome"] != "unknown"
        text = (reason or "").strip()[:400]
        if settled and not text:
            raise ValueError("已定结果改判必须给出原因")
        kind = "run_outcome_corrected" if settled else "run_outcome"
        detail = (f"run#{run_id} {row['outcome']}/{row['verified_by']} -> "
                  f"{outcome}/{verified_by}"
                  f" duration={duration_ms} corrections={corrections}")
        if text:
            detail += f" 原因：{text}"
        try:
            self.conn.execute(
                "UPDATE runs SET outcome=?, verified_by=?, duration_ms=?, corrections=?"
                " WHERE id=?", (outcome, verified_by, duration_ms, corrections, run_id))
            eid = self.add_event(run_id, None, kind, SCOPE_RUN_OUTCOME, 0.0,
                                 detail, commit=False)
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return {"changed": True, "event_id": eid, "outcome": outcome,
                "verified_by": verified_by, "checkpoint_count": n_steps}

    # ---- 信号事件：三类反馈分栏留痕，供验收按来源分开统计 ----

    def add_event(self, run_id: Optional[int], node_id: Optional[int], kind: str,
                  scope: str, weight: float = 0.0, detail: str = "",
                  commit: bool = True, limit: int = 400,
                  call_id: Optional[int] = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO events(run_id, node_id, call_id, kind, scope, weight,"
            " detail, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, node_id, call_id, kind, scope, float(weight),
             detail[:limit], time.time()),
        )
        if commit:
            self.conn.commit()
        return int(cur.lastrowid)

    def has_snapshot_table(self) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table'"
            " AND name='feedback_snapshots'").fetchone()
        return row is not None

    def ensure_snapshot_table(self) -> bool:
        """旧库补建 feedback_snapshots；返回本次是否新建。只建表，不动任何已有表。"""
        if self.has_snapshot_table():
            return False
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS feedback_snapshots ("
            "run_id INTEGER PRIMARY KEY, payload TEXT NOT NULL,"
            " created_at REAL NOT NULL)")
        self.conn.commit()
        return True

    def save_snapshot(self, run_id: int, payload: str, commit: bool = True) -> None:
        # 缺表就拒绝：反馈路径上不得建表，schema 变化必须走迁移
        if not self.has_snapshot_table():
            raise FeedbackGuardError(
                F2_SNAPSHOT_TABLE_MISSING, "目标库没有 feedback_snapshots 表")
        self.conn.execute(
            "INSERT INTO feedback_snapshots(run_id, payload, created_at) VALUES (?, ?, ?)"
            " ON CONFLICT(run_id) DO UPDATE SET payload=excluded.payload,"
            " created_at=excluded.created_at",
            (run_id, payload, time.time()))
        if commit:
            self.conn.commit()

    def get_snapshot(self, run_id: int) -> Optional[str]:
        if not self.has_snapshot_table():
            return None
        row = self.conn.execute(
            "SELECT payload FROM feedback_snapshots WHERE run_id=?", (run_id,)).fetchone()
        return row["payload"] if row else None

    def has_event(self, run_id: int, kind: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM events WHERE run_id=? AND kind=? LIMIT 1",
            (run_id, kind)).fetchone()
        return row is not None

    def event_stats(self) -> list:
        rows = self.conn.execute(
            "SELECT scope, kind, COUNT(*) n FROM events GROUP BY scope, kind"
            " ORDER BY scope, kind").fetchall()
        return [dict(r) for r in rows]

    def list_events(self, run_id: Optional[int] = None, scope: str = "") -> list:
        sql = "SELECT * FROM events WHERE 1=1"
        args = []
        if run_id is not None:
            sql += " AND run_id=?"
            args.append(run_id)
        if scope:
            sql += " AND scope=?"
            args.append(scope)
        sql += " ORDER BY id"
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    # ---- 草稿区：自增生先进隔离区，审批后才碰节点池 ----

    def add_draft(self, title: str, trigger: str, body: str, tool: str,
                  origin: str, sim: float = 0.0,
                  merge_target: Optional[int] = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO drafts(title, trigger, body, tool, origin, sim, merge_target,"
            " status, created_at) VALUES (?,?,?,?,?,?,?, 'pending', ?)",
            (title, trigger, body, tool, origin, float(sim), merge_target, time.time()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_draft(self, draft_id: int) -> Optional[dict]:
        row = self.conn.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
        return dict(row) if row else None

    def list_drafts(self, status: str = "pending") -> list:
        if status in ("", "all", "*"):
            rows = self.conn.execute("SELECT * FROM drafts ORDER BY id").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM drafts WHERE status=? ORDER BY id", (status,)).fetchall()
        return [dict(r) for r in rows]

    def set_draft_status(self, draft_id: int, status: str,
                         node_id: Optional[int] = None, action: str = "",
                         reason: str = "") -> None:
        self.conn.execute(
            "UPDATE drafts SET status=?, action=?, reason=?, node_id=?, decided_at=?"
            " WHERE id=?",
            (status, action, reason, node_id, time.time(), draft_id),
        )
        self.conn.commit()


class Engine:
    """信息素引擎：路由、反馈、蒸发、自增生、工具执行。"""

    def __init__(self, store: Store, seed: Optional[int] = None):
        self.store = store
        self.rng = random.Random(seed)

    def _index(self):
        nodes = self.store.active_nodes()
        idx = TextIndex({n["id"]: f'{n["title"]} {n["trigger"]}' for n in nodes})
        return nodes, idx

    def route(self, query: str, k: Optional[int] = None,
              sim_mode: str = "default",
              ant_shuffle_seed: Optional[int] = None) -> RouteResult:
        """sim_mode="known_only" 与 ant_shuffle_seed 只给对照实验用，生产调用一律走默认值。"""
        p = self.store.params()
        k = int(k or p["top_k"])
        nodes, idx = self._index()
        if not nodes:
            return RouteResult(0, [], [], p["eps"], True, 0, "empty")

        sim = idx.similarity(query, known_only=(sim_mode == "known_only"))
        best = max(sim.values() or [0.0])
        floor = float(p.get("refuse_floor", 0.0))
        if best <= floor:
            run_id = self.store.log_run(query, [], [], len(nodes), p["eps"], True,
                                        best_similarity=best)
            return RouteResult(run_id, [], [], p["eps"], True, len(nodes),
                               "insufficient", best)
        by_id = {n["id"]: n for n in nodes}
        ranked = sorted(nodes, key=lambda n: (-sim[n["id"]], _tie_key(n)))
        pool = ranked[: int(p["cand_pool"])]
        rest = [n for n in nodes if n["id"] not in {x["id"] for x in pool}]
        if rest:
            self.rng.shuffle(rest)
            pool += rest[: max(1, int(p["cand_pool"]) // 3)]
        ids = [n["id"] for n in pool]
        edges = self.store.edge_map(ids)
        # C1：步数按 M（相似度>0 的可达候选数）算，不按候选池长度算。
        # 步数 >= M 会踩到零相似候选（被迫落到它们身上），步数 = M-1 会踩满全部正相似节点
        # 使票数恒为 1/M，两者都让 τ 失效。M=2 时至少走 1 步，否则只有首步可采样、弱候选被饿死。
        M = sum(1 for i in ids if sim[i] > 0)
        walk_steps = 0 if M <= 1 else max(
            0, min(int(p["walk_len"]) - 1, max(1, M - 2)))

        counts = {i: 0.0 for i in ids}
        for _ in range(int(p["ants"])):
            w0 = [max(sim[i], 1e-6) ** p["beta"] for i in ids]
            cur = _sample(ids, w0, self.rng)
            seen = [cur]
            counts[cur] += 1.0
            for _step in range(walk_steps):
                cand = [i for i in ids if i not in seen] or ids
                w = []
                for j in cand:
                    tau = _walk_tau(by_id[j]["pheromone"], p, sim[j])
                    s = max(sim[j], 1e-6) ** p["beta"]
                    e = 1.0 + edges.get((cur, j), 0.0)
                    w.append(tau * s * (e ** p["gamma"]))
                nxt = _sample(cand, w, self.rng)
                counts[nxt] += 1.0
                seen.append(nxt)
                cur = nxt

        if ant_shuffle_seed is not None:
            counts = _shuffle_counts(counts, ant_shuffle_seed)
        total = sum(counts.values()) or 1.0
        # 第三环接线：信息素进最终打分。权重走参数，phe 用 phe/(phe+1) 归一到 0..1
        w_sim = float(p.get("w_sim", 0.5))
        w_vote = float(p.get("w_vote", 0.25))
        w_phe = float(p.get("w_phe", 0.25))
        w_all = (w_sim + w_vote + w_phe) or 1.0
        blend = {
            i: (w_sim * sim[i] + w_vote * (counts[i] / total)
                + w_phe * (by_id[i]["pheromone"] / (by_id[i]["pheromone"] + 1.0))) / w_all
            for i in ids
        }
        order = sorted(ids, key=lambda i: (-blend[i], _tie_key(by_id[i])))
        eligible = [i for i in order if sim[i] > 0]
        chosen = eligible[:k]

        eps = p["eps"]
        if self.rng.random() < eps and len(eligible) > k:
            spare = [i for i in eligible if i not in chosen]
            if spare:
                chosen[-1] = self.rng.choice(spare)

        scores = [round(blend[i], 6) for i in chosen]
        cold = max(sim.values() or [0.0]) < p["cold_start"]
        evidence = []
        for i in chosen:
            vote = counts[i] / total
            incoming = sum(w for (a, b), w in edges.items() if b == i)
            evidence.append({
                "id": i,
                "similarity": round(sim[i], 6),
                "ant_vote": round(vote, 6),
                "pheromone": round(by_id[i]["pheromone"], 4),
                "in_edge_weight": round(incoming, 4),
                "blend": round(blend[i], 6),
                "why": self._why(sim[i], vote, by_id[i]["pheromone"], incoming),
            })
        run_id = self.store.log_run(query, chosen, scores, len(ids), eps, cold,
                                    evidence, pool=ids, best_similarity=best)
        self.store.touch_nodes(chosen)
        return RouteResult(run_id, [by_id[i] for i in chosen], scores, eps, cold, len(ids),
                           "matched", best)

    @staticmethod
    def _why(s: float, vote: float, tau: float, incoming: float) -> str:
        """把选中理由拆成可核对的三项，不用模型解释。"""
        parts = [f"文本相似度 {s:.3f}", f"蚂蚁选票 {vote:.3f}", f"信息素(当时) {tau:.2f}"]
        if incoming > 0:
            parts.append(f"入边累计 {incoming:.2f}")
        return " / ".join(parts)

    def _weight_snapshot(self, path: list) -> dict:
        """反馈前的权重原样记下：撤销时照它复原，不靠反推公式。"""
        nodes = {}
        for nid in path:
            node = self.store.get_node(nid)
            if not node:
                continue
            nodes[str(nid)] = [node["pheromone"], node["reward_sum"],
                               node["times_ok"], node["times_bad"]]
        emap = self.store.edge_map(path) if path else {}
        edges = [[a, b, emap.get((a, b))] for a, b in zip(path, path[1:])]
        return {"v": 1, "nodes": nodes, "edges": edges}

    def _require_feedback_allowed(self, run_id: int, run: dict,
                                  used_ids: Optional[list]) -> None:
        """F2 准入守卫：结算、检查点、快照表、路径范围四项，拒绝不动任何业务状态。"""
        outcome = (run.get("outcome") or "unknown").strip()
        verified_by = (run.get("verified_by") or "none").strip()
        if outcome == "unknown" or verified_by == "none":
            raise FeedbackGuardError(
                F2_OUTCOME_UNSETTLED,
                f"run#{run_id} outcome={outcome} verified_by={verified_by}")
        if not self.store.list_run_steps(run_id):
            raise FeedbackGuardError(
                F2_OUTCOME_UNSETTLED, f"run#{run_id} 没有检查点")
        # PILOT-LEARN-01：快照表由 record_feedback 在真正加权前自行补齐，
        # 这里不再拦——否则旧库(正式 3.33 工作库没有该表)永远无法结算。
        if used_ids is not None:
            path = {int(x) for x in json.loads(run.get("path") or "[]")}
            outside = sorted({int(i) for i in used_ids} - path)
            if outside:
                raise FeedbackGuardError(
                    F2_USED_ID_OUTSIDE_PATH, f"used_ids 不在路径中：{outside}")

    def record_task_outcome(self, run_id: int, outcome: str, verified_by: str,
                            evidence: str = "",
                            used_ids: Optional[list] = None,
                            duration_ms: Optional[int] = None,
                            corrections: Optional[int] = None,
                            source: str = SCOPE_MCP) -> dict:
        """PILOT-LEARN-01：把「这次任务到底成没成」一次落定。

        与 set_run_outcome + record_feedback 的差别：这里 outcome、最终检查点、
        反馈权重、审计事件四件事同事务完成，任一步失败整体回滚，不留半截状态。

        success -> 反馈分 1.0；failed -> 0.0；partial / unknown 只记结果不动权重。
        没有 run_steps 时自动补一个最终检查点（step_index 接在已有步骤后）。
        已定非 unknown 结果拒绝重复落定；已反馈拒绝重复加权。
        """
        if outcome not in RUN_OUTCOMES:
            raise ValueError(f"未知 outcome {outcome!r}，只允许 {RUN_OUTCOMES}")
        if verified_by not in RUN_VERIFIED_BY:
            raise ValueError(f"未知 verified_by {verified_by!r}，只允许 {RUN_VERIFIED_BY}")
        if outcome == "unknown" and verified_by != "none":
            raise ValueError("outcome=unknown 只能配 verified_by=none")
        if outcome != "unknown" and verified_by == "none":
            raise ValueError(f"outcome={outcome} 必须给出验证来源，不能是 none")
        ev = (evidence or "").strip()
        if outcome in ("success", "failed") and not ev:
            raise ValueError(f"outcome={outcome} 必须提供非空 evidence")
        for name, val in (("duration_ms", duration_ms), ("corrections", corrections)):
            if val is None:
                continue
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(f"{name} 必须是整数或 None，收到 {val!r}")
            if val < 0:
                raise ValueError(f"{name} 不能为负：{val}")

        run = self.store.get_run(run_id)
        if not run:
            raise LookupError(f"run#{run_id} 不存在")
        # 旧库没有 feedback_snapshots 时补建，否则撤销无从取证
        self.store.ensure_snapshot_table()
        path = [int(x) for x in json.loads(run.get("path") or "[]")]
        used = None if used_ids is None else [int(x) for x in used_ids]
        if outcome in ("success", "failed"):
            if not used:
                raise ValueError(f"outcome={outcome} 必须给出至少一个 used_ids")
            outside = sorted(set(used) - set(path))
            if outside:
                raise ValueError(f"used_ids 不在 run#{run_id} 的路径 {path} 中：{outside}")
        elif used:
            outside = sorted(set(used) - set(path))
            if outside:
                raise ValueError(f"used_ids 不在 run#{run_id} 的路径 {path} 中：{outside}")

        settled = (run.get("outcome") or "unknown") != "unknown"
        # 已落定但还没反馈：允许补加权，结局一个字不改。执行层（task_runner 等）
        # 先把 outcome 落成 success/tool、fed 留在 0，这是反馈进不来的唯一口子；
        # 结局与请求不一致、或已经反馈过，一律拒绝，改判走 set_run_outcome。
        only_feedback = False
        if settled:
            if run.get("fed"):
                raise ValueError(
                    f"run#{run_id} 已有结果 {run['outcome']} 且已反馈，拒绝重复落定")
            if run["outcome"] != outcome:
                raise ValueError(
                    f"run#{run_id} 已有结果 {run['outcome']}，与请求 {outcome} 不一致；"
                    f"改判走 set_run_outcome")
            only_feedback = True
        already_fed = bool(run.get("fed"))
        if already_fed and outcome in ("success", "failed"):
            raise ValueError(f"run#{run_id} 已反馈过，拒绝重复加权")

        before = self._weight_snapshot(path)
        steps = self.store.list_run_steps(run_id)
        added_step = None
        event_ids: list[int] = []
        feedback_applied = False
        score = None
        try:
            # 1) 没有检查点就补一个最终检查点，让「做过什么」有据可查
            if not steps:
                step_index = 1
                added_step = self.store.add_run_step(
                    run_id, step_index,
                    node_ids=used or [],
                    input_summary=(run.get("query") or "")[:400],
                    output_summary=ev[:400],
                    validation=outcome,
                    error=ev[:400] if outcome in ("failed", "partial") else "")
            # 2) 结果落定 + 审计事件；已落定、只补加权时跳过落定
            if not only_feedback:
                res = self.store.set_run_outcome(run_id, outcome, verified_by,
                                           duration_ms=duration_ms,
                                           corrections=corrections, reason=ev)
                if res.get("event_id"):
                    event_ids.append(int(res["event_id"]))
            # 3) success/failed 才动权重
            if outcome in ("success", "failed"):
                score = 1.0 if outcome == "success" else 0.0
                ok = self.record_feedback(run_id, score, used_ids=used,
                                          source=source, strict=True)
                if not ok:
                    raise FeedbackGuardError(F2_ALREADY_APPLIED,
                                             f"run#{run_id} 反馈未生效")
                feedback_applied = True
                for e in self.store.list_events(run_id):
                    if e["kind"] in ("feedback", "no_used_signal") and e["id"] not in event_ids:
                        event_ids.append(int(e["id"]))
        except Exception:
            # 整体回滚：权重、结果、检查点、事件一起退回去
            try:
                self.undo_feedback(run_id)
            except Exception:
                pass
            try:
                if not only_feedback:
                    self.store.conn.execute(
                        "UPDATE runs SET outcome='unknown', verified_by='none',"
                        " duration_ms=NULL, corrections=NULL WHERE id=?", (run_id,))
                if added_step:
                    self.store.conn.execute(
                        "DELETE FROM run_steps WHERE id=?", (added_step,))
                self.store.conn.commit()
            except Exception:
                self.store.conn.rollback()
            raise

        after = self._weight_snapshot(path)
        return {
            "run_id": run_id,
            "outcome": outcome,
            "verified_by": verified_by,
            "feedback_applied": feedback_applied,
            "score": score,
            "used_ids": used or [],
            "before_weights": before,
            "after_weights": after,
            "event_ids": event_ids,
            "final_step_id": added_step,
            "only_feedback": only_feedback,
            "evidence": ev,
        }

    def record_feedback(self, run_id: int, score, used_ids: Optional[list] = None,
                        source: str = "", used_all: bool = False,
                        trace: bool = True, strict: bool = False) -> bool:
        """used_ids: 本次真正被用上的节点；used_all: 明确整条路径都算用上。
        两者都没给 = 不知道该奖励谁：不碰任何权重，只记反馈与事件。
        猜出来的奖励比不奖励更坏，它把搭便车固化进信息素。
        source: 反馈从哪来(user/tool/synthetic/unspecified)，写进 feedback_scope，
        验收时要能按来源分开统计，否则「真实信号」和「自造标注」分不开。"""
        run = self.store.get_run(run_id)
        if not run or run["fed"]:
            # 拒绝也要留痕：否则「谁试过反馈、因为什么被挡」查不到
            sc = (source or SCOPE_UNSPECIFIED).strip() or SCOPE_UNSPECIFIED
            try:
                raw_score = float(score)
            except (TypeError, ValueError):
                raw_score = str(score)
            self.store.add_event(
                None if not run else run_id, None, "feedback_rejected", sc, 0.0,
                json.dumps({"v": 1, "score": raw_score, "source": sc,
                            "requested_run_id": run_id,
                            "reason": "run_not_found" if not run else "already_fed"},
                           ensure_ascii=False, separators=(",", ":")),
                commit=True, limit=2000)
            if strict and run:
                raise FeedbackGuardError(F2_ALREADY_APPLIED,
                                         f"run#{run_id} 已反馈过")
            return False
        try:
            self._require_feedback_allowed(run_id, run, used_ids)
        except FeedbackGuardError as ex:
            # 结算/检查点/快照表/路径范围拒绝也要留痕，否则「谁试过反馈、
            # 被哪条守卫挡下」查不到；拒绝本身不动任何业务状态。
            sc = (source or SCOPE_UNSPECIFIED).strip() or SCOPE_UNSPECIFIED
            try:
                raw_score = float(score)
            except (TypeError, ValueError):
                raw_score = str(score)
            self.store.add_event(
                run_id, None, "feedback_rejected", sc, 0.0,
                json.dumps({"v": 1, "score": raw_score, "source": sc,
                            "requested_run_id": run_id,
                            "reason": getattr(ex, "code", None) or "guard_rejected",
                            "message": str(ex)},
                           ensure_ascii=False, separators=(",", ":")),
                commit=True, limit=2000)
            if strict:
                raise
            return False
        p = self.store.params()
        if score is True:
            s = 1.0
        elif score is False:
            s = 0.0
        else:
            s = float(score)
            if not 0.0 <= s <= 1.0:
                raise ValueError(f"score 必须在 0..1 之间，收到 {score!r}")
        path = json.loads(run["path"])
        n = max(len(path), 1)
        if used_all:
            used = set(path)
        elif used_ids is None:
            used = None
        else:
            used = {int(i) for i in used_ids}
        scope = (source or SCOPE_UNSPECIFIED).strip() or SCOPE_UNSPECIFIED
        if scope not in SCOPES:
            raise ValueError(f"未知 scope {scope!r}，只允许 {SCOPES}")
        # 反馈前的权重快照：和权重改动同一事务落库，撤销时照它精确复原
        snap = json.dumps(self._weight_snapshot(path), ensure_ascii=False,
                          separators=(",", ":"))
        # 整条路径一次事务：中途失败整体回滚，不留半截权重
        try:
            self.store.save_snapshot(run_id, snap, commit=False)
            if used is None or not used:
                why = "未提供使用信息" if used is None else "确认无节点被使用"
                self.store.add_event(
                    run_id, None, "no_used_signal", scope, 0.0,
                    json.dumps({"v": 1, "score": s, "source": scope,
                                "used_ids": [], "used_all": bool(used_all),
                                "reason": why, "changed": [], "changed_count": 0,
                                "truncated": False},
                               ensure_ascii=False, separators=(",", ":")),
                    commit=False, limit=2000)
                self.store.mark_run_fed(run_id, s, scope, used_ids=[])
                return True
            for pos, nid in enumerate(path):
                node = self.store.get_node(nid)
                if not node:
                    continue
                pos_w = 1.0 - 0.5 * (pos / n)
                if nid in used:
                    if s > 0.5:
                        tau = node["pheromone"] + p["eta"] * (2.0 * s - 1.0) * pos_w
                        ok, bad = 1, 0
                    elif s < 0.5:
                        tau = node["pheromone"] - p["eta"] * (0.5 - s) * pos_w * p["neg_factor"]
                        ok, bad = 0, 1
                    else:
                        tau = node["pheromone"]
                        ok, bad = 0, 0
                else:
                    tau = node["pheromone"] - p["eta"] * 0.2 * pos_w * abs(2.0 * s - 1.0)
                    ok, bad = 0, 0
                tau = min(max(tau, p["tau_min"]), p["tau_max"])
                self.store.set_pheromone(nid, tau, reward=s if nid in used else 0.0,
                                         ok=ok, bad=bad, touch=False, commit=False)
            for a, b in zip(path, path[1:]):
                if s > 0.5:
                    d = 2.0 * s - 1.0
                elif s < 0.5:
                    d = -(0.5 - s)
                else:
                    d = 0.0
                if d:
                    self.store.bump_edge(a, b, d, commit=False)
            self.store.mark_run_fed(run_id, s, scope, used_ids=sorted(used),
                                    commit=False)
            # trace=False 用于调用方自己已记账的路径（pick 回填的 pick_batch），避免同一动作两笔账
            if trace:
                # 改动前权重来自 snap，改动后从库里现读：一条 event 串起「这次反馈动了哪些节点」
                before_nodes = json.loads(snap).get("nodes", {})
                changes = []
                for nid in path:
                    node = self.store.get_node(nid)
                    old = before_nodes.get(str(nid))
                    if node and old and abs(float(old[0]) - float(node["pheromone"])) > 1e-12:
                        changes.append({"node_id": int(nid),
                                        "from": round(float(old[0]), 6),
                                        "to": round(float(node["pheromone"]), 6)})
                self.store.add_event(
                    run_id, None, "feedback_applied", scope, s,
                    json.dumps({"v": 1, "score": s, "source": scope,
                                "used_ids": sorted(used), "used_all": bool(used_all),
                                "changed": changes[:50], "changed_count": len(changes),
                                "truncated": len(changes) > 50},
                               ensure_ascii=False, separators=(",", ":")),
                    commit=False, limit=2000)
            self.store.conn.commit()
        except Exception:
            self.store.conn.rollback()
            raise
        return True

    def undo_feedback(self, run_id: int) -> dict:
        """撤销最近一次仍生效的反馈：照 weight_snapshot 把权重放回去，原事件一条不删。
        幂等只对「当前没有生效反馈」成立：已撤销且之后没再反馈 → already=True；
        撤销后又重新反馈过 → 允许再撤，复原到那次反馈前的快照。"""
        run = self.store.get_run(run_id)
        if not run:
            return {"ok": False, "reason": "run 不存在"}
        # fed 是当前状态位：undo 置 0，重新落定置 1。
        # 不能用「历史上有过 undo」判幂等——那样一次撤销就永久锁死，之后的反馈再也撤不回来。
        if not run["fed"]:
            events = self.store.list_events(run_id)
            if any(e["kind"] == "undo" for e in events):
                return {"ok": True, "already": True, "restored_nodes": 0,
                        "restored_edges": 0,
                        "reason": "该 run 已撤销过，之后没有再反馈"}
            return {"ok": False, "reason": "该 run 没有已计入的反馈"}
        payload = self.store.get_snapshot(run_id)
        if not payload:
            return {"ok": False, "reason": "缺少反馈前的权重快照，无法精确复原"}
        before = json.loads(payload)
        nodes = before.get("nodes") or {}
        edges = before.get("edges") or []
        try:
            for nid, row in nodes.items():
                self.store.conn.execute(
                    "UPDATE nodes SET pheromone=?, reward_sum=?, times_ok=?, times_bad=?"
                    " WHERE id=?",
                    (float(row[0]), float(row[1]), int(row[2]), int(row[3]), int(nid)))
            for a, b, w in edges:
                if w is None:
                    self.store.conn.execute(
                        "DELETE FROM edges WHERE src=? AND dst=?", (int(a), int(b)))
                else:
                    self.store.conn.execute(
                        "UPDATE edges SET weight=? WHERE src=? AND dst=?",
                        (float(w), int(a), int(b)))
            self.store.conn.execute(
                "UPDATE runs SET fed=0, score=NULL, feedback_scope='', used_ids='[]'"
                " WHERE id=?", (run_id,))
            self.store.add_event(
                run_id, None, "undo", run["feedback_scope"] or SCOPE_UNSPECIFIED, 0.0,
                json.dumps({"cancelled_score": run["score"],
                            "cancelled_used": json.loads(run["used_ids"] or "[]"),
                            "restored_nodes": len(nodes),
                            "restored_edges": len(edges)}, ensure_ascii=False),
                commit=False, limit=1000)
        except Exception:
            self.store.conn.rollback()
            raise
        self.store.conn.commit()
        return {"ok": True, "already": False, "restored_nodes": len(nodes),
                "restored_edges": len(edges)}

    # --auto 的隐式评分规则：预注册，跑后不改（见 06_审计\07_第4版执行报告.md）
    AUTO_RULE = {
        "used_and_tool_ok": 0.90,
        "used_no_tool": 0.80,
        "no_used": 0.20,
        "no_path": 0.10,
    }

    def feedback_auto(self, run_id: int) -> dict:
        """从一次运行留下的痕迹推隐式信号，不替人打分。

        工具状态按显式 status 分开（G0）：
          pending        从未执行 → tool_skipped，权重 0，不算失败
          success ok=1   真成功   → tool_ok，权重为正
          failed  ok=0   真失败   → tool_fail，权重为负
          其他(running/denied/expired) → tool_error，权重为负，与回填失败分开记
        只要还有 pending，证据就不完整：不锁 run，权重不动，人工反馈仍可进入。
        负例两个来源：展示过但没被用上(path-used)、候选池里没进展示(pool-path)。
        后者只留痕不进权重：没展示不等于不好，动它等于替人下判断。
        """
        run = self.store.get_run(run_id)
        if not run:
            return {"ok": False, "why": "run 不存在"}
        if self.store.has_event(run_id, "auto"):
            return {"ok": False, "why": "该 run 已有 auto 事件(幂等)"}
        path = json.loads(run["path"] or "[]")
        pool = json.loads(run["pool"] or "[]") or path
        used = json.loads(run["used_ids"] or "[]")
        used_set = set(used)
        shown_not_used = [i for i in path if i not in used_set]
        pool_not_shown = [i for i in pool if i not in set(path)]
        calls = self.store.conn.execute(
            "SELECT node_id, tool, ok, status, detail FROM tool_calls WHERE run_id=? ORDER BY id",
            (run_id,)).fetchall()

        def _state(c):
            s = c["status"]
            if s == "pending":
                return "pending"
            if s == "success":
                return "ok"
            if s == "failed":
                return "fail"
            return "error"

        pending_calls = [c for c in calls if _state(c) == "pending"]
        ok_calls = [c for c in calls if _state(c) == "ok"]
        bad_calls = [c for c in calls if _state(c) == "fail"]
        err_calls = [c for c in calls if _state(c) == "error"]
        evidence_complete = not pending_calls

        def _count():
            return self.store.conn.execute(
                "SELECT COUNT(*) c FROM events WHERE run_id=?", (run_id,)).fetchone()["c"]

        base = _count()
        if not path:
            score = self.AUTO_RULE["no_path"]
        elif used:
            score = self.AUTO_RULE["used_and_tool_ok"] if ok_calls \
                else self.AUTO_RULE["used_no_tool"]
        else:
            score = self.AUTO_RULE["no_used"]

        counts = {"used": len(used), "shown_not_used": len(shown_not_used),
                  "pool_not_shown": len(pool_not_shown), "score": score,
                  "tool_ok": len(ok_calls), "tool_fail": len(bad_calls),
                  "tool_skipped": len(pending_calls), "tool_error": len(err_calls)}

        self.store.conn.execute("BEGIN")
        try:
            self.store.add_event(run_id, None, "auto", SCOPE_IMPLICIT, 0.0,
                                 f"score={score} used={len(used)} shown_not_used="
                                 f"{len(shown_not_used)} pool_not_shown={len(pool_not_shown)} "
                                 f"pending={len(pending_calls)}", commit=False)
            for pos, nid in enumerate(shown_not_used):
                self.store.add_event(run_id, nid, "implicit_neg_shown", SCOPE_IMPLICIT,
                                     -round(1.0 / (1 + pos), 4),
                                     "展示过但未被使用", commit=False)
            for pos, nid in enumerate(pool_not_shown):
                self.store.add_event(run_id, nid, "implicit_neg_pool", SCOPE_IMPLICIT,
                                     -round(0.5 / (1 + pos), 4),
                                     "候选池内未进展示(仅留痕，不改权重)", commit=False)
            for c in pending_calls:
                self.store.add_event(run_id, c["node_id"], "tool_skipped", SCOPE_IMPLICIT,
                                     0.0, f"工具 {c['tool']} 未结算(从未执行，不算失败)",
                                     commit=False)
            for c in ok_calls:
                self.store.add_event(run_id, c["node_id"], "tool_ok", SCOPE_IMPLICIT,
                                     1.0, f"工具 {c['tool']} 成功", commit=False)
            for c in bad_calls:
                self.store.add_event(run_id, c["node_id"], "tool_fail", SCOPE_IMPLICIT,
                                     -1.0, f"工具 {c['tool']} 失败(已回填)", commit=False)
            for c in err_calls:
                self.store.add_event(run_id, c["node_id"], "tool_error", SCOPE_IMPLICIT,
                                     -1.0, f"工具 {c['tool']} 执行期出错(未注册/异常)",
                                     commit=False)
            if not evidence_complete:
                self.store.add_event(run_id, None, "evidence_incomplete", SCOPE_IMPLICIT,
                                     0.0, f"仍 {len(pending_calls)} 条工具未结算："
                                          "证据不完整，权重未更新，run 不锁定", commit=False)
                self.store.conn.commit()
                out = {"ok": True, "weighted": False, "locked": False,
                       "why": f"{len(pending_calls)} 条工具未结算，证据不完整，"
                              "权重未更新且不锁 run",
                       "events": _count() - base}
                out.update(counts)
                return out
            if run["fed"]:
                self.store.conn.commit()
                out = {"ok": True, "weighted": False, "locked": True,
                       "why": f"该 run 已由 {run.get('feedback_scope') or '?'} 反馈，"
                              f"本次只记事件不改权重",
                       "events": _count() - base}
                out.update(counts)
                return out
            # 不在此回滚：事件挂起，由 record_feedback 末尾的 commit 与权重同一事务提交
        except Exception:
            self.store.conn.rollback()
            raise

        weighted = self.record_feedback(run_id, score,
                                        used_ids=used or None, source=SCOPE_IMPLICIT)
        if not weighted:
            return {"ok": False, "why": "record_feedback 被拒(可能已反馈)"}
        out = {"ok": True, "weighted": True, "locked": True, "events": _count() - base}
        out.update(counts)
        return out

    def evaporate(self) -> int:
        p = self.store.params()
        base = p["tau_init"]
        n = 0
        for node in self.store.active_nodes():
            tau = (1 - p["rho"]) * node["pheromone"] + p["rho"] * base
            tau = min(max(tau, p["tau_min"]), p["tau_max"])
            self.store.conn.execute("UPDATE nodes SET pheromone=? WHERE id=?", (tau, node["id"]))
            n += 1
        self.store.conn.commit()
        self.store.evaporate_edges(1 - p["rho"])
        self.store.set_param("eps", max(p["eps_min"], p["eps"] * p["eps_decay"]))
        return n

    def propose_node(self, title: str, trigger: str, body: str = "", tool: str = "",
                     origin: str = "", direct: bool = False) -> dict:
        """自增生一律先落草稿，不直接进节点池。

        direct=True 只给 demo / 测试用，生产路径必须走 approve。
        """
        title = (title or "").strip()
        trigger = (trigger or "").strip()
        origin = (origin or "").strip()
        if not title or not trigger:
            raise ValueError("草稿必须有 title 与 trigger（触发短语是召回的唯一入口）")
        if not origin:
            raise ValueError("草稿必须写 origin：这条知识从哪来（哪次 run / 哪份文档 / 哪句话）")

        p = self.store.params()
        nodes, idx = self._index()
        best_id, best_sim = None, 0.0
        if nodes:
            sim = idx.similarity(f"{title} {trigger}")
            if sim:
                best_id, best_sim = max(sim.items(), key=lambda kv: kv[1])
        merge_target = best_id if (best_id is not None
                                   and best_sim >= p["merge_threshold"]) else None

        if direct:
            if merge_target is not None:
                self.store.merge_nodes(
                    merge_target,
                    {"title": title, "trigger": trigger, "body": body, "tool": tool},
                    bonus=0.5,
                )
                return {"node_id": merge_target, "action": "merged", "draft_id": None}
            mean_tau = (sum(n["pheromone"] for n in nodes) / len(nodes)
                        if nodes else p["tau_init"])
            nid = self.store.add_node(title, trigger, body, tool,
                                      pheromone=mean_tau * p["new_node_ratio"])
            return {"node_id": nid, "action": "created", "draft_id": None}

        draft_id = self.store.add_draft(title, trigger, body, tool, origin,
                                        best_sim, merge_target)
        return {"draft_id": draft_id,
                "action": "merge_suggest" if merge_target else "new",
                "merge_target": merge_target,
                "similarity": round(best_sim, 4)}

    def approve_draft(self, draft_id: int, force_new: bool = False) -> dict:
        """审批入池。合并目标在审批时重新算一遍——草稿可能躺了很久。"""
        d = self.store.get_draft(draft_id)
        if not d:
            return {"ok": False, "reason": "草稿不存在"}
        if d["status"] != "pending":
            return {"ok": False, "reason": f"草稿状态是 {d['status']}，只有 pending 能审批"}

        p = self.store.params()
        nodes, idx = self._index()
        target, sim = None, 0.0
        if nodes and not force_new:
            s = idx.similarity(f"{d['title']} {d['trigger']}")
            if s:
                bid, sim = max(s.items(), key=lambda kv: kv[1])
                if sim >= p["merge_threshold"]:
                    target = bid

        if target is not None:
            self.store.merge_nodes(
                target,
                {"title": d["title"], "trigger": d["trigger"],
                 "body": d["body"], "tool": d["tool"]},
                bonus=0.5, reason=f"approve_draft_{draft_id}",
            )
            self.store.set_draft_status(draft_id, "approved", node_id=target,
                                        action="merged")
            return {"ok": True, "action": "merged", "node_id": target,
                    "similarity": round(sim, 4)}

        mean_tau = sum(n["pheromone"] for n in nodes) / len(nodes) if nodes else p["tau_init"]
        nid = self.store.add_node(d["title"], d["trigger"], d["body"], d["tool"],
                                  pheromone=mean_tau * p["new_node_ratio"])
        self.store.set_draft_status(draft_id, "approved", node_id=nid, action="created")
        return {"ok": True, "action": "created", "node_id": nid}

    def reject_draft(self, draft_id: int, reason: str = "") -> dict:
        d = self.store.get_draft(draft_id)
        if not d:
            return {"ok": False, "reason": "草稿不存在"}
        if d["status"] != "pending":
            return {"ok": False, "reason": f"草稿状态是 {d['status']}，只有 pending 能驳回"}
        self.store.set_draft_status(draft_id, "rejected", reason=reason or "人工驳回")
        return {"ok": True, "draft_id": draft_id}

    def undo_draft(self, draft_id: int, reason: str = "") -> dict:
        """撤销一次已批准的草稿：新建的软删，合并过的按快照还原。"""
        d = self.store.get_draft(draft_id)
        if not d:
            return {"ok": False, "reason": "草稿不存在"}
        if d["status"] != "approved":
            return {"ok": False, "reason": f"草稿状态是 {d['status']}，只有 approved 能撤销"}
        nid = d["node_id"]
        if d["action"] == "created":
            self.store.conn.execute(
                "UPDATE nodes SET status='dead', retired_at=?, retire_reason=? WHERE id=?",
                (time.time(), reason or f"undo draft#{draft_id}", nid),
            )
            self.store.conn.commit()
        elif d["action"] == "merged":
            snap = self.store.conn.execute(
                "SELECT * FROM node_versions WHERE node_id=?"
                " AND (reason LIKE 'before_merge%' OR reason LIKE 'before_approve_draft_%')"
                " ORDER BY id DESC LIMIT 1", (nid,)
            ).fetchone()
            if not snap:
                return {"ok": False, "reason": f"节点 #{nid} 没有合并前快照，无法还原"}
            self.store.conn.execute(
                "UPDATE nodes SET title=?, trigger=?, body=?, tool=? WHERE id=?",
                (snap["title"], snap["trigger"], snap["body"], snap["tool"], nid),
            )
            self.store.conn.commit()
        else:
            return {"ok": False, "reason": f"未知动作 {d['action']!r}，无法撤销"}
        self.store.set_draft_status(draft_id, "rolled_back", node_id=nid,
                                    action=d["action"], reason=reason or "撤销")
        return {"ok": True, "node_id": nid, "action": d["action"]}

    def prune(self) -> list:
        p = self.store.params()
        now = time.time()
        dead = []
        for node in self.store.active_nodes():
            last = node["last_used_at"] or node["created_at"]
            idle = (now - last) / 86400.0
            if node["pheromone"] <= p["dead_threshold"] * p["tau_init"] * 2 and idle >= p["dead_age_days"]:
                self.store.conn.execute("UPDATE nodes SET status='dead' WHERE id=?", (node["id"],))
                dead.append(node["id"])
        self.store.conn.commit()
        return dead

    def execute_path(self, run_id: int, executor: Callable[[str, dict], str]) -> list:
        run = self.store.get_run(run_id)
        if not run:
            return []
        out = []
        for nid in json.loads(run["path"]):
            node = self.store.get_node(nid)
            if not node:
                continue
            tool = node["tool"]
            if not tool:
                out.append({"node": node["title"], "tool": None, "ok": None,
                            "detail": "无工具句柄"})
                continue
            try:
                detail = str(executor(tool, node))[:200]
                ok = True
                status = "success"
            except PendingExternal as exc:
                detail = str(exc)[:200]
                ok = False
                status = "pending"
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"[:200]
                ok = False
                status = "failed"
            self.store.log_tool_call(run_id, nid, tool, ok, detail, status=status)
            out.append({"node": node["title"], "tool": tool, "ok": ok,
                        "detail": detail, "status": status})
        return out

    def stats(self) -> dict:
        nodes = self.store.active_nodes()
        taus = [n["pheromone"] for n in nodes]
        alive = [n for n in self.store.all_nodes() if n["status"] == "active"]
        return {
            "节点总数": len(self.store.all_nodes()),
            "活跃节点": len(alive),
            "信息素均值": round(sum(taus) / len(taus), 3) if taus else 0.0,
            "信息素最高": round(max(taus), 3) if taus else 0.0,
            "信息素最低": round(min(taus), 3) if taus else 0.0,
            "参数": {k: round(v, 4) for k, v in self.store.params().items()},
            "边数": self.store.conn.execute("SELECT COUNT(*) c FROM edges").fetchone()["c"],
            "运行次数": self.store.conn.execute("SELECT COUNT(*) c FROM runs").fetchone()["c"],
            "工具调用": self.store.tool_call_stats(),
        }


def _t_stats(tool, node):
    return f"正文 {len(node['body'])} 字 / 触发词 {len(node['trigger'])} 字"


def _t_hash(tool, node):
    import hashlib as _hash
    return _hash.sha256(node["title"].encode("utf-8")).hexdigest()[:16]


def _t_now(tool, node):
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _t_upper(tool, node):
    return node["trigger"][:60].upper()


# 工具注册表：节点里的 tool 只是句柄，能不能执行由这里说了算。
# risk=high 的工具默认拒绝，必须显式 --allow-high；超时到点即判失败，不算成功。
TOOL_REGISTRY = {
    "text_stats": {"fn": _t_stats, "risk": "low", "timeout": 5.0,
                   "requires": ("body", "trigger"), "desc": "统计节点正文与触发词字数"},
    "hash": {"fn": _t_hash, "risk": "low", "timeout": 2.0,
             "requires": ("title",), "desc": "对标题做 sha256 取前 16 位"},
    "now": {"fn": _t_now, "risk": "low", "timeout": 2.0,
            "requires": (), "desc": "返回当前本地时间"},
    "upper": {"fn": _t_upper, "risk": "low", "timeout": 2.0,
              "requires": ("trigger",), "desc": "触发词转大写"},
}


def builtin_tools() -> dict:
    return {name: meta["fn"] for name, meta in TOOL_REGISTRY.items()}


# ALITA 侧真实工具：本引擎不自己跑，只登记成「待执行」，由 ALITA 本体调用后回填。
# 这样节点的句柄和真实可执行能力对得上，又不会把没跑过的调用记成跑过了。
EXTERNAL_TOOLS = {
    "safe_run", "run_command", "read_file", "write_file", "edit_file", "list_files",
    "file_stream_read", "memory_remember", "memory_search", "memory_update",
    "install_package_file", "search_web", "fetch_webpage", "b6_open", "b6_read_page",
    "send_wechat", "office_create_docx", "generate_image", "edit_image", "tts_speak",
    "compose_storyboard_video", "analyze_screen", "cdp_open_app", "ask_session_image",
}


def is_external(tool: str) -> bool:
    """节点会长出你事先想不到的工具名：靠白名单分类一定会漏（实测漏掉 recall_conversations）。
    所以按「形态」判定——mcp: 前缀、或形如标识符且不在内置注册表里，一律算外部待执行。
    带空格/怪字符的才当写错，直接报错。"""
    if tool in EXTERNAL_TOOLS or tool.startswith("mcp:"):
        return True
    if tool in TOOL_REGISTRY:
        return False
    return re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*", tool) is not None


class PendingExternal(Exception):
    """需要 ALITA 本体执行的外部工具：只登记，不冒充执行。"""


def _print_route(engine: Engine, res: RouteResult) -> None:
    print(f"run#{res.run_id}  epsilon={res.epsilon:.3f}  候选={res.candidates}  "
          f"冷启动={'是' if res.cold else '否'}  status={res.status}  "
          f"相似度上限={res.best_similarity:.4f}")
    if res.status == "empty":
        print("  (节点池为空：没有可路由的节点)")
        return
    if res.status == "insufficient":
        print("  (没有匹配到任何节点：相似度全为 0，拒绝编造路径)")
        return
    if not res.nodes:
        print("  (节点池为空)")
        return
    for i, (n, s) in enumerate(zip(res.nodes, res.scores), 1):
        tool = n["tool"] or "-"
        print(f"  {i}. [{n['id']:>3}] {n['title']}  score={s:.4f}  "
              f"tau={n['pheromone']:.3f}  tool={tool}")


def cmd_demo(args) -> int:
    explicit = Path(args.db).resolve() != Path(DB_PATH).resolve()
    db = Path(args.db) if explicit else Path(__file__).with_name("demo.db")
    if explicit and db.exists() and not getattr(args, "force", False):
        print(f"拒绝执行：{db} 已存在，demo 会重建整库。换个路径，或加 --force 明确覆盖。")
        return 2
    if db.exists():
        db.unlink()
    store = Store(db)
    eng = Engine(store, seed=args.seed)

    seed_nodes = [
        ("采购前的价格核查", "买东西 价格 预算 值不值", "先查历史价与合理区间，再谈下单。", "text_stats"),
        ("识破营销话术", "广告 促销 限时 话术", "限时/仅剩N件这类话术的真实目的。", ""),
        ("比价与历史价查询", "比价 历史价 优惠 便宜", "跨平台比价，看历史低点。", "now"),
        ("保修与退货条款核对", "退货 保修 售后 条款", "下单前先看退换条款。", ""),
        ("先验与后验的划界", "康德 认识论 先天 经验", "区分哪些是给定的，哪些是学来的。", ""),
        ("归因谬误排查", "因果 归因 相关 混淆", "相关不等于因果，找混淆项。", ""),
        ("沉没成本检查", "已投入 舍不得 继续投 止损", "已花的钱不该影响下一步决策。", ""),
        ("内容指纹校验", "校验 指纹 哈希 去重", "给一段内容生成指纹。", "hash"),
    ]
    ids = []
    for title, trigger, body, tool in seed_nodes:
        ids.append(store.add_node(title, trigger, body, tool))
    print(f"[1] 建库 {db.name}，写入 {len(ids)} 个节点：{ids}")

    print("\n[2] 节点增删改查自检")
    probe = store.add_node("临时节点-待删", "临时 测试", "", "")
    print(f"  新增 id={probe}")
    print(f"  改前 title={store.get_node(probe)['title']}")
    store.update_node(probe, title="临时节点-已改")
    print(f"  改后 title={store.get_node(probe)['title']}")
    store.remove_node(probe)
    print(f"  删除后查得到吗: {store.get_node(probe)['status']}")
    store.remove_node(probe, hard=True)
    print(f"  硬删后查得到吗: {store.get_node(probe)}")

    ground_truth = {ids[0], ids[2], ids[6]}
    query = "我要买这个东西，怎么判断值不值，会不会被营销话术忽悠"

    def hit_rate(path_ids):
        if not path_ids:
            return 0.0
        return len(set(path_ids) & ground_truth) / len(path_ids)

    print(f"\n[3] 路由自检：query = {query}")
    r = eng.route(query, k=3)
    _print_route(eng, r)

    print("\n[4] 闭环学习（模拟用户给分，真实场景由外部信号替换）")
    window = []
    rounds = args.rounds
    for i in range(1, rounds + 1):
        res = eng.route(query, k=3)
        path_ids = [n["id"] for n in res.nodes]
        used = [nid for nid in path_ids if nid in ground_truth]
        score = hit_rate(path_ids)
        eng.record_feedback(res.run_id, score, used_ids=used)
        eng.evaporate()
        window.append(score)
        if i % 20 == 0:
            recent = sum(window[-20:]) / 20
            print(f"  第 {i:>3} 轮  近20轮平均命中率={recent:.3f}  "
                  f"eps={store.get_param('eps'):.3f}")

    first = sum(window[:20]) / 20
    last = sum(window[-20:]) / 20
    print(f"\n[5] 学习效果：前20轮命中率 {first:.3f} -> 末20轮 {last:.3f}  "
          f"(提升 {last - first:+.3f})")

    print("\n[6] 信息素分布（学出来的，不是手填的）")
    for n in sorted(store.active_nodes(), key=lambda x: x["pheromone"], reverse=True):
        print(f"  [{n['id']:>3}] tau={n['pheromone']:>7.3f}  ok={n['times_ok']:<4} "
              f"bad={n['times_bad']:<4} {n['title']}")

    print("\n[7] 自增生与去重（先落隔离草稿，审批才入池）")
    d_new = eng.propose_node("消费决策的贴现率检查", "贴现 越晚越不值 犹豫", "", "",
                             origin="demo 第7步：全新主题")
    print(f"  全新主题 -> 草稿 #{d_new['draft_id']} 动作={d_new['action']} "
          f"相似度={d_new['similarity']}（节点池未动）")
    d_dup = eng.propose_node("采购前的价格核查", "买东西 价格 预算", "", "text_stats",
                             origin="demo 第7步：高度相似主题")
    print(f"  高度相似主题 -> 草稿 #{d_dup['draft_id']} 动作={d_dup['action']} "
          f"合并目标={d_dup['merge_target']} 相似度={d_dup['similarity']}")
    a_new = eng.approve_draft(d_new["draft_id"])
    a_dup = eng.approve_draft(d_dup["draft_id"])
    print(f"  审批 #{d_new['draft_id']} -> {a_new['action']} 节点 #{a_new['node_id']}")
    print(f"  审批 #{d_dup['draft_id']} -> {a_dup['action']} 节点 #{a_dup['node_id']}（应为 merged）")

    print("\n[8] 工具真调用（路径算出来 = 工具被执行一次）")
    res = eng.route("帮我核对这个东西的指纹和价格", k=4)
    calls = eng.execute_path(res.run_id, _dispatch(builtin_tools()))
    for c in calls:
        print(f"  {c['node']} -> tool={c['tool']} ok={c['ok']} :: {c['detail']}")

    print("\n[9] 最终状态")
    for k, v in eng.stats().items():
        print(f"  {k}: {v}")
    store.close()
    print("\n全部功能已跑通。")
    return 0


def _dispatch(tools: dict, allow_high: bool = False, strict: bool = False):
    from concurrent.futures import ThreadPoolExecutor
    from concurrent.futures import TimeoutError as FutureTimeout

    def run(tool: str, node: dict):
        # tool 字段允许逗号写多个句柄；含外部工具时整条转「待执行」，不冒充跑过。
        # strict=True 时不认外部工具，凡不在注册表里一律按「未注册」报错。
        names = [t.strip() for t in str(tool).replace("，", ",").split(",") if t.strip()]
        if not names:
            raise ValueError("工具句柄为空")
        if strict:
            unknown = [t for t in names if t not in TOOL_REGISTRY]
        else:
            unknown = [t for t in names if t not in TOOL_REGISTRY and not is_external(t)]
        if unknown:
            known = ", ".join(sorted(TOOL_REGISTRY)) or "无"
            raise KeyError(f"未注册的工具: {', '.join(unknown)}"
                           f"（内置: {known}；外部白名单 {len(EXTERNAL_TOOLS)} 个 + mcp:*）")
        pending = [t for t in names if t not in TOOL_REGISTRY and is_external(t)]
        if pending:
            raise PendingExternal("、".join(pending))
        details = []
        for name in names:
            meta = TOOL_REGISTRY[name]
            missing = [k for k in meta.get("requires", ()) if k not in node]
            if missing:
                raise ValueError(f"工具 {name} 缺少必需参数: {missing}")
            pool = ThreadPoolExecutor(max_workers=1)
            try:
                fut = pool.submit(tools[name], name, node)
                try:
                    details.append(str(fut.result(timeout=float(meta.get("timeout", 5.0)))))
                except (FutureTimeout, TimeoutError):
                    raise TimeoutError(f"工具 {name} 执行超时（上限 {meta.get('timeout')}s）")
            finally:
                pool.shutdown(wait=False)
        return " | ".join(details)
    return run


def cmd_route(args) -> int:
    store = Store(args.db)
    eng = Engine(store, seed=args.seed)
    _print_route(eng, eng.route(args.query, k=args.k))
    store.close()
    return 0


def cmd_add(args) -> int:
    title = args.title or args.title_opt
    trigger = args.trigger or args.trigger_opt
    if not title or not trigger:
        print("缺参数：需要 title 与 trigger（位置参数或 --title/--trigger 均可）")
        return 2
    store = Store(args.db)
    nid = store.add_node(title, trigger, args.body or "", args.tool or "")
    print(f"已加入节点 id={nid}：{title}")
    store.close()
    return 0


def cmd_grow(args) -> int:
    title = args.title or args.title_opt
    trigger = args.trigger or args.trigger_opt
    if not title or not trigger:
        print("缺参数：需要 title 与 trigger（位置参数或 --title/--trigger 均可）")
        return 2
    store = Store(args.db)
    eng = Engine(store)
    try:
        r = eng.propose_node(title, trigger, args.body or "",
                             args.tool or "", origin=args.origin or "")
    except ValueError as e:
        print(f"未生成草稿：{e}")
        store.close()
        return 2

    if r["action"] == "merge_suggest":
        print(f"草稿 #{r['draft_id']} 已隔离：与节点 #{r['merge_target']} 相似度 "
              f"{r['similarity']} 达阈值，审批时会合并进该节点")
    else:
        print(f"草稿 #{r['draft_id']} 已隔离：未命中已有节点，审批后会新建")
    print(f"待审队列用 drafts 查看；approve {r['draft_id']} 入池，"
          f"reject {r['draft_id']} --reason 说明 驳回")
    store.close()
    return 0


def cmd_drafts(args) -> int:
    store = Store(args.db)
    rows = store.list_drafts(args.status)
    if not rows:
        print(f"没有 {args.status} 状态的草稿")
        store.close()
        return 0
    for d in rows:
        tag = {"pending": "待审", "approved": "已入池",
               "rejected": "已驳回", "rolled_back": "已撤销"}.get(d["status"], d["status"])
        tail = f" -> 节点#{d['node_id']}({d['action']})" if d["node_id"] else ""
        print(f"[{d['id']:>3}] {tag:<4} sim={d['sim']:.3f}{tail} "
              f"来源={d['origin'] or '-':<24} {d['title']}")
    store.close()
    return 0


def cmd_approve(args) -> int:
    store = Store(args.db)
    r = Engine(store).approve_draft(args.id, force_new=args.force_new)
    if not r.get("ok"):
        print(f"未入池：{r.get('reason')}")
        store.close()
        return 1
    if r["action"] == "merged":
        print(f"已合并进节点 #{r['node_id']}（相似度 {r['similarity']}）")
    else:
        print(f"已新建节点 #{r['node_id']}")
    print(f"撤销用：undo {args.id}")
    store.close()
    return 0


def cmd_reject(args) -> int:
    store = Store(args.db)
    r = Engine(store).reject_draft(args.id, args.reason or "")
    print(f"已驳回草稿 #{args.id}" if r.get("ok") else f"未驳回：{r.get('reason')}")
    store.close()
    return 0 if r.get("ok") else 1


def cmd_undo(args) -> int:
    store = Store(args.db)
    r = Engine(store).undo_draft(args.id, args.reason or "")
    if not r.get("ok"):
        print(f"未撤销：{r.get('reason')}")
        store.close()
        return 1
    print(f"已撤销草稿 #{args.id}（{r['action']} 节点 #{r['node_id']}）")
    store.close()
    return 0


def cmd_ls(args) -> int:
    store = Store(args.db)
    for n in store.all_nodes():
        print(f"[{n['id']:>3}] {n['status']:<6} tau={n['pheromone']:>7.3f} "
              f"visits={n['visits']:<4} tool={n['tool'] or '-':<10} {n['title']}")
    store.close()
    return 0


def cmd_update(args) -> int:
    nid = args.id if args.id is not None else args.id_opt
    if nid is None:
        print("缺参数：需要节点 id（位置参数或 --id 均可）")
        return 2
    store = Store(args.db)
    ok = store.update_node(nid, args.title, args.trigger, args.body, args.tool)
    print("已更新" if ok else "节点不存在")
    store.close()
    return 0 if ok else 1


def cmd_rm(args) -> int:
    nid = args.id if args.id is not None else args.id_opt
    if nid is None:
        print("缺参数：需要节点 id（位置参数或 --id 均可）")
        return 2
    store = Store(args.db)
    ok = store.remove_node(nid, hard=args.hard)
    print(("已彻底删除" if args.hard else "已软删(可恢复)") if ok else "节点不存在")
    store.close()
    return 0 if ok else 1


def cmd_unrm(args) -> int:
    store = Store(args.db)
    ok = store.restore_node(args.id)
    print("已恢复为 active" if ok else "节点不存在或本来就是 active")
    store.close()
    return 0 if ok else 1


PICK_CREDIT = {"A": "engine", "B": "tfidf"}
PICK_SCORE = 1.0


def cmd_feedback_from_pick(args, store, eng) -> int:
    """把人做的 A/B/S 选择批量变成可落库信号。

    每条按 uncertain 文件里那一份 engine 排名重建一个 run（不重新采样，
    否则人评的是一个路径、强化的是另一个），再用「所选项 ∩ 该 run 路径」
    作为 used_ids 喂 record_feedback，source 写 user。

    规则预注册：score 恒为 1.0 —— 人已确认答案在 A 或 B 里，任务算解决；
    区分度只由 used_ids 承载，A 得整条路径，B 只得不重合之外的部分。
    A/B 一律取自 pick-map，绝不从 relevant 反推——那是自证。
    """
    import hashlib

    src = Path(args.from_pick)
    if not src.exists():
        print(f"未回灌：找不到 {src}")
        return 2
    if not args.pick_map:
        print("未回灌：批量回灌必须给 --pick-map（人填的选择表）")
        return 2
    mp_path = Path(args.pick_map)
    if not mp_path.exists():
        print(f"未回灌：找不到选择表 {mp_path}")
        return 2

    try:
        raw = json.loads(src.read_text(encoding="utf-8"))
        items = raw.get("items") or []
        mp = json.loads(mp_path.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"未回灌：JSON 读不动（{e.__class__.__name__}）")
        return 2

    if not items:
        print(f"未回灌：{src.name} 里没有 items")
        return 2
    if args.expect and len(items) != args.expect:
        print(f"未回灌：{src.name} 有 {len(items)} 条，与 --expect {args.expect} 不符")
        return 2

    answers = {}
    for a in mp.get("answers") or []:
        try:
            answers[int(a["idx"])] = a
        except Exception:
            print("未回灌：选择表里有条目缺 idx 或 idx 不是整数")
            return 2

    sha = hashlib.sha256(mp_path.read_bytes()).hexdigest()[:16]
    k = int(raw.get("k") or 0)

    if not args.dry_run and not getattr(args, "force", False):
        dup = store.conn.execute(
            "SELECT COUNT(*) FROM events WHERE kind='pick_batch' AND detail LIKE ?",
            (f"%map={sha}%",)).fetchone()[0]
        if dup:
            print(f"未回灌：这份选择表（sha={sha}）已经回灌过 {dup} 条，"
                  f"再灌一次会重复加权；确认要重来请加 --force")
            store.close()
            return 2

    fed_a = fed_b = skipped = 0
    bad = []
    plan = []
    for i, item in enumerate(items, 1):
        a = answers.get(i)
        if a is None:
            bad.append(f"#{i} 未作答")
            continue
        if str(a.get("query", "")).strip() != str(item.get("query", "")).strip():
            bad.append(f"#{i} query 与 uncertain 文件对不上")
            continue
        pick = str(a.get("pick", "")).strip().upper()
        if pick == "S":
            skipped += 1
            continue
        if pick not in PICK_CREDIT:
            bad.append(f"#{i} pick={pick or '空'} 不是 A/B/S")
            continue
        shown = [int(x) for x in item.get("engine") or []]
        group = [int(x) for x in item.get(PICK_CREDIT[pick]) or []]
        if k:
            group = group[:k]
        plan.append((i, item, pick, shown, [x for x in shown if x in set(group)]))

    # 先整体校验，任一条不合格就整批不写，避免半截入库
    if bad:
        print(f"未回灌：校验没通过，整批不写（{len(bad)} 处）")
        for b in bad:
            print(f"  - {b}")
        store.close()
        return 1

    if args.dry_run:
        for i, item, pick, shown, used in plan:
            print(f"  [预演] #{i} pick={pick} 路径={len(shown)} 计入={len(used)}")
        print(f"预演：共 {len(items)} 条  "
              f"A={sum(1 for x in plan if x[2] == 'A')}  "
              f"B={sum(1 for x in plan if x[2] == 'B')}  弃权={skipped}  "
              f"选择表={mp_path.name} sha={sha}")
        store.close()
        return 0

    for i, item, pick, shown, used in plan:
        run_id = store.log_run(item.get("query", ""), shown, [0.0] * len(shown),
                               len(shown), float(store.params()["eps"]), False,
                               [], pool=shown)
        store.add_run_step(run_id, 1, node_ids=used,
                           input_summary=item.get("query", ""),
                           output_summary=f"pick={pick}", validation="success")
        store.set_run_outcome(run_id, "success", "user")
        ok = eng.record_feedback(run_id, PICK_SCORE, used_ids=used,
                                 source=SCOPE_USER, trace=False)
        store.add_event(run_id, None, "pick_batch", SCOPE_USER, PICK_SCORE,
                        f"idx={i} pick={pick} credit={len(used)} map={sha}")
        if not ok:
            bad.append(f"#{i} 反馈未计入（run#{run_id}）")
            continue
        if pick == "A":
            fed_a += 1
        else:
            fed_b += 1

    print(f"已回灌：共 {len(items)} 条  A={fed_a}  B={fed_b}  弃权={skipped}  "
          f"问题={len(bad)}  选择表={mp_path.name} sha={sha}")
    for b in bad:
        print(f"  - {b}")
    store.close()
    return 0 if not bad else 1


def cmd_feedback(args) -> int:
    store = Store(args.db)
    eng = Engine(store)
    if getattr(args, "from_pick", ""):
        return cmd_feedback_from_pick(args, store, eng)
    if args.run is None:
        print("缺参数：需要 --run N（或用 --from-pick + --pick-map 批量回灌）")
        store.close()
        return 2
    if getattr(args, "auto", False):
        res = eng.feedback_auto(args.run)
        if not res.get("ok"):
            print(f"未计入：{res.get('why')}")
            store.close()
            return 1
        print(f"隐式反馈已记：run#{args.run} score={res['score']}"
              f" 加权={'是' if res.get('weighted') else '否'}"
              f" 事件={res.get('events')} 展示未用={res.get('shown_not_used')}"
              f" 池内未展示={res.get('pool_not_shown')}"
              f" 工具成功={res.get('tool_ok')} 失败={res.get('tool_fail')}")
        if not res.get("weighted"):
            print(f"  说明：{res.get('why')}")
        store.close()
        return 0
    raw = (getattr(args, "used", "") or "").strip().lower()
    used = None
    used_all = False
    if raw in ("all", "*"):
        used_all = True
    elif raw in ("none", "-"):
        used = []
    elif raw:
        try:
            used = [int(x) for x in raw.replace(",", " ").split()]
        except ValueError:
            print(f"--used 只接受 all / none / 节点 id 列表，收到：{args.used}")
            store.close()
            return 2
    if args.score is None:
        print("需要 --score，或改用 --auto（从运行痕迹推隐式信号，不替人打分）")
        store.close()
        return 2
    ok = eng.record_feedback(args.run, args.score, used_ids=used,
                             source=getattr(args, "source", "") or "",
                             used_all=used_all)
    if ok:
        if used_all:
            note = "，整条路径都算用上(--used all)"
        elif used == []:
            note = "，确认一个都没用上(--used none)，权重未更新"
        elif used:
            note = f"，强化节点 {used}"
        else:
            note = "；未指定 --used，权重未更新（不知道用了哪个就不奖励，整条路径请用 --used all）"
        print(f"反馈已计入(score={args.score})" + note)
    else:
        print(f"未计入：run#{args.run} 不存在，或已经喂过反馈(幂等)")
    store.close()
    return 0 if ok else 1


def cmd_evaporate(args) -> int:
    store = Store(args.db)
    n = Engine(store).evaporate()
    print(f"已蒸发 {n} 个节点，eps={store.get_param('eps'):.4f}")
    store.close()
    return 0


def cmd_prune(args) -> int:
    store = Store(args.db)
    dead = Engine(store).prune()
    print(f"淘汰节点: {dead or '无'}")
    store.close()
    return 0


def cmd_exec(args) -> int:
    store = Store(args.db)
    eng = Engine(store)
    calls = eng.execute_path(args.run, _dispatch(builtin_tools(), allow_high=args.allow_high,
                                                strict=getattr(args, "strict", False)))
    for c in calls:
        print(f"{c['node']} -> tool={c['tool']} status={c['status']} ok={c['ok']} :: {c['detail']}")
    store.close()
    return 0


def cmd_stats(args) -> int:
    store = Store(args.db)
    for k, v in Engine(store).stats().items():
        print(f"{k}: {v}")
    for e in store.top_edges(8):
        print(f"  edge {e['src']}->{e['dst']} w={e['weight']:.3f} hits={e['hits']}")
    store.close()
    return 0


def cmd_show(args) -> int:
    """按 run 交付正文、证据、来源与选中理由。"""
    store = Store(args.db)
    run = store.get_run(args.run)
    if not run:
        print(f"run#{args.run} 不存在")
        store.close()
        return 2
    path = json.loads(run["path"] or "[]")
    if getattr(args, "pick", None) is not None:
        pick_id = int(args.pick)
        if pick_id not in path:
            print(f"pick 失败：#{pick_id} 不在 run#{args.run} 的路径 {path} 里，"
                  f"未记录任何信号")
            store.close()
            return 2
        store.add_event(args.run, pick_id, "pick", SCOPE_PICK, 1.0, "用户一次点击选中")
        if run["fed"]:
            print(f"pick 已记：run#{args.run} → #{pick_id}"
                  f"（该 run 已由 {run.get('feedback_scope') or '?'} 反馈，不重复加权）")
        else:
            ok = Engine(store).record_feedback(args.run, 1.0, used_ids=[pick_id],
                                               source=SCOPE_PICK)
            print(f"pick 已记并加权：run#{args.run} → #{pick_id}  record_feedback={ok}")
        store.close()
        return 0
    scores = json.loads(run["scores"] or "[]")
    evid = {e["id"]: e for e in json.loads(run["evidence"] or "[]")}
    used = json.loads(run.get("used_ids") or "[]")
    print(f"run#{run['id']}  查询: {run['query']}")
    print(f"  时间={time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(run['created_at']))}"
          f"  候选={run['candidates']}  epsilon={run['epsilon']:.3f}"
          f"  冷启动={'是' if run['cold'] else '否'}")
    fed = "已反馈 score={} used={} scope={}".format(run["score"], used, run.get("feedback_scope") or "-") \
        if run["fed"] else "未反馈"
    print(f"  {fed}")
    steps = store.list_run_steps(args.run)
    if steps:
        print(f"  检查点轨迹（{len(steps)} 步）:")
        for s in steps:
            line = (f"    [{s['step_index']}] validation={s['validation']}"
                    f"  nodes={json.loads(s['node_ids'] or '[]')}"
                    f"  tools={json.loads(s['tool_call_ids'] or '[]')}")
            if s["input_summary"]:
                line += f"  输入: {s['input_summary']}"
            if s["output_summary"]:
                line += f"  输出: {s['output_summary']}"
            if s["error"]:
                line += f"  错误: {s['error']}"
            print(line)
    if not path:
        print("  (本次没有任何节点被选中)")
    for i, nid in enumerate(path, 1):
        node = store.get_node(nid)
        score = scores[i - 1] if i - 1 < len(scores) else 0.0
        if not node:
            print(f"  {i}. #{nid} 已不存在")
            continue
        ev = evid.get(nid, {})
        print(f"\n  {i}. [#{nid}] {node['title']}  score={score:.4f}  状态={node['status']}")
        print(f"     触发: {node['trigger']}")
        print(f"     工具: {node['tool'] or '无'}   信息素: {node['pheromone']:.3f}"
              f"   版本: v{node.get('version', 1)}")
        if ev:
            print(f"     证据: 相似度={ev['similarity']:.3f}  蚂蚁选票={ev['ant_vote']:.3f}"
                  f"  入边={ev['in_edge_weight']:.2f}")
            print(f"     选中理由: {ev['why']}")
        created = node.get("created_at") or 0
        print(f"     来源: 本地库 · 创建于 {time.strftime('%Y-%m-%d %H:%M', time.localtime(created))}"
              f" · 来源节点 {node.get('merged_into') or '无'}")
        calls = store.conn.execute(
            "SELECT tool, ok, status, detail FROM tool_calls WHERE run_id=? AND node_id=? ORDER BY id",
            (run["id"], nid)).fetchall()
        for c in calls:
            print(f"     工具结果: {c['tool']} {c['status']} ok={c['ok']} :: {c['detail']}")
        if not args.brief:
            body = (node["body"] or "").strip()
            print("     正文:")
            print("\n".join("       " + ln for ln in body.splitlines()) if body else "       （该节点没有正文）")
    store.close()
    return 0


def cmd_pending(args) -> int:
    store = Store(args.db)
    sql = "SELECT * FROM tool_calls WHERE status='pending'"
    params: tuple = ()
    if getattr(args, "run", 0):
        sql += " AND run_id=?"
        params = (args.run,)
    rows = store.conn.execute(sql + " ORDER BY id", params).fetchall()
    if not rows:
        print("没有待执行的外部工具")
        store.close()
        return 0
    print(f"待 ALITA 本体执行 {len(rows)} 项（本引擎只登记，不冒充执行）:")
    for r in rows:
        print(f"  call#{r['id']}  run#{r['run_id']}  node#{r['node_id']}  "
              f"tool={r['tool']}  需求={r['detail']}")
    print("\n跑完用: settle --call <call#> --ok 1 --detail \"真实结果摘要\"")
    store.close()
    return 0


def cmd_start(args) -> int:
    """把一条待执行工具标成 running：真跑之前先落标记。

    退出码 0 = 标记成功；2 = 不存在或状态不允许（不是 pending）。
    """
    store = Store(args.db)
    try:
        row = store.start_tool_call(args.call)
    except LookupError as e:
        print(str(e))
        store.close()
        return 2
    except ValueError as e:
        print(f"call#{args.call} {e}")
        store.close()
        return 2
    print(f"已标记 call#{args.call} running: tool={row['tool']} "
          f"run#{row['run_id']} node#{row['node_id']}")
    store.close()
    return 0


def cmd_settle(args) -> int:
    """退出码只表示“这次回填动作成不成”，不表示工具本身成不成。

    ok=0 是一条真实的失败结果，回填动作本身是成功的，返回 0；
    只有入参非法、call 不存在、或已回填过才返回 2。
    """
    store = Store(args.db)
    ok = 1 if str(args.ok).lower() in ("1", "true", "ok") else 0
    if not (args.detail or "").strip():
        print("拒绝回填：--detail 不能为空，必须写真跑出来的结果")
        store.close()
        return 2
    try:
        res = store.settle_tool_call(args.call, ok, args.detail)
    except LookupError as e:
        print(str(e))
        store.close()
        return 2
    except ValueError as e:
        print(f"call#{args.call} {e}，拒绝重复回填")
        store.close()
        return 2
    except Exception as e:  # noqa: BLE001
        print(f"回填失败，已整体回滚（工具状态与事件都没写）："
              f"{type(e).__name__}: {e}")
        store.close()
        return 2
    print(f"已回填 call#{args.call}: ok={ok}  event#{res['event_id']}（同一事务）")
    print(f"  {res['detail']}")
    store.close()
    return 0


def cmd_task(args) -> int:
    """真实业务入口：只读任务走完整状态机。

    退出码 2 = 请求被拒（越界、相对路径、节点不存在），库一行没写；
    退出码 0 = 任务已如实收口，业务成没成看输出里的 ok；
    退出码 1 = 库本身不可用。
    """
    import task_runner

    db = Path(args.db)
    if not db.exists():
        raise DBError(db, "库不存在")
    store = Store(args.db)
    try:
        if args.action == "read":
            roots = list(task_runner.default_roots(db))
            for extra in args.allow_root or []:
                roots.append(Path(extra))
            try:
                target = task_runner.resolve_target(args.file, roots)
                res = task_runner.read_task(
                    store, target, node_id=args.node, max_bytes=args.max_bytes)
            except task_runner.TaskRejected as exc:
                print(f"拒绝执行，库未改动：{exc}")
                return 2
            print(f"run#{res['run_id']} call#{res['call_id']} "
                  f"event#{res['event_id']} ok={res['ok']}")
            print(f"  {res['detail']}")
            return 0

        if args.action == "recover":
            done = task_runner.recover_stale(store, args.older_than)
            if not done:
                print(f"没有 running 超过 {args.older_than}s 的中断记录")
                return 0
            for d in done:
                print(f"call#{d['call_id']} -> expired  event#{d['event_id']}")
                print(f"  {d['detail']}")
            return 0

        if not args.call:
            print("calls 需要 --call <call#>")
            return 2
        info = task_runner.trace_call(store, args.call)
        if not info:
            print(f"call#{args.call} 不存在")
            return 2
        call = info["call"]
        print(f"call#{call['id']}  tool={call['tool']}  status={call['status']} "
              f"ok={call['ok']}")
        print(f"  run#{call['run_id']}  node#{call['node_id']}")
        if info["run"]:
            print(f"  run.query: {info['run']['query']}")
        if info["node"]:
            print(f"  node.title: {info['node']['title']}")
        print(f"  事件 {len(info['events'])} 条:")
        for ev in info["events"]:
            print(f"    event#{ev['id']} kind={ev['kind']} scope={ev['scope']} "
                  f"call#{ev['call_id']} {ev['detail']}")
        return 0
    finally:
        store.close()


def cmd_check(args) -> int:
    db = Path(args.db)
    if not db.exists():
        raise DBError(db, "库不存在")
    store = Store(args.db)
    ver = store.schema_version()
    ok = store.integrity_check()
    counts = {r["status"]: r["c"] for r in store.conn.execute(
        "SELECT status, COUNT(*) c FROM nodes GROUP BY status").fetchall()}
    size = Path(args.db).stat().st_size / 1024 if Path(args.db).exists() else 0.0
    print(f"库: {args.db}")
    print(f"schema_version: {ver}")
    print(f"integrity_check: {ok}")
    print(f"节点: {counts or '无'}")
    print(f"边: {store.conn.execute('SELECT COUNT(*) c FROM edges').fetchone()['c']}")
    print(f"运行记录: {store.conn.execute('SELECT COUNT(*) c FROM runs').fetchone()['c']}")
    print(f"工具调用: {store.conn.execute('SELECT COUNT(*) c FROM tool_calls').fetchone()['c']}")
    pend = store.conn.execute(
        "SELECT COUNT(*) c FROM tool_calls WHERE status='pending'").fetchone()['c']
    done = store.conn.execute(
        "SELECT COUNT(*) c FROM tool_calls WHERE status IN"
        " ('success','failed','denied','expired')").fetchone()['c']
    print(f"  其中待外部执行: {pend}")
    print(f"  已回填: {done}")
    print("  工具状态机: pending/running/success/failed/denied/expired 已实现")
    scopes = {r["s"]: r["c"] for r in store.conn.execute(
        "SELECT feedback_scope s, COUNT(*) c FROM runs WHERE fed=1 GROUP BY s").fetchall()}
    print(f"反馈溯源: {scopes or '无已反馈运行'}")
    print(f"大小: {size:.1f} KB")
    store.close()
    return 0 if ok == "ok" else 1


def cmd_backup(args) -> int:
    src = Path(args.db)
    if not src.exists():
        raise DBError(src, "库不存在")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out = Path(args.out) if args.out else src.with_name(f"{src.stem}-{stamp}.bak.db")
    out.parent.mkdir(parents=True, exist_ok=True)
    s = sqlite3.connect(str(src))
    d = sqlite3.connect(str(out))
    with d:
        s.backup(d)
    chk = d.execute("PRAGMA integrity_check").fetchone()[0]
    n = d.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
    d.close()
    s.close()
    print(f"备份完成: {out}")
    print(f"  校验={chk}  节点数={n}  大小={out.stat().st_size / 1024:.1f} KB")
    return 0 if chk == "ok" else 1


def cmd_restore(args) -> int:
    src = Path(args.src)
    dst = Path(args.db)
    if not src.exists():
        print(f"备份文件不存在: {src}")
        return 2
    try:
        s = sqlite3.connect(str(src))
        chk = s.execute("PRAGMA integrity_check").fetchone()[0]
        has = s.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='nodes'").fetchone()[0]
        s.close()
    except sqlite3.DatabaseError as exc:
        print(f"拒绝恢复: 备份文件不是可用数据库（{exc}）")
        return 2
    if chk != "ok" or not has:
        print(f"拒绝恢复: 备份校验失败（integrity={chk}, nodes表={has}）")
        return 2
    if dst.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        safety = dst.with_name(f"{dst.stem}-before-restore-{stamp}.bak.db")
        s2 = sqlite3.connect(str(dst))
        d2 = sqlite3.connect(str(safety))
        with d2:
            s2.backup(d2)
        d2.close()
        s2.close()
        print(f"当前库已先备份: {safety}")
    import shutil
    shutil.copy2(src, dst)
    store = Store(dst)
    print(f"恢复完成: {dst}")
    print(f"  校验={store.integrity_check()}  schema_version={store.schema_version()}"
          f"  节点数={store.conn.execute('SELECT COUNT(*) FROM nodes').fetchone()[0]}")
    store.close()
    return 0


def cmd_tools(args) -> int:
    print(f"已注册工具 {len(TOOL_REGISTRY)} 个（节点里的 tool 只是句柄，未注册一律拒绝执行）")
    for name, meta in sorted(TOOL_REGISTRY.items()):
        req = ", ".join(meta.get("requires", ())) or "-"
        print(f"  {name:<12} risk={meta.get('risk', 'low'):<5} timeout={meta.get('timeout')}s"
              f"  必需参数={req}  说明={meta.get('desc', '')}")
    print("  高风险工具默认拒绝，确需执行须加 --allow-high")
    return 0


def _ndcg(ranked: list, rel: set, k: int) -> float:
    dcg = sum(1.0 / math.log2(i + 2) for i, nid in enumerate(ranked[:k]) if nid in rel)
    ideal = sum(1.0 / math.log2(i + 2) for i in range(min(len(rel), k)))
    return dcg / ideal if ideal else 0.0


def _kendall(a: list, b: list) -> float:
    """两个排序的 Kendall tau：只看共同元素，-1 完全反序，+1 完全同序。"""
    sb = set(b)
    common = [x for x in a if x in sb]
    pos = {x: i for i, x in enumerate(b)}
    seq = [pos[x] for x in common]
    conc = disc = 0
    for i in range(len(seq)):
        for j in range(i + 1, len(seq)):
            if seq[i] < seq[j]:
                conc += 1
            elif seq[i] > seq[j]:
                disc += 1
    tot = conc + disc
    return (conc - disc) / tot if tot else 0.0


def cmd_eval(args) -> int:
    """在库的副本上跑离线评测：Recall@k / nDCG@k / MRR / 延迟，对比基线与随机。"""
    import shutil
    import tempfile
    src = Path(args.db)
    if not src.exists():
        raise DBError(src, "库不存在")
    work = Path(tempfile.mkdtemp(prefix="phero-eval-"))
    k = args.k
    try:
        probe = work / "probe.db"
        shutil.copyfile(src, probe)
        store = Store(probe)
        nodes = store.active_nodes()
        store.close()
        if not nodes:
            print("节点池为空，无法评测")
            return 2
        if args.labels:
            labels = json.loads(Path(args.labels).read_text(encoding="utf-8"))
        else:
            labels = [{"query": n["trigger"], "relevant": [n["id"]]}
                      for n in nodes if (n["trigger"] or "").strip()]
            print("未给 --labels：用每个节点的触发词当查询、该节点为唯一命中，属自问自答，"
                  "只衡索引与游走能否把它排上来。")
        if not labels:
            print("没有可用评测样本")
            return 2

        def fresh(tag):
            p = work / f"{tag}.db"
            shutil.copyfile(src, p)
            return Store(p)

        s_eng = fresh("engine")
        eng = Engine(s_eng, seed=args.seed)
        s_sim = fresh("sim")
        sim_nodes = s_sim.active_nodes()
        idx = TextIndex({n["id"]: f'{n["title"]} {n["trigger"]}' for n in sim_nodes})
        rng = random.Random(args.seed)

        rows = {"engine": [[], [], [], []], "tfidf": [[], [], [], []],
                "random": [[], [], [], []], "oracle": [[], [], [], []]}
        uncertain = []
        for item in labels:
            q = item["query"]
            rel = set(item["relevant"])
            t0 = time.perf_counter()
            res = eng.route(q, k)
            dt = (time.perf_counter() - t0) * 1000
            rows["engine"][0].append(len(rel & {n["id"] for n in res.nodes}) / len(rel))
            rows["engine"][1].append(_ndcg([n["id"] for n in res.nodes], rel, k))
            first = next((i + 1 for i, n in enumerate(res.nodes) if n["id"] in rel), 0)
            rows["engine"][2].append(1.0 / first if first else 0.0)
            rows["engine"][3].append(dt)

            sim = idx.similarity(q)
            ranked = sorted(sim, key=lambda i: sim[i], reverse=True)[:k]
            rows["tfidf"][0].append(len(rel & set(ranked)) / len(rel))
            rows["tfidf"][1].append(_ndcg(ranked, rel, k))
            f2 = next((i + 1 for i, i2 in enumerate(ranked) if i2 in rel), 0)
            rows["tfidf"][2].append(1.0 / f2 if f2 else 0.0)

            ids = [n["id"] for n in sim_nodes]
            rng.shuffle(ids)
            pick = ids[:k]
            rows["random"][0].append(len(rel & set(pick)) / len(rel))
            rows["random"][1].append(_ndcg(pick, rel, k))
            f3 = next((i + 1 for i, i2 in enumerate(pick) if i2 in rel), 0)
            rows["random"][2].append(1.0 / f3 if f3 else 0.0)

            oracle = list(rel) + [n["id"] for n in sim_nodes if n["id"] not in rel]
            rows["oracle"][0].append(len(rel & set(oracle[:k])) / len(rel))
            rows["oracle"][1].append(_ndcg(oracle, rel, k))
            f4 = next((i + 1 for i, i2 in enumerate(oracle) if i2 in rel), 0)
            rows["oracle"][2].append(1.0 / f4 if f4 else 0.0)

            eng_rank = [n["id"] for n in res.nodes]
            tf_rank = sorted(sim, key=lambda i: sim[i], reverse=True)[:max(k, 10)]
            tau = _kendall(eng_rank, tf_rank)
            uncertain.append({"query": q, "relevant": sorted(rel),
                              "engine": eng_rank, "tfidf": tf_rank,
                              "kendall_tau": round(tau, 4),
                              "disagreement": round(1.0 - tau, 4)})

        s_eng.close()
        s_sim.close()
        order = (("random", "随机基线(下界)"), ("tfidf", "纯TF-IDF基线"),
                 ("engine", "信息素引擎"), ("oracle", "标注答案(上界)"))
        cells = {}
        print(f"评测库: {src}   样本={len(labels)}   k={k}   节点={len(nodes)}"
              f"  seed={args.seed}")
        print(f"{'方法':<10}{'Recall@'+str(k):<12}{'nDCG@'+str(k):<11}{'MRR':<9}{'p50延迟(ms)':<12}")
        for name, label in order:
            r, nd, mrr, lat = rows[name]
            lat_s = f"{sorted(lat)[len(lat) // 2]:.2f}" if lat else "-"
            cells[name] = {"recall": round(sum(r) / len(r), 6),
                           "ndcg": round(sum(nd) / len(nd), 6),
                           "mrr": round(sum(mrr) / len(mrr), 6),
                           "p50_ms": lat_s}
            print(f"{name:<10}{cells[name]['recall']:<12.3f}{cells[name]['ndcg']:<11.3f}"
                  f"{cells[name]['mrr']:<9.3f}{lat_s:<12}  {label}")
        delta = round(cells["engine"]["ndcg"] - cells["tfidf"]["ndcg"], 6)
        print(f"\nengine 相对 tfidf 的 nDCG@{k} 增益 δ = {delta:+.4f}"
              f"（阈值已预注册，判定用 verdict）")

        hard = {"checked": 0, "ok": 0, "unreachable": 0}
        if args.labels:
            node_by_id = {n["id"]: n for n in nodes}
            for item in labels:
                qg = _grams(item["query"])
                for nid in item.get("relevant", []):
                    nd = node_by_id.get(nid)
                    if not nd:
                        continue
                    tg = _grams(f'{nd["title"]} {nd["trigger"]}')
                    union = qg | tg
                    ov = len(qg & tg) / len(union) if union else 0.0
                    hard["checked"] += 1
                    if ov < 0.2:
                        hard["ok"] += 1
                    else:
                        hard["unreachable"] += 1
            print(f"硬负例自检：检查 {hard['checked']} 对，合格(重叠<0.2) {hard['ok']}，"
                  f"unreachable(重叠≥0.2，字面即可命中，不算硬例) {hard['unreachable']}")

        report = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "db": str(src), "k": k, "samples": len(labels), "seed": args.seed,
            "labels_source": str(args.labels) if args.labels else "synthetic_selfmatch",
            "cells": cells,
            "delta_ndcg_engine_minus_tfidf": delta,
            "hard_neg": hard,
            "note": "oracle 是上界参照，不是 engine 成绩；四栏同库同查询同 k",
        }
        if args.out:
            outp = Path(args.out)
            outp.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                            encoding="utf-8")
            print(f"已写 {outp}")

        if args.select_uncertain:
            n = int(args.select_uncertain)
            uncertain.sort(key=lambda x: x["kendall_tau"])
            sel = uncertain[:n]
            base = Path(args.out).parent if args.out else Path(".")
            p = base / f"uncertain_{n}.json"
            payload = {
                "generated_at": report["generated_at"], "k": k, "n": n,
                "note": "按 Kendall tau 升序取分歧最大的 N 条；每题只需人做二选一",
                "items": sel,
            }
            p.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                         encoding="utf-8")
            print(f"已写 {p}  共 {len(sel)} 条，tau 最小 "
                  f"{sel[0]['kendall_tau'] if sel else '-'}")
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


# 预注册阈值：写死在代码里，跑前定死、跑后不改
VERDICT_GAIN = 0.05


def cmd_verdict(args) -> int:
    """按预注册阈值判定：δ≥+0.05 且各种子方向一致→gain；|δ|<0.05→tie；δ≤-0.05→harm。"""
    reports = []
    for p in args.report:
        path = Path(p)
        if not path.exists():
            print(f"报告不存在: {path}")
            return 2
        reports.append((path, json.loads(path.read_text(encoding="utf-8"))))
    deltas = [float(r[1].get("delta_ndcg_engine_minus_tfidf", 0.0)) for r in reports]
    seeds = [r[1].get("seed") for r in reports]
    mean_d = sum(deltas) / len(deltas)
    same_dir = all(d > 0 for d in deltas) or all(d < 0 for d in deltas)
    if len(deltas) < 3:
        print(f"警告：只有 {len(deltas)} 个种子，判据5 要求 3 个种子方向一致")
    if mean_d >= VERDICT_GAIN and same_dir:
        verdict = "gain"
    elif mean_d <= -VERDICT_GAIN and same_dir:
        verdict = "harm"
    else:
        verdict = "tie"
    print(f"种子 {seeds}   δ = {[round(d, 4) for d in deltas]}")
    print(f"均值 δ = {mean_d:+.4f}   方向一致 = {'是' if same_dir else '否'}")
    print(f"verdict = {verdict}"
          f"（预注册：δ≥+{VERDICT_GAIN} 且方向一致→gain；|δ|<{VERDICT_GAIN}→tie；"
          f"δ≤-{VERDICT_GAIN}→harm）")
    if verdict == "gain":
        print("下一步：才许启动语义召回，且必须先加可插拔召回接口，不许直接换 TF-IDF")
    else:
        print("下一步：维持零依赖，力气改投「节点触发短语改写」——那才对应最脆的前提 A")
    out = Path(args.out) if args.out else Path(args.report[0]).with_name("verdict.json")
    payload = {"seeds": seeds, "deltas": [round(d, 6) for d in deltas],
               "mean_delta": round(mean_d, 6), "same_direction": same_dir,
               "threshold": VERDICT_GAIN, "verdict": verdict,
               "reports": [str(r[0]) for r in reports]}
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已写 {out}")
    return 0


def cmd_undo_feedback(args) -> int:
    store = Store(args.db)
    r = Engine(store).undo_feedback(args.run)
    store.close()
    if not r.get("ok"):
        print(f"未撤销：{r.get('reason')}")
        return 1
    if r.get("already"):
        print(f"已撤销过（幂等）：run#{args.run} 权重未再变化")
        return 0
    print(f"已撤销 run#{args.run} 的反馈：复原节点 {r['restored_nodes']} 个、"
          f"边 {r['restored_edges']} 条（原事件保留，另记一条 undo 事件）")
    return 0



def cmd_events(args) -> int:
    store = Store(args.db)
    rows = store.list_events(args.run, args.scope)
    if not rows:
        print("没有事件")
        store.close()
        return 0
    print(f"{'scope':<10}{'kind':<24}{'node':<7}{'weight':<9}detail")
    for r in rows[:200]:
        print(f"{r['scope']:<10}{r['kind']:<24}{str(r['node_id'] if r['node_id'] else '-'):<7}"
              f"{r['weight']:<9.3f}{str(r['detail'])[:40]}")
    if len(rows) > 200:
        print(f"... 还有 {len(rows) - 200} 条")
    print("\n分栏统计（三类不相加）:")
    for s in store.event_stats():
        print(f"  {s['scope']:<10}{s['kind']:<24}{s['n']}")
    store.close()
    return 0


def _score_arg(raw: str) -> float:
    """score 只收 true/false 或 0..1 的数字；越界和乱写直接报错，不静默夹逼。"""
    t = str(raw).strip().lower()
    if t in ("true", "t", "yes", "y"):
        return 1.0
    if t in ("false", "f", "no", "n"):
        return 0.0
    try:
        v = float(t)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"score 只接受 true/false 或 0..1 的数字，收到 {raw!r}")
    if not 0.0 <= v <= 1.0:
        raise argparse.ArgumentTypeError(f"score 必须在 0..1 之间，收到 {v}")
    return v


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="信息素自组织节点引擎")
    ap.add_argument("--db", default=str(DB_PATH), help="数据库路径")
    sub = ap.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("demo", help="全功能自测")
    d.add_argument("--rounds", type=int, default=80)
    d.add_argument("--seed", type=int, default=7)
    d.add_argument("--force", action="store_true",
                   help="允许对已存在的 --db 文件重建（默认拒绝，防止误删主库）")
    d.set_defaults(func=cmd_demo)

    r = sub.add_parser("route", help="给一个任务，算一条节点路径")
    r.add_argument("query")
    r.add_argument("-k", type=int, default=5)
    r.add_argument("--seed", type=int, default=None)
    r.set_defaults(func=cmd_route)

    a = sub.add_parser("add", help="加节点")
    a.add_argument("title", nargs="?")
    a.add_argument("trigger", nargs="?")
    a.add_argument("--title", dest="title_opt", default=None,
                   help="同位置参数 title，两种写法都支持")
    a.add_argument("--trigger", dest="trigger_opt", default=None,
                   help="同位置参数 trigger，两种写法都支持")
    a.add_argument("--body", default="")
    a.add_argument("--tool", default="")
    a.set_defaults(func=cmd_add)

    g = sub.add_parser("grow", help="自增生：先落草稿，审批后才入池")
    g.add_argument("title", nargs="?")
    g.add_argument("trigger", nargs="?")
    g.add_argument("--title", dest="title_opt", default=None,
                   help="同位置参数 title，两种写法都支持")
    g.add_argument("--trigger", dest="trigger_opt", default=None,
                   help="同位置参数 trigger，两种写法都支持")
    g.add_argument("--body", default="")
    g.add_argument("--tool", default="")
    g.add_argument("--origin", default="",
                   help="来源：哪次 run / 哪份文档 / 哪句话（必填，空则拒绝生成草稿）")
    g.set_defaults(func=cmd_grow)

    dr = sub.add_parser("drafts", help="看草稿队列")
    dr.add_argument("--status", default="pending",
                    help="pending(默认) / approved / rejected / rolled_back / all")
    dr.set_defaults(func=cmd_drafts)

    apv = sub.add_parser("approve", help="批准草稿入池")
    apv.add_argument("id", type=int)
    apv.add_argument("--force-new", action="store_true",
                     help="即使相似度达合并阈值也强制新建节点")
    apv.set_defaults(func=cmd_approve)

    rj = sub.add_parser("reject", help="驳回草稿")
    rj.add_argument("id", type=int)
    rj.add_argument("--reason", default="")
    rj.set_defaults(func=cmd_reject)

    ud = sub.add_parser("undo", help="撤销已批准的草稿（可回滚）")
    ud.add_argument("id", type=int)
    ud.add_argument("--reason", default="")
    ud.set_defaults(func=cmd_undo)

    sub.add_parser("ls", help="列出全部节点").set_defaults(func=cmd_ls)

    u = sub.add_parser("update", help="改节点")
    u.add_argument("id", nargs="?", type=int)
    u.add_argument("--id", dest="id_opt", type=int, help="同位置参数 id，两种写法都支持")
    u.add_argument("--title")
    u.add_argument("--trigger")
    u.add_argument("--body")
    u.add_argument("--tool")
    u.set_defaults(func=cmd_update)

    rm = sub.add_parser("rm", help="删节点")
    rm.add_argument("id", nargs="?", type=int)
    rm.add_argument("--id", dest="id_opt", type=int, help="同位置参数 id，两种写法都支持")
    rm.add_argument("--hard", action="store_true")
    rm.set_defaults(func=cmd_rm)

    un = sub.add_parser("unrm", help="恢复被软删/淘汰的节点")
    un.add_argument("id", type=int)
    un.set_defaults(func=cmd_unrm)

    f = sub.add_parser("feedback", help="喂反馈 score 0..1")
    f.add_argument("--run", type=int, default=None,
                   help="要喂反馈的运行号；用 --from-pick 批量回灌时不必填")
    f.add_argument("--score", type=_score_arg, default=None,
                   help="人工打分 0..1；用 --auto 时不必填")
    f.add_argument("--from-pick", default="",
                   help="批量回灌：读 uncertain_N.json，按 --pick-map 里人做的 A/B/S 逐条建 run 并记账")
    f.add_argument("--pick-map", default="",
                   help="人填的选择表，answers=[{idx,query,pick:A|B|S}]")
    f.add_argument("--dry-run", action="store_true",
                   help="只预演一遍，不写库")
    f.add_argument("--expect", type=int, default=0,
                   help="要求 uncertain 文件条数等于该值（如 30），不符则整体拒绝")
    f.add_argument("--force", action="store_true",
                   help="同一份选择表已经回过灌，仍要再灌一遍（会重复加权）")
    f.add_argument("--auto", action="store_true",
                   help="从本次运行留下的痕迹推隐式信号(展示未用/候选池未展示/工具成败)")
    f.add_argument("--used", default="",
                   help="本次真正用上的节点：all=整条路径 / none=一个都没用上 / 逗号或空格分隔的 id。"
                        "省略则权重不更新（不猜）")
    f.add_argument("--source", default=SCOPE_UNSPECIFIED,
                   choices=list(SCOPES),
                   help="反馈来源，写进 feedback_scope。验收时必须能按来源分开统计")
    f.set_defaults(func=cmd_feedback)

    uf = sub.add_parser("undo-feedback",
                        help="撤销某次反馈：权重回到反馈前（写 undo 事件，不删原事件）")
    uf.add_argument("--run", type=int, required=True, help="要撤销反馈的运行号")
    uf.set_defaults(func=cmd_undo_feedback)


    sub.add_parser("evaporate", help="蒸发一轮").set_defaults(func=cmd_evaporate)
    sub.add_parser("prune", help="淘汰低效节点").set_defaults(func=cmd_prune)

    e = sub.add_parser("exec", help="执行某次路径上的工具")
    e.add_argument("--run", type=int, required=True)
    e.add_argument("--allow-high", action="store_true", help="允许执行高风险工具（默认拒绝）")
    e.add_argument("--strict", action="store_true",
                   help="不认外部工具：凡不在内置注册表里一律按未注册报错（默认排成待执行）")
    e.set_defaults(func=cmd_exec)

    pd = sub.add_parser("pending", help="列出待 ALITA 本体执行的外部工具")
    pd.add_argument("--run", type=int, default=0)
    pd.set_defaults(func=cmd_pending)

    st = sub.add_parser("start", help="真跑之前把待执行工具标成 running")
    st.add_argument("--call", type=int, required=True, help="tool_calls 行号（pending 里看到的 call#N）")
    st.set_defaults(func=cmd_start)

    st = sub.add_parser("settle", help="外部工具真跑完后回填结果")
    st.add_argument("--call", type=int, required=True, help="tool_calls 行号（pending 里看到的 call#N）")
    st.add_argument("--ok", default="1", help="1=成功 0=失败")
    st.add_argument("--detail", default="", help="真跑出来的结果摘要，别写空话")
    st.set_defaults(func=cmd_settle)

    sub.add_parser("stats", help="看状态").set_defaults(func=cmd_stats)

    sh = sub.add_parser("show", help="看某次运行的正文、证据、来源和选中理由")
    sh.add_argument("--run", type=int, required=True)
    sh.add_argument("--brief", action="store_true", help="只看证据，不打印正文")
    sh.add_argument("--pick", type=int, default=None,
                    help="从这次运行的路径里点中一个节点(一次点击信号，写 pick)")
    sh.set_defaults(func=cmd_show)

    tk = sub.add_parser("task", help="业务执行入口：真实只读任务走完整状态机")
    tk.add_argument("action", choices=["read", "recover", "calls"])
    tk.add_argument("--file", default="", help="要读的绝对路径")
    tk.add_argument("--node", type=int, default=1, help="登记用的节点 id")
    tk.add_argument("--max-bytes", type=int, default=1024 * 1024)
    tk.add_argument("--allow-root", action="append", default=None,
                    help="额外允许的读取根，可重复；默认只有库同级 沙箱")
    tk.add_argument("--older-than", type=int, default=300)
    tk.add_argument("--call", type=int, default=0)
    tk.add_argument("--db", default=argparse.SUPPRESS,
                    help="库路径（也可写在子命令之前）")
    tk.set_defaults(func=cmd_task)

    chk = sub.add_parser("check", help="schema 版本与完整性自查")
    chk.add_argument("--db", default=argparse.SUPPRESS,
                     help="库路径（也可写在子命令之前）")
    chk.set_defaults(func=cmd_check)

    b = sub.add_parser("backup", help="备份当前库（校验通过才算成功）")
    b.add_argument("--out", default="")
    b.set_defaults(func=cmd_backup)

    rs = sub.add_parser("restore", help="从备份恢复（会先备份当前库）")
    rs.add_argument("--from", dest="src", required=True)
    rs.set_defaults(func=cmd_restore)

    sub.add_parser("tools", help="看工具注册表").set_defaults(func=cmd_tools)

    ev = sub.add_parser("eval", help="离线评测：Recall/nDCG/MRR/延迟")
    ev.add_argument("-k", type=int, default=5)
    ev.add_argument("--seed", type=int, default=7)
    ev.add_argument("--labels", default="", help="标注文件 JSON: [{query, relevant:[id...]}]")
    ev.add_argument("--out", default="", help="把四栏结果写成 eval_report.json 的路径")
    ev.add_argument("--select-uncertain", type=int, default=0, metavar="N",
                    help="挑 engine 与 tfidf 排序分歧最大的 N 条，写 uncertain_<N>.json")
    ev.set_defaults(func=cmd_eval)

    vd = sub.add_parser("verdict", help="按预注册阈值判定 gain/tie/harm")
    vd.add_argument("--report", required=True, nargs="+",
                    help="eval_report.json 路径，给多个(3个种子)才判方向一致性")
    vd.add_argument("--out", default="", help="verdict.json 写哪，默认与首份报告同目录")
    vd.set_defaults(func=cmd_verdict)

    eg = sub.add_parser("events", help="看三类信号事件（分栏，不相加）")
    eg.add_argument("--run", type=int, default=None)
    eg.add_argument("--scope", default="", choices=["", *SCOPES])
    eg.set_defaults(func=cmd_events)
    return ap


def main(argv=None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if getattr(args, "db", "") in ("", None):
        args.db = str(DB_PATH)
    # CLI 边界：数据库类故障一律 stderr + 退出码 2，不把 traceback 甩给用户
    try:
        return args.func(args)
    except DBError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except sqlite3.Error as exc:
        print(f"数据库无法使用：{exc}（路径：{getattr(args, 'db', '?')}）", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
