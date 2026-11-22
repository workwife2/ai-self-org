#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""P3-02 三档控制实验：五种终点信用分配策略的离线信息素对照。

预注册（跑之前固定，跑后不改）：
  1. 世界：9 个档位节点（high/mid/low 各 3 个）+ 1 个搭便车节点 R + 1 个失败源 F。
     三个档位的节点内容完全相同，文本相似度一致；差别只在预设真值质量。
  2. 每条 run 的路径 = [档位节点, R, F]，位置每次随机打乱。
  3. 每档恰好 10 条反馈，三档共 30 条；反馈顺序打乱。
  4. 采用概率按档位固定：high 0.85 / mid 0.50 / low 0.90（低档会被采用，但会失败）。
  5. 结果由档位决定，不加标签噪声：high=success / mid=partial / low=failed。
  6. 参数不调：path_model 用 m=2.0, q0=0.5；beta_binomial 用 a0=1.0, b0=1.0。
  7. seed 固定为 0/1/2，每个 seed 100 次独立重复；不挑 seed、不挑阈值。
  8. 主判据五项在 experiment_criteria() 里写死，跑完只读不算。

仿真器只做一件事：把方法给出的节点信用，按生产 record_feedback 的同一套
翻译规则落到信息素上。它不写主库、不写 clean_sample.db、不改生产代码。
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import random
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT / "01_框架", ROOT / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from pheromone_engine import DEFAULT_PARAMS, Engine, Store  # noqa: E402
import credit_assignment_study as cas  # noqa: E402

# 冻结协议的本地副本：门禁只用这份，不依赖 3.19 目录是否存在。
PROTOCOL_PATH = ROOT / "05_运行数据" / "P3-02B_protocol_frozen.json"
PROTOCOL_SHA256 = "a40c6855a00f2f801a7031e63ef338b8bc5885f33a1764910089f6ee0ec8b128"
def _find_freeze_db():
    rel = Path("snapshots") / "2026-11-17_freeze_3.0" / "active_workspace.db"
    for base in (ROOT, *ROOT.parents):
        for cand in (base / "自组织_skills_4.0" / rel, base / rel):
            if cand.is_file():
                return cand
    return ROOT.parent / "自组织_skills_4.0" / rel


DEFAULT_FREEZE_DB = _find_freeze_db()
FREEZE_DB = Path(os.environ.get("SELF_ORG_FREEZE_DB", str(DEFAULT_FREEZE_DB))).expanduser()


def protocol_sha256(path=None) -> str:
    return hashlib.sha256(Path(path or PROTOCOL_PATH).read_bytes()).hexdigest()


def protocol_ok(path=None) -> bool:
    p = Path(path or PROTOCOL_PATH)
    return p.exists() and protocol_sha256(p) == PROTOCOL_SHA256

SEEDS = (0, 1, 2)
REPEATS = 100
PER_TIER = 10
TIERS = ("high", "mid", "low")
METHODS = ("no_learning", "current_prod", "used_only",
           "step_segment", "path_model", "beta_binomial")
BASELINE = "no_learning"

TAU_INIT = float(DEFAULT_PARAMS["tau_init"])
TAU_MIN = float(DEFAULT_PARAMS["tau_min"])
TAU_MAX = float(DEFAULT_PARAMS["tau_max"])
ETA = float(DEFAULT_PARAMS["eta"])
NEG = float(DEFAULT_PARAMS["neg_factor"])

OUTCOME = {"high": "success", "mid": "partial", "low": "failed"}
ADOPT_P = {"high": 0.85, "mid": 0.50, "low": 0.90}
# 检查点的 validation 必须落在 step_segment 认识的三种取值里。
# 3.18 这里写成 "passed"，而 assign_step_segment 只认 success/partial/failed，
# 于是 high 档整档没有可用检查点，静默退化成 used_only——P3-02 的读数由此失真。
VALIDATION = {"high": "success", "mid": "partial", "low": "failed"}
STEP_OK = ("success", "partial", "failed")
VALIDATION_BY_OUTCOME = {"success": "success", "partial": "partial", "failed": "failed"}
STEP_MODE = "tier"
TRAIN_QUERY = "三档对照查询"
TRUE_QUALITY = {"high": 1.0, "mid": 0.5, "low": 0.0}

CORE = {"high": (1, 2, 3), "mid": (4, 5, 6), "low": (7, 8, 9)}
RIDER = 10
FAILSRC = 11
ALL_NODES = tuple(range(1, 12))
LOW_TRUTH = (RIDER, FAILSRC) + CORE["low"]

SHARED_TEXT = "同构占位内容"

TIER_OF = {nid: t for t, ids in CORE.items() for nid in ids}
TIER_OF[RIDER] = "noise"
TIER_OF[FAILSRC] = "noise"


def tier_of(nid: int) -> str:
    return TIER_OF[nid]


# ------------------------------------------------------------------ 世界

# ------------------------------------------------------------------ 三实验世界

WORLDS = ("null", "overlap", "easy")
PRIMARY_WORLD = "overlap"
WORLD_SPEC = {
    "null": {"quality": {"high": 0.5, "mid": 0.5, "low": 0.5}, "formula": "fixed"},
    "overlap": {"quality": {"high": 0.8, "mid": 0.5, "low": 0.2}, "formula": "overlap"},
    "easy": {"quality": {"high": 0.9, "mid": 0.5, "low": 0.1}, "formula": "easy"},
}
ADOPT_WORLD = 0.75
UNKNOWN_RATE = 0.05
MISSING_USED_RATE = 0.10
EMPTY_USED_RATE = 0.10
DECOY_USED_P = 0.50


def node_quality(nid: int, world: str) -> float:
    t = tier_of(nid)
    return 0.0 if t == "noise" else WORLD_SPEC[world]["quality"][t]


def outcome_probs(q: float, world: str) -> tuple:
    """世界的成功概率公式：q 是被采用节点的平均质量。"""
    f = WORLD_SPEC[world]["formula"]
    if f == "fixed":
        return 0.50, 0.25, 0.25
    if f == "overlap":
        ps, pp = 0.15 + 0.7 * q, 0.25
    else:
        ps, pp = q, 0.05
    ps = min(max(ps, 0.0), 1.0)
    pp = min(max(pp, 0.0), 1.0 - ps)
    return ps, pp, max(0.0, 1.0 - ps - pp)


