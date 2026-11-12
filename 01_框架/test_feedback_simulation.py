# -*- coding: utf-8 -*-
"""3.18 P3-02 三档控制实验套件。

锁住这些行为：
  - 仿真器与生产 record_feedback 逐项等价：信息素、逐节点改写次数、边权、检索排序；
  - used_ids=[] 与 used_ids=None 都不许动权重（生产此时只记事件）；
  - success 只奖励被采用节点，partial 中位不加不减，failed 只罚不奖；
  - 未被采用的路径节点只减不增，绝不因为「走过这条路」拿正分；
  - 世界可复现：同 seed/rep 两次完全一致，五种方法看到同一批输入；
  - 判据在结果前固定，evaluate 对乱序/基线分离的数据能判否；
  - 跑研究只碰临时库，clean_sample.db 字节不变；
  - 本套件已登记进 check_all 门禁。

P3_STUDY_PATH 环境变量只给变异验证用：把它指向一份改坏的副本，
本套件必须报红——这是「先红后绿」里红的那一半。
"""
import hashlib
import importlib.util
import os
import random
import re
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for p in (HERE, ROOT / "tools"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


def _load_study():
    override = os.environ.get("P3_STUDY_PATH")
    if override:
        spec = importlib.util.spec_from_file_location("p3_study_under_test", override)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    import feedback_simulation_study as mod
    return mod


fs = _load_study()
import credit_assignment_study as cas

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print(f"[PASS] {name}")
    else:
        FAIL.append(name)
        print(f"[FAIL] {name} {detail}")


def run(tier="high", core=1, path=(1, 10, 11), used=None, outcome=None):
    return {
        "run_id": 1, "tier": tier, "core": core, "path": tuple(path),
        "used_ids": list(used) if used is not None else None,
        "outcome": outcome or fs.OUTCOME[tier],
    }


def delta_of(deltas, nid):
    for n, d in deltas:
        if n == nid:
            return d
    return None


def main():
    # ------------------------------------------------ 1 等价性
    eq = fs.equivalence_check()
    check("1 仿真器与生产 record_feedback 等价性通过", eq["passed"], eq)
    check("2 信息素逐节点一致", eq["tau_max_diff"] < 1e-12, eq["tau_max_diff"])
    check("3 边权逐键一致", eq["edge_max_diff"] < 1e-12, eq["edge_max_diff"])
    check("4 逐节点改写次数一致", eq["changes_match"],
          (eq["prod_changes"], eq["sim_changes"]))
    check("5 检索排序一致", eq["prod_order"] == eq["sim_order"],
          (eq["prod_order"], eq["sim_order"]))
    check("6 检索分数一致", eq["score_max_diff"] is not None
          and eq["score_max_diff"] < 1e-9, eq["score_max_diff"])

    # ------------------------------------------------ 2 空采用的语义
    check("7 used_ids=[] 时生产语义返回 None（不罚不奖）",
          fs.credit_current_prod(run(used=[]), {}) is None)
    check("8 used_ids 缺失时返回 None",
          fs.credit_current_prod(run(used=None), {}) is None)

    tau = {n: fs.TAU_INIT for n in fs.ALL_NODES}
    edges = {}
    empty_run = run(used=[], outcome="success")
    fs.apply_run(tau, edges, empty_run, fs.credit_current_prod(empty_run, {}))
    check("9 空采用的 run 一条信息素都不改",
          all(abs(tau[n] - fs.TAU_INIT) < 1e-12 for n in fs.ALL_NODES))

    # ------------------------------------------------ 3 增量符号
    tau = {n: fs.TAU_INIT for n in fs.ALL_NODES}
    edges = {}
    succ = run(core=1, path=(1, 10, 11), used=[1], outcome="success")
    deltas = fs.apply_run(tau, edges, succ, fs.credit_current_prod(succ, {}))
    check("10 未采用的路径节点只减不增",
          (delta_of(deltas, 10) or 0) < 0 and (delta_of(deltas, 11) or 0) < 0,
          deltas)
    check("11 成功 run 的采用节点拿到正增量", (delta_of(deltas, 1) or 0) > 0, deltas)

    tau = {n: fs.TAU_INIT for n in fs.ALL_NODES}
    edges = {}
    mid = run(tier="mid", core=4, path=(4, 10, 11), used=[4], outcome="partial")
    deltas = fs.apply_run(tau, edges, mid, fs.credit_current_prod(mid, {}))
    check("12 partial 的采用节点中位不加不减",
          abs(delta_of(deltas, 4) or 0) < 1e-12, deltas)

    tau = {n: fs.TAU_INIT for n in fs.ALL_NODES}
    edges = {}
    low = run(tier="low", core=7, path=(7, 10, 11), used=[7], outcome="failed")
    deltas = fs.apply_run(tau, edges, low, fs.credit_current_prod(low, {}))
    check("13 failed 的采用节点只罚不奖", (delta_of(deltas, 7) or 0) < 0, deltas)

    check("14 位置权重随位置单调递减",
          fs.pos_weight(0, 3) > fs.pos_weight(1, 3) > fs.pos_weight(2, 3))

    # ------------------------------------------------ 4 世界可复现
    a = fs.build_runs(0, 0)
    b = fs.build_runs(0, 0)
    check("15 同 seed/rep 两次 build_runs 完全一致", a == b)
    check("16 每批三档各 10 条、共 30 条",
          len(a) == 30 and all(sum(1 for r in a if r["tier"] == t) == 10
                               for t in fs.TIERS), len(a))
    check("17 每条 run 路径都含档位节点与搭便车/失败源",
          all(len(r["path"]) == 4 and fs.RIDER in r["path"] and fs.FAILSRC in r["path"]
              for r in a), sorted({len(r["path"]) for r in a}))
    sig = {repr(fs.to_input(r)) for r in a}
    check("18 to_input 与归因方法无关（同一批输入指纹唯一）",
          len(sig) == len(a), (len(sig), len(a)))

    # ------------------------------------------------ 5 基线与判据
    base = fs.simulate("no_learning", a)
    check("19 基线 n-learning 三档都停在 tau_init",
          all(abs(base["tau"][n] - fs.TAU_INIT) < 1e-12 for n in fs.ALL_NODES))

    crit = fs.experiment_criteria()
    check("20 主判据五项、键名与任务卡第六节逐条对应",
          list(crit) == ["P1_monotonic", "P2_gap", "P3_bootstrap",
                         "P4_direction", "P5_no_error_reinforce"], list(crit))
    check("21 判据阈值写死在模块常量里（0.10 门槛 + 2000 次 bootstrap）",
          fs.GAP_MIN == 0.10 and fs.BOOTSTRAP_ITERS == 2000
          and fs.BOOTSTRAP_ALPHA == 0.05
          and fs.GAP_SPREAD_MAX == 0.30 and fs.MID_SPREAD_MAX == 0.10,
          (fs.GAP_MIN, fs.BOOTSTRAP_ITERS, fs.BOOTSTRAP_ALPHA))

    # ------------------------------------------------ 6 evaluate 的判定能力
    def seed_stat(high, mid, low):
        return {"tiers": {"high": high, "mid": mid, "low": low},
                "gap": high - low,
                "errors": {"rider": 0, "failsrc": 0, "lowtier": 0, "total": 0},
                "reps": 100}

    def batch_series(method, tiers, n=100):
        return [{"method": method, "seed": 0, "rep": i, "tiers": dict(tiers)}
                for i in range(n)]

    good = {"no_learning": {str(s): seed_stat(1.0, 1.0, 1.0) for s in (0, 1, 2)},
            "current_prod": {str(s): seed_stat(1.6, 1.0, 0.4) for s in (0, 1, 2)}}
    good_batches = batch_series("current_prod", {"high": 1.6, "mid": 1.0, "low": 0.4})
    ev = fs.evaluate(good, good_batches)
    check("22 evaluate 对干净分离的数据判通过",
          ev["control"]["pass"] and ev["per_method"]["current_prod"]["pass"], ev)

    bad = {"no_learning": good["no_learning"],
           "current_prod": {str(s): seed_stat(1.0, 1.5, 0.4) for s in (0, 1, 2)}}
    ev_bad = fs.evaluate(bad, good_batches)
    check("23 evaluate 对乱序数据判不通过",
          not ev_bad["per_method"]["current_prod"]["pass"]
          and not ev_bad["per_method"]["current_prod"]["P1_monotonic"],
          ev_bad["per_method"])

    base_split = {"no_learning": {str(s): seed_stat(1.2, 1.0, 0.8) for s in (0, 1, 2)},
                  "current_prod": good["current_prod"]}
    check("24 基线自己分离时对照校验判失败（实验无效）",
          fs.evaluate(base_split, good_batches)["control"]["pass"] is False)

    swing = (batch_series("current_prod", {"high": 2.2, "mid": 1.0, "low": 1.0}, 50)
             + batch_series("current_prod", {"high": 1.0, "mid": 1.0, "low": 2.2}, 50))
    check("24b 配对 bootstrap：全同批次下界≈真差，零均值波动批次下界<0",
          abs(fs.paired_bootstrap_lower(good_batches, "current_prod") - 1.2) < 1e-9
          and fs.paired_bootstrap_lower(swing, "current_prod") < 0,
          (fs.paired_bootstrap_lower(good_batches, "current_prod"),
           fs.paired_bootstrap_lower(swing, "current_prod")))

    # ------------------------------------------------ 7 错误强化计数
    ev_run = [{"run": {"outcome": "failed"},
               "deltas": [(fs.RIDER, 0.1), (fs.FAILSRC, 0.2), (7, 0.3), (1, -0.1)]}]
    err = fs.error_events(ev_run)
    check("25 error_events 抓到搭便车/失败源/低档正增量",
          err["rider"] == 1 and err["failsrc"] == 1 and err["lowtier"] == 1
          and err["total"] == 3, err)

    clean_run = [{"run": {"outcome": "failed"},
                  "deltas": [(fs.RIDER, -0.1), (fs.FAILSRC, 0.0), (1, -0.2)]}]
    err0 = fs.error_events(clean_run)
    check("26 只有负增量时错误强化计数为 0", err0["total"] == 0, err0)

    # ------------------------------------------------ 8 可复现与只读
    s1 = fs.simulate("path_model", a)
    s2 = fs.simulate("path_model", a)
    check("27 同输入两次 simulate 逐节点一致", s1["tau"] == s2["tau"])

    state = random.getstate()
    fs.simulate("beta_binomial", a)
    check("28 跑仿真不动模块级 random 状态", random.getstate() == state)

    clean_db = ROOT / "05_运行数据" / "clean_sample.db"
    h0 = hashlib.sha256(clean_db.read_bytes()).hexdigest()
    result = fs.run_study(seeds=(0,), repeats=1)
    h1 = hashlib.sha256(clean_db.read_bytes()).hexdigest()
    check("29 跑研究不碰干净的样本库", h0 == h1, (h0[:12], h1[:12]))

    check("30 run_study 结构完整、六方法齐全",
          set(result) >= {"equivalence", "criteria", "summary", "evaluation", "meta", "batches"}
          and set(result["summary"]) == set(fs.METHODS)
          and len(result["evaluation"]["per_method"]) == len(fs.METHODS) - 1,
          list(result))

    # ------------------------------------------------ 9 门禁已登记
    csrc = (ROOT / "tools" / "check_all.py").read_text(encoding="utf-8")
    check("31 本套件已登记进 check_all 的 SUITES",
          "test_feedback_simulation.py" in csrc, "未登记")
    m = re.search(r"EXPECTED\s*=\s*\{([^}]*)\}", csrc, re.S)
    check("32 EXPECTED 里给本套件写了期望数",
          m is not None and "test_feedback_simulation.py" in m.group(1),
          m.group(1)[:200] if m else "未找到 EXPECTED")

    # ------------------------------------------------ 10 P3-02B 三世界与混合路径
    many = [r for s in (0, 1, 2) for p in (0, 1, 2) for r in fs.build_runs(s, p)]
    check("33 混合路径四段、含搭便车与失败源、两个质量节点不同档",
          all(len(r["path"]) == 4 and fs.RIDER in r["path"] and fs.FAILSRC in r["path"]
              and fs.tier_of(r["core"]) != fs.tier_of(r["decoy"]) for r in many))
    rp = {tuple(r["path"]).index(fs.RIDER) for r in many}
    fp = {tuple(r["path"]).index(fs.FAILSRC) for r in many}
    check("34 搭便车与失败源的位置随机（四个位置都出现过）",
          rp == {0, 1, 2, 3} and fp == {0, 1, 2, 3}, (sorted(rp), sorted(fp)))
    check("35 结果不由档位一对一决定（高档出现失败、低档出现成功）",
          any(r["tier"] == "high" and r["outcome"] == "failed" for r in many)
          and any(r["tier"] == "low" and r["outcome"] == "success" for r in many))
    check("36 冲突样本被如实标记",
          all(r["conflict"] == ((r["tier"] == "high" and r["outcome"] == "failed")
                                or (r["tier"] == "low" and r["outcome"] == "success"))
              for r in many))
    check("37 三世界齐备、主世界在列表里",
          set(fs.WORLDS) == {"null", "overlap", "easy"} and fs.PRIMARY_WORLD in fs.WORLDS,
          list(fs.WORLDS))
    pn = {t: fs.outcome_probs(fs.node_quality(fs.CORE[t][0], "null"), "null")
          for t in fs.TIERS}
    check("38 空世界三档同一结果分布（没有可学的真实差异）",
          len(set(pn.values())) == 1, pn)
    oh = fs.outcome_probs(fs.node_quality(fs.CORE["high"][0], "overlap"), "overlap")
    ol = fs.outcome_probs(fs.node_quality(fs.CORE["low"][0], "overlap"), "overlap")
    check("39 重叠世界有可测区分力但不干净（高档仍会失败、低档仍会成功）",
          oh[0] > ol[0] and oh[2] > 0 and ol[0] > 0, (oh, ol))
    eh = fs.outcome_probs(fs.node_quality(fs.CORE["high"][0], "easy"), "easy")
    el = fs.outcome_probs(fs.node_quality(fs.CORE["low"][0], "easy"), "easy")
    check("40 易世界高档成功概率严格高于低档", eh[0] > el[0], (eh, el))

    # ------------------------------------------------ 11 独立冻结评价集
    check("41 评价查询与训练查询不相交、且无重复",
          fs.TRAIN_QUERY not in fs.EVAL_QUERIES
          and len(set(fs.EVAL_QUERIES)) == len(fs.EVAL_QUERIES),
          len(fs.EVAL_QUERIES))
    check("42 评价装置指纹与冻结值一致",
          fs.eval_fingerprint() == fs.EVAL_FINGERPRINT, fs.eval_fingerprint()[:16])
    tau_flat = {n: fs.TAU_INIT for n in fs.ALL_NODES}
    tau_hi = dict(tau_flat)
    tau_hi[fs.CORE["high"][0]] = fs.TAU_MAX
    check("43 评价排序只由信息素决定（改信息素就改排序）",
          fs.eval_rank(tau_flat) != fs.eval_rank(tau_hi))
    check("44 不同评价查询给出不同基线排序（破平局是查询相关的对照）",
          len({fs.eval_rank(tau_hi, q) for q in fs.EVAL_QUERIES[:20]}) > 1)
    base = fs.eval_metrics(tau_flat)
    check("45 评价集本身不偏向任何一档（基线 top1 高低档率都在 0.2~0.8）",
          0.2 <= base["top1_high_rate"] <= 0.8
          and 0.2 <= base["top1_low_rate"] <= 0.8,
          (base["top1_high_rate"], base["top1_low_rate"]))
    snap = fs.eval_snapshot(tau_hi)
    check("46b 评价快照带 Top-1 与 Top-5 的三档组成",
          snap["top1_tier"] in ("high", "mid", "low", "noise")
          and set(snap["top5_tiers"]) == {"high", "mid", "low", "noise"}, snap)

    # ------------------------------------------------ 12 passed 被拒与 high 不退化
    check("46 当前代码 high 档 validation 是 success",
          fs.step_validation("high") == "success", fs.step_validation("high"))
    src = (ROOT / "tools" / "feedback_simulation_study.py").read_text(encoding="utf-8")
    old_line = 'VALIDATION = {"high": "success", "mid": "partial", "low": "failed"}'
    mut_src = src.replace(old_line,
                          'VALIDATION = {"high": "passed", "mid": "partial", "low": "failed"}')
    check("47 变异副本确实把 high 改回 passed", mut_src != src)
    mut_dir = Path(tempfile.mkdtemp())
    mut_path = mut_dir / "fs_mut.py"
    mut_path.write_text(mut_src, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("fs_mut", mut_path)
    fsm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fsm)
    raised = False
    try:
        fsm.step_validation("high")
    except ValueError as exc:
        raised = "passed" in str(exc)
    check("48 passed 被当场拒绝，不流进 step_segment", raised)

    high_runs = [r for r in many if r["tier"] == "high"
                 and r["outcome"] != "unknown" and r["used_ids"]]
    degraded = 0
    for r in high_runs:
        inp = cas.make_input(cas.RunRecord(
            run_id=r["run_id"], query=fs.TRAIN_QUERY, path=tuple(r["path"]),
            used_ids=tuple(r["used_ids"]),
            steps=(cas.StepRecord(step_index=1, node_ids=(r["core"],),
                                  validation="passed"),),
            tool_calls=(), outcome=r["outcome"], verified_by="user"))
        if cas.assign_step_segment(inp).credits == cas.assign_used_only(inp).credits:
            degraded += 1
    check("49 一旦 validation=passed，step_segment 整档退化为 used_only（先红证据）",
          degraded == len(high_runs), f"{degraded}/{len(high_runs)} 条相同")

    fixed = [r for r in high_runs
             if fs.credit_from_assigner("step_segment", r, {})
             != fs.credit_from_assigner("used_only", r, {})]
    check("50 修好之后 high 档 step_segment 不再等价于 used_only",
          len(fixed) > 0, f"{len(fixed)}/{len(high_runs)} 条不同")

    # ------------------------------------------------ 13 协议冻结
    check("51 协议哈希与冻结值逐字一致",
          fs.protocol_sha256() == fs.PROTOCOL_SHA256, fs.protocol_sha256()[:16])
    check("52 冻结协议在盘上且 protocol_ok() 为真", fs.protocol_ok() is True)

    print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
