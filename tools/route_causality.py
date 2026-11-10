# -*- coding: utf-8 -*-
"""P1-08R 五臂检索因果对照（离线，只读源库临时副本）。

五臂：
  route            当前生产：蚂蚁票 + 相似度各半，全范数
  lexical          纯字面相似度排序
  route_shuffled   route，但蚂蚁票按固定种子打乱分配
  lexical_knownonly 纯字面，查询范数只含库内二元组
  route_knownonly  route，查询范数只含库内二元组

种子 0/1/2：每个 (臂, 种子) 组合都从源库新复制一份副本、新建 Engine，
避免同一 Engine 的 rng 状态与 pheromone 热度跨臂串味。

不改生产：不动 refuse_floor / eta / rho / k / seed / schema，只在临时副本写。
退出码：0 跑完；2 环境缺失或题面非法。
"""
import argparse
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

_sys_out = sys.stdout
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "01_框架"))
import pheromone_engine as m  # noqa: E402

ARMS = ("route", "lexical", "route_shuffled", "lexical_knownonly", "route_knownonly")
ROUTE_ARMS = ("route", "route_shuffled", "route_knownonly")
SEEDS = (0, 1, 2)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def top_from_sim(sim, k):
    """与 eval_tasks._top_from_sim 同口径：只留分数 > 0 的。"""
    ranked = sorted(sim.items(), key=lambda kv: kv[1], reverse=True)
    top = [i for i, s in ranked[:k] if s > 0]
    return top, ("matched" if top else "insufficient")


def judge(task, top, status):
    """与 eval_tasks._judge 同口径。"""
    if task["expect"] == "answer":
        exp = set(task["expected_node_ids"])
        hit = exp & set(top)
        return {
            "recall": (len(hit) / len(exp)) if exp else None,
            "success": exp.issubset(set(top)),
            "body_open": bool(top) and top[0] in exp,
        }
    refused = (not top) or status in ("insufficient", "empty")
    return {"recall": None, "success": refused, "body_open": not top}


def run_arm(src_db, spec, arm, seed, k, tmpdir):
    """一个 (臂, 种子) 组合：新副本、新 Engine，逐题跑。"""
    copy = os.path.join(tmpdir, f"{arm}_{seed}.db")
    shutil.copy2(src_db, copy)
    store = m.Store(copy)
    eng = m.Engine(store, seed=seed)
    nodes = store.active_nodes()
    idx = m.TextIndex({n["id"]: f'{n["title"]} {n["trigger"]}' for n in nodes})
    id2title = {n["id"]: n["title"] for n in nodes}

    rows = []
    for t in spec["tasks"]:
        q = t["query"]
        rec = {"id": t["id"], "category": t["category"], "split": t["split"],
               "kind": t.get("kind"), "expect": t["expect"], "query": q}
        if arm in ROUTE_ARMS:
            kw = {}
            if arm == "route_shuffled":
                kw["ant_shuffle_seed"] = seed
            if arm == "route_knownonly":
                kw["sim_mode"] = "known_only"
            res = eng.route(q, **kw)
            top = [n["id"] for n in res.nodes]
            status = res.status
            best = res.best_similarity
            sim_all = idx.similarity(q, known_only=(arm == "route_knownonly"))
            scores = list(res.scores)
            # blend = 0.5*ant_vote + 0.5*sim，反算 Top1 的蚂蚁票分量
            ant_vote = None
            if top and scores:
                s0 = sim_all.get(top[0], 0.0)
                ant_vote = round(2.0 * scores[0] - s0, 6)
            rec["ant_vote_top1"] = ant_vote
        else:
            known_only = (arm == "lexical_knownonly")
            sim_all = idx.similarity(q, known_only=known_only)
            top, status = top_from_sim(sim_all, k)
            best = max(sim_all.values()) if sim_all else 0.0
            rec["ant_vote_top1"] = None
        rec["top"] = top
        rec["top_titles"] = [id2title.get(i, "?") for i in top]
        rec["status"] = status
        rec["best_similarity"] = round(float(best or 0.0), 6)
        rec.update(judge(t, top, status))
        rows.append(rec)
    try:
        store.close()
    except Exception:
        pass
    return rows


