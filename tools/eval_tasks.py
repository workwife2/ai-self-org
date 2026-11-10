# -*- coding: utf-8 -*-
"""3.8 真实任务评测基础：20 条分层任务对比三种检索策略，按类分栏出报告。

三种策略：
  lexical  纯字面 TF-IDF（TextIndex.similarity），无候选池、无蚂蚁、无信息素
  route    当前路由（Engine.route），含候选池 + 蚁群 + 信息素混合
  history  历史案例复用：取历史 runs 中相似查询的路径

数据纪律：
  - 只在源库副本上运行，不写源库（AGENTS 第 4 条）；
  - 不写个人原文，任务清单里只有查询与节点 id；
  - 不调 eta/rho/k/seed 制造增益（seed 固定 0 仅为可重复）；
  - 合成任务单独一栏，不进真实效果结论；
  - 测不出来的指标写 unknown 并给原因，不填 0 冒充。

用法：
  python tools/eval_tasks.py --validate-only
  python tools/eval_tasks.py --out-json 05_运行数据/eval/report.json --out-md 05_运行数据/eval/report.md
退出码：0 正常跑完；1 任务清单校验失败；2 环境缺失
"""
import argparse
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
FW = ROOT / "01_框架"
if str(FW) not in sys.path:
    sys.path.insert(0, str(FW))

import pheromone_engine as m  # noqa: E402

SCHEMAS = ("eval_tasks/v1", "eval_tasks/v2", "eval_tasks/v3")
SCHEMA = "eval_tasks/v2"
KINDS = ("core", "robustness")
LEAK_TARGET = 0.20
LEAK_HARD = 0.25
CATEGORIES = ("project", "personal_masked", "synthetic")
CATEGORIES_BY_SCHEMA = {
    "eval_tasks/v1": ("project", "personal_masked", "synthetic"),
    "eval_tasks/v2": ("project", "personal_masked", "synthetic"),
    "eval_tasks/v3": ("project", "personal_masked", "synthetic_adversarial", "robustness"),
}
CATEGORY_CN = {"project": "项目任务", "personal_masked": "脱敏个人任务",
               "synthetic": "合成任务", "synthetic_adversarial": "越界对抗任务",
               "robustness": "空输入鲁棒性"}
SPLITS = ("train", "dev", "test")
EXPECTS = ("answer", "refuse")
REQUIRED = ("id", "category", "split", "query", "expect", "expected_node_ids",
            "evidence", "annotator", "source")


