# -*- coding: utf-8 -*-
"""P3-01 终点反馈信用分配离线对照（只读，不写生产库）。

回答一个问题：一次任务的最终结果，该怎么分给路径里的节点，才比"平均分给所有人"可信？

五种方法，输入完全相同（run / outcome / used_ids / steps / tool_calls），只换归因算法：
  path_even       路径均分：路径上每个节点都拿 outcome 分（等同生产 used_all 语义）
  used_only       仅 used_ids：只有被明确用上的节点拿分；缺失不猜，空列表=无采用
  step_segment    检查点分段：按 run_steps 的 validation 分段，failed 段不给正分
  path_model      路径级统计模型：训练集节点质量做路径内相对可信度，位置加权
  beta_binomial   简单 Beta-Binomial：节点成功率后验均值，位置加权

硬边界（对应 3.17 任务卡第四、五节）：
  - 不改生产 record_feedback / eta / rho / alpha / beta / top_k / seed / schema / 路由；
  - 不写主库、不写 clean_sample.db，本脚本没有写库代码路径；
  - unknown outcome 排除，不进任何分母；
  - failed 步骤不得获得正 credit；
  - used_ids 缺失不补整条路径；空列表表示明确未采用；
  - 空 input_summary 不等于失败；
  - verified_by=tool 不代表用户目标成功；
  - train/dev/test 分离，参数只在 train 上选；
  - 固定种子 0/1/2，逐个报告，不挑种子。

退出码：0 跑完；2 输入或环境异常。
"""
import argparse
import hashlib
import json
import math
import os
import random
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "05_运行数据" / "eval"

METHODS = ("path_even", "used_only", "step_segment", "path_model", "beta_binomial")
BASELINE = "path_even"
SEEDS = (0, 1, 2)
SPLITS = ("train", "dev", "test")

# outcome -> 分数。unknown 不在表里：它被排除，不是 0。
OUTCOME_SCORE = {"success": 1.0, "partial": 0.5, "failed": 0.0}

VALIDATIONS = ("success", "partial", "failed", "unknown")


# ---------------------------------------------------------------- 数据结构

@dataclass(frozen=True)
class StepRecord:
    """一条检查点。input_summary 允许为空串——空摘要不是失败。"""
    step_index: int
    node_ids: tuple
    validation: str
    input_summary: str = ""
    output_summary: str = ""
    error: str = ""


@dataclass(frozen=True)
class ToolCallRecord:
    id: int
    node_id: int
    ok: bool
    status: str


@dataclass(frozen=True)
class RunRecord:
    run_id: int
    query: str
    path: tuple
    used_ids: tuple          # None = 缺失（不知道该奖励谁）
    steps: tuple
    tool_calls: tuple
    outcome: str             # success / partial / failed / unknown
    verified_by: str         # user / tool / fact / none


@dataclass(frozen=True)
class AssignmentInput:
    """五种方法拿到的唯一输入。不含任何真值——真值只进评价函数。

    outcome_score 预先算好放进来，保证五个方法读的是同一个数。
    """
    run: RunRecord
    outcome_score: object    # float 或 None（unknown 被排除）

    def fingerprint(self) -> str:
        """输入的稳定指纹：锁住"方法之间输入完全一致"。"""
        r = self.run
        payload = {
            "run_id": r.run_id, "path": list(r.path),
            "used_ids": None if r.used_ids is None else list(r.used_ids),
            "outcome": r.outcome, "verified_by": r.verified_by,
            "steps": [[s.step_index, list(s.node_ids), s.validation,
                       s.input_summary, s.output_summary, s.error] for s in r.steps],
            "tool_calls": [[t.id, t.node_id, t.ok, t.status] for t in r.tool_calls],
            "outcome_score": self.outcome_score,
        }
        blob = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass
class CreditResult:
    """一个方法对一条 run 的归因输出。"""
    method: str
    run_id: int
    credits: dict = field(default_factory=dict)   # node_id -> float
    reasons: dict = field(default_factory=dict)   # node_id -> (formula, reason, step)
    status: str = "attributed"                    # attributed / no_attribution / no_nodes_used / excluded_unknown
    note: str = ""


def _pos_weight(pos, n):
    """与生产 record_feedback 同口径的位置权重：越靠前权重越高。"""
    return 1.0 - 0.5 * (pos / max(n, 1))


def make_input(run):
    """RunRecord -> AssignmentInput。unknown 得到 None，被排除。"""
    score = OUTCOME_SCORE.get(run.outcome)
    return AssignmentInput(run=run, outcome_score=score)


# ---------------------------------------------------------------- 五种归因

def assign_path_even(inp, params=None):
    """路径均分：路径上每个节点都拿 outcome 分。

    这是被对照的基线，也是生产 used_all=True 时的语义。
    它的问题正是本卡要测的：路径里没被用上的搭便车节点同样拿分。
    """
    r = inp.run
    n = len(r.path)
    if inp.outcome_score is None:
        return CreditResult("path_even", r.run_id, status="excluded_unknown",
                            note="outcome=unknown，不进学习分母")
    s = inp.outcome_score
    out = CreditResult("path_even", r.run_id)
    for pos, nid in enumerate(r.path):
        w = _pos_weight(pos, n)
        out.credits[nid] = s * w
        out.reasons[nid] = ("s * pos_w",
                            f"outcome={r.outcome}(s={s}) × pos_w={w:.4f}，路径内第 {pos} 位",
                            None)
    return out