def build_runs(seed: int, rep: int, world: str = PRIMARY_WORLD) -> list:
    """同一 (world, seed, rep) 必得同一批输入——跨方法输入完全一致。

    路径四个节点：主档节点 + 一个不同档的诱饵 + 搭便车 R + 失败源 F，位置随机。
    结果按世界公式抽样，不由档位一对一决定——所以高档会失败、低档会成功。
    """
    tag = int(hashlib.blake2b(f"{world}|{seed}|{rep}".encode("utf-8"),
                              digest_size=8).hexdigest(), 16)
    rng = random.Random((tag ^ (seed * 1_000_003 + rep)) * 2_654_435_761)
    runs = []
    for tier in TIERS:
        others = [t for t in TIERS if t != tier]
        for i in range(PER_TIER):
            core = CORE[tier][i % 3]
            decoy_tier = others[i % len(others)]
            decoy = CORE[decoy_tier][i % 3]
            path = [core, decoy, RIDER, FAILSRC]
            rng.shuffle(path)
            adopted = rng.random() < ADOPT_WORLD
            true_used = []
            if adopted:
                true_used = [core]
                if rng.random() < DECOY_USED_P:
                    true_used.append(decoy)
            q = (statistics.fmean(node_quality(n, world) for n in true_used)
                 if true_used else node_quality(core, world))
            ps, pp, _pf = outcome_probs(q, world)
            u = rng.random()
            outcome = "success" if u < ps else ("partial" if u < ps + pp else "failed")
            r = rng.random()
            if r < MISSING_USED_RATE:
                used_ids = None
            elif r < MISSING_USED_RATE + EMPTY_USED_RATE:
                used_ids = []
            else:
                used_ids = list(true_used)
            if rng.random() < UNKNOWN_RATE:
                outcome = "unknown"
            runs.append({
                "run_id": 0, "world": world, "tier": tier, "core": core,
                "decoy": decoy, "decoy_tier": decoy_tier,
                "path": tuple(path), "used_ids": used_ids,
                "true_used": list(true_used), "outcome": outcome,
                "adopted": adopted, "quality": q,
                "conflict": ((tier == "high" and outcome == "failed")
                             or (tier == "low" and outcome == "success")),
            })
    for idx, r in enumerate(runs, start=1):
        r["run_id"] = idx
    rng.shuffle(runs)
    return runs


def step_validation(tier: str, outcome: str = None) -> str:
    """档位 -> 检查点 validation。写错就当场报错，不许静默退化。

    STEP_MODE="tier"（默认，任务卡 §1 口径）：检查点状态按档位固定映射，
    与 P3-02 的写法一致；
    STEP_MODE="outcome"（无泄漏诊断口径）：检查点记录这一条 run 的真实结果，
    不再把档位塞进方法输入。
    """
    if STEP_MODE == "outcome" and outcome is not None:
        v = VALIDATION_BY_OUTCOME.get(outcome)
        if v is None:
            raise ValueError(f"结果 {outcome!r} 没有对应的检查点状态")
    else:
        v = VALIDATION[tier]
    if v not in STEP_OK:
        raise ValueError(
            f"档位 {tier} 的 validation={v!r} 不在 {STEP_OK} 里；"
            "step_segment 认不出这种取值，会把整档静默退化成 used_only")
    return v


def to_input(run: dict):
    """把世界里的 run 变成 P3-01 的 AssignmentInput。"""
    tier = run["tier"]
    steps = (cas.StepRecord(step_index=1, node_ids=(run["core"],),
                            validation=step_validation(tier, run.get("outcome"))),)
    rr = cas.RunRecord(
        run_id=run["run_id"], query=TRAIN_QUERY,
        path=tuple(run["path"]),
        used_ids=None if run["used_ids"] is None else tuple(run["used_ids"]),
        steps=steps, tool_calls=(),
        outcome=run["outcome"], verified_by="user",
    )
    return cas.make_input(rr)


# ------------------------------------------------------------ 独立冻结评价装置

# 评价装置与训练世界共用 11 个节点，但内容一字不同：节点标题 = 同构占位内容 + 一个
# 等长单字后缀，查询里不出现这些后缀，所以任何查询对任何节点的文本相似度完全相等。
# 于是评价排序只由信息素决定——这正是要测的东西，而不是再测一遍文本检索。
EVAL_SUFFIX = "甲乙丙丁戊己庚辛壬癸子"
EVAL_QUERY_PER_TIER = 20
EVAL_QUERIES = tuple(
    f"{SHARED_TEXT}-{ti}-{i:02d}"
    for ti in range(len(TIERS)) for i in range(EVAL_QUERY_PER_TIER)
)
EVAL_FINGERPRINT = "290281438200263ce5f1b29f1d0c3e232906fa490c9ac121cf181cb0b3de5a33"


def eval_node_title(nid: int) -> str:
    return f"{SHARED_TEXT}·{EVAL_SUFFIX[nid - 1]}"


