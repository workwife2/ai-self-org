#!/usr/bin/env python3
"""当前字符 n-gram 召回的基线测量。只测、不改引擎。

边界：
- 复用引擎自己的 TextIndex（字符二元组 TF-IDF 余弦）与同分破平局规则，不重写、不改排序；
- 数据库一律 immutable 只读打开，不建侧车、不写信息素、不动 params；
- 只用文本相似度排序，不含信息素：这是「召回」基线，不是「路由」效果；
- 没有人工标注时只输出「无标注，不能计算。」并退出，不返回 0 分、不生成指标。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
FW = ROOT / "01_框架"
TOOLS = Path(__file__).resolve().parent
for p in (str(FW), str(TOOLS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import pheromone_engine as engine_mod  # noqa: E402
import validate_recall_labels as vl  # noqa: E402

DEFAULT_LABELS = ROOT / "05_运行数据" / "recall_eval" / "query_labels.jsonl"
DEFAULT_DB = ROOT / "05_运行数据" / "clean_sample.db"
EXIT_NO_LABELS = 3


def sha256_file(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_nodes(db_path):
    """只读取节点，字段与引擎 _index() 一致：id -> 'title trigger'。"""
    con = vl.open_ro(db_path)
    try:
        cur = con.cursor()
        tables = {r[0] for r in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "nodes" not in tables:
            raise ValueError("库里没有 nodes 表")
        rows = cur.execute(
            "SELECT id, title, trigger FROM nodes WHERE retired_at IS NULL ORDER BY id"
        ).fetchall() if "retired_at" in [r[1] for r in cur.execute(
            "PRAGMA table_info(nodes)")] else cur.execute(
            "SELECT id, title, trigger FROM nodes ORDER BY id").fetchall()
    finally:
        con.close()
    return {r[0]: {"id": r[0], "title": r[1], "trigger": r[2]} for r in rows}


def git_head(root):
    try:
        out = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=20)
        return out.stdout.strip() if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def rank_for(idx, nodes, query):
    sim = idx.similarity(query)
    return sorted(nodes.values(), key=lambda n: (-sim[n["id"]], engine_mod._tie_key(n))), sim


def measure(labels, db_path, labels_path, ks=(1, 3, 5, 10)):
    nodes = load_nodes(db_path)
    idx = engine_mod.TextIndex({nid: f'{n["title"]} {n["trigger"]}' for nid, n in nodes.items()})

    per_query = []
    sums = {k: 0.0 for k in ks}
    rr_total = 0.0
    for rec in labels:
        relevant = set(rec["relevant_node_ids"])
        ranked, sim = rank_for(idx, nodes, rec["query"])
        order = [n["id"] for n in ranked]
        rr = 0.0
        for pos, nid in enumerate(order, 1):
            if nid in relevant:
                rr = 1.0 / pos
                break
        rr_total += rr
        hits = {}
        for k in ks:
            topk = set(order[:k])
            hit = len(topk & relevant)
            sums[k] += hit / len(relevant)
            hits[f"recall@{k}"] = round(hit / len(relevant), 4)
        per_query.append({
            "query": rec["query"],
            "relevant_node_ids": sorted(relevant),
            "topk": order[:max(ks)],
            "reciprocal_rank": round(rr, 4),
            "hits": hits,
            "top1_similarity": round(sim[order[0]], 6) if order else 0.0,
        })

    n = len(labels)
    misses = [q for q in per_query if q["hits"]["recall@5"] == 0.0]
    return {
        "labels_path": str(labels_path),
        "labels_sha256": sha256_file(labels_path),
        "db_path": str(Path(db_path).resolve()),
        "db_sha256": sha256_file(db_path),
        "code_head": git_head(ROOT),
        "labeled_queries": n,
        "node_pool": len(nodes),
        "metrics": {f"recall@{k}": round(sums[k] / n, 4) for k in ks},
        "mrr": round(rr_total / n, 4),
        "misses_at_5": [{"query": m["query"], "candidates": m["topk"][:5],
                         "relevant": m["relevant_node_ids"]} for m in misses],
        "per_query": per_query,
        "method": "字符二元组 TF-IDF 余弦（引擎 TextIndex 原样复用），排序 -sim 后按 _tie_key 破平局",
        "scope": "只测文本召回；不含信息素、不含反馈效果，不代表学习效果提升。",
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="字符 n-gram 召回基线（只读，不改引擎）")
    ap.add_argument("--labels", default=str(DEFAULT_LABELS))
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--json", default=None, help="写 JSON 到文件，- 表示打印")
    ap.add_argument("--k", default="1,3,5,10")
    args = ap.parse_args(argv)

    if not Path(args.db).exists():
        print(f"FAIL 节点库不存在：{args.db}", file=sys.stderr)
        return 2

    report = vl.check_labels(args.labels, args.db)
    if not report["exists"]:
        print(f"无标注，不能计算。标注文件不存在：{report['labels_path']}")
        return EXIT_NO_LABELS
    if report["count"] == 0:
        print(f"无标注，不能计算。标注文件是空模板：{report['labels_path']}")
        print("（0 条标注不产生 0 分：没有标注时任何指标都是编的）")
        return EXIT_NO_LABELS
    if not report["evaluable"]:
        vl.print_report(report)
        print(f"无标注，不能计算。原因：{report['reason']}")
        return EXIT_NO_LABELS

    ks = tuple(int(x) for x in str(args.k).split(",") if x.strip())
    result = measure(vl.read_jsonl(args.labels), args.db, args.labels, ks=ks)

    print(f"标注 {result['labeled_queries']} 条，节点池 {result['node_pool']} 个")
    for name, value in result["metrics"].items():
        print(f"  {name} = {value:.4f}")
    print(f"  MRR = {result['mrr']:.4f}")
    print(f"未命中（Recall@5=0）：{len(result['misses_at_5'])} 条")
    for miss in result["misses_at_5"][:10]:
        print(f"  - {miss['query']!r} 候选 {miss['candidates']}")
    print(f"评测集 sha256: {result['labels_sha256']}")
    print(f"代码 HEAD: {result['code_head']}")
    print(f"范围: {result['scope']}")

    if args.json:
        text = json.dumps(result, ensure_ascii=False, indent=2)
        if args.json == "-":
            print(text)
        else:
            Path(args.json).write_text(text + "\n", encoding="utf-8")
            print(f"[json] {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