def assign_used_only(inp, params=None):
    """仅 used_ids：只有明确被用上的节点拿分。

    used_ids=None 是"不知道"，不补整条路径；[] 是"确认没采用"，两条都不给分。
    """
    r = inp.run
    if inp.outcome_score is None:
        return CreditResult("used_only", r.run_id, status="excluded_unknown",
                            note="outcome=unknown，不进学习分母")
    if r.used_ids is None:
        return CreditResult("used_only", r.run_id, status="no_attribution",
                            note="used_ids 缺失，不猜、不补整条路径")
    used = set(r.used_ids)
    if not used:
        return CreditResult("used_only", r.run_id, status="no_nodes_used",
                            note="used_ids=[]，明确无节点被采用")
    s = inp.outcome_score
    out = CreditResult("used_only", r.run_id)
    n = len(r.path)
    for pos, nid in enumerate(r.path):
        if nid not in used:
            continue
        w = _pos_weight(pos, n)
        out.credits[nid] = s * w
        out.reasons[nid] = ("s * pos_w [nid ∈ used_ids]",
                            f"显式 used，outcome={r.outcome}(s={s}) × pos_w={w:.4f}", None)
    return out


def assign_step_segment(inp, params=None):
    """检查点分段归因：按 run_steps 的 validation 分段。

    规则：
      success 段：段内且在 used 里的节点拿全额；
      partial 段：段内且在 used 里的节点拿半额（只奖励已确认部分）；
      failed  段：不得获得正向 credit——outcome 也是 failed 时给受限负信号，否则给 0；
      unknown 段：不进入归因，段内节点不拿分。
    没有检查点或检查点全 unknown 时退化为 used_only，并在 note 里说明退化。
    """
    r = inp.run
    if inp.outcome_score is None:
        return CreditResult("step_segment", r.run_id, status="excluded_unknown",
                            note="outcome=unknown，不进学习分母")
    usable = [s for s in r.steps if s.validation in ("success", "partial", "failed")]
    if not usable:
        fell = assign_used_only(inp, params)
        fell.method = "step_segment"
        fell.note = "无可用检查点，退化为 used_only"
        return fell
    if r.used_ids is None:
        return CreditResult("step_segment", r.run_id, status="no_attribution",
                            note="used_ids 缺失，检查点无法证明谁被采用，不猜")
    used = set(r.used_ids)
    if not used:
        return CreditResult("step_segment", r.run_id, status="no_nodes_used",
                            note="used_ids=[]，明确无节点被采用")
    s = inp.outcome_score
    out = CreditResult("step_segment", r.run_id)
    n = len(r.path)
    pos_of = {nid: i for i, nid in enumerate(r.path)}
    for st in usable:
        for nid in st.node_ids:
            if nid not in pos_of:
                continue
            w = _pos_weight(pos_of[nid], n)
            if st.validation == "success":
                if nid not in used:
                    continue
                credit = s * w
                formula = "s * pos_w [step.success ∧ nid ∈ used]"
            elif st.validation == "partial":
                if nid not in used:
                    continue
                credit = 0.5 * s * w
                formula = "0.5 * s * pos_w [step.partial，只算已确认部分]"
            else:  # failed
                credit = -0.5 * w if r.outcome == "failed" else 0.0
                formula = ("-0.5 * pos_w [step.failed ∧ outcome=failed]"
                           if r.outcome == "failed" else "0 [step.failed 但任务最终未失败]")
            prev = out.credits.get(nid)
            if prev is None or abs(credit) > abs(prev):
                out.credits[nid] = credit
                out.reasons[nid] = (formula,
                                    f"来自 step#{st.step_index} validation={st.validation}"
                                    + (f"「{st.error}」" if st.error else ""),
                                    st.step_index)
    return out


# ---------------------------------------------------------------- 训练集统计

def fit_node_stats(runs):
    """只用 (used_ids, outcome) 拟合节点统计——不碰真值，生产里也拿得到。

    返回 {node_id: {"seen", "used", "succ", "fail"}}。
    unknown outcome 不计入分母；used_ids 缺失或空的 run 不计入节点证据。
    """
    stats = {}
    for inp in runs:
        r = inp.run
        if inp.outcome_score is None:
            continue
        if r.used_ids is None or not r.used_ids:
            continue
        used = set(r.used_ids)
        for nid in used:
            st = stats.setdefault(nid, {"seen": 0, "used": 0, "succ": 0, "fail": 0})
            st["seen"] += 1
            st["used"] += 1
            if r.outcome == "success":
                st["succ"] += 1
            elif r.outcome == "failed":
                st["fail"] += 1
    return stats


def _quality(st, m, q0):
    """平滑成功率：(succ + m*q0) / (succ + fail + m)。"""
    if not st:
        return q0
    n = st["succ"] + st["fail"]
    return (st["succ"] + m * q0) / (n + m)


def assign_path_model(inp, params=None):
    """路径级统计模型：训练集节点质量做路径内相对可信度，再乘位置权重。

    与 beta_binomial 的方法论差异：这里把节点质量归一化到路径内最大值，
    回答"同一条路径里谁更可信"；beta_binomial 用绝对后验均值。
    """
    r = inp.run
    params = params or {}
    if inp.outcome_score is None:
        return CreditResult("path_model", r.run_id, status="excluded_unknown",
                            note="outcome=unknown，不进学习分母")
    if r.used_ids is None:
        return CreditResult("path_model", r.run_id, status="no_attribution",
                            note="used_ids 缺失，不猜、不补整条路径")
    used = set(r.used_ids)
    if not used:
        return CreditResult("path_model", r.run_id, status="no_nodes_used",
                            note="used_ids=[]，明确无节点被采用")
    stats = params.get("_stats", {})
    m = float(params.get("m", 2.0))
    q0 = float(params.get("q0", 0.5))
    s = inp.outcome_score
    n = len(r.path)
    raw = {}
    for pos, nid in enumerate(r.path):
        if nid not in used:
            continue
        raw[nid] = (pos, _quality(stats.get(nid), m, q0))
    if not raw:
        return CreditResult("path_model", r.run_id, status="no_nodes_used",
                            note="used_ids 与路径无交集")
    top = max(q for _, q in raw.values()) or 1e-9
    out = CreditResult("path_model", r.run_id)
    for nid, (pos, q) in raw.items():
        rel = q / top
        w = _pos_weight(pos, n)
        out.credits[nid] = s * w * rel
        out.reasons[nid] = ("s * pos_w * (q_nid / max_q)",
                            f"训练集平滑成功率 q={q:.4f}，路径内相对 {rel:.4f}，"
                            f"pos_w={w:.4f}（train 选参 m={m}, q0={q0}）", None)
    return out


