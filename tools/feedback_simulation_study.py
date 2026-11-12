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
import random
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

def build_runs(seed: int, rep: int) -> list:
    """同一 seed/rep 必得同一批输入——跨方法输入完全一致。"""
    rng = random.Random((seed * 1_000_003 + rep) * 2_654_435_761)
    runs = []
    for tier in TIERS:
        for i in range(PER_TIER):
            core = CORE[tier][i % 3]
            path = [core, RIDER, FAILSRC]
            rng.shuffle(path)
            adopted = rng.random() < ADOPT_P[tier]
            runs.append({
                "run_id": 0,
                "tier": tier,
                "core": core,
                "path": tuple(path),
                "used_ids": [core] if adopted else [],
                "outcome": OUTCOME[tier],
                "adopted": adopted,
            })
    for idx, r in enumerate(runs, start=1):
        r["run_id"] = idx
    rng.shuffle(runs)
    return runs


def step_validation(tier: str) -> str:
    """档位 -> 检查点 validation。写错就当场报错，不许静默退化。"""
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
                            validation=step_validation(tier)),)
    rr = cas.RunRecord(
        run_id=run["run_id"], query=TRAIN_QUERY,
        path=tuple(run["path"]), used_ids=tuple(run["used_ids"]),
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


def _eval_tie(nid: int) -> str:
    raw = f"{eval_node_title(nid)}\x00".encode("utf-8")
    return hashlib.blake2b(raw, digest_size=8).hexdigest()


def eval_rank(tau: dict) -> tuple:
    """内容相似度全等时的检索排序：信息素降序，同分按内容指纹（与生产同算法）。"""
    return tuple(sorted(ALL_NODES,
                        key=lambda n: (-round(float(tau[n]), 12), _eval_tie(n))))


def eval_snapshot(tau: dict, k: int = 5) -> dict:
    order = eval_rank(tau)
    top5 = order[:k]
    counts = {"high": 0, "mid": 0, "low": 0, "noise": 0}
    for nid in top5:
        counts[tier_of(nid)] += 1
    return {"top1": order[0], "top1_tier": tier_of(order[0]),
            "top5": list(top5), "top5_tiers": counts,
            "top1_high": order[0] in CORE["high"]}


def core_rank(tau: dict) -> list:
    """九个档位节点内部的排序，不含搭便车/失败源。"""
    core = set(ALL_NODES) - {RIDER, FAILSRC}
    return [n for n in eval_rank(tau) if n in core]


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
    s = cas.OUTCOME_SCORE[run["outcome"]]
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
    s = cas.OUTCOME_SCORE[run["outcome"]]
    for nid in set(used):
        st = stats.setdefault(nid, {"seen": 0, "used": 0, "succ": 0, "fail": 0})
        st["seen"] += 1
        st["used"] += 1
        if s > 0.5:
            st["succ"] += 1
        elif s < 0.5:
            st["fail"] += 1


def simulate(method: str, runs: list) -> dict:
    tau = {nid: TAU_INIT for nid in ALL_NODES}
    edges = {}
    stats = {}
    per_run = []
    for run in runs:
        if method == "no_learning":
            credits = None
        elif method == "current_prod":
            credits = credit_current_prod(run, stats)
        else:
            credits = credit_from_assigner(method, run, stats)
        deltas = apply_run(tau, edges, run, credits)
        per_run.append({"run": run, "credits": credits, "deltas": deltas})
        update_stats(stats, run)
    return {"tau": dict(tau), "edges": dict(edges), "per_run": per_run}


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

def equivalence_check(seed: int = 0, rep: int = 0) -> dict:
    """仿真器 vs 真实 record_feedback 逐项比对：信息素、改写次数、边权、检索排序。"""
    runs = build_runs(seed, rep)
    probe = SHARED_TEXT
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        real = Store(Path(d) / "real.db")
        for nid in ALL_NODES:
            real.add_node(f"节点{nid}", SHARED_TEXT, body=SHARED_TEXT)
        eng = Engine(real, seed=7)
        prod_changes = {n: 0 for n in ALL_NODES}
        for run in runs:
            rid = real.log_run(probe, list(run["path"]), [], len(ALL_NODES), 0.25, False)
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
        for run in runs:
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


# ------------------------------------------------------------------ 主流程

def run_study(seeds=SEEDS, repeats=REPEATS) -> dict:
    batches = []
    for method in METHODS:
        for seed in seeds:
            for rep in range(repeats):
                runs = build_runs(seed, rep)
                sim = simulate(method, runs)
                batches.append({
                    "method": method, "seed": seed, "rep": rep,
                    "tiers": {t: tier_median(sim["tau"], t) for t in TIERS},
                    "errors": error_events(sim["per_run"]),
                })
    summary = summarize(batches)
    return {
        "equivalence": equivalence_check(),
        "criteria": experiment_criteria(),
        "summary": summary,
        "evaluation": evaluate(summary, batches),
        "meta": {
            "seeds": list(seeds), "repeats": repeats,
            "methods": list(METHODS), "per_tier": PER_TIER,
            "adopt_p": ADOPT_P, "outcome": OUTCOME,
            "params": {"eta": ETA, "neg_factor": NEG, "tau_init": TAU_INIT},
        },
        "batches": batches,
    }


def render_md(result: dict) -> str:
    ev = result["evaluation"]
    eq = result["equivalence"]
    meta = result["meta"]
    out = ["# P3-02 三档控制实验（离线仿真）", ""]
    out.append(f"- 设计：{meta['per_tier']} 条/档 × 3 档 = {meta['per_tier'] * 3} 条 run/批；"
               f"{len(meta['seeds'])} 个 seed × {meta['repeats']} 次独立重复")
    out.append(f"- 方法：{'、'.join(meta['methods'])}（基线 {BASELINE}）")
    out.append(f"- 参数：eta={meta['params']['eta']}、neg_factor={meta['params']['neg_factor']}、"
               f"tau_init={meta['params']['tau_init']}")
    out.append("")
    out.append("## 等价性（仿真器 vs 生产 record_feedback）")
    out.append("")
    out.append(f"- 结论：{'通过' if eq['passed'] else '未通过'}")
    out.append(f"- 信息素最大差：{eq['tau_max_diff']:.3g}")
    out.append(f"- 边权最大差：{eq['edge_max_diff']:.3g}")
    out.append(f"- 逐节点改写次数：{'一致' if eq['changes_match'] else '不一致'}"
               f"（生产 {list(eq['prod_changes'].values())}）")
    out.append(f"- 检索排序：{'一致' if eq['prod_order'] == eq['sim_order'] else '不一致'}"
               f"（{eq['prod_order']}）")
    out.append("")
    out.append("## 五项主判据（结果前固定）")
    out.append("")
    for k, v in ev["criteria"].items():
        out.append(f"- **{k}**：{v}")
    out.append("")
    out.append(f"**对照有效性（前置校验）**：{'通过' if ev['control']['pass'] else '未通过'}"
               f"（基线 no_learning 三档极差 {ev['control']['tier_spread_by_seed']}）")
    out.append("")
    out.append("## 各方法结果（每格为重复批次的均值）")
    out.append("")
    out.append("| 方法 | seed | high | mid | low | gap | 错误强化 |")
    out.append("|---|---|---|---|---|---|---|")
    for method, seeds in result["summary"].items():
        for seed, s in seeds.items():
            e = s["errors"]
            out.append(f"| {method} | {seed} | {s['tiers']['high']:.4f} | "
                       f"{s['tiers']['mid']:.4f} | {s['tiers']['low']:.4f} | "
                       f"{s['gap']:.4f} | {e['rider']}/{e['failsrc']}/{e['lowtier']} |")
    out.append("")
    out.append("## 判定（任务卡第六节五项，逐条对应）")
    out.append("")
    out.append("| 方法 | P1 单调 | P2 幅度≥0.10 | P3 bootstrap 下界>0 | P4 三种子同向 | P5 无错误强化 | 通过 |")
    out.append("|---|---|---|---|---|---|---|")
    for method, v in ev["per_method"].items():
        out.append(f"| {method} | {'✓' if v['P1_monotonic'] else '✗'} | "
                   f"{'✓' if v['P2_gap'] else '✗'} | "
                   f"{'✓' if v['P3_bootstrap'] else '✗'}（{v['bootstrap_lower']:.4f}） | "
                   f"{'✓' if v['P4_direction'] else '✗'} | "
                   f"{'✓' if v['P5_no_error_reinforce'] else '✗'} | "
                   f"{'通过' if v['pass'] else '不通过'} |")
    out.append("")
    out.append("## 辅助指标（只解释主结论，不参与判定）")
    out.append("")
    out.append("| 方法 | gap 均值 | gap 最小 | 跨 seed gap 极差 | 跨 seed mid 极差 | bootstrap 下界 |")
    out.append("|---|---|---|---|---|---|")
    for method, v in ev["per_method"].items():
        out.append(f"| {method} | {v['gap_mean']:.4f} | {v['gap_min']:.4f} | "
                   f"{v['gap_spread']:.4f} | {v['mid_spread']:.4f} | "
                   f"{v['bootstrap_lower']:.4f} |")
    out.append("")
    out.append(f"**结论**：{ev['verdict']}")
    out.append("")
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="P3-02 三档控制实验（离线仿真）")
    ap.add_argument("--json", default=str(ROOT / "05_运行数据" / "P3-02_feedback_simulation.json"))
    ap.add_argument("--md", default=str(ROOT / "04_证据" / "P3-02_三档控制实验.md"))
    ap.add_argument("--repeats", type=int, default=REPEATS)
    ap.add_argument("--seeds", default=",".join(str(s) for s in SEEDS))
    ap.add_argument("--no-write", action="store_true")
    args = ap.parse_args(argv)

    seeds = tuple(int(x) for x in args.seeds.split(",") if x.strip())
    t0 = time.time()
    result = run_study(seeds=seeds, repeats=args.repeats)
    result["meta"]["elapsed_sec"] = round(time.time() - t0, 2)

    md = render_md(result)
    if args.no_write:
        print(md)
    else:
        jp = Path(args.json)
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        mp = Path(args.md)
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text(md, encoding="utf-8")
        print(f"JSON -> {jp}")
        print(f"MD   -> {mp}")
    print("等价性:", "通过" if result["equivalence"]["passed"] else "未通过")
    print(result["evaluation"]["verdict"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
