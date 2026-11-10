# -*- coding: utf-8 -*-
"""P1-08 拒答判据对照实验（离线，只读源库副本，不改生产 refuse_floor）。

做什么：
  1. 对 v3 题面每条任务算候选特征：best / second / margin / title 覆盖 / trigger 覆盖；
  2. 在 train 上给每种规则选参数，dev 上验、test 上报；
  3. 逐条列误杀（该答却拒）与漏放（该拒却答）清单；
  4. robustness（空查询）单列，不进拒答率分母。

不改生产：本脚本只读库副本、只写报告，引擎默认 refuse_floor 保持 0.0。
退出码：0 跑完；2 环境缺失或题面非法。
"""
import argparse
import io
import json
import shutil
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
FW = ROOT / "01_框架"
sys.path.insert(0, str(FW))
import pheromone_engine as m  # noqa: E402

SCHEMA = "refusal_study/v1"
EXCLUDED = {"robustness"}          # 不进拒答率分母
SPLITS = ("train", "dev", "test")


def grams(s: str) -> set:
    return m._grams(s)


def cover(query: str, text: str) -> float:
    """查询二元组被 text 覆盖的比例：检验判定是否只靠字面蹭到。"""
    gq = grams(query)
    if not gq:
        return 0.0
    return len(gq & grams(text)) / len(gq)


def collect(spec: dict, workdir: Path) -> list:
    src = ROOT / spec["db"]
    if not src.exists():
        raise FileNotFoundError(f"源库不存在: {src}")
    dst = workdir / "study_copy.db"
    shutil.copy2(src, dst)
    st = m.Store(str(dst))
    try:
        nodes = st.active_nodes()
        docs = {n["id"]: f'{n["title"]} {n["trigger"]}' for n in nodes}
        by_id = {n["id"]: n for n in nodes}
        idx = m.TextIndex(docs)
        rows = []
        for t in spec["tasks"]:
            q = t["query"]
            if not q.strip():
                rows.append({
                    "id": t["id"], "category": t["category"], "split": t["split"],
                    "expect": t["expect"], "query": "", "skipped": True,
                    "reason": "空查询：走 empty 分支，不进拒答率",
                })
                continue
            sim = idx.similarity(q)
            ranked = sorted(sim.items(), key=lambda kv: kv[1], reverse=True)
            best_id, best = (ranked[0][0], ranked[0][1]) if ranked else (None, 0.0)
            second = next((s for i, s in ranked[1:] if i != best_id), 0.0)
            node = by_id.get(best_id, {})
            rows.append({
                "id": t["id"], "category": t["category"], "split": t["split"],
                "expect": t["expect"], "query": q, "skipped": False,
                "gold": t.get("expected_node_ids") or [],
                "top1": best_id, "best": round(best, 6), "second": round(second, 6),
                "margin": round(best - second, 6),
                "ratio": round((best + 1e-9) / (second + 1e-9), 6),
                "title_cov": round(cover(q, node.get("title", "")), 4),
                "trig_cov": round(cover(q, node.get("trigger", "")), 4),
                "doc_cov": round(cover(q, docs.get(best_id, "")), 4),
            })
        return rows
    finally:
        st.close()


def rules():
    """规则定义：返回 (名字, 说明, 参数网格, 判定函数)。判定 True = 拒答。"""
    def grid(a, b, step):
        out, x = [], a
        while x <= b + 1e-12:
            out.append(round(x, 4))
            x += step
        return out
    return [
        ("R1_best_abs", "best < T 则拒（即当前生产判据的族）",
         grid(0.0, 0.30, 0.005), lambda r, T: r["best"] < T),
        ("R2_margin_abs", "best - second < M 则拒（领先不够）",
         grid(0.0, 0.15, 0.005), lambda r, M: r["margin"] < M),
        ("R3_ratio", "best/second < K 则拒（相对领先不足）",
         grid(1.0, 4.0, 0.05), lambda r, K: r["ratio"] < K),
        ("R4_doc_cov", "查询二元组被 top1 文档覆盖 < C 则拒",
         grid(0.0, 1.0, 0.01), lambda r, C: r["doc_cov"] < C),
        ("R5_best_and_margin", "best < T 且 margin < M 才拒",
         None, None),
        ("R6_best_or_cov", "best < T 或 doc_cov < C 则拒",
         None, None),
    ]


def evaluate_rule(rows, decide, param):
    out = {}
    for sp in SPLITS:
        sub = [r for r in rows if r["split"] == sp and not r["skipped"]
               and r["category"] not in EXCLUDED]
        tp = fp = fn = tn = 0
        kills, leaks = [], []
        for r in sub:
            refuse = decide(r, param)
            want = r["expect"] == "refuse"
            if want and refuse:
                tp += 1
            elif want and not refuse:
                fn += 1
                leaks.append(r["id"])
            elif not want and refuse:
                fp += 1
                kills.append(r["id"])
            else:
                tn += 1
        out[sp] = {"n": len(sub), "tp": tp, "fp": fp, "fn": fn, "tn": tn,
                   "误杀": kills, "漏放": leaks,
                   "误杀数": fp, "漏放数": fn, "错判合计": fp + fn}
    return out