def eval_fingerprint() -> str:
    payload = {
        "per_tier": EVAL_QUERY_PER_TIER,
        "queries": list(EVAL_QUERIES),
        "titles": [eval_node_title(n) for n in ALL_NODES],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _eval_tie(nid: int, query: str) -> str:
    raw = f"{query}\x00{eval_node_title(nid)}\x00".encode("utf-8")
    return hashlib.blake2b(raw, digest_size=8).hexdigest()


def eval_rank(tau: dict, query: str = None) -> tuple:
    """内容相似度全等时的检索排序：信息素降序，同分按「查询×节点」内容指纹。

    生产检索在同分时由蚂蚁抽样决定先后；这里用查询相关的指纹破平局，
    作用等价但可复现——不同查询得到不同的基线排序，正是我们要的对照。
    """
    q = EVAL_QUERIES[0] if query is None else query
    return tuple(sorted(ALL_NODES,
                        key=lambda n: (-round(float(tau[n]), 12), _eval_tie(n, q))))


def eval_snapshot(tau: dict, k: int = 5, query: str = None) -> dict:
    order = eval_rank(tau, query)
    top5 = order[:k]
    counts = {"high": 0, "mid": 0, "low": 0, "noise": 0}
    for nid in top5:
        counts[tier_of(nid)] += 1
    return {"top1": order[0], "top1_tier": tier_of(order[0]),
            "top5": list(top5), "top5_tiers": counts,
            "top1_high": order[0] in CORE["high"]}


def eval_metrics(tau: dict) -> dict:
    """冻结评价集上的四个指标：60 条查询逐条排序后汇总。"""
    top1_high = top1_low = 0
    recall = []
    comp1 = {"high": 0, "mid": 0, "low": 0, "noise": 0}
    comp5 = {"high": 0, "mid": 0, "low": 0, "noise": 0}
    for q in EVAL_QUERIES:
        snap = eval_snapshot(tau, query=q)
        t1 = snap["top1_tier"]
        top1_high += 1 if t1 == "high" else 0
        top1_low += 1 if t1 == "low" else 0
        comp1[t1] += 1
        for t, c in snap["top5_tiers"].items():
            comp5[t] += c
        recall.append(snap["top5_tiers"]["high"] / float(len(CORE["high"])))
    n = float(len(EVAL_QUERIES))
    return {
        "queries": int(len(EVAL_QUERIES)),
        "top1_high_rate": top1_high / n,
        "top5_high_recall": statistics.fmean(recall),
        "top1_low_rate": top1_low / n,
        "top1_composition": comp1,
        "top5_composition": comp5,
    }


def core_rank(tau: dict, query: str = None) -> list:
    """九个档位节点内部的排序，不含搭便车/失败源。"""
    core = set(ALL_NODES) - {RIDER, FAILSRC}
    return [n for n in eval_rank(tau, query) if n in core]


def eval_rig_equivalence(samples=(None, "learned")) -> dict:
    """评价装置 vs 真实 Engine.route：同一组信息素下 top-k 是否对得上。

    真实检索的排序由 0.5*蚂蚁票 + 0.5*相似度 决定，相似度全等时票数才是变量；
    本函数只证明「按信息素排序」这个廉价代理与真实检索同向，不声称逐位相同。
    """
    out = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        db = Store(Path(d) / "eval.db")
        for nid in ALL_NODES:
            db.add_node(eval_node_title(nid), "", body=SHARED_TEXT)
        rng = random.Random(20261112)
        taus = {}
        for tag in samples:
            if tag is None:
                taus["init"] = {n: TAU_INIT for n in ALL_NODES}
            else:
                taus[str(tag)] = {n: TAU_INIT + (1.2 if n in CORE["high"] else
                                                0.6 if n in CORE["mid"] else 0.0)
                                  + rng.random() * 0.05 for n in ALL_NODES}
        for tag, tau in taus.items():
            for nid, v in tau.items():
                db.set_pheromone(nid, v, touch=False)
            eng = Engine(db, seed=7)
            res = eng.route(EVAL_QUERIES[0], k=5)
            prod = [n["id"] for n in res.nodes]
            mine = list(eval_snapshot(tau)["top5"])
            out.append({"tau": tag, "prod_top1": prod[0] if prod else None,
                        "eval_top1": mine[0],
                        "top1_match": bool(prod) and prod[0] == mine[0],
                        "top1_tier_match": bool(prod) and tier_of(prod[0]) == tier_of(mine[0]),
                        "prod_top5": prod, "eval_top5": mine})
        db.conn.close()
    return {"samples": out,
            "top1_match_all": all(s["top1_match"] for s in out),
            "top1_tier_match_all": all(s["top1_tier_match"] for s in out)}


# ------------------------------------------------------------------ 翻译层

def pos_weight(pos: int, n: int) -> float:
    return 1.0 - 0.5 * (float(pos) / float(max(n, 1)))


def translate(credits):
    """生产 record_feedback 的信用 -> 信息素增量。

    credits 为 None 表示这条 run 不学习（no_learning / used_ids 缺失）。
    credits 里没有的节点走"未采用"惩罚，与生产 used_ids=[] 的语义一致。
    """
    def delta(nid: int, pos: int, n: int, s: float) -> float:
        w = pos_weight(pos, n)
        half = 0.5 * w
        if nid in credits:
            c = float(credits[nid])
            if c > half:
                return ETA * 2.0 * (c - half)
            if c < half:
                return -ETA * NEG * (half - c)
            return 0.0
        return -ETA * 0.2 * w * abs(2.0 * s - 1.0)
    return delta


def apply_run(tau: dict, edges: dict, run: dict, credits,
              counters: dict = None, updates: dict = None) -> list:
    """把一条 run 落到 tau/edges 上，返回 [(node_id, delta)]。

    counters/updates 只用于与真实引擎逐项比对：生产对路径上每个节点都调一次
    set_pheromone，所以每个节点每条 run 记一次更新；reward/ok/bad 只给被采用的节点。
    """
    if credits is None:
        return []
    s = cas.OUTCOME_SCORE[run["outcome"]]
    path = run["path"]
    n = len(path)
    used = set(run["used_ids"] or [])
    delta = translate(credits)
    out = []
    for pos, nid in enumerate(path):
        d = delta(nid, pos, n, s)
        tau[nid] = min(max(tau[nid] + d, TAU_MIN), TAU_MAX)
        out.append((nid, d))
        if updates is not None:
            updates[nid] = updates.get(nid, 0) + 1
        if counters is not None and nid in used:
            c = counters.setdefault(nid, [0.0, 0, 0])
            c[0] += s
            if s > 0.5:
                c[1] += 1
            elif s < 0.5:
                c[2] += 1
    for a, b in zip(path, path[1:]):
        if s > 0.5:
            dd = 2.0 * s - 1.0
        elif s < 0.5:
            dd = -(0.5 - s)
        else:
            dd = 0.0
        if dd:
            key = (a, b)
            edges[key] = max(0.0, edges.get(key, 0.0) + dd)
    return out


# ------------------------------------------------------------------ 六个策略

def credit_no_learning(run, stats):
    return None


def credit_current_prod(run, stats):
    """生产语义：被采用的节点拿 s*pos_w；未采用节点走自由搭车惩罚。

    used_ids 为空时生产整条不更新权重（只记 no_used_signal 事件），
    所以这里必须返回 None——返回 {} 会让仿真器给路径上每个节点补惩罚。
    """
    used = run["used_ids"]
    if not used:
        return None
    s = cas.OUTCOME_SCORE.get(run["outcome"])
    if s is None:
        return None
    n = len(run["path"])
    used_set = set(used)
    out = {}
    for pos, nid in enumerate(run["path"]):
        if nid in used_set:
            out[nid] = s * pos_weight(pos, n)
    return out


def credit_from_assigner(name, run, stats):
    inp = to_input(run)
    params = {}
    if name in ("path_model", "beta_binomial"):
        params["_stats"] = stats
    if name == "path_model":
        params.setdefault("m", 2.0)
        params.setdefault("q0", 0.5)
    if name == "beta_binomial":
        params.setdefault("a0", 1.0)
        params.setdefault("b0", 1.0)
    res = cas.ASSIGNERS[name](inp, params)
    if res.status in ("excluded_unknown", "no_attribution"):
        return None
    return dict(res.credits)


def update_stats(stats: dict, run: dict) -> None:
    """online 统计：只用已经发生过的 run，不看未来。"""
    used = run["used_ids"]
    if not used:
        return
    s = cas.OUTCOME_SCORE.get(run["outcome"])
    if s is None:
        return
    for nid in set(used):
        st = stats.setdefault(nid, {"seen": 0, "used": 0, "succ": 0, "fail": 0})
        st["seen"] += 1
        st["used"] += 1
        if s > 0.5:
            st["succ"] += 1
        elif s < 0.5:
            st["fail"] += 1


def credit_detail(method: str, run: dict, stats: dict) -> tuple:
    """返回 (credits, status, note)。credits=None 表示这条 run 不学习。"""
    if run.get("outcome") == "unknown":
        return None, "excluded_unknown", "unknown 结果被排除，不学习"
    if run.get("used_ids") is None:
        return None, "excluded_missing_used", "used_ids 缺失，不猜，整条不学"
    if method == "no_learning":
        return None, "no_learning", "基线不学习"
    if method == "current_prod":
        c = credit_current_prod(run, stats)
        if c is None:
            return None, "no_used_signal", "used_ids 缺失或为空，生产只记事件"
        return c, "credited", ""
    inp = to_input(run)
    params = {}
    if method in ("path_model", "beta_binomial"):
        params["_stats"] = stats
    if method == "path_model":
        params.setdefault("m", 2.0)
        params.setdefault("q0", 0.5)
    if method == "beta_binomial":
        params.setdefault("a0", 1.0)
        params.setdefault("b0", 1.0)
    res = cas.ASSIGNERS[method](inp, params)
    note = getattr(res, "note", "") or ""
    if res.status in ("excluded_unknown", "no_attribution"):
        return None, res.status, note
    return dict(res.credits), res.status, note


def simulate(method: str, runs: list) -> dict:
    tau = {nid: TAU_INIT for nid in ALL_NODES}
    edges = {}
    stats = {}
    per_run = []
    for run in runs:
        before = eval_snapshot(tau)
        credits, status, note = credit_detail(method, run, stats)
        deltas = apply_run(tau, edges, run, credits)
        after = eval_snapshot(tau)
        per_run.append({"run": run, "credits": credits, "deltas": deltas,
                        "status": status, "note": note,
                        "eval_before": before, "eval_after": after})
        update_stats(stats, run)
    return {"tau": dict(tau), "edges": dict(edges), "per_run": per_run,
            "eval": eval_metrics(tau)}


def tier_median(tau: dict, tier: str) -> float:
    return statistics.median(tau[n] for n in CORE[tier])


def error_events(per_run: list) -> dict:
    """错误强化：真值为低档/失败源的节点拿到正增量。"""
    rider = failsrc = lowtier = failed_step_pos = 0
    for item in per_run:
        run = item["run"]
        for nid, d in item["deltas"]:
            if d <= 0:
                continue
            if nid == RIDER:
                rider += 1
            elif nid == FAILSRC:
                failsrc += 1
            elif nid in CORE["low"]:
                lowtier += 1
        if run["outcome"] == "failed":
            for nid, d in item["deltas"]:
                if d > 0:
                    failed_step_pos += 1
    return {"rider": rider, "failsrc": failsrc, "lowtier": lowtier,
            "failed_run_positive": failed_step_pos,
            "total": rider + failsrc + lowtier}


# ------------------------------------------------------------------ 判据

# 与任务卡第六节「预先固定的主判据」逐条对应；跑前固定，跑后不改。
GAP_MIN = 0.10          # P2：high - low 平均差门槛，项目工程门槛，不是论文常数
BOOTSTRAP_ITERS = 2000  # P3：配对 bootstrap 重采样次数
BOOTSTRAP_ALPHA = 0.05  # P3：95% 区间
BOOTSTRAP_SEED = 20261112
GAP_SPREAD_MAX = 0.30   # 辅助指标：跨 seed 的 gap 极差上限（不参与判定）
MID_SPREAD_MAX = 0.10   # 辅助指标：跨 seed 的 mid 中位极差上限（不参与判定）


def experiment_criteria() -> dict:
    """五项主判据，跑之前固定，跑完只读不算。"""
    return {
        "P1_monotonic": "三档中位信息素严格满足 high > mid > low（每个方法 × 每个 seed）",
        "P2_gap": f"high - low 的平均差至少 {GAP_MIN}（项目工程门槛）",
        "P3_bootstrap": (f"配对 bootstrap 95% 区间下界 > 0"
                         f"（{BOOTSTRAP_ITERS} 次重采样，逐批 high-low 配对）"),
        "P4_direction": "三个固定种子的方向一致（每个 seed 的 gap > 0 且符号相同）",
        "P5_no_error_reinforce": ("相对 no_learning 错误强化不增加：搭便车节点正增量 = 0、"
                                  "失败源正增量 = 0、低档节点正增量 = 0"
                                  "（全部 {seeds}x{reps} 条 run 合计）"),
    }


def paired_bootstrap_lower(batches: list, method: str) -> float:
    """同一批 run 内 high 与 low 天然配对，对逐批差值重采样，取 95% 区间下界。"""
    diffs = [b["tiers"]["high"] - b["tiers"]["low"]
             for b in batches if b["method"] == method]
    if not diffs:
        return 0.0
    rng = random.Random(BOOTSTRAP_SEED)
    n = len(diffs)
    means = sorted(sum(diffs[rng.randrange(n)] for _ in range(n)) / n
                   for _ in range(BOOTSTRAP_ITERS))
    return means[int(BOOTSTRAP_ALPHA / 2 * BOOTSTRAP_ITERS)]


def summarize(batches: list) -> dict:
    """把逐批结果按 方法 -> seed 汇总：各档中位数的均值 + 错误强化合计。"""
    grouped = {}
    for b in batches:
        grouped.setdefault(b["method"], {}).setdefault(b["seed"], []).append(b)
    out = {}
    for method, per_seed in grouped.items():
        seed_stats = {}
        for seed, items in sorted(per_seed.items()):
            meds = {t: statistics.fmean(i["tiers"][t] for i in items) for t in TIERS}
            errs = {"rider": 0, "failsrc": 0, "lowtier": 0, "total": 0}
            for i in items:
                for k in errs:
                    errs[k] += i["errors"][k]
            seed_stats[str(seed)] = {
                "tiers": {t: round(meds[t], 6) for t in TIERS},
                "gap": round(meds["high"] - meds["low"], 6),
                "errors": errs,
                "reps": len(items),
            }
        out[method] = seed_stats
    return out



def evaluate(summary: dict, batches: list) -> dict:
    """按任务卡第六节五项判据逐条判定。只读 summary/batches，不改任何数据。"""
    base = summary.get(BASELINE, {})
    base_flat = bool(base)
    base_detail = {}
    for seed, s in base.items():
        vals = list(s["tiers"].values())
        spread = max(vals) - min(vals)
        base_detail[seed] = round(spread, 9)
        if spread >= 1e-12:
            base_flat = False

    per_method = {}
    for method, seeds in summary.items():
        if method == BASELINE:
            continue
        tiers = {seed: s["tiers"] for seed, s in seeds.items()}
        gaps = [s["gap"] for s in seeds.values()]
        mids = [s["tiers"]["mid"] for s in seeds.values()]
        mono = all(t["high"] > t["mid"] > t["low"] for t in tiers.values())
        gap_mean = statistics.fmean(gaps)
        gap_ok = gap_mean >= GAP_MIN
        boot_low = paired_bootstrap_lower(batches, method)
        boot_ok = boot_low > 0
        signs = {1 if g > 0 else -1 if g < 0 else 0 for g in gaps}
        direction_ok = len(signs) == 1 and 0 not in signs
        errs = {"rider": 0, "failsrc": 0, "lowtier": 0}
        for s in seeds.values():
            for k in errs:
                errs[k] += s["errors"][k]
        no_err = errs["rider"] == 0 and errs["failsrc"] == 0 and errs["lowtier"] == 0
        per_method[method] = {
            "P1_monotonic": mono,
            "P2_gap": gap_ok,
            "P3_bootstrap": boot_ok,
            "P4_direction": direction_ok,
            "P5_no_error_reinforce": no_err,
            "gap_mean": round(gap_mean, 6),
            "gap_min": round(min(gaps), 6),
            "gap_spread": round(max(gaps) - min(gaps), 6),
            "mid_spread": round(max(mids) - min(mids), 6),
            "bootstrap_lower": round(boot_low, 6),
            "errors": errs,
            "pass": mono and gap_ok and boot_ok and direction_ok and no_err,
        }

    passed = [m for m, v in per_method.items() if v["pass"]]
    return {
        "criteria": experiment_criteria(),
        "control": {"pass": base_flat, "tier_spread_by_seed": base_detail},
        "per_method": per_method,
        "methods_passing": passed,
        "verdict": ("实验有效：基线未分离，方法 " + "、".join(passed) + " 同时满足 P1-P5")
                   if base_flat and passed else
                   ("实验无效：基线自己就分离了，世界或度量有偏" if not base_flat else
                    "实验有效但无方法同时满足 P1-P5"),
    }


# ------------------------------------------------------------------ 等价性

def _fixture_db(dest: Path) -> Path:
    """从冻结快照复制一份库，只清业务表行，保留 11 表 schema 与 feedback_snapshots 表本身。"""
    if not FREEZE_DB.exists():
        raise FileNotFoundError(f"冻结快照不存在：{FREEZE_DB}")
    shutil.copy2(FREEZE_DB, dest)
    for suffix in ("-wal", "-shm"):
        side = Path(str(dest) + suffix)
        if side.exists():
            side.unlink()
    conn = sqlite3.connect(str(dest))
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name NOT LIKE 'sqlite_%'").fetchall()]
        for t in tables:
            conn.execute(f'DELETE FROM "{t}"')
        has_seq = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table'"
            " AND name='sqlite_sequence'").fetchone()
        if has_seq:
            conn.execute("DELETE FROM sqlite_sequence")
        conn.commit()
    finally:
        conn.close()
    return dest