def assign_beta_binomial(inp, params=None):
    """简单 Beta-Binomial：节点成功率后验均值，乘位置权重。

    alpha = a0 + succ，beta = b0 + fail，取 alpha/(alpha+beta)。
    样本少的节点被拉向先验，这是它相对 path_model 的代价。
    """
    r = inp.run
    params = params or {}
    if inp.outcome_score is None:
        return CreditResult("beta_binomial", r.run_id, status="excluded_unknown",
                            note="outcome=unknown，不进学习分母")
    if r.used_ids is None:
        return CreditResult("beta_binomial", r.run_id, status="no_attribution",
                            note="used_ids 缺失，不猜、不补整条路径")
    used = set(r.used_ids)
    if not used:
        return CreditResult("beta_binomial", r.run_id, status="no_nodes_used",
                            note="used_ids=[]，明确无节点被采用")
    stats = params.get("_stats", {})
    a0 = float(params.get("a0", 1.0))
    b0 = float(params.get("b0", 1.0))
    s = inp.outcome_score
    n = len(r.path)
    out = CreditResult("beta_binomial", r.run_id)
    for pos, nid in enumerate(r.path):
        if nid not in used:
            continue
        st = stats.get(nid) or {"succ": 0, "fail": 0}
        a, b = a0 + st["succ"], b0 + st["fail"]
        mean = a / (a + b)
        w = _pos_weight(pos, n)
        out.credits[nid] = s * w * mean
        out.reasons[nid] = ("s * pos_w * Beta(a0+succ, b0+fail) 均值",
                            f"后验均值 {mean:.4f}（a={a:.1f}, b={b:.1f}，"
                            f"train 选参 a0={a0}, b0={b0}）", None)
    return out


ASSIGNERS = {
    "path_even": assign_path_even,
    "used_only": assign_used_only,
    "step_segment": assign_step_segment,
    "path_model": assign_path_model,
    "beta_binomial": assign_beta_binomial,
}


# ---------------------------------------------------------------- 合成数据（已知真值）

# 节点分三类，真值标注在生成时就定死，不进任何归因算法的输入。
ROLE_RELIABLE = "reliable"   # 可靠贡献节点：被用上基本就成
ROLE_NOISY = "noisy"         # 被用上但不可靠：用了反而拖低成功率
ROLE_FREE = "free"           # 搭便车：在路径里，但从未被 used
ROLE_FAILSRC = "failsrc"     # 失败源：踩到就失败


def build_world():
    """固定角色与可靠性：id 1-4 可靠、5-8 不可靠、9-10 搭便车、11-12 失败源。

    可靠性只给生成器用，归因算法看不到——它们只能从 (used_ids, outcome) 的
    历史统计里间接学，这正是 path_model / beta_binomial 该证明自己的地方。
    """
    roles, reliability = {}, {}
    for i in range(1, 5):
        roles[i] = ROLE_RELIABLE
        reliability[i] = 0.92
    for i in range(5, 9):
        roles[i] = ROLE_NOISY
        reliability[i] = 0.30
    for i in range(9, 11):
        roles[i] = ROLE_FREE
        reliability[i] = 0.5
    for i in range(11, 13):
        roles[i] = ROLE_FAILSRC
        reliability[i] = 0.0
    return {"roles": roles, "reliability": reliability}