def jaccard(a, b):
    sa, sb = set(a), set(b)
    if not sa and not sb:
        return 1.0
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def group(rows, name):
    if name == "answer":
        return [r for r in rows if r["expect"] == "answer"]
    if name == "ood":
        return [r for r in rows if r["id"].startswith("OOD")]
    if name == "syn":
        return [r for r in rows if r["id"].startswith("SYN") and r["kind"] != "robustness"]
    if name == "robustness":
        return [r for r in rows if r["kind"] == "robustness"]
    raise KeyError(name)


GROUPS = ("answer", "ood", "syn", "robustness")


def rate(rs):
    if not rs:
        return None
    return round(sum(1 for r in rs if r["success"]) / len(rs), 4)


def mean(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 6) if xs else None


def p50(xs):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    n = len(xs)
    mid = n // 2
    if n % 2:
        return round(xs[mid], 6)
    return round((xs[mid - 1] + xs[mid]) / 2, 6)


def auc_refuse(rows):
    """best_similarity 区分 refuse（正类）与 answer 的 AUC。

    0.5 没有区分力；>0.5 库外更高（可用方向）；<0.5 方向相反，取反才可用。
    """
    pos = [r["best_similarity"] for r in rows if r["expect"] == "refuse"
           and r.get("kind") != "robustness"]
    neg = [r["best_similarity"] for r in rows if r["expect"] == "answer"]
    if not pos or not neg:
        return None
    wins = ties = 0
    for p in pos:
        for n in neg:
            if p > n:
                wins += 1
            elif p == n:
                ties += 1
    return round((wins + 0.5 * ties) / (len(pos) * len(neg)), 4)


def refuse_sweep(per_seed, seeds_s):
    """在 best_similarity 上扫「低于阈值即拒答」的切点。

    准入条件先写后跑，不因为没扫到可用点再回改：
    ① OOD 拒答率 >= 0.50；② 答案题误伤 <= 1/16；③ 三种子逐题一致。
    """
    out = {}
    s0 = seeds_s[0]
    for arm in ARMS:
        grid = sorted({round(r["best_similarity"], 6) for r in per_seed[s0][arm]
                       if r["best_similarity"] > 0})
        best, admissible = None, []
        for t in grid:
            rows = per_seed[s0][arm]
            kept = [r["id"] for r in rows if r["expect"] == "answer" and r["best_similarity"] >= t]
            hurt = [r["id"] for r in rows if r["expect"] == "answer" and r["best_similarity"] < t]
            ref = [r["id"] for r in rows if r["id"].startswith("OOD") and r["best_similarity"] < t]
            miss = [r["id"] for r in rows if r["id"].startswith("OOD") and r["best_similarity"] >= t]
            n_ans, n_ood = len(kept) + len(hurt), len(ref) + len(miss)
            if not n_ans or not n_ood:
                continue
            rec = {
                "threshold": t,
                "answer_kept": len(kept), "answer_total": n_ans,
                "ood_refused": len(ref), "ood_total": n_ood,
                "balanced_acc": round(0.5 * (len(kept) / n_ans + len(ref) / n_ood), 4),
                "hurt_ids": hurt, "miss_ids": miss,
            }
            if best is None or rec["balanced_acc"] > best["balanced_acc"]:
                best = rec
            if len(ref) / n_ood >= 0.5 and len(hurt) / n_ans <= 1 / 16:
                admissible.append(rec)
        # 条件③：同一阈值在三个种子上逐题判定的结果必须相同
        stable = []
        for rec in admissible:
            t = rec["threshold"]
            sig = []
            for s in seeds_s:
                sig.append(tuple(r["id"] for r in per_seed[s][arm]
                                 if (r["expect"] == "answer" and r["best_similarity"] < t)
                                 or (r["id"].startswith("OOD") and r["best_similarity"] >= t)))
            if len(set(sig)) == 1:
                stable.append(rec)
        out[arm] = {
            "n_grid": len(grid),
            "best": best,
            "admissible_count": len(admissible),
            "stable_admissible_count": len(stable),
            "stable_admissible": stable[:3],
        }
    return out