def equivalence_check(seed: int = 0, rep: int = 0) -> dict:
    """仿真器 vs 真实 record_feedback 逐项比对：信息素、改写次数、边权、检索排序。"""
    runs = build_runs(seed, rep)
    probe = SHARED_TEXT
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        real = Store(_fixture_db(Path(d) / "real.db"))
        for nid in ALL_NODES:
            real.add_node(f"节点{nid}", SHARED_TEXT, body=SHARED_TEXT)
        eng = Engine(real, seed=7)
        prod_changes = {n: 0 for n in ALL_NODES}
        eligible = [r for r in runs
                    if r["used_ids"] and r["outcome"] in cas.OUTCOME_SCORE]
        for run in eligible:
            rid = real.log_run(probe, list(run["path"]), [], len(ALL_NODES), 0.25, False)
            validation = VALIDATION_BY_OUTCOME[run["outcome"]]
            error = "" if run["outcome"] == "success" else f"F2-03 fixture outcome={run['outcome']}"
            real.add_run_step(rid, 1, node_ids=[run["core"]],
                              validation=validation, error=error)
            real.set_run_outcome(rid, run["outcome"], "fact")
            before = {n: real.get_node(n)["pheromone"] for n in run["path"]}
            eng.record_feedback(rid, cas.OUTCOME_SCORE[run["outcome"]],
                                used_ids=list(run["used_ids"]))
            for n in run["path"]:
                if abs(real.get_node(n)["pheromone"] - before[n]) > 1e-12:
                    prod_changes[n] += 1

        tau = {n: TAU_INIT for n in ALL_NODES}
        edges = {}
        stats = {}
        sim_changes = {n: 0 for n in ALL_NODES}
        for run in eligible:
            credits = credit_current_prod(run, stats)
            before = dict(tau)
            apply_run(tau, edges, run, credits)
            for n in run["path"]:
                if abs(tau[n] - before[n]) > 1e-12:
                    sim_changes[n] += 1
            update_stats(stats, run)

        sim = Store(Path(d) / "sim.db")
        for nid in ALL_NODES:
            sim.add_node(f"节点{nid}", SHARED_TEXT, body=SHARED_TEXT)
        for nid, v in tau.items():
            sim.set_pheromone(nid, v, touch=False)
        for (a, b), w in edges.items():
            if w > 0:
                sim.bump_edge(a, b, w)

        r1 = Engine(real, seed=7).route(probe, k=5)
        r2 = Engine(sim, seed=7).route(probe, k=5)

        prod_tau = {n: real.get_node(n)["pheromone"] for n in ALL_NODES}
        prod_edges = real.edge_map(list(ALL_NODES))
        keys = set(prod_edges) | set(edges)

        tau_diff = max(abs(prod_tau[n] - tau[n]) for n in ALL_NODES)
        edge_diff = max([abs(prod_edges.get(k, 0.0) - edges.get(k, 0.0))
                         for k in keys] or [0.0])
        ids1 = [n["id"] for n in r1.nodes]
        ids2 = [n["id"] for n in r2.nodes]
        score_diff = (max([abs(a - b) for a, b in zip(r1.scores, r2.scores)] or [0.0])
                      if ids1 == ids2 else None)
        changes_match = all(prod_changes[n] == sim_changes[n] for n in ALL_NODES)
        passed = (tau_diff < 1e-9 and edge_diff < 1e-9 and changes_match
                  and ids1 == ids2 and (score_diff is not None and score_diff < 1e-9))
        real.conn.close()
        sim.conn.close()
        return {
            "seed": seed, "rep": rep, "runs": len(runs),
            "passed": passed,
            "tau_max_diff": tau_diff,
            "edge_max_diff": edge_diff,
            "changes_match": changes_match,
            "prod_changes": prod_changes,
            "sim_changes": sim_changes,
            "prod_order": ids1,
            "sim_order": ids2,
            "score_max_diff": score_diff,
            "prod_tau": {n: round(v, 9) for n, v in prod_tau.items()},
            "sim_tau": {n: round(v, 9) for n, v in tau.items()},
        }