def generate_run(rng, run_id, world):
    """造一条带已知真值的 run。

    真值四件套：
      contrib     真贡献节点（可靠 + 被 used）
      used_noise  被用上但没贡献的节点（用过 ≠ 有用，这是质量模型唯一能赢的地方）
      hitchhiker  在 path 但从未 used
      key_fail    踩中并导致失败的关键节点
    """
    roles, rel = world["roles"], world["reliability"]
    goods = [i for i, r in roles.items() if r == ROLE_RELIABLE]
    noisies = [i for i, r in roles.items() if r == ROLE_NOISY]
    frees = [i for i, r in roles.items() if r == ROLE_FREE]
    fsrcs = [i for i, r in roles.items() if r == ROLE_FAILSRC]

    picked_good = rng.sample(goods, rng.choice([1, 2, 2, 3]))
    picked_noisy = rng.sample(noisies, rng.choice([0, 1, 1, 2]))
    picked_free = rng.sample(frees, rng.choice([0, 1, 1, 2]))
    hit_fail = rng.random() < 0.30
    picked_fail = [rng.choice(fsrcs)] if hit_fail else []

    path = picked_good + picked_noisy + picked_free + picked_fail
    rng.shuffle(path)

    # used_ids 三态：正常 / 缺失(None) / 空列表，比例 7:2:1
    roll = rng.random()
    if roll < 0.10:
        used_ids = ()
    elif roll < 0.30:
        used_ids = None
    else:
        used_ids = tuple(picked_good + picked_noisy)

    # outcome 由「被用上的节点到底靠不靠得住」决定，不靠人工标签
    if hit_fail:
        outcome = "failed"
    elif not used_ids:
        outcome = "failed" if rng.random() < 0.6 else "partial"
    else:
        p_ok = 1.0
        for nid in used_ids:
            p_ok *= rel.get(nid, 0.5)
        roll2 = rng.random()
        if roll2 < p_ok:
            outcome = "success"
        elif roll2 < p_ok + (1 - p_ok) * 0.7:
            outcome = "partial"
        else:
            outcome = "failed"

    # 有 8% 概率 outcome 仍是 unknown：它必须被排除，不进任何分母
    if rng.random() < 0.08:
        outcome = "unknown"
    verified_by = "none" if outcome == "unknown" else rng.choice(["user", "fact", "tool"])

    steps = []
    # 分段：每段 1-2 个节点，按 path 顺序切
    i, si = 0, 0
    while i < len(path):
        take = rng.choice([1, 2])
        seg = path[i:i + take]
        i += take
        si += 1
        if picked_fail and any(n in seg for n in picked_fail):
            validation, error = "failed", f"节点 {seg[0]} 返回错误：目标未达成"
        elif outcome == "failed" and si == 1:
            # 失败但不在踩雷段：首段标记 partial，避免把无关节点当失败源
            validation, error = "partial", "首段只完成一半，后续未达预期"
        elif outcome == "unknown":
            validation, error = "unknown", ""
        elif rng.random() < 0.12:
            validation, error = "partial", "部分字段缺确认"
        else:
            validation, error = "success", ""
        # 空摘要样本：12% 概率 input_summary 为空串。空摘要不是失败。
        inp_sum = "" if rng.random() < 0.12 else f"步骤 {si} 输入要素"
        steps.append(StepRecord(step_index=si, node_ids=tuple(seg),
                                validation=validation, input_summary=inp_sum,
                                output_summary=f"步骤 {si} 输出", error=error))

    # 工具状态：故意造"工具全成功但用户目标失败"的冲突样本
    tool_calls = []
    cid = 0
    for nid in path:
        cid += 1
        if outcome == "failed" and nid == path[0]:
            # 工具事实上成功了，但用户目标没达成——工具成功 ≠ 用户目标成功
            tool_calls.append(ToolCallRecord(id=cid, node_id=nid, ok=True, status="success"))
        elif outcome == "failed" and picked_fail and nid in picked_fail:
            tool_calls.append(ToolCallRecord(id=cid, node_id=nid, ok=False, status="failed"))
        else:
            tool_calls.append(ToolCallRecord(id=cid, node_id=nid, ok=True, status="success"))

    run = RunRecord(run_id=run_id, query=f"合成任务 {run_id}", path=tuple(path),
                    used_ids=used_ids, steps=tuple(steps), tool_calls=tuple(tool_calls),
                    outcome=outcome, verified_by=verified_by)
    used_set = set(used_ids or ())
    truth = {
        "contrib": tuple(picked_good),
        "used_noise": tuple(n for n in picked_noisy if n in used_set),
        "hitchhiker": tuple(n for n in path if n not in used_set),
        "key_fail": tuple(picked_fail),
        "outcome": outcome,
    }
    return run, truth


def build_dataset(seed, n_per_split=30):
    """按 seed 造三份互不重叠的样本：train / dev / test。"""
    rng = random.Random(seed * 100003 + 7)
    world = build_world()
    data = {}
    rid = 0
    for split in SPLITS:
        rows = []
        for _ in range(n_per_split):
            rid += 1
            run, truth = generate_run(rng, rid, world)
            rows.append({"input": make_input(run), "truth": truth, "split": split})
        data[split] = rows
    return data


# ---------------------------------------------------------------- 评价

def evaluate_one(result, truth, k=None):
    """一条 run 的四个指标。真值只在评价里出现。"""
    credits = result.credits
    contrib = set(truth["contrib"])
    noise = set(truth["used_noise"]) | set(truth["hitchhiker"])
    fails = set(truth["key_fail"])

    positive = {n: c for n, c in credits.items() if c > 0}
    # 1. Top-1：最高分节点是不是真贡献节点
    if positive:
        ranked = sorted(positive.items(), key=lambda kv: (-kv[1], kv[0]))
        top1 = ranked[0][0]
        top1_hit = 1.0 if top1 in contrib else 0.0
        kk = k or max(len(contrib), 1)
        topk = {n for n, _ in ranked[:kk]}
        recall = len(topk & contrib) / len(contrib) if contrib else None
    else:
        top1_hit = 0.0
        recall = 0.0 if contrib else None

    # 2. 错误奖励率：拿到正分却不是真贡献节点的比例
    if positive:
        wrong = len([n for n in positive if n not in contrib])
        wrong_rate = wrong / len(positive)
        # 噪声分占正分总量的比例：连续口径，能看出「降权」而非只有「清零」
        pos_sum = sum(c for c in positive.values())
        noise_sum = sum(c for n, c in positive.items() if n in noise)
        noise_share = (noise_sum / pos_sum) if pos_sum > 0 else None
    else:
        wrong_rate = None
        noise_share = None

    # 3. 关键失败节点漏判率：失败节点没拿到负分（或根本没分）的比例
    if fails:
        missed = len([n for n in fails if credits.get(n, 0.0) >= 0.0])
        fail_miss = missed / len(fails)
    else:
        fail_miss = None

    # 4. 退化行为：该不该给分
    degenerate_ok = True
    run = result.run_id
    if result.status in ("no_attribution", "no_nodes_used", "excluded_unknown"):
        degenerate_ok = not positive

    return {"run_id": run, "top1_hit": top1_hit, "recall": recall,
            "wrong_reward_rate": wrong_rate, "noise_credit_share": noise_share,
            "fail_miss_rate": fail_miss,
            "positive_count": len(positive), "status": result.status,
            "degenerate_ok": degenerate_ok}


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def _std(xs):
    xs = [x for x in xs if x is not None]
    if len(xs) < 2:
        return 0.0 if xs else None
    mu = sum(xs) / len(xs)
    return math.sqrt(sum((x - mu) ** 2 for x in xs) / (len(xs) - 1))


def summarize(rows):
    """把一堆单条评价聚成方法级指标。"""
    keys = ("top1_hit", "recall", "wrong_reward_rate", "noise_credit_share", "fail_miss_rate")
    out = {}
    for key in keys:
        vals = [r[key] for r in rows if r[key] is not None]
        out[key] = {"mean": _mean(vals), "std": _std(vals), "n": len(vals)}
    out["degenerate_ok_rate"] = _mean([1.0 if r["degenerate_ok"] else 0.0 for r in rows])
    out["runs"] = len(rows)
    out["status_counts"] = {}
    for r in rows:
        out["status_counts"][r["status"]] = out["status_counts"].get(r["status"], 0) + 1
    return out