def build_report(per_seed, per_task, spec, db, k, seeds):
    seeds_s = [str(s) for s in seeds]
    summary = {}
    for arm in ARMS:
        acc = {}
        for g in GROUPS:
            succ = []
            for s in seeds_s:
                rs = group(per_seed[s][arm], g)
                if group(per_seed["0"][arm], g):  # 该栏非空才统计
                    succ.append(rate(rs))
            if succ:
                acc[g] = {
                    "success_mean": mean(succ),
                    "success_by_seed": succ,
                    "success_stdev": round(
                        (sum((x - (sum(succ) / len(succ))) ** 2 for x in succ) / len(succ)) ** 0.5, 6)
                    if len(succ) > 1 else 0.0,
                }
        recs = []
        for s in seeds_s:
            recs.append(mean([r["recall"] for r in group(per_seed[s][arm], "answer")]))
        summary[arm] = {
            "groups": acc,
            "recall5_mean": mean(recs),
            "recall5_by_seed": recs,
            "best_sim_answer_mean": mean([r["best_similarity"]
                                         for s in seeds_s
                                         for r in group(per_seed[s][arm], "answer")]),
            "best_sim_ood_mean": mean([r["best_similarity"]
                                      for s in seeds_s
                                      for r in group(per_seed[s][arm], "ood")]),
        }

    # 跨种子不稳定题：同一臂同一题，三个种子里 success 不一致
    unstable = {}
    for arm in ARMS:
        bad = []
        for r0 in per_seed[seeds_s[0]][arm]:
            flags = [next(r for r in per_seed[s][arm] if r["id"] == r0["id"])["success"]
                     for s in seeds_s]
            if len(set(flags)) > 1:
                bad.append({"id": r0["id"], "flags": flags})
        unstable[arm] = {"count": len(bad), "items": bad}

    # 排序层增量：route 与 lexical 的 Top-K 重合；打乱票是否改变排序
    overlap = {}
    for arm_a, arm_b in (("route", "lexical"), ("route", "route_shuffled"),
                         ("lexical", "lexical_knownonly"), ("route", "route_knownonly")):
        per_seed_j = []
        identical = 0
        total = 0
        for s in seeds_s:
            js = []
            for ra, rb in zip(per_seed[s][arm_a], per_seed[s][arm_b]):
                js.append(jaccard(ra["top"], rb["top"]))
                total += 1
                if ra["top"] == rb["top"]:
                    identical += 1
            per_seed_j.append(round(sum(js) / len(js), 4) if js else None)
        overlap[f"{arm_a}_vs_{arm_b}"] = {
            "mean_jaccard_by_seed": per_seed_j,
            "identical_topk_rate": round(identical / total, 4) if total else None,
        }

    # blend 分解：Top1 的蚂蚁票分量
    decomp = {}
    for arm in ROUTE_ARMS:
        vals = [r["ant_vote_top1"] for s in seeds_s for r in per_seed[s][arm]
                if r.get("ant_vote_top1") is not None]
        nz = [v for v in vals if abs(v) > 1e-9]
        decomp[arm] = {
            "n_top1": len(vals),
            "nonzero_ant_vote": len(nz),
            "nonzero_rate": round(len(nz) / len(vals), 4) if vals else None,
            "ant_vote_mean": mean(vals),
            "ant_vote_max": round(max(vals), 6) if vals else None,
            "sim_component_mean": None,
        }
        sims = [r["best_similarity"] for s in seeds_s for r in group(per_seed[s][arm], "answer")]
        decomp[arm]["sim_component_mean"] = mean([0.5 * x for x in sims])

    # 拒答区分力：known-only 把库外二元组从范数里去掉，分数尺度会变，方向也要重看
    refuse_auc = {}
    for arm in ARMS:
        vals = [auc_refuse(per_seed[s][arm]) for s in seeds_s]
        ans_all, ood_all = [], []
        for s in seeds_s:
            for r in per_seed[s][arm]:
                if r["expect"] == "answer":
                    ans_all.append(r["best_similarity"])
                elif r["id"].startswith("OOD"):
                    ood_all.append(r["best_similarity"])
        refuse_auc[arm] = {
            "auc_by_seed": vals,
            "auc_mean": mean(vals),
            "answer_best_p50": p50(ans_all),
            "ood_best_p50": p50(ood_all),
            "answer_best_mean": mean(ans_all),
            "ood_best_mean": mean(ood_all),
        }

    return {
        "schema": "route_causality/v1",
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source_db": str(db),
        "source_db_sha256": sha256(db),
        "spec": str(spec.get("schema", "eval_tasks/v3")),
        "n_tasks": len(per_task),
        "k": k,
        "seeds": list(seeds),
        "arms": list(ARMS),
        "summary": summary,
        "overlap": overlap,
        "refuse_auc": refuse_auc,
        "refuse_sweep": refuse_sweep(per_seed, seeds_s),
        "blend_decomp": decomp,
        "cross_seed_unstable": unstable,
        "per_task": per_task,
        "note": "全部数字来自临时副本实跑；源库只读不写。生产 refuse_floor 仍为 0.0。",
    }


