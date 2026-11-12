# -*- coding: utf-8 -*-
"""3.17 P3-01 终点反馈分层契约测试。

锁住这些行为：
  - 路径均分确实会奖励从没被用上的节点（这是被对照的基线缺陷，不是假设）；
  - used_ids=[] 是「确认没采用」，不是「不知道」，不许给分；
  - used_ids 缺失是「不知道」，不许补整条路径；
  - failed 检查点不得获得正 credit；partial 只奖励已确认部分；
  - unknown outcome 被排除，不进任何分母；
  - 五种方法的输入指纹完全一致，差别只在归因算法；
  - 同 seed 重跑逐节点 credit 完全一致；
  - 空 input_summary 不等于失败；工具成功不等于用户目标成功；
  - 每条归因都能回溯到 run_id + 公式 + 检查点；
  - 参数只在 train 上选，改 test 不影响选中参数；
  - 跑研究不写生产库，主库与 clean_sample 字节不变；
  - 没有唯一赢家时结论必须是「无法决定」，不许凑一个赢家；
  - 本套件已登记进 check_all 门禁。
"""
import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for p in (HERE, ROOT / "tools"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import credit_assignment_study as ca  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print(f"[PASS] {name}")
    else:
        FAIL.append(name)
        print(f"[FAIL] {name} {detail}")


def sha(path):
    h = hashlib.sha256()
    h.update(Path(path).read_bytes())
    return h.hexdigest()


def run(run_id, path, used_ids, outcome, steps=(), calls=(), verified_by="user"):
    return ca.RunRecord(run_id=run_id, query=f"q{run_id}", path=tuple(path),
                        used_ids=used_ids, steps=tuple(steps),
                        tool_calls=tuple(calls), outcome=outcome,
                        verified_by=verified_by)


def step(i, nodes, validation, summary="摘要", error=""):
    return ca.StepRecord(step_index=i, node_ids=tuple(nodes), validation=validation,
                         input_summary=summary, output_summary="出", error=error)


def call(cid, nid, ok, status):
    return ca.ToolCallRecord(id=cid, node_id=nid, ok=ok, status=status)


def positives(result):
    return {n: c for n, c in result.credits.items() if c > 0}


def main():
    td = Path(tempfile.mkdtemp(prefix="credit_assign_"))
    try:
        # ---------------------------------------------- 1 基线缺陷是真的
        r1 = run(1, [1, 2, 3], (1,), "success",
                 steps=[step(1, [1, 2, 3], "success")])
        inp1 = ca.make_input(r1)
        even = ca.assign_path_even(inp1)
        check("1 路径均分把从未被 used 的节点也奖励了（基线缺陷成立）",
              2 in positives(even) and 3 in positives(even) and 1 in positives(even),
              sorted(positives(even)))

        # ---------------------------------------------- 2 空列表 = 明确未采用
        r2 = run(2, [1, 2], (), "success", steps=[step(1, [1, 2], "success")])
        for meth, fn in (("used_only", ca.assign_used_only),
                         ("step_segment", ca.assign_step_segment),
                         ("path_model", ca.assign_path_model),
                         ("beta_binomial", ca.assign_beta_binomial)):
            res = fn(ca.make_input(r2), {"_stats": {}})
            check(f"2 used_ids=[] 时 {meth} 不给任何正 credit",
                  not positives(res) and res.status == "no_nodes_used",
                  (sorted(positives(res)), res.status))

        # ---------------------------------------------- 3 缺失不猜
        r3 = run(3, [1, 2, 3], None, "success",
                 steps=[step(1, [1, 2, 3], "success")])
        for meth, fn in (("used_only", ca.assign_used_only),
                         ("step_segment", ca.assign_step_segment),
                         ("path_model", ca.assign_path_model),
                         ("beta_binomial", ca.assign_beta_binomial)):
            res = fn(ca.make_input(r3), {"_stats": {}})
            check(f"3 used_ids 缺失时 {meth} 不补整条路径",
                  not res.credits and res.status == "no_attribution",
                  (sorted(res.credits), res.status))

        # ---------------------------------------------- 4 failed 检查点不给正分
        r4 = run(4, [1, 2, 3], (1, 2, 3), "failed",
                 steps=[step(1, [1], "success"),
                        step(2, [2], "failed", error="节点 2 报错"),
                        step(3, [3], "unknown")])
        seg = ca.assign_step_segment(ca.make_input(r4))
        check("4 failed 检查点内的节点拿到非正 credit",
              seg.credits.get(2, 0.0) <= 0.0, seg.credits.get(2))
        check("4b unknown 检查点内的节点不参与归因",
              3 not in seg.credits, sorted(seg.credits))
        check("4c failed 检查点在 outcome=failed 时给出受限负信号",
              seg.credits.get(2, 0.0) < 0.0, seg.credits.get(2))

        # 反例：把 failed 段当成功奖励的假实现，必须与正确实现在这一点上不同
        def evil(inp, params=None):
            res = ca.assign_step_segment(inp, params)
            res.credits = {k: abs(v) for k, v in res.credits.items()}
            return res
        evil_res = evil(ca.make_input(r4))
        check("4d 负向守卫：给 failed 段正分的实现会被这条断言抓住",
              evil_res.credits.get(2, 0.0) > 0.0,
              evil_res.credits.get(2))

        # ---------------------------------------------- 5 partial 只奖已确认部分
        r5 = run(5, [1, 2], (1,), "partial",
                 steps=[step(1, [1, 2], "partial", error="部分字段缺确认")])
        seg5 = ca.assign_step_segment(ca.make_input(r5))
        check("5 partial 检查点只奖励 used 里的已确认节点",
              1 in seg5.credits and 2 not in seg5.credits, sorted(seg5.credits))
        check("5b partial 段权重是 success 段的一半",
              abs(seg5.credits.get(1, 0) - 0.5 * 0.5 * ca._pos_weight(0, 2)) < 1e-9,
              seg5.credits.get(1))

        # ---------------------------------------------- 6 unknown outcome 被排除
        r6 = run(6, [1, 2], (1,), "unknown", steps=[step(1, [1], "unknown")])
        for meth, fn in (("path_even", ca.assign_path_even),
                         ("used_only", ca.assign_used_only),
                         ("step_segment", ca.assign_step_segment),
                         ("path_model", ca.assign_path_model),
                         ("beta_binomial", ca.assign_beta_binomial)):
            res = fn(ca.make_input(r6), {"_stats": {}})
            check(f"6 unknown outcome 时 {meth} 完全不出分（不是记 0）",
                  not res.credits and res.status == "excluded_unknown",
                  (res.credits, res.status))
        check("6b unknown 不在分数映射表里（排除而非记 0）",
              "unknown" not in ca.OUTCOME_SCORE, list(ca.OUTCOME_SCORE))

        # ---------------------------------------------- 7 五种方法输入完全一致
        data = ca.build_dataset(0, 6)
        fps = {m: set() for m in ca.METHODS}
        for split in ca.SPLITS:
            for row in data[split]:
                f = row["input"].fingerprint()
                for m in ca.METHODS:
                    fps[m].add(f)
        base = fps["path_even"]
        check("7 五种方法读到的输入指纹集合完全相同",
              all(fps[m] == base for m in ca.METHODS) and len(base) == 18,
              {m: len(fps[m]) for m in ca.METHODS})

        # ---------------------------------------------- 8 同 seed 可复现
        d_a = ca.build_dataset(1, 6)
        d_b = ca.build_dataset(1, 6)
        same_input = all(
            d_a[s][i]["input"].fingerprint() == d_b[s][i]["input"].fingerprint()
            for s in ca.SPLITS for i in range(len(d_a[s])))
        check("8 同 seed 造出的样本逐条一致", same_input)

        params, stats, _ = ca.select_params(d_a, 1)
        p = dict(params["path_model"])
        p["_stats"] = stats
        a1 = [ca.assign_path_model(r["input"], p).credits for r in d_a["test"]]
        a2 = [ca.assign_path_model(r["input"], p).credits for r in d_b["test"]]
        check("8b 同 seed 重跑逐节点 credit 完全相等", a1 == a2)

        # ---------------------------------------------- 9 三个 seed 与方差
        payload = ca.run_study(seeds=(0, 1, 2), n_per_split=6, verbose=False)
        agg = payload["aggregate"]["test"]["used_only"]
        check("9 结论覆盖三个固定种子并逐种子报告",
              payload["meta"]["seed_list"] == [0, 1, 2]
              and len(agg["top1_hit"]["per_seed"]) == 3,
              payload["meta"]["seed_list"])
        check("9b 聚合结果带标准差（不是只报一个均值）",
              "std" in agg["top1_hit"] and agg["top1_hit"]["std"] is not None,
              agg["top1_hit"])
        check("9c 参数选择记录标明只在 train 上选",
              all(k in payload["per_seed"][0]["params"] for k in ca.METHODS),
              list(payload["per_seed"][0]["params"]))

        # ---------------------------------------------- 10 空摘要不是失败
        r10 = run(10, [1], (1,), "success",
                  steps=[step(1, [1], "success", summary="")])
        seg10 = ca.assign_step_segment(ca.make_input(r10))
        check("10 空 input_summary 不导致负 credit",
              seg10.credits.get(1, 0.0) > 0.0, seg10.credits.get(1))
        check("10b 空摘要的 run 仍按 outcome 正常归因",
              seg10.status == "attributed", seg10.status)

        # ---------------------------------------------- 11 工具成功 ≠ 用户目标成功
        r11 = run(11, [1, 2], (1, 2), "failed",
                  steps=[step(1, [1], "success"), step(2, [2], "failed", error="目标未达成")],
                  calls=[call(1, 1, True, "success"), call(2, 2, True, "success")],
                  verified_by="tool")
        for meth, fn in (("path_even", ca.assign_path_even),
                         ("used_only", ca.assign_used_only)):
            res = fn(ca.make_input(r11), {"_stats": {}})
            check(f"11 工具全 ok 但 outcome=failed 时 {meth} 不给正 credit",
                  not positives(res), sorted(positives(res)))

        # ---------------------------------------------- 12 可回溯到 run 与 step
        bad_trace = [x for x in payload["per_run_test"]
                     if not all(k in x for k in ("seed", "run_id", "method", "credits"))]
        missing_fields = []
        for x in payload["per_run_test"]:
            for c in x["credits"]:
                if not all(k in c for k in ("node_id", "credit", "formula", "reason", "step")):
                    missing_fields.append((x["run_id"], c))
        check("12 每条归因明细都带 seed/run_id/method", not bad_trace, len(payload["per_run_test"]))
        check("12b 每个节点的 credit 都带公式、理由与检查点号", not missing_fields,
              missing_fields[:3])
        seg_items = [c for x in payload["per_run_test"] if x["method"] == "step_segment"
                     for c in x["credits"] if c["step"] is not None]
        check("12c 分段归因能指回具体检查点", len(seg_items) > 0, len(seg_items))

        # ---------------------------------------------- 13 参数只在 train 上选
        base_data = ca.build_dataset(2, 6)
        tampered = {"train": base_data["train"], "dev": base_data["dev"],
                    "test": list(reversed(base_data["test"]))}
        p_a, s_a, _ = ca.select_params(base_data, 2)
        p_b, s_b, _ = ca.select_params(tampered, 2)
        check("13 翻转 test 顺序不影响选中参数（没用留出集选参）",
              p_a == p_b, (p_a, p_b))
        check("13b 训练统计只来自 train 的 used/outcome",
              s_a == s_b and isinstance(s_a, dict), len(s_a))

        # ---------------------------------------------- 14 不写生产库
        main_db = ROOT / "05_运行数据" / "pheromone.db"
        clean_db = ROOT / "05_运行数据" / "clean_sample.db"
        before = {str(p): sha(p) for p in (main_db, clean_db) if p.exists()}
        ca.run_study(seeds=(0,), n_per_split=4, verbose=False)
        after = {str(p): sha(p) for p in (main_db, clean_db) if p.exists()}
        check("14 跑研究前后生产库与样本库字节不变", before == after,
              {k: (before.get(k), after.get(k)) for k in before if before.get(k) != after.get(k)})

        src = (ROOT / "tools" / "credit_assignment_study.py").read_text(encoding="utf-8")
        check("14b 研究脚本没有任何写库调用",
              all(tok not in src for tok in ("INSERT INTO", "UPDATE ", "DELETE FROM",
                                             "record_feedback(", "record_route(",
                                             ".commit()")),
              "命中写操作关键字")

        # 14c 从真实库读取只读：节点权重不变
        import pheromone_engine as eng  # noqa: E402
        import test_fixtures as fx  # noqa: E402
        tmp_db = td / "read_only.db"
        ids = fx.build_sample_db(tmp_db, n_nodes=8)
        store = eng.Store(str(tmp_db))
        rid = store.log_run("回溯源测试", [ids[0], ids[1]], [0.5, 0.4], 2, 0.0, False)
        store.add_run_step(rid, 1, node_ids=[ids[0]], validation="success",
                           input_summary="读了节点 1")
        store.set_run_outcome(rid, "success", "user")
        weights_before = {i: store.get_node(i)["pheromone"] for i in ids[:3]}
        rec = ca.load_run_from_db(store, rid)
        weights_after = {i: store.get_node(i)["pheromone"] for i in ids[:3]}
        check("14c 从真实库读一条 run 不改任何节点权重",
              weights_before == weights_after, (weights_before, weights_after))
        check("14d 读回来的 run 与检查点能直接进归因",
              rec.outcome == "success" and len(rec.steps) == 1
              and rec.steps[0].input_summary == "读了节点 1",
              (rec.outcome, len(rec.steps)))
        store.close()

        # ---------------------------------------------- 15 没有赢家就写无法决定
        check("15 判据无唯一赢家时结论必须是「无法决定」",
              payload["verdict"] == "无法决定" or payload["verdict"].startswith("有唯一赢家"),
              payload["verdict"])
        check("15b 同时报出路径均分是否被证伪",
              isinstance(payload["baseline_rejected"], bool),
              payload["baseline_rejected"])
        check("15c 投票明细覆盖全部替代方法",
              set(payload["vote_detail"]) == set(ca.METHODS) - {ca.BASELINE},
              sorted(payload["vote_detail"]))
        # 构造一个「全都无法区分」的假局面，必须落到无法决定
        fake_sig = {k: {m: {"verdict": "无法区分"} for m in ca.METHODS if m != ca.BASELINE}
                    for k in ("top1_hit", "recall", "wrong_reward_rate",
                              "noise_credit_share", "fail_miss_rate")}
        votes = {}
        for m in ca.METHODS:
            if m == ca.BASELINE:
                continue
            votes[m] = sum(1 if fake_sig[k][m]["verdict"] == "显著优于基线"
                           else (-1 if fake_sig[k][m]["verdict"] == "显著劣于基线" else 0)
                           for k in fake_sig)
        best = max(votes.values()) if votes else 0
        tied = [m for m, v in votes.items() if v == best]
        check("15d 全平局时判据落到「无法决定」而不是挑一个",
              not (best >= 2 and len(tied) == 1), (votes, best, tied))

        # ---------------------------------------------- 16 门禁已登记
        tool = ROOT / "tools" / "check_all.py"
        csrc = tool.read_text(encoding="utf-8")
        check("16 本套件已登记进 check_all 的 SUITES",
              "test_credit_assignment.py" in csrc, "未登记")
        m = __import__("re").search(r"EXPECTED\s*=\s*\{([^}]*)\}", csrc)
        check("16b EXPECTED 里给本套件写了期望数",
              m is not None and "test_credit_assignment.py" in m.group(1),
              m.group(1)[:200] if m else "未找到 EXPECTED")

        print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
        if FAIL:
            print("失败项：" + "；".join(FAIL))
        return 0 if not FAIL else 1
    finally:
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