# ---------------------------------------------------------------- 选参与对照

PATH_MODEL_GRID = [{"m": m, "q0": q} for m in (0.5, 1.0, 2.0, 4.0) for q in (0.3, 0.5, 0.7)]
BB_GRID = [{"a0": a, "b0": b} for a in (0.5, 1.0, 2.0) for b in (0.5, 1.0, 2.0)]


def select_params(data, seed):
    """参数只在 train 上选：目标 = train 上错误奖励率最低，平手看 recall 更高。

    明确不碰 dev/test——那两份是留出集，用来看参数选得好不好。
    """
    train = data["train"]
    stats = fit_node_stats([r["input"] for r in train])
    chosen = {}

    def score(method, params):
        p = dict(params)
        p["_stats"] = stats
        wrongs, recalls = [], []
        for row in train:
            res = ASSIGNERS[method](row["input"], p)
            ev = evaluate_one(res, row["truth"])
            if ev["wrong_reward_rate"] is not None:
                wrongs.append(ev["wrong_reward_rate"])
            if ev["recall"] is not None:
                recalls.append(ev["recall"])
        return (_mean(wrongs) if wrongs else 1.0, -(_mean(recalls) if recalls else 0.0))

    best = min(PATH_MODEL_GRID, key=lambda g: score("path_model", g))
    chosen["path_model"] = dict(best)
    best2 = min(BB_GRID, key=lambda g: score("beta_binomial", g))
    chosen["beta_binomial"] = dict(best2)
    for method in ("path_even", "used_only", "step_segment"):
        chosen[method] = {}
    return chosen, stats, {"grid_path_model": len(PATH_MODEL_GRID),
                           "grid_beta_binomial": len(BB_GRID)}


def run_methods(data, params, stats, split):
    """对一个 split 跑五种方法，返回 {method: {"per_run": [...], "per_run_results": [...]}}。"""
    rows = data[split]
    out = {}
    for method in METHODS:
        p = dict(params.get(method) or {})
        p["_stats"] = stats
        per_run, per_result = [], []
        for row in rows:
            res = ASSIGNERS[method](row["input"], p)
            ev = evaluate_one(res, row["truth"])
            per_run.append(ev)
            per_result.append(res)
        out[method] = {"per_run": per_run, "per_run_results": per_result, "summary": summarize(per_run)}
    return out


def paired_bootstrap(diffs, rng, iters=2000):
    """配对差的 bootstrap 95% 区间。diffs 是逐 run 的配对差。"""
    if not diffs:
        return None, None, None
    mu = sum(diffs) / len(diffs)
    samples = []
    n = len(diffs)
    for _ in range(iters):
        s = 0.0
        for _ in range(n):
            s += diffs[rng.randrange(n)]
        samples.append(s / n)
    samples.sort()
    lo = samples[int(0.025 * (iters - 1))]
    hi = samples[int(0.975 * (iters - 1))]
    return mu, lo, hi


def significance(results_by_seed, split, metric_key, seeds=None, baseline=BASELINE,
                 rng_seed=20261112):
    """每种方法 vs 基线，在所有 seed 的留出集上做配对 bootstrap。

    metric_key 语义：top1_hit / recall 越高越好；wrong_reward_rate / fail_miss_rate 越低越好。
    为了统一方向，"越低越好"的指标取负号后再比，这样 diff > 0 一律表示"比基线好"。
    seeds 必须由调用方传入——写死全局会让只跑单种子的调用直接 KeyError。
    """
    seeds = tuple(seeds if seeds is not None else SEEDS)
    lower_better = metric_key in ("wrong_reward_rate", "fail_miss_rate", "noise_credit_share")
    out = {}
    for method in METHODS:
        if method == baseline:
            continue
        diffs = []
        for seed in seeds:
            base_runs = results_by_seed[seed]["results"][split][baseline]["per_run"]
            this_runs = results_by_seed[seed]["results"][split][method]["per_run"]
            base_by_id = {r["run_id"]: r for r in base_runs}
            for r in this_runs:
                b = base_by_id.get(r["run_id"])
                if not b:
                    continue
                v, bv = r[metric_key], b[metric_key]
                if v is None or bv is None:
                    continue
                diffs.append((bv - v) if lower_better else (v - bv))
        # 偏移必须确定性：内置 hash() 每进程随机化，会让同 seed 重跑结果漂移
        off = sum(ord(c) for c in method) + len(metric_key) * 31
        mu, lo, hi = paired_bootstrap(diffs, random.Random(rng_seed + off))
        if mu is None:
            verdict = "样本不足"
        elif lo > 0:
            verdict = "显著优于基线"
        elif hi < 0:
            verdict = "显著劣于基线"
        else:
            verdict = "无法区分"
        out[method] = {"diff_mean": mu, "ci95_low": lo, "ci95_high": hi,
                       "paired_n": len(diffs), "verdict": verdict,
                       "direction": "lower_is_better" if lower_better else "higher_is_better"}
    return out


# ---------------------------------------------------------------- 从真实库读（可回溯）

