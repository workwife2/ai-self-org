#!/usr/bin/env python3
"""人工标注集校验器：没标注就说没标注，绝不替人编标注。

检查项（对应本轮任务卡第三节）：
1. query 非空；
2. relevant_node_ids 必须是真实存在的节点；
3. query 不重复（规范化后比较）；
4. 标注必须由人写：annotator 不能是空、auto、system、ai 等机器来源；
5. 记下标注文件的 SHA-256，评测可复现。

只读：数据库一律 immutable 打开，不建 -wal/-shm，不改库。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LABELS = ROOT / "05_运行数据" / "recall_eval" / "query_labels.jsonl"
DEFAULT_DB = ROOT / "05_运行数据" / "clean_sample.db"

MACHINE_ANNOTATORS = {
    "auto", "system", "ai", "gpt", "alita", "model", "generated", "script",
    "synthetic", "simulated", "robot", "bot", "machine", "none", "null",
}
REQUIRED_FIELDS = ("query", "relevant_node_ids", "annotator")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def open_ro(db_path):
    p = Path(db_path).resolve()
    if not p.exists():
        raise FileNotFoundError(str(p))
    return sqlite3.connect(p.as_uri() + "?mode=ro&immutable=1", uri=True)


def node_ids_in(db_path):
    con = open_ro(db_path)
    try:
        cur = con.cursor()
        tables = {r[0] for r in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "nodes" not in tables:
            raise ValueError(f"{p_label(db_path)} 里没有 nodes 表")
        return {r[0] for r in cur.execute("SELECT id FROM nodes")}
    finally:
        con.close()


def p_label(db_path):
    return Path(db_path).resolve().name


def norm_query(text):
    return re.sub(r"\s+", " ", str(text)).strip().casefold()


def read_jsonl(path):
    p = Path(path)
    if not p.exists():
        return None
    records = []
    for no, line in enumerate(p.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ValueError(f"第 {no} 行不是合法 JSON：{exc.msg}") from exc
    return records


def check_labels(labels_path, db_path):
    """返回 report。report['valid']=True 且 count>0 才允许算指标。"""
    labels_path = Path(labels_path)
    report = {
        "labels_path": str(labels_path),
        "db_path": str(Path(db_path).resolve()),
        "exists": labels_path.exists(),
        "sha256": None,
        "count": 0,
        "valid": False,
        "evaluable": False,
        "reason": "",
        "errors": [],
        "warnings": [],
        "duplicates": [],
        "unknown_node_ids": [],
        "missing_fields": [],
        "annotators": {},
    }
    if not labels_path.exists():
        report["reason"] = "标注文件不存在"
        return report

    report["sha256"] = sha256_file(labels_path)
    try:
        records = read_jsonl(labels_path)
    except ValueError as exc:
        report["reason"] = str(exc)
        return report
    if records is None:
        report["reason"] = "标注文件不存在"
        return report
    report["count"] = len(records)

    try:
        real_ids = node_ids_in(db_path)
    except (FileNotFoundError, ValueError, sqlite3.Error) as exc:
        report["reason"] = f"读不到节点表：{exc}"
        return report
    report["node_count"] = len(real_ids)

    seen = {}
    for i, rec in enumerate(records, 1):
        if not isinstance(rec, dict):
            report["errors"].append(f"第 {i} 条不是 JSON 对象")
            continue

        for field in REQUIRED_FIELDS:
            if field not in rec:
                report["missing_fields"].append(f"第 {i} 条缺 {field}")
        if any(f"第 {i} 条缺" in x for x in report["missing_fields"]):
            continue

        q = rec.get("query")
        if not isinstance(q, str) or not q.strip():
            report["errors"].append(f"第 {i} 条 query 为空")
            continue
        key = norm_query(q)
        if key in seen:
            report["duplicates"].append({"query": q, "lines": [seen[key], i]})
        else:
            seen[key] = i

        rel = rec.get("relevant_node_ids")
        if not isinstance(rel, list) or not rel:
            report["errors"].append(
                f"第 {i} 条 relevant_node_ids 必须是非空整数数组（空数组等于没标注）")
        else:
            bad_type = [x for x in rel if not isinstance(x, int) or isinstance(x, bool)]
            if bad_type:
                report["errors"].append(f"第 {i} 条 relevant_node_ids 含非整数：{bad_type[:3]}")
            else:
                ghost = sorted({x for x in rel if x not in real_ids})
                if ghost:
                    report["unknown_node_ids"].append({"line": i, "ids": ghost})

        who = rec.get("annotator")
        label = str(who).strip().casefold() if who is not None else ""
        if not label:
            report["errors"].append(f"第 {i} 条缺 annotator：无法证明这是人写的标注")
        elif label in MACHINE_ANNOTATORS:
            report["errors"].append(
                f"第 {i} 条 annotator='{who}' 是机器来源，标注不能由系统自动生成")
        else:
            report["annotators"][str(who).strip()] = report["annotators"].get(
                str(who).strip(), 0) + 1

    if report["duplicates"]:
        report["errors"].append(f"{len(report['duplicates'])} 组 query 重复")
    if report["unknown_node_ids"]:
        report["errors"].append(
            f"{len(report['unknown_node_ids'])} 条标注引用了库里不存在的节点")

    report["valid"] = not report["errors"] and not report["missing_fields"]
    report["evaluable"] = report["valid"] and report["count"] > 0
    if not report["errors"] and not report["missing_fields"] and report["count"] == 0:
        report["reason"] = "无标注，不能计算。"
    elif not report["valid"]:
        report["reason"] = f"标注有 {len(report['errors']) + len(report['missing_fields'])} 处问题，不能计算"
    else:
        report["reason"] = f"{report['count']} 条标注可用"
    return report


def print_report(report):
    print(f"标注文件: {report['labels_path']}")
    print(f"记录数: {report['count']}  sha256: {report['sha256']}")
    print(f"节点库: {report['db_path']}（{report.get('node_count', '?')} 个节点）")
    for w in report["warnings"]:
        print(f"[warn] {w}")
    for e in report["errors"]:
        print(f"FAIL {e}")
    for m in report["missing_fields"]:
        print(f"FAIL {m}")
    for d in report["duplicates"]:
        print(f"FAIL 重复 query: {d['query']!r} 行 {d['lines']}")
    for u in report["unknown_node_ids"]:
        print(f"FAIL 第 {u['line']} 行引用了不存在的节点 {u['ids']}")
    if report["annotators"]:
        print(f"标注人: {report['annotators']}")
    print(f"{'OK' if report['valid'] else 'FAIL'} {report['reason']}")
    return report


def main(argv=None):
    ap = argparse.ArgumentParser(description="人工标注集校验器（只读）")
    ap.add_argument("--labels", default=str(DEFAULT_LABELS))
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--json", default=None, help="写 JSON 到文件，- 表示打印")
    args = ap.parse_args(argv)

    if not Path(args.db).exists():
        print(f"FAIL 节点库不存在：{args.db}", file=sys.stderr)
        return 2

    report = check_labels(args.labels, args.db)
    print_report(report)
    if args.json:
        text = json.dumps(report, ensure_ascii=False, indent=2)
        if args.json == "-":
            print(text)
        else:
            Path(args.json).write_text(text + "\n", encoding="utf-8")
            print(f"[json] {args.json}")
    if not report["exists"]:
        return 2
    return 0 if report["valid"] else 1


if __name__ == "__main__":
    sys.exit(main())