def pick_param(rows, decide, grid):
    """只在 train 上选参数：错判合计最小；并列时误杀最少；再并列取网格中位。"""
    best = None
    mid = len(grid) // 2
    for i, p in enumerate(grid):
        st = evaluate_rule(rows, decide, p)["train"]
        key = (st["错判合计"], st["误杀数"], abs(i - mid))
        if best is None or key < best[0]:
            best = (key, p)
    return best[1]


def auc(rows, feat):
    """区分力：P(refuse 组该特征 > answer 组)，正类 = refuse。

    0.5 = 没有区分力。<0.5 表示方向相反（refuse 的该特征反而更小），
    这时有区分力的是 1-AUC，不能读成「没有区分力」。
    """
    pos = [r[feat] for r in rows if not r["skipped"] and r["expect"] == "refuse"
           and r["category"] not in EXCLUDED]
    neg = [r[feat] for r in rows if not r["skipped"] and r["expect"] == "answer"]
    if not pos or not neg:
        return None
    s = 0.0
    for p in pos:
        for n in neg:
            s += 1.0 if p > n else (0.5 if p == n else 0.0)
    raw = s / (len(pos) * len(neg))
    return {
        "raw": round(raw, 4),
        "strength": round(max(raw, 1.0 - raw), 4),
        "direction": "refuse 更高" if raw >= 0.5 else "refuse 更低（方向相反）",
        "n_pos": len(pos),
        "n_neg": len(neg),
    }


def quantiles(vals):
    v = sorted(vals)
    if not v:
        return None
    def at(p):
        i = min(len(v) - 1, max(0, int(round(p * (len(v) - 1)))))
        return round(v[i], 4)
    return {"n": len(v), "min": round(v[0], 4), "p25": at(.25), "p50": at(.50),
            "p75": at(.75), "max": round(v[-1], 4)}