def fmt(v, nd=4):
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return f"{v:.{nd}f}"
    return str(v)


def render_md(rep):
    L = []
    L.append("# P1-08R 五臂检索因果对照 · 实跑报告\n")
    L.append(f"> 源库：`{rep['source_db']}`")
    L.append(f"> 源库 SHA-256：`{rep['source_db_sha256']}`")
    L.append(f"> 题面：`{rep['spec']}`，{rep['n_tasks']} 条，Top-K = {rep['k']}，种子 {rep['seeds']}")
    L.append(f"> 生成时间：{rep['built_at']}\n")
    L.append("五臂：`route`（生产）、`lexical`（纯字面）、`route_shuffled`（打乱蚂蚁票）、"
             "`lexical_knownonly`、`route_knownonly`。每臂每个种子都从源库新复制副本、新建 Engine。\n")

    L.append("## 一、成功率（跨 3 种子均值，分母为该栏任务数）\n")
    names = {"answer": "答案题（16）", "ood": "库外 OOD（12）",
             "syn": "合成越界（3，不含空查询）", "robustness": "空查询（1）"}
    L.append("| 臂 | " + " | ".join(names[g] for g in GROUPS) + " | Recall@5 | 跨种子不稳定题数 |")
    L.append("|---" * (len(GROUPS) + 3) + "|")
    for arm in rep["arms"]:
        cells = []
        for g in GROUPS:
            d = rep["summary"][arm]["groups"].get(g)
            cells.append(fmt(d["success_mean"]) if d else "n/a")
        L.append(f"| {arm} | " + " | ".join(cells) +
                 f" | {fmt(rep['summary'][arm]['recall5_mean'])}"
                 f" | {rep['cross_seed_unstable'][arm]['count']} |")

    L.append("\n## 二、逐种子成功率（第一栏只看答案题，第二栏只看库外）\n")
    L.append("| 臂 | 种子 | 答案题 | 库外 OOD | Recall@5 |")
    L.append("|---|---|---|---|---|")
    for arm in rep["arms"]:
        for i, s in enumerate(rep["seeds"]):
            a = rep["summary"][arm]["groups"].get("answer", {}).get("success_by_seed", [None])
            o = rep["summary"][arm]["groups"].get("ood", {}).get("success_by_seed", [None])
            r = rep["summary"][arm]["recall5_by_seed"]
            L.append(f"| {arm} | {s} | {fmt(a[i] if i < len(a) else None)} "
                     f"| {fmt(o[i] if i < len(o) else None)} | {fmt(r[i] if i < len(r) else None)} |")

    L.append("\n## 三、排序层增量（Top-K 重合度）\n")
    L.append("| 对比 | 平均 Jaccard | Top-K 完全相同比例 |")
    L.append("|---|---|---|")
    for k, v in rep["overlap"].items():
        L.append(f"| {k} | {fmt(mean(v['mean_jaccard_by_seed']))} | {fmt(v['identical_topk_rate'])} |")

    L.append("\n## 四、blend 分解（Top-1 节点的蚂蚁票分量）\n")
    L.append("| 臂 | Top1 条数 | 蚂蚁票非零 | 非零率 | 蚂蚁票均值 | 蚂蚁票最大 | 相似度分量均值 |")
    L.append("|---|---|---|---|---|---|---|")
    for arm in rep["arms"]:
        if arm not in rep["blend_decomp"]:
            continue
        d = rep["blend_decomp"][arm]
        L.append(f"| {arm} | {d['n_top1']} | {d['nonzero_ant_vote']} | {fmt(d['nonzero_rate'])} "
                 f"| {fmt(d['ant_vote_mean'], 6)} | {fmt(d['ant_vote_max'], 6)} "
                 f"| {fmt(d['sim_component_mean'], 6)} |")

    L.append("\n## 四之二、拒答区分力（best_similarity 的 AUC，正类 = refuse）\n")
    L.append("| 臂 | AUC（3 种子均值） | 逐种子 | answer p50 | OOD p50 | answer 均值 | OOD 均值 |")
    L.append("|---|---|---|---|---|---|---|")
    for arm in rep["arms"]:
        d = rep["refuse_auc"][arm]
        L.append(f"| {arm} | {fmt(d['auc_mean'])} | {d['auc_by_seed']} "
                 f"| {fmt(d['answer_best_p50'])} | {fmt(d['ood_best_p50'])} "
                 f"| {fmt(d['answer_best_mean'])} | {fmt(d['ood_best_mean'])} |")
    L.append("")
    L.append("读法：AUC 0.5 = 完全没有区分力；>0.5 才是「库外分数更高」的可用方向。")

    L.append("\n## 四之三、拒答阈值扫描（准入条件先写后跑）\n")
    L.append("规则：best_similarity < 阈值即拒答。准入三条同时满足才算可用 —— "
             "① OOD 拒答率 ≥ 0.50；② 答案题误伤 ≤ 1/16；③ 三种子逐题判定一致。")
    L.append("| 臂 | 网格点 | 最优阈值 | 答案保留 | OOD 拒答 | 平衡准确率 | 满足①②的阈值数 | 满足①②③的阈值数 |")
    L.append("|---|---|---|---|---|---|---|---|")
    for arm in rep["arms"]:
        d = rep["refuse_sweep"][arm]
        b = d["best"] or {}
        L.append(f"| {arm} | {d['n_grid']} | {fmt(b.get('threshold'), 6)} "
                 f"| {b.get('answer_kept')}/{b.get('answer_total')} "
                 f"| {b.get('ood_refused')}/{b.get('ood_total')} "
                 f"| {fmt(b.get('balanced_acc'))} | {d['admissible_count']} "
                 f"| {d['stable_admissible_count']} |")
    L.append("")
    for arm in rep["arms"]:
        d = rep["refuse_sweep"][arm]
        if d["stable_admissible"]:
            for rec in d["stable_admissible"][:1]:
                L.append(f"- **{arm} 可用切点** threshold={fmt(rec['threshold'], 6)}："
                         f"拒掉 OOD {rec['ood_refused']}/{rec['ood_total']}，"
                         f"误伤答案 {rec['hurt_ids'] or '无'}")
        else:
            b = d["best"] or {}
            L.append(f"- **{arm}** 无可用切点；最优平衡准确率 {fmt(b.get('balanced_acc'))} "
                     f"（答案保留 {b.get('answer_kept')}/{b.get('answer_total')}、"
                     f"OOD 拒答 {b.get('ood_refused')}/{b.get('ood_total')}），"
                     f"误伤 {b.get('hurt_ids') or '无'}")

    L.append("\n## 五、跨种子不稳定逐题\n")
    for arm in rep["arms"]:
        d = rep["cross_seed_unstable"][arm]
        if d["count"]:
            L.append(f"- **{arm}**（{d['count']} 条）：" +
                     "；".join(f"{x['id']} {x['flags']}" for x in d["items"]))
        else:
            L.append(f"- **{arm}**：0 条，三种子结果一致")

    L.append("\n## 六、答案题逐题 Top-5（种子 0，route 臂）\n")
    L.append("| 题目 | 期望节点 | route Top5 | 命中 |")
    L.append("|---|---|---|---|")
    s0 = str(rep["seeds"][0])
    for r in rep["per_task"]:
        if r["expect"] != "answer":
            continue
        row = r["arms"]["route"]
        exp = r.get("expected_node_ids") or []
        L.append(f"| {r['id']} | {exp} | {row['top']} | {'是' if row['success'] else '否'} |")

    L.append("\n## 七、库外题逐题 best_similarity（种子 0）\n")
    L.append("| 题目 | " + " | ".join(rep["arms"]) + " |")
    L.append("|---" * (len(rep["arms"]) + 1) + "|")
    for r in rep["per_task"]:
        if not r["id"].startswith("OOD"):
            continue
        cells = [fmt(r["arms"][a]["best_similarity"]) for a in rep["arms"]]
        L.append(f"| {r['id']} | " + " | ".join(cells) + " |")

    L.append("\n## 八、口径与边界\n")
    L.append("- 成功率与 Recall@5 与 `tools/eval_tasks.py` 的 `_judge` / `_top_from_sim` 同口径："
             "答案题要求金标节点全部落在 Top-K，库外题要求不返回任何节点。")
    L.append("- 空查询（SYN-003）单列，不进任何比例分母。")
    L.append("- 每个 (臂, 种子) 组合独立复制源库、独立新建 Engine；同一臂内按题序连续跑，"
             "因此包含 `touch_nodes` 带来的热度累积，这是真实连续使用行为，不是缺陷。")
    L.append("- 蚂蚁票分量由 `blend = 0.5*ant_vote + 0.5*sim` 反算，误差 ≤ 1e-6（blend 存 6 位小数）。")
    L.append("- 未修改任何生产参数；`refuse_floor` 仍 0.0。")
    return "\n".join(L) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(Path(__file__).resolve().parent.parent
                                       / "05_运行数据" / "clean_sample.db"))
    ap.add_argument("--spec", default=str(Path(__file__).resolve().parent.parent
                                        / "05_运行数据" / "eval" / "tasks.v3.json"))
    ap.add_argument("--out-json", default=str(Path(__file__).resolve().parent.parent
                                             / "05_运行数据" / "eval" / "route_causality.json"))
    ap.add_argument("--out-md", default=str(Path(__file__).resolve().parent.parent
                                           / "05_运行数据" / "eval" / "route_causality.md"))
    ap.add_argument("--seeds", default="0,1,2")
    args = ap.parse_args(argv)

    db = Path(args.db)
    spec_path = Path(args.spec)
    if not db.exists():
        print(f"[错] 库不存在: {db}")
        return 2
    if not spec_path.exists():
        print(f"[错] 题面不存在: {spec_path}")
        return 2
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    if spec.get("schema") != "eval_tasks/v3":
        print(f"[错] 本脚本只认 eval_tasks/v3，拿到 {spec.get('schema')!r}")
        return 2
    seeds = [int(x) for x in args.seeds.split(",") if x.strip() != ""]

    tmpdir = tempfile.mkdtemp(prefix="route_causality_")
    per_seed = {}
    per_task_index = {}
    try:
        # 先取 k
        probe = m.Store(str(db))
        k = int(probe.params()["top_k"])
        try:
            probe.close()
        except Exception:
            pass
        print(f"[info] top_k={k} seeds={seeds} tasks={len(spec['tasks'])}")

        for s in seeds:
            per_seed[str(s)] = {}
            for arm in ARMS:
                rows = run_arm(str(db), spec, arm, s, k, tmpdir)
                per_seed[str(s)][arm] = rows
                ans = group(rows, "answer")
                print(f"[{arm} seed={s}] 答案题成功 {sum(1 for r in ans if r['success'])}/{len(ans)}")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    per_task = []
    for t in spec["tasks"]:
        item = {"id": t["id"], "category": t["category"], "split": t["split"],
                "kind": t.get("kind"), "expect": t["expect"],
                "expected_node_ids": t.get("expected_node_ids") or [],
                "query": t["query"], "arms": {}}
        for arm in ARMS:
            r = next(x for x in per_seed[str(seeds[0])][arm] if x["id"] == t["id"])
            item["arms"][arm] = {kk: r[kk] for kk in
                                 ("top", "top_titles", "status", "best_similarity",
                                  "recall", "success", "body_open", "ant_vote_top1")}
        per_task.append(item)

    rep = build_report(per_seed, per_task, spec, db, k, seeds)
    out_json = Path(args.out_json)
    out_md = Path(args.out_md)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    out_md.write_text(render_md(rep), encoding="utf-8")
    print(f"[out] {out_json}")
    print(f"[out] {out_md}")

    # 一句人话结论
    sm = rep["summary"]
    a_route = sm["route"]["groups"].get("answer", {}).get("success_mean")
    a_lex = sm["lexical"]["groups"].get("answer", {}).get("success_mean")
    print(f"[结论] 答案题 route={fmt(a_route)} lexical={fmt(a_lex)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