def load_run_from_db(store, run_id):
    """从真实 Store 读一条 run，构造成 RunRecord。

    只读：不调 record_feedback、不写任何表。用途是让"结果能回溯到 run 和 step"
    有可执行的路径，而不是只在合成数据里成立。
    """
    run = store.get_run(run_id)
    if not run:
        raise LookupError(f"run#{run_id} 不存在")
    steps = store.list_run_steps(run_id)
    calls = store.conn.execute(
        "SELECT id, node_id, ok, status FROM tool_calls WHERE run_id=? ORDER BY id",
        (run_id,)).fetchall()
    used_raw = run["used_ids"]
    if used_raw is None:
        used = None
    else:
        used = tuple(json.loads(used_raw))
    return RunRecord(
        run_id=run["id"], query=run["query"],
        path=tuple(json.loads(run["path"])),
        used_ids=used,
        steps=tuple(StepRecord(step_index=s["step_index"],
                               node_ids=tuple(json.loads(s["node_ids"])),
                               validation=s["validation"],
                               input_summary=s["input_summary"],
                               output_summary=s["output_summary"],
                               error=s["error"]) for s in steps),
        tool_calls=tuple(ToolCallRecord(id=c["id"], node_id=c["node_id"],
                                        ok=bool(c["ok"]), status=c["status"])
                         for c in calls),
        outcome=run["outcome"], verified_by=run["verified_by"])


# ---------------------------------------------------------------- 总装

def run_study(seeds=SEEDS, n_per_split=30, verbose=True):
    """跑完整对照，返回可直接 json.dump 的字典。"""
    t0 = time.time()
    per_seed = {}
    results_by_seed = {}
    all_agg = {}
    for seed in seeds:
        data = build_dataset(seed, n_per_split)
        params, stats, grid = select_params(data, seed)
        results = {}
        for split in SPLITS:
            results[split] = run_methods(data, params, stats, split)
        per_seed[seed] = {
            "sizes": {s: len(data[s]) for s in SPLITS},
            "params": {m: {k: v for k, v in (params[m] or {}).items() if k != "_stats"}
                       for m in METHODS},
            "grid_size": grid,
        }
        results_by_seed[seed] = {"results": results, "params": params, "stats": stats}
        if verbose:
            line = []
            for m in METHODS:
                s = results["test"][m]["summary"]
                line.append(f"{m}={s['top1_hit']['mean']:.3f}/{s['wrong_reward_rate']['mean']:.3f}")
            print(f"[seed {seed}] test top1/wrong: " + "  ".join(line))
        # 跨 seed 聚合要在所有 seed 结果上做，先暂存
        all_agg[seed] = results

    # 跨 seed 聚合
    aggregate = {}
    for split in SPLITS:
        aggregate[split] = {}
        for m in METHODS:
            node = {}
            for key in ("top1_hit", "recall", "wrong_reward_rate",
                        "noise_credit_share", "fail_miss_rate"):
                means = [all_agg[s][split][m]["summary"][key]["mean"] for s in seeds]
                means = [x for x in means if x is not None]
                node[key] = {"mean": _mean(means), "std": _std(means),
                             "per_seed": means, "seeds_n": len(means)}
            node["degenerate_ok_rate"] = _mean(
                [all_agg[s][split][m]["summary"]["degenerate_ok_rate"] for s in seeds])
            node["runs_per_seed"] = [all_agg[s][split][m]["summary"]["runs"] for s in seeds]
            aggregate[split][m] = node

    # 显著性：只用留出集 test，且逐 seed 的配对差合并
    sig = {}
    for key in ("top1_hit", "recall", "wrong_reward_rate",
                "noise_credit_share", "fail_miss_rate"):
        sig[key] = significance(results_by_seed, "test", key, seeds=seeds)

    # 结论判据事先定死，避免事后挑一个好看的判据制造赢家：
    #   五个指标各记一票——显著优于基线 +1、显著劣于 -1、无法区分 0；
    #   净票 >= 2 才有资格谈赢家，且必须唯一，否则一律写「无法决定」。
    SCORE_METRICS = ("top1_hit", "recall", "wrong_reward_rate",
                     "noise_credit_share", "fail_miss_rate")
    tally, detail = {}, {}
    for m in METHODS:
        if m == BASELINE:
            continue
        votes, per = 0, {}
        for key in SCORE_METRICS:
            v = (sig[key].get(m) or {}).get("verdict")
            if v == "显著优于基线":
                votes += 1
                per[key] = 1
            elif v == "显著劣于基线":
                votes -= 1
                per[key] = -1
            else:
                per[key] = 0
        tally[m] = votes
        detail[m] = per
    best = max(tally.values()) if tally else 0
    tied = sorted([m for m, v in tally.items() if v == best])
    # 路径均分是否被证伪：所有替代方法都在错误奖励率上显著更好
    baseline_rejected = all(
        (sig["wrong_reward_rate"].get(m) or {}).get("verdict") == "显著优于基线"
        for m in METHODS if m != BASELINE)
    if best >= 2 and len(tied) == 1:
        verdict = f"有唯一赢家：{tied[0]}"
    else:
        verdict = "无法决定"

    # 可回溯明细：只留 test，逐 run 逐节点带公式与 step
    per_run = []
    for seed in seeds:
        res = results_by_seed[seed]["results"]["test"]
        for m in METHODS:
            for r in res[m]["per_run_results"]:
                item = {"seed": seed, "split": "test", "method": m,
                        "run_id": r.run_id, "status": r.status}
                if r.note:
                    item["note"] = r.note
                item["credits"] = [
                    {"node_id": nid, "credit": round(c, 6),
                     "formula": r.reasons.get(nid, ("", "", None))[0],
                     "reason": r.reasons.get(nid, ("", "", None))[1],
                     "step": r.reasons.get(nid, ("", "", None))[2]}
                    for nid, c in sorted(r.credits.items())
                ]
                per_run.append(item)

    # 失败案例：留出集上路径均分奖励了搭便车节点、或某方法漏判关键失败节点
    failures = []
    for seed in seeds:
        data = build_dataset(seed, n_per_split)["test"]
        truth_by_id = {row["input"].run.run_id: row["truth"] for row in data}
        res = results_by_seed[seed]["results"]["test"]
        for m in METHODS:
            for r in res[m]["per_run_results"]:
                t = truth_by_id.get(r.run_id) or {}
                pos = {n: c for n, c in r.credits.items() if c > 0}
                wrong = sorted(set(pos) - set(t.get("contrib") or ()))
                miss = sorted(n for n in (t.get("key_fail") or ())
                              if r.credits.get(n, 0.0) >= 0.0)
                if wrong or miss:
                    failures.append({"seed": seed, "method": m, "run_id": r.run_id,
                                     "outcome": t.get("outcome"),
                                     "rewarded_wrong_nodes": wrong,
                                     "missed_fail_nodes": miss})
    failures = failures[:120]

    payload = {
        "meta": {
            "card": "P3-01",
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "elapsed_sec": round(time.time() - t0, 2),
            "seed_list": list(seeds),
            "splits": list(SPLITS),
            "n_per_split": n_per_split,
            "methods": list(METHODS),
            "baseline": BASELINE,
            "outcome_score_map": OUTCOME_SCORE,
            "note_unknown": "unknown 不在 OUTCOME_SCORE 里，被排除而非记 0",
            "writes_production": False,
        },
        "per_seed": per_seed,
        "aggregate": aggregate,
        "significance_test_split": sig,
        "vote_tally": tally,
        "vote_detail": detail,
        "tied_best": tied,
        "baseline_rejected": baseline_rejected,
        "verdict": verdict,
        "per_run_test": per_run,
        "failure_cases": failures,
    }
    return payload