def pareto(rows, feat, grid, dec):
    """阈值-代价曲线：同一阈值下误杀与漏放各多少，用来看有没有可用的折中点。"""
    out = []
    for p in grid:
        st = evaluate_rule(rows, dec, p)
        out.append({"param": p,
                    "train": [st["train"]["误杀数"], st["train"]["漏放数"]],
                    "dev": [st["dev"]["误杀数"], st["dev"]["漏放数"]],
                    "test": [st["test"]["误杀数"], st["test"]["漏放数"]]})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--spec", default="05_运行数据/eval/tasks.v3.json")
    ap.add_argument("--out-json", default="05_运行数据/eval/refusal_study.json")
    ap.add_argument("--out-md", default="05_运行数据/eval/refusal_study.md")
    a = ap.parse_args(argv)

    spec_path = ROOT / a.spec
    if not spec_path.exists():
        print(f"[错误] 题面不存在: {spec_path}")
        return 2
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    if spec.get("schema") != "eval_tasks/v3":
        print(f"[错误] 需要 eval_tasks/v3 题面，实际 {spec.get('schema')!r}")
        return 2

    with tempfile.TemporaryDirectory() as td:
        rows = collect(spec, Path(td))

    tiles = rules()
    results = []
    # 基线：生产当前判据 best <= 0.0
    base = evaluate_rule(rows, lambda r, p: r["best"] <= 0.0, 0.0)
    results.append({"name": "R0_生产当前", "desc": "refuse_floor=0.0：best<=0 才拒",
                    "param": 0.0, "splits": base})

    for name, desc, grid, fn in tiles:
        if grid is None:
            if name == "R5_best_and_margin":
                best = None
                mid_t, mid_m = 30, 15
                for i, T in enumerate([x / 1000 for x in range(0, 301, 5)]):
                    for j, M in enumerate([x / 1000 for x in range(0, 151, 5)]):
                        st = evaluate_rule(rows, lambda r, p: r["best"] < p[0] and r["margin"] < p[1],
                                           (T, M))["train"]
                        key = (st["错判合计"], st["误杀数"], abs(i - mid_t) + abs(j - mid_m))
                        if best is None or key < best[0]:
                            best = (key, (T, M))
                p = best[1]
                dec = lambda r, p: r["best"] < p[0] and r["margin"] < p[1]
            else:
                best = None
                mid_t, mid_c = 30, 50
                for i, T in enumerate([x / 1000 for x in range(0, 301, 5)]):
                    for j, C in enumerate([x / 100 for x in range(0, 101, 1)]):
                        st = evaluate_rule(rows, lambda r, p: r["best"] < p[0] or r["doc_cov"] < p[1],
                                           (T, C))["train"]
                        key = (st["错判合计"], st["误杀数"], abs(i - mid_t) + abs(j - mid_c))
                        if best is None or key < best[0]:
                            best = (key, (T, C))
                p = best[1]
                dec = lambda r, p: r["best"] < p[0] or r["doc_cov"] < p[1]
        else:
            p = pick_param(rows, fn, grid)
            dec = fn
        results.append({"name": name, "desc": desc, "param": p,
                        "splits": evaluate_rule(rows, dec, p)})

    feats = ("best", "second", "margin", "ratio", "doc_cov", "title_cov", "trig_cov")
    feat_auc = {f: auc(rows, f) for f in feats}
    dist = {}
    for f in feats:
        dist[f] = {
            "answer": quantiles([r[f] for r in rows if not r["skipped"] and r["expect"] == "answer"]),
            "refuse": quantiles([r[f] for r in rows if not r["skipped"] and r["expect"] == "refuse"
                                 and r["category"] not in EXCLUDED]),
        }
    curve = pareto(rows, "best", [x / 1000 for x in range(0, 121, 5)],
                   lambda r, p: r["best"] < p)

    payload = {
        "schema": SCHEMA,
        "built_at": "2026-11-10",
        "built_by": "ALITA",
        "spec": a.spec,
        "prod_refuse_floor": 0.0,
        "note": "全部为离线模拟：只读源库副本，未改生产默认 refuse_floor",
        "excluded_categories": sorted(EXCLUDED),
        "n_tasks": len(rows),
        "n_skipped": sum(1 for r in rows if r["skipped"]),
        "rows": rows,
        "rules": results,
        "feature_auc": feat_auc,
        "feature_dist": dist,
        "threshold_curve_best": curve,
    }
    (ROOT / a.out_json).write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n",
                                   encoding="utf-8")

    L = ["# P1-08 拒答判据对照实验（离线）", "",
         f"> 题面：`{a.spec}`（32 条：answer 16 / refuse 15 / 空查询 1）  ",
         f"> 生产 `refuse_floor` 保持 **0.0**，本报告全部是离线模拟  ",
         f"> 空查询（robustness）不进拒答率分母", "",
         "## 一、每条任务的特征（可复核）", "",
         "| id | 类别 | split | 期望 | top1 | best | second | margin | doc_cov |",
         "|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        if r["skipped"]:
            L.append(f"| {r['id']} | {r['category']} | {r['split']} | {r['expect']} | — | — | — | — | —（空查询） |")
        else:
            L.append(f"| {r['id']} | {r['category']} | {r['split']} | {r['expect']} | "
                     f"{r['top1']} | {r['best']:.4f} | {r['second']:.4f} | {r['margin']:.4f} | {r['doc_cov']:.2f} |")

    L += ["", "## 二、规则对照（train 选参，dev 验，test 上报）", "",
          "| 规则 | 参数 | train 误杀/漏放 | dev 误杀/漏放 | test 误杀/漏放 |", "|---|---|---|---|---|"]
    for res in results:
        s = res["splits"]
        L.append(f"| {res['name']} | {res['param']} | {s['train']['误杀数']}/{s['train']['漏放数']} "
                 f"| {s['dev']['误杀数']}/{s['dev']['漏放数']} | {s['test']['误杀数']}/{s['test']['漏放数']} |")

    L += ["", "## 三、误杀与漏放清单（逐条）", ""]
    for res in results:
        L.append(f"### {res['name']}（{res['desc']}，参数 {res['param']}）")
        for sp in SPLITS:
            s = res["splits"][sp]
            L.append(f"- {sp}：误杀 {s['误杀'] or '无'}；漏放 {s['漏放'] or '无'}")
        L.append("")
    L += ["## 四、口径说明", "",
          "- 误杀 = 该答却拒（answer 被判 refuse）；漏放 = 该拒却答（refuse 未被拒）。",
          "- 参数只在 train 上选，判据为「错判合计最小 → 误杀最少 → 参数离网格中位最近」；",
          "- dev/test 不上调参数，只用来看选出的阈值是否站得住；",
          "- 本报告不构成生产默认值变更，改默认值须另行拍板。"]
    md = "\n".join(L) + "\n"
    (ROOT / a.out_md).write_text(md, encoding="utf-8")

    for res in results:
        s = res["splits"]
        print(f"{res['name']:<20} param={res['param']} "
              f"train {s['train']['误杀数']}/{s['train']['漏放数']}  "
              f"dev {s['dev']['误杀数']}/{s['dev']['漏放数']}  "
              f"test {s['test']['误杀数']}/{s['test']['漏放数']}")
    print(f"[out] {a.out_json} / {a.out_md}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