# ------------------------------------------------------------------ 三世界驱动

BOOT_ITERS = 2000
BOOT_CONF = 0.95
PRIMARY = "heldout_top1_high_gain"


def wrong_reinforcement(per_run: list) -> dict:
    """低档节点或纯噪声源（搭便车/失败源）拿到正增量，计一次错误强化。"""
    noise = {RIDER, FAILSRC}
    low = set(CORE["low"])
    out = {"lowtier": 0, "rider": 0, "failsrc": 0, "total": 0}
    for item in per_run:
        for nid, d in item["deltas"]:
            if d <= 0:
                continue
            if nid == RIDER:
                out["rider"] += 1
            elif nid == FAILSRC:
                out["failsrc"] += 1
            elif nid in low:
                out["lowtier"] += 1
            else:
                continue
            out["total"] += 1
    return out


def evidence_lines(world, method, seed, rep, per_run) -> list:
    """逐 run 证据：路径、采用、结果、信用、增量、状态、评价前后。"""
    lines = []
    for item in per_run:
        run = item["run"]
        lines.append({
            "world": world, "method": method, "seed": seed, "rep": rep,
            "run_id": run["run_id"], "tier": run["tier"],
            "path": list(run["path"]), "used_ids": run["used_ids"],
            "true_used": run.get("true_used"),
            "outcome": run["outcome"], "status": item["status"],
            "note": item["note"],
            "credits": ({str(k): round(float(v), 6) for k, v in item["credits"].items()}
                        if item["credits"] else None),
            "deltas": [[int(n), round(float(d), 6)] for n, d in item["deltas"]],
            "eval_before": {"top1": item["eval_before"]["top1"],
                            "top1_tier": item["eval_before"]["top1_tier"],
                            "top5_tiers": item["eval_before"]["top5_tiers"]},
            "eval_after": {"top1": item["eval_after"]["top1"],
                           "top1_tier": item["eval_after"]["top1_tier"],
                           "top5_tiers": item["eval_after"]["top5_tiers"]},
        })
    return lines