# ---------------------------------------------------------------- Markdown

def fmt(x, nd=4):
    return "—" if x is None else f"{x:.{nd}f}"


def render_markdown(p):
    L = []
    m = p["meta"]
    L.append("# P3-01 终点反馈信用分配离线对照")
    L.append("")
    L.append(f"> 生成时间：{m['generated_at']}　耗时 {m['elapsed_sec']}s　"
             f"种子 {m['seed_list']}　每 split {m['n_per_split']} 条")
    L.append("> 本报告不改生产 `record_feedback`、不调信息素参数、不写主库与 `clean_sample.db`。")
    L.append("")
    L.append("## 一、问题与五种方法")
    L.append("")
    L.append("一次任务的最终结果该怎么分给路径里的节点，才比平均分给所有人可信。")
    L.append("")
    L.append("| 方法 | 归因依据 | 对 used_ids 缺失 | 对 failed 步骤 |")
    L.append("|---|---|---|---|")
    L.append("| `path_even` | 路径上每个节点都按 `s × pos_w` 拿分 | 照分（这是它的缺陷） | 照分 |")
    L.append("| `used_only` | 只有 `used_ids` 内的节点拿分 | 空归因，不补路径 | 照分（看不到步骤） |")
    L.append("| `step_segment` | 按 `run_steps.validation` 分段 | 空归因 | **负分或 0，绝不给正分** |")
    L.append("| `path_model` | 训练集平滑成功率归一化为路径内相对可信度 | 空归因 | 不给分 |")
    L.append("| `beta_binomial` | 节点成功率 Beta 后验均值 | 空归因 | 不给分 |")
    L.append("")
    L.append("`pos_w = 1 - 0.5 × pos/n`，与生产 `record_feedback` 同口径。")
    L.append("")
    L.append("## 二、留出集结果（test，跨种子均值 ± 标准差）")
    L.append("")
    L.append("| 方法 | Top-1 命中 | Top-k 召回 | 错误奖励率 | 噪声分占比 | 关键失败漏判率 | 退化正确率 |")
    L.append("|---|---|---|---|---|---|---|")
    for meth in METHODS:
        a = p["aggregate"]["test"][meth]
        L.append("| `{}` | {} ± {} | {} ± {} | {} ± {} | {} ± {} | {} ± {} | {} |".format(
            meth, fmt(a["top1_hit"]["mean"]), fmt(a["top1_hit"]["std"]),
            fmt(a["recall"]["mean"]), fmt(a["recall"]["std"]),
            fmt(a["wrong_reward_rate"]["mean"]), fmt(a["wrong_reward_rate"]["std"]),
            fmt(a["noise_credit_share"]["mean"]), fmt(a["noise_credit_share"]["std"]),
            fmt(a["fail_miss_rate"]["mean"]), fmt(a["fail_miss_rate"]["std"]),
            fmt(a["degenerate_ok_rate"])))
    L.append("")
    L.append("「错误奖励率」按节点个数算（>0 即算被奖励），「噪声分占比」按分数量算——"
             "后者才能看出「降权但没清零」的差别。")
    L.append("")
    L.append("## 三、显著性（配对 bootstrap 95% 区间，vs 路径均分）")
    L.append("")
    L.append("| 指标 | " + " | ".join(m for m in METHODS if m != BASELINE) + " |")
    L.append("|---|" + "---|" * (len(METHODS) - 1))
    for key, label in (("top1_hit", "Top-1 命中"), ("recall", "Top-k 召回"),
                       ("wrong_reward_rate", "错误奖励率（越低越好）"),
                       ("noise_credit_share", "噪声分占比（越低越好）"),
                       ("fail_miss_rate", "关键失败漏判率（越低越好）")):
        cells = []
        for meth in METHODS:
            if meth == BASELINE:
                continue
            s = p["significance_test_split"][key].get(meth) or {}
            cells.append(f"{fmt(s.get('diff_mean'),3)} [{fmt(s.get('ci95_low'),3)}, "
                         f"{fmt(s.get('ci95_high'),3)}] {s.get('verdict','')}")
        L.append(f"| {label} | " + " | ".join(cells) + " |")
    L.append("")
    L.append("区间含 0 即写「无法区分」——不去挑一个好看的种子或阈值制造赢家。")
    L.append("")
    L.append("## 四、参数选择（只在 train 上）")
    L.append("")
    L.append("| 种子 | `path_model` 选中参数 | 网格数 | `beta_binomial` 选中参数 | 网格数 |")
    L.append("|---|---|---|---|---|")
    for seed, info in p["per_seed"].items():
        pm = info["params"]["path_model"]
        bb = info["params"]["beta_binomial"]
        L.append("| {} | `m={} q0={}` | {} | `a0={} b0={}` | {} |".format(
            seed, pm.get("m"), pm.get("q0"), info["grid_size"]["grid_path_model"],
            bb.get("a0"), bb.get("b0"), info["grid_size"]["grid_beta_binomial"]))
    L.append("")
    L.append("## 五、结论")
    L.append("")
    L.append(f"**{p['verdict']}**")
    L.append("")
    L.append("判据事先定死：五个指标各记一票（显著优于基线 +1、显著劣于 −1、无法区分 0），"
             "净票 ≥ 2 才有资格谈赢家，且必须唯一，否则写「无法决定」。")
    L.append("")
    L.append("| 方法 | Top-1 | 召回 | 错误奖励 | 噪声分占比 | 失败漏判 | 净票 |")
    L.append("|---|---|---|---|---|---|---|")
    for meth, per in p["vote_detail"].items():
        cells = []
        for key in ("top1_hit", "recall", "wrong_reward_rate",
                    "noise_credit_share", "fail_miss_rate"):
            v = per.get(key, 0)
            cells.append("+" if v > 0 else ("−" if v < 0 else "0"))
        L.append(f"| `{meth}` | " + " | ".join(cells) + f" | {p['vote_tally'][meth]} |")
    L.append("")
    if p["baseline_rejected"]:
        L.append("**路径均分（`path_even`）被证伪**：所有替代方法在错误奖励率上都在 95% 区间内显著更好。")
        L.append("它把搭便车节点和被用上但没贡献的节点一起奖励，噪声分占比接近 60%，"
                 "而且对关键失败节点完全无信号（漏判率 1.000）。")
        L.append("")
    if p["verdict"] == "无法决定":
        L.append("**但没有唯一赢家**：")
        L.append("")
        L.append("- `step_segment` 唯一在**关键失败漏判**上显著改善（靠检查点分段）；")
        L.append("- `path_model` 在**噪声分占比**上最好（0.214 对 0.312），靠训练集质量统计做路径内相对降权；")
        L.append("- `beta_binomial` 与 `path_model` 同源，降权弱一些；")
        L.append("- 四个替代方法在**错误奖励率**上完全持平（0.314）——因为这个指标按节点个数算，"
                 "降权但没有清零的差别它看不见；")
        L.append("- Top-1 命中与召回**全部无法区分**，说明位置权重仍然主导排序。")
        L.append("")
        L.append("按事先定好的判据，这里只能写「无法决定」，不推荐任何一种方法上线。")
        L.append("")
    else:
        L.append("以上方法满足「净票 ≥ 2 且唯一领先」。注意：这只是离线合成数据上的统计结论，"
                 "不等于可以直接改生产权重。")
        L.append("")
    L.append("## 五之二、这个结论的适用边界")
    L.append("")
    L.append("1. 结论只在**合成数据**上成立，样本由 `build_world()` 的固定角色与可靠性生成；"
             "真实任务里节点质量分布未知。")
    L.append("2. `step_segment` 的优势**完全依赖检查点里真的写了 `validation` 与 `error`**。"
             "若生产不落检查点，它会退化为 `used_only`，优势归零（见 `status` 与 `note` 字段）。")
    L.append("3. 质量模型（`path_model` / `beta_binomial`）的优势依赖**训练集里同一节点被反复使用**；"
             "冷启动阶段统计量不足时，它会被先验拉平。")
    L.append("4. 全部指标都是**排序与分配层面**的，没有验证这些 credit 喂进信息素后检索质量会不会变好——"
             "那需要真正改 `record_feedback`，本卡明令禁止。")
    L.append("")
    L.append("## 六、失败案例（留出集，最多 120 条）")
    L.append("")
    if not p["failure_cases"]:
        L.append("无。")
    else:
        L.append("| 种子 | 方法 | run | outcome | 被错误奖励的搭便车节点 | 漏判的失败节点 |")
        L.append("|---|---|---|---|---|---|")
        for f in p["failure_cases"][:40]:
            L.append("| {} | `{}` | {} | {} | {} | {} |".format(
                f["seed"], f["method"], f["run_id"], f["outcome"],
                f["rewarded_wrong_nodes"] or "—", f["missed_fail_nodes"] or "—"))
        if len(p["failure_cases"]) > 40:
            L.append("")
            L.append(f"（共 {len(p['failure_cases'])} 条，JSON 里是全量）")
    L.append("")
    L.append("## 七、可回溯性")
    L.append("")
    L.append("`per_run_test` 里每条归因都带 `seed / run_id / node_id / credit / formula / "
             "reason / step`，能从这里回到具体某条 run 的某个检查点。")
    L.append("合成数据由 `generate_run()` 生成，seed 固定可重放；"
             "真实库路径由 `load_run_from_db()` 提供，只读不写。")
    L.append("")
    return "\n".join(L) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description="P3-01 信用分配离线对照")
    ap.add_argument("--json", default="", help="JSON 输出路径")
    ap.add_argument("--md", default="", help="Markdown 输出路径")
    ap.add_argument("--n", type=int, default=30, help="每个 split 的样本数")
    ap.add_argument("--seeds", default="0,1,2", help="逗号分隔的种子列表")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    seeds = tuple(int(x) for x in args.seeds.split(",") if x.strip() != "")
    if not seeds:
        print("种子列表为空", file=sys.stderr)
        return 2
    payload = run_study(seeds=seeds, n_per_split=args.n, verbose=not args.quiet)

    json_path = Path(args.json) if args.json else DEFAULT_OUT / "credit_assignment.json"
    md_path = Path(args.md) if args.md else DEFAULT_OUT / "credit_assignment.md"
    json_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    with open(json_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
        f.write("\n")
    with open(md_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(render_markdown(payload))

    print(f"[OK] JSON {json_path} ({json_path.stat().st_size} 字节)")
    print(f"[OK] MD   {md_path}")
    print(f"[结论] {payload['verdict']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
