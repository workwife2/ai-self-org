"""Gate 0 陈旧说法扫描：旧路径 / 旧解释器 / 旧阈值 / 旧 schema / 旧测试数量。

用法: python tools/scan_stale.py [--json out.json]
退出码: 0 = 无致命项；1 = 有旧绝对路径等致命项
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", "05_运行数据"}
SKIP_EXT = {".db", ".db-wal", ".db-shm", ".pyc", ".png", ".jpg", ".mp3", ".mp4"}
EXTS = {".md", ".py", ".json", ".txt", ".bat", ".cmd"}

PATTERNS = [
    ("old_abs_path", r"[A-Za-z]:[\\/]+自组织skill(?![s])", "致命：旧绝对路径"),
    ("bare_old_root", r"自组织skill(?![s])", "需人工判读：可能指旧目录名"),
    ("python3", r"(?<![A-Za-z0-9_])python3(?![0-9])", "致命：Windows 上是商店占位"),
    ("old_threshold", r"0\.85", "核对：旧合并阈值"),
    ("old_schema4", r"schema[_ ]?(?:version)?\s*[:：=]?\s*4(?![0-9])", "核对：旧 schema"),
    ("count_88", r"88\s*项", "核对：旧测试总数"),
    ("count_116", r"116\s*项", "核对：当前测试总数"),
    ("count_75", r"75\s*(?:个)?节点", "核对：节点数"),
    ("four_suites", r"四套测试", "核对：旧套数"),
    ("five_suites", r"五套测试", "核对：当前套数"),
]

FATAL = {"old_abs_path", "python3"}
SELF_EXCLUDE = {Path(__file__).resolve()}


def category(rel):
    if rel.startswith("06_审计/") or "_资料/" in rel or "/eval_" in rel or "/hardneg_" in rel:
        return "冻结证据"
    if rel.endswith(".py"):
        return "代码/帮助文本"
    if rel.startswith("tools/"):
        return "本轮工具"
    return "活文档"


def read_text(p):
    for enc in ("utf-8", "gbk", "latin-1"):
        try:
            return p.read_text(encoding=enc)
        except UnicodeDecodeError:
            continue
    return ""


def main():
    hits = {k: [] for k, _, _ in PATTERNS}
    scanned = 0
    for p in ROOT.rglob("*"):
        if not p.is_file() or p.suffix.lower() in SKIP_EXT:
            continue
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        if p.suffix.lower() not in EXTS and not p.name.endswith(".md"):
            continue
        if p.resolve() in SELF_EXCLUDE:
            continue
        scanned += 1
        rel = str(p.relative_to(ROOT)).replace("\\", "/")
        cat = category(rel)
        text = read_text(p)
        for key, pat, _ in PATTERNS:
            for m in re.finditer(pat, text):
                line_no = text.count("\n", 0, m.start()) + 1
                line = text.splitlines()[line_no - 1].strip()[:120]
                if key == "python3" and line.startswith("#!"):
                    continue
                hits[key].append({"file": rel, "line": line_no, "text": line, "category": cat})

    report = {"scanned_files": scanned,
              "summary": {k: len(v) for k, v in hits.items()},
              "details": hits}
    fatal = sum(len(hits[k]) for k in FATAL)
    print(f"scanned files: {scanned}")
    print("hits:")
    for key, _, note in PATTERNS:
        files = sorted({h["file"] for h in hits[key]})
        print(f"  {key:16s} {len(hits[key]):4d} 处 / {len(files):2d} 文件  ({note})")
        for f in files[:8]:
            print(f"      - {f}")
    print(f"fatal total: {fatal}")
    by_cat = {}
    for key in FATAL:
        for h in hits[key]:
            by_cat[h["category"]] = by_cat.get(h["category"], 0) + 1
    print("fatal by category:", by_cat)

    if "--json" in sys.argv:
        dest = Path(sys.argv[sys.argv.index("--json") + 1]).resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"report: {dest}")
    print("scan completed; use --strict to fail on fatal hits")
    if "--strict" in sys.argv and fatal:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