def run_world(world, methods, seeds, repeats, sink=None) -> list:
    batches = []
    for method in methods:
        for seed in seeds:
            for rep in range(repeats):
                runs = build_runs(seed, rep, world)
                sim = simulate(method, runs)
                batches.append({
                    "world": world, "method": method, "seed": seed, "rep": rep,
                    "eval": sim["eval"],
                    "tiers": {t: tier_median(sim["tau"], t) for t in TIERS},
                    "errors": error_events(sim["per_run"]),
                    "wrong": wrong_reinforcement(sim["per_run"]),
                    "conflicts": sum(1 for r in runs if r.get("conflict")),
                })
                if sink is not None:
                    for line in evidence_lines(world, method, seed, rep, sim["per_run"]):
                        sink.write(json.dumps(line, ensure_ascii=False) + "\n")
    return batches


def _boot_lower(values: list, rng: random.Random) -> tuple:
    n = len(values)
    if n == 0:
        return 0.0, 0.0
    boots = []
    for _ in range(BOOT_ITERS):
        total = 0.0
        for _k in range(n):
            total += values[rng.randrange(n)]
        boots.append(total / n)
    boots.sort()
    lo = boots[int((1.0 - BOOT_CONF) / 2.0 * BOOT_ITERS)]
    hi = boots[min(BOOT_ITERS - 1, int((1.0 + BOOT_CONF) / 2.0 * BOOT_ITERS))]
    return lo, hi


def world_summary(batches: list, world: str = None, baseline: str = BASELINE) -> dict:
    """逐方法汇总：评价集指标、相对基线的配对增益与 bootstrap 下界、三档信息素间距。"""
    by_method = {}
    for b in batches:
        by_method.setdefault(b["method"], []).append(b)
    base = {(b["seed"], b["rep"]): b["eval"] for b in batches if b["method"] == baseline}
    rng = random.Random(20_261_112)
    out = {"world": world, "baseline": baseline, "methods": {}}
    for method, bs in by_method.items():
        gains = [b["eval"]["top1_high_rate"] - base[(b["seed"], b["rep"])]["top1_high_rate"]
                 for b in bs]
        lo, hi = _boot_lower(gains, rng)
        seeds = {}
        for b in bs:
            s = seeds.setdefault(str(b["seed"]), [])
            s.append(b["eval"]["top1_high_rate"] - base[(b["seed"], b["rep"])]["top1_high_rate"])
        comp1 = {"high": 0, "mid": 0, "low": 0, "noise": 0}
        comp5 = {"high": 0, "mid": 0, "low": 0, "noise": 0}
        for b in bs:
            for t, c in b["eval"]["top1_composition"].items():
                comp1[t] += c
            for t, c in b["eval"]["top5_composition"].items():
                comp5[t] += c
        gaps = [b["tiers"]["high"] - b["tiers"]["low"] for b in bs]
        out["methods"][method] = {
            "top1_high_rate": statistics.fmean(b["eval"]["top1_high_rate"] for b in bs),
            "top5_high_recall": statistics.fmean(b["eval"]["top5_high_recall"] for b in bs),
            "top1_low_rate": statistics.fmean(b["eval"]["top1_low_rate"] for b in bs),
            "gain": statistics.fmean(gains),
            "gain_ci_lower": lo,
            "gain_ci_upper": hi,
            "seed_gains": {k: statistics.fmean(v) for k, v in sorted(seeds.items())},
            "seeds_all_positive": all(statistics.fmean(v) > 0 for v in seeds.values()),
            "wrong_reinforcement": {k: sum(b["wrong"][k] for b in bs)
                                    for k in ("lowtier", "rider", "failsrc", "total")},
            "pheromone_gap_mean": statistics.fmean(gaps),
            "pheromone_gap_min": min(gaps),
            "conflicts_total": sum(b["conflicts"] for b in bs),
            "tier_median_mean": {t: statistics.fmean(b["tiers"][t] for b in bs) for t in TIERS},
            "top1_composition": comp1,
            "top5_composition": comp5,
            "batches": len(bs),
        }
    return out


def baseline_metrics() -> dict:
    """学习前的评价集组成（tau 全为初值），作为「学习前后」的前一半。"""
    return eval_metrics({n: TAU_INIT for n in ALL_NODES})


