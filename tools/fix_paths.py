"""把活文档里可执行的旧绝对路径统一到当前目录。

只改显式列出的活文档；历史审计/评测快照与故意警告旧路径的文件不动。
用法: python tools/fix_paths.py [--apply]
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGETS = [
    "README.md",
    "SKILL.md",
    "00_总索引.md",
    "交接_产品说明书_20261107.md",
    "具体更改提示词5.md",
    "01_框架/01_运行说明.md",
    "01_框架/autolog_说明.md",
]
PAT = re.compile(r"([A-Za-z]):[\\/]+自组织skill(?![s])")
NEW = r"E:\自组织_skills_2.0"


def main():
    apply = "--apply" in sys.argv
    total = 0
    for rel in TARGETS:
        p = ROOT / rel
        if not p.exists():
            print(f"missing: {rel}")
            continue
        text = p.read_text(encoding="utf-8")
        hits = len(PAT.findall(text))
        total += hits
        if hits and apply:
            new = PAT.sub(NEW, text)
            p.write_text(new, encoding="utf-8")
        print(f"  {hits:3d}  {rel}{'  -> 已替换' if (hits and apply) else ''}")
    print(f"total matches: {total}")
    if not apply:
        print("dry-run; add --apply to write")
    return 0


if __name__ == "__main__":
    sys.exit(main())
