#!/usr/bin/env python3
"""硬负例生成器 + 正文派生标注生成（机器可做的那一半）。

用法：
    python hardneg_gen.py --labels eval_labels_synthetic.json
    python hardneg_gen.py --labels real.json --out hardneg.json
    python hardneg_gen.py --from-body --out-labels eval_labels_body.json --out hardneg_body.json

规则（预注册，跑后不改）：
1. 字面重叠率 = 查询与目标「标题＋触发短语」的字符二元组 Jaccard，< 阈值(默认 0.2) 才算 hard。
   达不到的记 trivial —— 字面方法即可命中，测不出召回上限，单独报数、不从分母剔除。
2. recall_miss = 目标不在引擎候选池（top cand_pool 按相似度），这才是召回层真失效的实测证据。
   两者语义相反，必须分开报：trivial 说的是评测集太容易，recall_miss 说的是召回够不着。
3. --from-body 从节点正文派生查询（正文不入召回索引，因此不会自证），
   派生标注只用于衡量「换个说法还能否找到」，来源标 body-derived，不当人工金标使用。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import pheromone_engine as m  # noqa: E402


def _pairs(query: str, node: dict) -> tuple[float, float]:
    """返回 (Jaccard, containment)。containment=查询有多少被目标覆盖，字面命中的直接判据。"""
    qg = m._grams(query)
    tg = m._grams(f'{node["title"]} {node["trigger"]}')
    union = qg | tg
    jac = len(qg & tg) / len(union) if union else 0.0
    con = len(qg & tg) / len(qg) if qg else 0.0
    return jac, con


def body_queries(nodes: dict, lo: int = 8, hi: int = 40) -> list:
    """从正文切出一个不像标题的子句当查询。"""
    out = []
    for nid, node in sorted(nodes.items()):
        body = (node.get("body") or "").strip()
        if not body:
            continue
        parts = [p.strip() for p in body.replace("；", "。").replace("，", "。").split("。")]
        cand = [p for p in parts if lo <= len(p) <= hi] or [p for p in parts if p]
        if not cand:
            continue
        out.append({"query": cand[0], "relevant": [int(nid)], "source": "body-derived"})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="硬负例生成器 / 正文派生标注")
    ap.add_argument("--db", default=str(HERE / "pheromone.db"))
    ap.add_argument("--labels", default="")
    ap.add_argument("--from-body", action="store_true", help="从节点正文派生查询建标注")
    ap.add_argument("--out-labels", default="")
    ap.add_argument("--out", default="")
    ap.add_argument("--threshold", type=float, default=0.2)
    args = ap.parse_args(argv)

    store = m.Store(args.db)
    nodes = {n["id"]: n for n in store.all_nodes()}
    active = {n["id"]: n for n in store.active_nodes()}
    p = store.params()
    pool_n = int(p["cand_pool"])
    idx = m.TextIndex({n["id"]: f'{n["title"]} {n["trigger"]}' for n in active.values()})

    if args.from_body:
        labels = body_queries(nodes)
        labels_path = Path(args.out_labels) if args.out_labels else HERE / "eval_labels_body.json"
        labels_path.write_text(json.dumps(labels, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"正文派生标注 {len(labels)} 条 → {labels_path}")
    else:
        if not args.labels:
            print("需要 --labels 或 --from-body", file=sys.stderr)
            store.close()
            return 2
        labels_path = Path(args.labels)
        labels = json.loads(labels_path.read_text(encoding="utf-8"))
        if isinstance(labels, dict):
            labels = labels.get("items", [])

    items = []
    stat = {"checked": 0, "hard": 0, "trivial": 0, "recall_miss": 0, "missing_node": 0}
    for item in labels:
        q = item.get("query", "")
        sim = idx.similarity(q)
        ranked = sorted(active.values(), key=lambda n: sim[n["id"]], reverse=True)
        pool = {n["id"] for n in ranked[:pool_n]}
        for nid in item.get("relevant", []):
            node = nodes.get(int(nid))
            if not node:
                stat["missing_node"] += 1
                continue
            jac, con = _pairs(q, node)
            stat["checked"] += 1
            hard = jac < args.threshold
            stat["hard" if hard else "trivial"] += 1
            miss = int(nid) not in pool
            if miss:
                stat["recall_miss"] += 1
            items.append({"query": q, "node_id": int(nid),
                          "overlap": round(jac, 4), "containment": round(con, 4),
                          "in_pool": not miss,
                          "status": "hard" if hard else "trivial",
                          "source": item.get("source", "")})

    out = Path(args.out) if args.out else labels_path.with_name("hardneg.json")
    payload = {
        "source": str(labels_path),
        "threshold": args.threshold,
        "cand_pool": pool_n,
        "stats": stat,
        "items": items,
        "note": "hard=字面重叠<阈值；trivial=字面即可命中，测不出召回上限；"
                "recall_miss=目标不在候选池，召回真失效。三者分开报数，均不从分母剔除。"
                "候选池按 top cand_pool 相似度取，不含引擎的随机补位，故为确定性下界。",
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    store.close()

    print(f"检查 {stat['checked']} 对：hard {stat['hard']}，trivial {stat['trivial']}，"
          f"recall_miss {stat['recall_miss']}，节点缺失 {stat['missing_node']}")
    print(f"已写 {out}")
    if stat["checked"] and stat["trivial"] / stat["checked"] > 0.5:
        print("警告：半数以上 trivial —— 这份评测集靠字面就能命中，结论不可用于效果判定")
    if stat["checked"] and stat["recall_miss"] / stat["checked"] > 0.5:
        print("警告：半数以上 recall_miss —— 召回层够不着这些目标，这才是召回上限")
    return 0


if __name__ == "__main__":
    sys.exit(main())