def decide(worlds: dict) -> dict:
    """按协议决策表判定：先排世界级证伪，再看候选个数。"""
    learning = [m for m in METHODS if m != BASELINE]
    checks = []

    null = worlds["null"]["summary"]["methods"]
    null_gap = max(abs(null[m]["pheromone_gap_mean"]) for m in learning)
    null_gain_ci = max((null[m]["gain"] for m in learning), default=0.0)
    null_gain_lo = max((null[m]["gain_ci_lower"] for m in learning), default=0.0)
    f1 = null_gap >= 0.10 or (null_gain_ci > 0 and null_gain_lo > 0)
    checks.append({"id": "F1", "world": "null", "hit": bool(f1),
                   "detail": f"空世界高-低档信息素间距最大 {null_gap:.4f}（门槛 0.10）；"
                             f"评价增益最大 {null_gain_ci:.4f}，下界 {null_gain_lo:.4f}"})

    ov = worlds["overlap"]["summary"]["methods"]
    any_positive = any(ov[m]["gain"] > 0 for m in learning)
    checks.append({"id": "F2", "world": "overlap", "hit": not any_positive,
                   "detail": "重叠世界没有任何方法取得正增益" if not any_positive
                             else "重叠世界存在正增益方法"})

    rates = [ov[m]["top1_high_rate"] for m in learning]
    identical = max(rates) - min(rates) < 1e-12
    checks.append({"id": "F3", "world": "overlap", "hit": bool(identical),
                   "detail": f"各方法 top1_high_rate 极差 {max(rates) - min(rates):.12g}"})

    ez = worlds["easy"]["summary"]["methods"]
    ez_bad = [m for m in learning if ez[m]["pheromone_gap_mean"] < 0.10]
    checks.append({"id": "F4", "world": "easy", "hit": bool(ez_bad),
                   "detail": ("易世界信息素间距不足 0.10：" + "、".join(ez_bad)) if ez_bad
                             else f"易世界各方法间距最小 {min(ez[m]['pheromone_gap_mean'] for m in learning):.4f}"})

    seed_rev = [m for m in learning
                if ov[m]["gain"] > 0 and any(v < 0 for v in ov[m]["seed_gains"].values())]
    checks.append({"id": "F5", "world": "overlap", "hit": bool(seed_rev),
                   "detail": ("种子方向反转：" + "、".join(seed_rev)) if seed_rev
                             else "三种子方向未反转"})

    wrong = {m: ov[m]["wrong_reinforcement"]["total"] for m in learning}
    checks.append({"id": "F6", "world": "overlap", "hit": any(v > 0 for v in wrong.values()),
                   "detail": "；".join(f"{m}={wrong[m]}" for m in learning)})

    candidates = [m for m in learning
                  if ov[m]["gain"] > 0 and ov[m]["gain_ci_lower"] > 0
                  and ov[m]["seeds_all_positive"]
                  and ov[m]["wrong_reinforcement"]["total"] == 0]
    invalid = any(c["hit"] for c in checks if c["id"] in ("F1", "F4"))
    if invalid:
        verdict = "实验无效，不推进合同"
    elif not any_positive:
        verdict = "没有任何方法证明学习收益，不推进合同"
    elif not candidates:
        verdict = "无法决定，不推进合同"
    elif len(candidates) == 1:
        verdict = f"报告唯一候选 {candidates[0]}；仍不得直接接生产"
    else:
        verdict = "无法选出唯一候选，不推进合同"
    return {"primary_endpoint": PRIMARY, "checks": checks, "candidates": candidates,
            "verdict": verdict,
            "note": "纠偏后复跑，不是严格盲测；协议 prior_results_seen=true"}


# ------------------------------------------------------------------ 主流程

def run_study(seeds=SEEDS, repeats=REPEATS, worlds=WORLDS, evidence_path=None,
              step_mode: str = "tier") -> dict:
    global STEP_MODE
    prev_mode = STEP_MODE
    STEP_MODE = step_mode
    sink = None
    gz = None
    if evidence_path is not None:
        gz = gzip.open(str(evidence_path), "wt", encoding="utf-8")
        sink = gz
    try:
        per_world = {}
        for world in worlds:
            batches = run_world(world, METHODS, seeds, repeats, sink=sink)
            per_world[world] = {
                "batches": batches,
                "summary": world_summary(batches, world=world),
            }
    finally:
        if gz is not None:
            gz.close()
        STEP_MODE = prev_mode

    settlement = decide(per_world)
    primary = per_world[PRIMARY_WORLD]["batches"]
    summary = summarize(primary)
    result = {
        "protocol": {"id": "P3-02B-v1", "sha256": PROTOCOL_SHA256,
                     "eval_fingerprint": EVAL_FINGERPRINT,
                     "confirmatory_blind_test": False,
                     "label": "纠偏后复跑（非严格盲测）"},
        "worlds": {w: {"summary": per_world[w]["summary"],
                       "node_quality": WORLD_SPEC[w]["quality"],
                       "formula": WORLD_SPEC[w]["formula"]} for w in worlds},
        "primary_world": PRIMARY_WORLD,
        "primary": per_world[PRIMARY_WORLD]["summary"],
        "eval_before": baseline_metrics(),
        "decision": settlement,
        "equivalence": equivalence_check(),
        "criteria": experiment_criteria(),
        "summary": summary,
        "evaluation": evaluate(summary, primary),
        "meta": {
            "seeds": list(seeds), "repeats": repeats, "worlds": list(worlds),
            "methods": list(METHODS), "per_tier": PER_TIER,
            "adopt_p": ADOPT_WORLD, "outcome": OUTCOME,
            "rates": {"unknown": UNKNOWN_RATE, "missing_used": MISSING_USED_RATE,
                      "empty_used": EMPTY_USED_RATE, "decoy_used": DECOY_USED_P},
            "eval_queries": len(EVAL_QUERIES), "eval_per_tier": EVAL_QUERY_PER_TIER,
            "params": {"eta": ETA, "neg_factor": NEG, "tau_init": TAU_INIT},
        },
        "batches": primary,
    }
    if evidence_path is not None:
        raw = Path(evidence_path).read_bytes()
        with gzip.open(str(evidence_path), "rt", encoding="utf-8") as f:
            count = sum(1 for _ in f)
        result["evidence"] = {"path": str(evidence_path),
                              "sha256": hashlib.sha256(raw).hexdigest(),
                              "bytes": len(raw), "lines": count}
    return result


