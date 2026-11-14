#!/usr/bin/env python3
"""人工标注集校验器：没标注就说没标注，绝不替人编标注。

检查项（对应 3.23 任务卡）：
1. query 非空、不重复（规范化后比较）；
2. relevant_node_ids 必须是当前工作库里真实存在的 active 节点；
3. annotator 必须是人写的：空、auto、system、ai、model 等机器来源一律拒；
4. 标注与评测配置里的节点目录指纹对不上时拒绝计算，不拿旧标注算新节点；
5. 记下标注文件的 SHA-256 和当前节点目录指纹，评测可复现。

边界：只读。数据库一律 immutable 打开，不建 -wal/-shm，不改库。
不再默认使用 clean_sample.db；没有评测配置又没给 --db 就直接报错并说明怎么建。

退出码：0 通过（含"0 条标注"），1 标注不合格，2 配置缺失/不可用，
        3 无标注不能计算，4 节点目录指纹不一致拒绝计算。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

sys.dont_write_bytecode = True

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

sys.path.insert(0, str(Path(__file__).resolve().parent))

import eval_binding  # noqa: E402  同目录公共模块：指纹与配置

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LABELS = eval_binding.DEFAULT_LABELS
DEFAULT_CONFIG = eval_binding.DEFAULT_CONFIG

EXIT_OK = 0
EXIT_INVALID = 1
EXIT_NO_LABELS = 3
EXIT_CATALOG_MISMATCH = eval_binding.EXIT_CATALOG_MISMATCH

MACHINE_ANNOTATORS = {
    "auto", "system", "ai", "gpt", "alita", "model", "generated", "script",
    "synthetic", "simulated", "robot", "bot", "machine", "none", "null",
    "assistant", "claude", "chatgpt", "llm",
}
REQUIRED_FIELDS = ("query", "relevant_node_ids", "task_type", "annotator", "annotated_at")


def sha256_file(path):
    return eval_binding.file_sha256(path)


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


def validate(labels_path, db_path, config=None):
    """返回 (report, exit_code)。config 非空时按节点目录指纹判定是否可计算。"""
    labels_path = Path(labels_path)
    db_path = Path(db_path)
    report = {
        "labels_path": str(labels_path),
        "db_path": str(db_path),
        "config_path": config["_config_path"] if config else None,
        "exists": labels_path.exists(),
        "sha256": None,
        "count": 0,
        "node_count": None,
        "node_catalog_sha256": None,
        "config_catalog_sha256": config["node_catalog_sha256"] if config else None,
        "catalog_status": "未绑定配置" if not config else "待核对",
        "valid": False,
        "evaluable": False,
        "errors": [],
        "warnings": [],
        "duplicates": [],
        "unknown_node_ids": [],
        "missing_fields": [],
        "annotators": {},
    }

    exit_code = EXIT_OK
    catalog = None
    try:
        catalog = eval_binding.node_catalog(db_path)
        report["node_count"] = catalog["count"]
        report["node_catalog_sha256"] = catalog["sha256"]
        real_ids = {row[0] for row in catalog["rows"]}
    except (FileNotFoundError, ValueError, sqlite3.Error) as exc:
        report["reason"] = f"读不到节点表：{exc}"
        report["valid"] = False
        return report, eval_binding.EXIT_CONFIG

    if config:
        problems = eval_binding.compare_catalog(config, catalog, db_path)
        if problems:
            report["catalog_status"] = "不一致"
            report["errors"].extend(problems)
            exit_code = EXIT_CATALOG_MISMATCH
        else:
            report["catalog_status"] = "一致"
            if Path(config["labels_path"]).resolve() != labels_path.resolve():
                report["warnings"].append(
                    f"标注文件与配置里的 labels_path 不同：配置 "
                    f"{config['labels_path']}，本次 {labels_path}")

    if not labels_path.exists():
        report["reason"] = "标注文件不存在"
        return report, EXIT_NO_LABELS if exit_code == EXIT_OK else exit_code

    report["sha256"] = sha256_file(labels_path)
    try:
        records = read_jsonl(labels_path)
    except ValueError as exc:
        report["reason"] = str(exc)
        return report, EXIT_INVALID
    if records is None:
        report["reason"] = "标注文件不存在"
        return report, EXIT_NO_LABELS
    report["count"] = len(records)

    seen = {}
    for i, rec in enumerate(records, 1):
        if not isinstance(rec, dict):
            report["errors"].append(f"第 {i} 条不是 JSON 对象")
            continue

        missing = [f for f in REQUIRED_FIELDS if f not in rec]
        for field in missing:
            report["missing_fields"].append(f"第 {i} 条缺 {field}")
        if missing:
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

        if not str(rec.get("annotated_at") or "").strip():
            report["errors"].append(f"第 {i} 条 annotated_at 为空：标注要能追溯时间")

    if report["duplicates"]:
        report["errors"].append(f"{len(report['duplicates'])} 组 query 重复")
    if report["unknown_node_ids"]:
        report["errors"].append(
            f"{len(report['unknown_node_ids'])} 条标注引用了库里不存在的节点")

    report["valid"] = not report["errors"] and not report["missing_fields"]
    if not report["valid"] and exit_code == EXIT_OK:
        exit_code = EXIT_INVALID

    if not report["valid"]:
        report["evaluable"] = False
        report["reason"] = (f"标注有 {len(report['errors']) + len(report['missing_fields'])} "
                            f"处问题，不能计算")
    elif report["count"] == 0:
        report["evaluable"] = False
        report["reason"] = "无标注，不能计算。"
        exit_code = EXIT_NO_LABELS
    elif exit_code == EXIT_CATALOG_MISMATCH:
        report["evaluable"] = False
        report["reason"] = "节点目录已变化，旧标注不能用于计算"
    else:
        report["evaluable"] = True
        report["reason"] = f"{report['count']} 条标注可用"
    return report, exit_code


def check_labels(labels_path, db_path, config=None):
    """兼容旧调用：只要报告，不要退出码。"""
    return validate(labels_path, db_path, config)[0]


def print_report(report):
    print(f"标注文件: {report['labels_path']}")
    print(f"记录数: {report['count']}  sha256: {report['sha256']}")
    print(f"节点库: {report['db_path']}（{report.get('node_count', '?')} 个 active 节点）")
    print(f"节点目录指纹: {report.get('node_catalog_sha256')}")
    if report.get("config_path"):
        print(f"评测配置: {report['config_path']}（{report['catalog_status']}）")
    else:
        print("评测配置: 未绑定（本次用 --db 显式指定库）")
    for w in report["warnings"]:
        print(f"[warn] {w}")
    for e in report["errors"]:
        print(f"FAIL {e}")
    for m in report["missing_fields"]:
        print(f"FAIL {m}")
    for d in report["duplicates"]:
        print(f"FAIL 重复 query: {d['query']!r} 行 {d['lines']}")
    for g in report["unknown_node_ids"]:
        print(f"FAIL 第 {g['line']} 行引用了不存在的节点：{g['ids']}")
    if report["annotators"]:
        print("标注人: " + ", ".join(f"{k}×{v}" for k, v in sorted(report["annotators"].items())))
    quiet_ok = report["count"] == 0 and not report["errors"] and not report["missing_fields"]
    print(("OK " if (report["evaluable"] or quiet_ok) else "FAIL ") + report.get("reason", ""))
    if not report["evaluable"] and not report["errors"] and not report["missing_fields"]:
        print("    没有可用标注就不出任何指标：不给 0 分，也不给占位数字。")


def build_parser():
    ap = argparse.ArgumentParser(description="人工标注集校验器（只读）")
    ap.add_argument("--labels", default=None, help="标注 JSONL；默认取评测配置里的 labels_path")
    ap.add_argument("--db", default=None, help="显式指定工作库；不给就读评测配置")
    ap.add_argument("--config", default=None, help="评测配置，默认 05_运行数据\\recall_eval\\evaluation_config.json")
    ap.add_argument("--json", default=None, help="把报告写成 JSON；- 表示打印")
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)

    config = None
    config_path = args.config or (str(DEFAULT_CONFIG) if args.db is None else None)
    if config_path:
        try:
            config = eval_binding.load_config(config_path)
        except eval_binding.ConfigError as exc:
            print(f"FAIL {exc}")
            print("    没有评测配置就不做任何默认回落：不读 clean_sample.db，也不猜库。")
            return eval_binding.EXIT_CONFIG

    db_path = Path(args.db) if args.db else Path(config["active_db_path"])
    labels = Path(args.labels) if args.labels else (
        Path(config["labels_path"]) if config else DEFAULT_LABELS)

    report, code = validate(labels, db_path, config)
    print_report(report)

    if args.json:
        text = json.dumps(report, ensure_ascii=False, indent=2)
        if args.json == "-":
            print(text)
        else:
            Path(args.json).write_text(text + "\n", encoding="utf-8")
            print(f"[json] {args.json}")
    return code


if __name__ == "__main__":
    sys.exit(main())