def load_spec(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def categories_for(sch) -> tuple:
    """按 schema 取合法类别集合；未知 schema 回落到 v1/v2 的三分类。"""
    return CATEGORIES_BY_SCHEMA.get(sch, CATEGORIES)


def validate(spec: dict, node_ids: set | None = None) -> list[str]:
    """校验任务清单。返回错误列表，空列表才算通过。每条错误带任务 id 与字段名。"""
    errs: list[str] = []
    sch = spec.get("schema")
    if sch not in SCHEMAS:
        errs.append(f"spec.schema 必须是 {SCHEMAS} 之一，实际 {sch!r}")
    cats = categories_for(sch)
    tasks = spec.get("tasks")
    if not isinstance(tasks, list):
        return errs + ["spec.tasks 必须是数组"]
    if not tasks:
        errs.append("spec.tasks 为空")

    seen: dict[str, int] = {}
    for i, t in enumerate(tasks):
        tag = t.get("id") or f"tasks[{i}]"
        if not isinstance(t, dict):
            errs.append(f"tasks[{i}] 不是对象")
            continue
        for f in REQUIRED:
            if f not in t:
                errs.append(f"{tag}: 缺字段 {f}")
        tid = t.get("id")
        if isinstance(tid, str) and tid:
            if tid in seen:
                errs.append(f"{tag}: id 重复（首次出现在 tasks[{seen[tid]}]）")
            else:
                seen[tid] = i
        elif "id" in t:
            errs.append(f"{tag}: id 必须是非空字符串")

        cat = t.get("category")
        if cat not in cats:
            errs.append(f"{tag}: category={cat!r} 不在 {cats}")
        sp = t.get("split")
        if sp not in SPLITS:
            errs.append(f"{tag}: split={sp!r} 不在 {SPLITS}")
        ex = t.get("expect")
        if ex not in EXPECTS:
            errs.append(f"{tag}: expect={ex!r} 不在 {EXPECTS}")
        if "query" in t and not isinstance(t.get("query"), str):
            errs.append(f"{tag}: query 必须是字符串（空串合法）")

        kind = t.get("kind")
        if sch in ("eval_tasks/v2", "eval_tasks/v3") and "kind" not in t:
            errs.append(f"{tag}: {sch.split('/')[-1]} 清单每条必须显式标 kind（{KINDS}）")
        if kind is not None and kind not in KINDS:
            errs.append(f"{tag}: kind={kind!r} 不在 {KINDS}")
        if (sch in ("eval_tasks/v2", "eval_tasks/v3") and isinstance(t.get("query"), str)
                and not t["query"].strip() and kind != "robustness"):
            errs.append(f"{tag}: 空查询必须标 kind=robustness，不得计入拒答准确率")
        if kind == "robustness" and ex != "refuse":
            errs.append(f"{tag}: kind=robustness 的 expect 必须是 refuse")
        if sch == "eval_tasks/v3":
            if cat == "robustness" and kind != "robustness":
                errs.append(f"{tag}: v3 中 category=robustness 的任务 kind 必须是 robustness")
            if kind == "robustness" and cat != "robustness":
                errs.append(f"{tag}: v3 中 kind=robustness 的任务 category 必须是 robustness")

        ids = t.get("expected_node_ids")
        if not isinstance(ids, list) or any(not isinstance(x, int) for x in ids):
            errs.append(f"{tag}: expected_node_ids 必须是整数数组")
            ids = []
        if len(set(ids)) != len(ids):
            errs.append(f"{tag}: expected_node_ids 有重复")
        if ex == "answer" and not ids:
            errs.append(f"{tag}: expect=answer 但 expected_node_ids 为空")
        if ex == "refuse" and ids:
            errs.append(f"{tag}: expect=refuse 却给了 expected_node_ids")

        for f in ("evidence", "annotator", "source"):
            v = t.get(f)
            if f in t and (not isinstance(v, str) or not v.strip()):
                errs.append(f"{tag}: {f} 不能为空")

        if node_ids is not None and ids:
            missing = [x for x in ids if x not in node_ids]
            if missing:
                errs.append(f"{tag}: expected_node_ids 在库里不存在 {missing}")

    want = spec.get("categories") or {}
    got = {c: 0 for c in cats}
    for t in tasks:
        if isinstance(t, dict) and t.get("category") in got:
            got[t["category"]] += 1
    for c in cats:
        if c in want and want[c] != got[c]:
            errs.append(f"spec.categories.{c} 声明 {want[c]} 条，实际 {got[c]} 条")
    total = sum(got.values())
    if len(tasks) != total:
        errs.append(f"有 {len(tasks) - total} 条任务类别非法，未被计入分类统计")
    return errs


def _top_from_sim(sim: dict[int, float], k: int) -> tuple[list[int], str]:
    ranked = sorted(sim.items(), key=lambda kv: kv[1], reverse=True)
    top = [i for i, s in ranked[:k] if s > 0]
    return top, ("matched" if top else "insufficient")


def _overlap(a: str, b: str) -> float:
    """查询与金标节点文本的字符二元组 Jaccard，用来自查评测题目泄漏。"""
    ga = m._grams(a)
    gb = m._grams(b)
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / len(ga | gb)


def check_leakage(spec: dict, docs: dict) -> list[dict]:
    """逐条算 query 与金标节点（标题+触发词）的二阶重合度，给达标判定。

    达标 < LEAK_TARGET；>= LEAK_HARD 判超标。指标只能暴露泄漏，不能消除泄漏：
    题面必须照真实使用者会问的话写，不能照节点标题反向造句。
    """
    rows = []
    for t in spec.get("tasks", []):
        if t.get("expect") != "answer" or not t.get("expected_node_ids"):
            continue
        gold = " ".join(docs[i] for i in t["expected_node_ids"] if i in docs)
        ov = round(_overlap(t["query"], gold), 4)
        verdict = "达标" if ov < LEAK_TARGET else ("超标" if ov >= LEAK_HARD else "未达目标")
        rows.append({"id": t["id"], "overlap": ov, "verdict": verdict})
    return rows


def history_top(snapshot, query: str, k: int, threshold: float = 0.5) -> dict:
    """历史案例复用：在评测开始前的 runs 快照里找最相似查询，复用它的路径。

    snapshot 必须是评测开始那一刻抓的，不能用实时表：本评测自己跑 route 会写 runs，
    实时查等于拿自己刚产生的记录当历史，结果为假。
    """
    rows = snapshot
    if not rows:
        return {"supported": False, "status": "unknown", "top": [],
                "reason": "评测开始时 runs 表为 0 行，没有历史案例可复用"}
    hist = {}
    for q, p in rows:
        try:
            hist[q] = json.loads(p) if p else []
        except Exception:
            continue
    if not hist:
        return {"supported": False, "status": "unknown", "top": [],
                "reason": "历史 runs 的 path 无法解析"}
    idx = m.TextIndex({i: q for i, q in enumerate(hist.keys())})
    keys = list(hist.keys())
    sim = idx.similarity(query)
    if not sim:
        return {"supported": False, "status": "unknown", "top": [], "reason": "无可比历史查询"}
    best_i, best_s = max(sim.items(), key=lambda kv: kv[1])
    if best_s < threshold:
        return {"supported": True, "status": "insufficient", "top": [],
                "reason": f"最相似历史查询相似度 {best_s:.3f} < {threshold}"}
    return {"supported": True, "status": "matched", "top": list(hist[keys[best_i]])[:k],
            "reason": f"复用历史查询（相似度 {best_s:.3f}）"}


def _judge(row: dict, strat: str, k: int) -> dict:
    """按任务期望判断某策略这一次是否算成功。"""
    top = row[strat]["top"]
    if row["expect"] == "answer":
        exp = set(row["expected_node_ids"])
        hit = exp & set(top)
        return {
            "recall": len(hit) / len(exp) if exp else None,
            "success": exp.issubset(set(top)),
            "body_open": bool(top) and top[0] in exp,
        }
    refused = (not top) or row[strat]["status"] in ("insufficient", "empty")
    return {"recall": None, "success": refused, "body_open": not top}


def evaluate(spec: dict, root: Path, workdir: Path) -> dict:
    src = root / spec["db"]
    if not src.exists():
        raise FileNotFoundError(f"评测源库不存在: {src}")
    db = workdir / "eval_copy.db"
    shutil.copy2(src, db)
    k = int(spec.get("k", 5))
    st = m.Store(str(db))
    try:
        nodes = st.active_nodes()
        docs = {n["id"]: f'{n["title"]} {n["trigger"]}' for n in nodes}
        by_id = {n["id"]: n for n in nodes}
        idx = m.TextIndex(docs)
        eng = m.Engine(st, seed=int(spec.get("seed", 0)))
        run_snapshot = list(st.conn.execute(
            "SELECT query, path FROM runs ORDER BY id DESC LIMIT 500"))

        rows = []
        for t in spec["tasks"]:
            q = t["query"]
            t0 = time.perf_counter()
            sim = idx.similarity(q)
            top_l, status_l = _top_from_sim(sim, k)
            ms_l = (time.perf_counter() - t0) * 1000

            t0 = time.perf_counter()
            res = eng.route(q, k=k)
            ms_r = (time.perf_counter() - t0) * 1000

            t0 = time.perf_counter()
            hist = history_top(run_snapshot, q, k)
            hist["ms"] = round((time.perf_counter() - t0) * 1000, 3)

            leak = None
            if t["expect"] == "answer" and t["expected_node_ids"]:
                gold = " ".join(docs[i] for i in t["expected_node_ids"] if i in docs)
                leak = round(_overlap(q, gold), 4)

            row = {
                "id": t["id"],
                "category": t["category"],
                "split": t["split"],
                "expect": t["expect"],
                "kind": t.get("kind", "core"),
                "query": q,
                "expected_node_ids": t["expected_node_ids"],
                "query_gold_overlap": leak,
                "lexical": {"top": top_l, "status": status_l, "ms": round(ms_l, 3)},
                "route": {"top": [n["id"] for n in res.nodes], "status": res.status,
                          "ms": round(ms_r, 3), "run_id": res.run_id,
                          "cold": res.cold, "candidates": res.candidates,
                          "best_similarity": round(float(res.best_similarity), 4)},
                "history": hist,
            }
            for strat in ("lexical", "route", "history"):
                row[strat]["judge"] = _judge(row, strat, k)
            rows.append(row)

        return {
            "schema": spec.get("schema", SCHEMA),
            "source_db": str(spec["db"]),
            "k": k,
            "seed": int(spec.get("seed", 0)),
            "leak_target": LEAK_TARGET,
            "leak_hard": LEAK_HARD,
            "node_count": len(nodes),
            "run_count_before": 0,
            "tasks": rows,
        }
    finally:
        st.close()


def summarize(result: dict) -> dict:
    """按类别 × 策略汇总。合成任务单独一栏，不并入真实效果。"""
    out = {}
    for cat in categories_for(result.get("schema")):
        subset = [r for r in result["tasks"] if r["category"] == cat]
        out[cat] = {"n": len(subset), "strategies": {}}
        for strat in ("lexical", "route", "history"):
            sup_all = [r for r in subset if r[strat]["status"] != "unknown"]
            rob = [r for r in sup_all if r.get("kind") == "robustness"]
            sup = [r for r in sup_all if r.get("kind") != "robustness"]
            ans = [r for r in sup if r["expect"] == "answer"]
            ref = [r for r in sup if r["expect"] == "refuse"]
            unf = [r for r in subset if r[strat]["status"] == "unknown"]
            rec = [r[strat]["judge"]["recall"] for r in ans
                   if r[strat]["judge"]["recall"] is not None]
            out[cat]["strategies"][strat] = {
                "supported": len(sup),
                "unsupported": len(unf),
                "unsupported_reason": unf[0][strat].get("reason", "") if unf else "",
                "n_answer": len(ans),
                "n_refuse": len(ref),
                "n_robustness": len(rob),
                "robustness_pass": sum(1 for r in rob if r[strat]["judge"]["success"]),
                "recall_at_k": round(sum(rec) / len(rec), 4) if rec else None,
                "success_rate": round(sum(r[strat]["judge"]["success"] for r in sup) / len(sup), 4) if sup else None,
                "body_open_rate": round(sum(r[strat]["judge"]["body_open"] for r in sup) / len(sup), 4) if sup else None,
                "refuse_accuracy": round(sum(r[strat]["judge"]["success"] for r in ref) / len(ref), 4) if ref else None,
                "false_answer_rate": round(sum(1 - r[strat]["judge"]["success"] for r in ref) / len(ref), 4) if ref else None,
                "avg_ms": round(sum(r[strat]["ms"] for r in sup) / len(sup), 3) if sup else None,
                "tool_success_rate": "unknown",
                "manual_fix_count": "unknown",
                "tokens": 0,
                "cost": 0.0,
            }
    return out


def _fmt(v):
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return f"{v:.4f}"
    return str(v)


def render_md(result: dict, summary: dict) -> str:
    L = []
    L.append("# 3.8 真实任务评测报告")
    L.append("")
    L.append(f"> 源库：`{result['source_db']}`（副本运行，未写源库）")
    L.append(f"> 节点数：{result['node_count']}　k={result['k']}　seed={result['seed']}")
    L.append("> 按类别分栏给结论；合成与越界对抗任务只用于回归，不并入真实效果结论。")
    L.append("")
    L.append("## 一、指标口径")
    L.append("")
    L.append("| 指标 | 口径 |")
    L.append("|---|---|")
    L.append("| Recall@5 | 仅 expect=answer 的任务；top-5 命中期望节点数 / 期望节点总数，按任务平均 |")
    L.append("| 任务成功率 | answer：期望节点全部进 top-5；refuse：top-5 为空或 status 非 matched |")
    L.append("| 正文打开率 | answer：top-1 属于期望节点；refuse：top-1 为空 |")
    L.append("| 工具成功率 | 本评测不执行节点里的工具，判 unknown |")
    L.append("| 人工修正次数 | 无人工标注流程，判 unknown |")
    L.append("| 完成时间 | 单条查询在本机取 top-k 的墙钟毫秒平均 |")
    L.append("| token 与成本 | 三策略均为本地零依赖、零 LLM 调用，恒为 0 |")
    L.append("| 无依据拒答准确率 | 仅 expect=refuse 的任务；正确不返回节点即算对 |")
    L.append("")
    L.append("## 二、分类分栏")
    L.append("")
    for cat in categories_for(result.get("schema")):
        s = summary[cat]
        L.append(f"### {CATEGORY_CN[cat]}（{cat}，{s['n']} 条）")
        L.append("")
        L.append("| 策略 | 支持条数 | Recall@5 | 任务成功率 | 正文打开率 | 拒答准确率 | 误答率 | 平均毫秒 |")
        L.append("|---|---|---|---|---|---|---|---|")
        for strat in ("lexical", "route", "history"):
            v = s["strategies"][strat]
            if v["supported"] == 0:
                L.append(f"| {strat} | 0（{v['unsupported_reason']}） | unknown | unknown | unknown | unknown | unknown | n/a |")
                continue
            L.append(f"| {strat} | {v['supported']}/{s['n']} | {_fmt(v['recall_at_k'])} | "
                     f"{_fmt(v['success_rate'])} | {_fmt(v['body_open_rate'])} | "
                     f"{_fmt(v['refuse_accuracy'])} | {_fmt(v['false_answer_rate'])} | {_fmt(v['avg_ms'])} |")
        L.append("")
    L.append("## 三、逐条明细")
    L.append("")
    L.append("| 任务 | 类别 | split | 期望 | lexical top | route top | route 状态 | 相似度上限 | 成功 |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    for r in result["tasks"]:
        ok = r["route"]["judge"]["success"]
        L.append(f"| {r['id']} | {r['category']} | {r['split']} | {r['expect']} | "
                 f"{r['lexical']['top']} | {r['route']['top']} | {r['route']['status']} | "
                 f"{r['route'].get('best_similarity')} | {'是' if ok else '否'} |")
    L.append("")
    fails = [r for r in result["tasks"] if not r["route"]["judge"]["success"]]
    L.append(f"## 四、失败案例（{len(fails)} 条，全部保留）")
    L.append("")
    if not fails:
        L.append("当前路由在 20 条任务上全部达标。")
    else:
        for r in fails:
            L.append(f"- **{r['id']}**（{r['category']}）：`{r['query']}`")
            L.append(f"  - 期望 {r['expect']} {r['expected_node_ids']}，实际 top {r['route']['top']}，"
                     f"状态 {r['route']['status']}")
    L.append("")
    leaks = [r for r in result["tasks"] if r.get("query_gold_overlap") is not None]
    tgt = float(result.get("leak_target", LEAK_TARGET))
    hard = float(result.get("leak_hard", LEAK_HARD))
    over_hard = [r for r in leaks if r["query_gold_overlap"] >= hard]
    ok_cnt = sum(1 for r in leaks if r["query_gold_overlap"] < tgt)
    L.append(f"## 五、题目泄漏自查（达标 {ok_cnt}/{len(leaks)}，目标 <{tgt:.2f}，硬门槛 <{hard:.2f}）")
    L.append("")
    L.append("查询与金标节点（标题+触发词）的字符二元组 Jaccard。查询若是照节点标题反向写的，")
    L.append("分数就高，此时的命中率只证明管线通，不证明检索能力。")
    L.append("")
    if leaks:
        L.append("| 任务 | 类别 | 重合度 | 判定 |")
        L.append("|---|---|---|---|")
        for r in sorted(leaks, key=lambda x: -x["query_gold_overlap"]):
            ov = r["query_gold_overlap"]
            verdict = "达标" if ov < tgt else ("超标" if ov >= hard else "未达目标")
            L.append(f"| {r['id']} | {r['category']} | {ov:.4f} | {verdict} |")
    L.append("")
    rob = [r for r in result["tasks"] if r.get("kind") == "robustness"]
    L.append("## 六、稳健性与相似度分布")
    L.append("")
    if rob:
        for r in rob:
            L.append(f"- 空查询 {r['id']}：route 状态 {r['route']['status']}，"
                     f"{'通过' if r['route']['judge']['success'] else '未通过'}；"
                     "单列计数，不计入拒答准确率（空查询相似度恒为 0，计入会抬高指标）。")
    else:
        L.append("- 本轮无空查询条目。")
    L.append("")
    for grp in ("answer", "refuse"):
        vals = sorted(r["route"]["best_similarity"] for r in result["tasks"]
                      if r["expect"] == grp and r.get("kind") != "robustness"
                      and r["route"].get("best_similarity") is not None)
        if vals:
            mid = vals[len(vals) // 2]
            L.append(f"- best_similarity（{grp} 组 {len(vals)} 条）：min {vals[0]:.4f} / "
                     f"中位 {mid:.4f} / max {vals[-1]:.4f}")
    L.append("- 该字段为本轮新增的可观测项：拒答阈值应当按真实分布定，不能拍脑袋设。")
    L.append("")
    L.append("## 七、已知边界")
    L.append("")
    L.append(f"- answer 题面重合度达标 {ok_cnt}/{len(leaks)}，超硬门槛 {len(over_hard)} 条；"
             "重合度达标只说明题面不是照节点标题抄的，不证明检索能力更强；")
    L.append("- 20 条任务不足以支撑统计显著性，只能作为管线可用性的证据；")
    L.append("- 期望标签由执行者自标，未经第二人复核，存在标注者偏差；")
    L.append("- 工具成功率与人工修正次数无数据源，本轮为 unknown；")
    L.append("- 空查询单列计数，不进拒答准确率；拒绝越界查询的能力另按越界条数算；")
    L.append("- 拒答判据是 `best <= refuse_floor`，默认 0.0 与旧行为一致；"
             "字符二元组检索在中文上几乎不会降到 0，所以默认配置下仍无拒答能力；")
    L.append("- `history` 策略用评测开始前的 runs 快照，快照为 0 行时判 unknown 而非 0 分。")
    L.append("")
    return "\n".join(L)


def compare_results(a: dict, b: dict) -> str:
    """两份评测结果并列对比：同一口径、按类别分栏，不合并成单一总效果。

    只比能比的三项：route 成功率、拒答准确率、题面泄漏重合度。
    耗时受机器状态影响，不进结论。
    """
    sa, sb = summarize(a), summarize(b)
    L = ["# 评测清单并列对比", ""]
    L.append(f"> A：`{a.get('schema')}`，{len(a['tasks'])} 条，k={a.get('k')}")
    L.append(f"> B：`{b.get('schema')}`，{len(b['tasks'])} 条，k={b.get('k')}")
    L.append("> 两份结果同源库同一 k，差异只来自题面；不做平均，不算总分。")
    L.append("")
    L.append("| 类别 | A 条数 | B 条数 | A route 成功率 | B route 成功率 | "
             "A 拒答准确率 | B 拒答准确率 |")
    L.append("|---|---|---|---|---|---|---|")
    for cat in categories_for(a.get("schema")):
        ra, rb = sa[cat]["strategies"]["route"], sb[cat]["strategies"]["route"]
        L.append(f"| {CATEGORY_CN[cat]} | {sa[cat]['n']} | {sb[cat]['n']} | "
                 f"{_fmt(ra['success_rate'])} | {_fmt(rb['success_rate'])} | "
                 f"{_fmt(ra['refuse_accuracy'])} | {_fmt(rb['refuse_accuracy'])} |")
    L.append("")
    L.append("| 清单 | answer 条数 | 泄漏达标 | 超硬门槛 | 最大重合度 | 均值 |")
    L.append("|---|---|---|---|---|---|")
    for name, res in (("A", a), ("B", b)):
        ovs = [r["query_gold_overlap"] for r in res["tasks"]
               if r.get("query_gold_overlap") is not None]
        ok_n = sum(1 for v in ovs if v < LEAK_TARGET)
        over = sum(1 for v in ovs if v >= LEAK_HARD)
        mean = round(sum(ovs) / len(ovs), 4) if ovs else 0.0
        L.append(f"| {name} | {len(ovs)} | {ok_n}/{len(ovs)} | {over} | "
                 f"{max(ovs, default=0.0):.4f} | {mean:.4f} |")
    L.append("")
    for name, res in (("A", a), ("B", b)):
        fails = [r["id"] for r in res["tasks"] if not r["route"]["judge"]["success"]]
        L.append(f"- {name} route 未达标 {len(fails)} 条：{('、'.join(fails) if fails else '无')}")
    L.append("")
    return "\n".join(L)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", default=str(ROOT / "05_运行数据" / "eval" / "tasks.json"))
    ap.add_argument("--validate-only", action="store_true")
    ap.add_argument("--out-json", default="")
    ap.add_argument("--out-md", default="")
    ap.add_argument("--compare", nargs=2, default=None, metavar=("A_JSON", "B_JSON"))
    ap.add_argument("--allow-leak", action="store_true",
                    help="历史清单复现用：允许在题面泄漏超门槛时继续评测，结果必须标注含泄漏")
    args = ap.parse_args(argv)

    if args.compare:
        a = json.loads(Path(args.compare[0]).read_text(encoding="utf-8"))
        b = json.loads(Path(args.compare[1]).read_text(encoding="utf-8"))
        md = compare_results(a, b)
        if args.out_md:
            p = Path(args.out_md)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(md, encoding="utf-8")
            print(f"report-md: {p}")
        print("[compare] 并列对比已生成，不合并总效果")
        return 0

    tp = Path(args.tasks)
    if not tp.exists():
        print(f"任务清单不存在: {tp}")
        return 2
    spec = load_spec(tp)
    errs = validate(spec, None)
    if not errs:
        src = ROOT / spec.get("db", "")
        if not src.is_file():
            print(f"评测源库不存在或不是文件: {src}")
            return 2
        st = m.Store(str(src))
        try:
            act = st.active_nodes()
            node_ids = {n["id"] for n in act}
            docs = {n["id"]: f'{n["title"]} {n["trigger"]}' for n in act}
        finally:
            st.close()
        errs = validate(spec, node_ids)
    if errs:
        print(f"[validate] FAIL 共 {len(errs)} 条：")
        for e in errs:
            print(f"  - {e}")
        return 1
    counts = {c: sum(1 for t in spec["tasks"] if t["category"] == c) for c in categories_for(spec.get("schema"))}
    print(f"[validate] OK 共 {len(spec['tasks'])} 条 → "
          + " / ".join(f"{c}={n}" for c, n in counts.items()))
    leak_rows = check_leakage(spec, docs)
    over = [x for x in leak_rows if x["overlap"] >= LEAK_HARD]
    ok_n = sum(1 for x in leak_rows if x["overlap"] < LEAK_TARGET)
    top = max((x["overlap"] for x in leak_rows), default=0.0)
    print(f"[leak] 达标 {ok_n}/{len(leak_rows)}  超硬门槛 {len(over)}  最大值 {top:.4f}")
    if over:
        for x in over:
            print(f"  - {x['id']} 重合度 {x['overlap']:.4f} ≥ {LEAK_HARD}")
        if not args.allow_leak:
            print("[leak] FAIL 题面照节点标题反向构造，先把题面改掉再评测")
            return 1
        print("[leak] 警告：按 --allow-leak 继续，本条结果含泄漏，不得当作能力基线")
    if args.validate_only:
        return 0

    with tempfile.TemporaryDirectory(prefix="eval_tasks_") as td:
        result = evaluate(spec, ROOT, Path(td))
    summary = summarize(result)
    result["summary"] = summary
    out_json = Path(args.out_json) if args.out_json else None
    out_md = Path(args.out_md) if args.out_md else None
    md = render_md(result, summary)
    if out_json:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"report-json: {out_json}")
    if out_md:
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(md, encoding="utf-8")
        print(f"report-md: {out_md}")
    for cat in categories_for(spec.get("schema")):
        s = summary[cat]["strategies"]
        print(f"[{cat}] n={summary[cat]['n']} "
              f"lexical 成功 {_fmt(s['lexical']['success_rate'])} "
              f"route 成功 {_fmt(s['route']['success_rate'])} "
              f"history {s['history']['supported']} 条可评估")
    print("[结论] 评测跑完，结论按类分栏见报告，不合并总效果")
    return 0


if __name__ == "__main__":
    sys.exit(main())