def render_md(result: dict) -> str:
    meta = result["meta"]
    dec = result["decision"]
    out = ["# P3-02B 三世界纠偏复跑（离线仿真）", ""]
    out.append("> **性质：纠偏后复跑，不是严格盲测。** 协议 prior_results_seen=true，"
               "本报告不宣称严格盲测，也不据此推进合同。")
    out.append("")
    out.append(f"- 协议：{result['protocol']['id']}，SHA-256 `{result['protocol']['sha256']}`")
    out.append(f"- 评价集指纹：`{result['protocol']['eval_fingerprint']}`"
               f"（{meta['eval_queries']} 条查询，{meta['eval_per_tier']} 条/档）")
    out.append(f"- 预算：{len(meta['seeds'])} seed × {meta['repeats']} 次重复 × "
               f"{meta['per_tier'] * 3} 条 run/批；方法 {len(meta['methods'])} 个")
    out.append("")
    out.append("## 一、世界参数")
    out.append("")
    out.append("| 世界 | high | mid | low | 结果公式 |")
    out.append("|---|---|---|---|---|")
    for w in meta["worlds"]:
        q = result["worlds"][w]["node_quality"]
        out.append(f"| {w} | {q['high']} | {q['mid']} | {q['low']} | "
                   f"{result['worlds'][w]['formula']} |")
    out.append("")
    out.append("## 二、独立评价集指标（每格为 300 批均值；基线 = no_learning）")
    for w in meta["worlds"]:
        out.append("")
        out.append(f"### {w} 世界{'（主实验）' if w == PRIMARY_WORLD else '（只做健全性检查）'}")
        out.append("")
        out.append("| 方法 | top1_high | 增益 | 95% 下界 | top5_high_recall | top1_low | "
                   "错误强化(low/rider/failsrc) | gap 均值 |")
        out.append("|---|---|---|---|---|---|---|---|")
        for m, v in result["worlds"][w]["summary"]["methods"].items():
            wr = v["wrong_reinforcement"]
            out.append(f"| {m} | {v['top1_high_rate']:.4f} | {v['gain']:+.4f} | "
                       f"{v['gain_ci_lower']:+.4f} | {v['top5_high_recall']:.4f} | "
                       f"{v['top1_low_rate']:.4f} | "
                       f"{wr['lowtier']}/{wr['rider']}/{wr['failsrc']} | "
                       f"{v['pheromone_gap_mean']:.4f} |")
    out.append("")
    out.append("## 三、Top-1 / Top-5 三档组成（重叠世界，60 条查询 × 300 批）")
    out.append("")
    before = result["eval_before"]
    out.append("| 时点 | Top-1 high | Top-1 mid | Top-1 low | Top-5 high | Top-5 mid | Top-5 low | Top-5 noise |")
    out.append("|---|---|---|---|---|---|---|---|")
    c1, c5 = before["top1_composition"], before["top5_composition"]
    out.append(f"| 学习前（基线） | {c1['high']} | {c1['mid']} | {c1['low']} | "
               f"{c5['high']} | {c5['mid']} | {c5['low']} | {c5['noise']} |")
    for m, v in result["primary"]["methods"].items():
        c1, c5 = v["top1_composition"], v["top5_composition"]
        out.append(f"| 学习后 {m} | {c1['high']} | {c1['mid']} | {c1['low']} | "
                   f"{c5['high']} | {c5['mid']} | {c5['low']} | {c5['noise']} |")
    out.append("")
    out.append("## 四、判定漏斗")
    out.append("")
    out.append("| 编号 | 世界 | 命中 | 依据 |")
    out.append("|---|---|---|---|")
    for c in dec["checks"]:
        out.append(f"| {c['id']} | {c['world']} | {'是' if c['hit'] else '否'} | {c['detail']} |")
    out.append("")
    out.append(f"- 候选方法：{'、'.join(dec['candidates']) if dec['candidates'] else '无'}")
    out.append(f"- **结论：{dec['verdict']}**")
    out.append(f"- {dec['note']}")
    out.append("")
    if "evidence" in result:
        e = result["evidence"]
        out.append("## 五、逐 run 证据")
        out.append("")
        out.append(f"- 文件：`{e['path']}`（gzip JSONL）")
        out.append(f"- 行数：{e['lines']}；字节：{e['bytes']}；SHA-256：`{e['sha256']}`")
        out.append("")
    out.append("## 六、仿真器 vs 生产等价性（辅助）")
    out.append("")
    eq = result["equivalence"]
    out.append(f"- 结论：{'通过' if eq['passed'] else '未通过'}；"
               f"信息素最大差 {eq['tau_max_diff']:.3g}；边权最大差 {eq['edge_max_diff']:.3g}")
    out.append("")
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="P3-02B 三世界纠偏复跑（离线仿真）")
    ap.add_argument("--outdir-json", default=str(ROOT / "05_运行数据"))
    ap.add_argument("--outdir-md", default=str(ROOT / "04_证据"))
    ap.add_argument("--step-modes", default="tier,outcome")
    ap.add_argument("--repeats", type=int, default=REPEATS)
    ap.add_argument("--seeds", default=",".join(str(s) for s in SEEDS))
    ap.add_argument("--no-write", action="store_true")
    args = ap.parse_args(argv)

    seeds = tuple(int(x) for x in args.seeds.split(",") if x.strip())
    modes = [m.strip() for m in args.step_modes.split(",") if m.strip()]
    jd, md_dir = Path(args.outdir_json), Path(args.outdir_md)
    jd.mkdir(parents=True, exist_ok=True)
    md_dir.mkdir(parents=True, exist_ok=True)
    rc = 0
    for mode in modes:
        tag = "confirmatory" if mode == "tier" else "diagnostic"
        ev = None if args.no_write else jd / f"P3-02B_runs_{tag}.jsonl.gz"
        t0 = time.time()
        result = run_study(seeds=seeds, repeats=args.repeats,
                           evidence_path=ev, step_mode=mode)
        result["meta"]["elapsed_sec"] = round(time.time() - t0, 2)
        result["meta"]["step_mode"] = mode
        result["meta"]["role"] = ("确证口径（任务卡 §1：检查点状态按档位固定映射）"
                                  if mode == "tier" else
                                  "诊断口径（检查点记录真实结果，方法输入不含档位）")
        md = render_md(result)
        if args.no_write:
            print(md)
        else:
            jp = jd / f"P3-02B_worlds_{tag}.json"
            jp.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
            (md_dir / f"P3-02B_三世界复跑_{tag}.md").write_text(md, encoding="utf-8")
            print(f"[{mode}] JSON -> {jp.name}")
            print(f"[{mode}] MD   -> P3-02B_三世界复跑_{tag}.md")
            if "evidence" in result:
                e = result["evidence"]
                print(f"[{mode}] EV   -> {Path(e['path']).name} 行 {e['lines']} "
                      f"{e['bytes']}B {e['sha256'][:16]}…")
        print(f"[{mode}] 等价性:", "通过" if result["equivalence"]["passed"] else "未通过")
        print(f"[{mode}] {result['decision']['verdict']}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
