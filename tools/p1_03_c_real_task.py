#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1-03C：在独立工作库上跑真实任务，证明 events 真的增加。

为什么要有这一步：
  测试里的库是造出来的，clean_sample 是干净的验收基准库。
  只有在一份从 clean_sample 复制出来、可随意写的工作库上跑成功，
  "业务代码真的留下了事件"才算事实，而不是测试替身。

步骤：
  1. 记录 clean_sample.db 的 sha256 与 0 runs/0 events/0 tool_calls；
  2. 复制成独立工作库（默认 %TEMP%/p1_03_work/work.db）；
  3. 在库同级 沙箱 放一个自建文本文件；
  4. 用 CLI `task read` 跑真实任务：成功一次、目标缺失一次、越界一次；
  5. 读工作库：events 增量、call 能否回溯 run/node；
  6. 复算 clean_sample.db 的 sha256，证明它一个字节都没动；
  7. 证据写进 04_证据/P1-03_真实事件证据.md。

用法: py tools/p1_03_c_real_task.py [--work-dir DIR]
退出码: 0 = 断言全过；1 = 有断言不过
"""
from __future__ import annotations

import argparse
import hashlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FW = ROOT / "01_框架"
CLEAN = ROOT / "05_运行数据" / "clean_sample.db"
EVIDENCE = ROOT / "04_证据" / "P1-03_真实事件证据.md"

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def counts(db: Path) -> dict:
    conn = sqlite3.connect(str(db))
    try:
        return {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                for t in ("runs", "tool_calls", "events")}
    finally:
        conn.close()


def run_cli(*argv) -> subprocess.CompletedProcess:
    cmd = [sys.executable, str(FW / "pheromone_engine.py"), "task",
           *[str(a) for a in argv]]
    return subprocess.run(cmd, cwd=str(FW), capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work-dir", default="",
                    help="独立工作库放在哪；默认系统临时目录下 p1_03_work")
    ap.add_argument("--write-evidence", action="store_true",
                    help="把证据写进 04_证据（会改工作树；默认只打印）")
    args = ap.parse_args()

    work = Path(args.work_dir) if args.work_dir else Path(tempfile.mkdtemp(prefix="p1_03_work_"))
    work.mkdir(parents=True, exist_ok=True)
    db = work / "work.db"
    sandbox = work / "沙箱"
    sandbox.mkdir(exist_ok=True)

    # 1. 基准库现状
    clean_before = sha256(CLEAN)
    clean_counts = counts(CLEAN)
    check("clean_sample 起步是空账本",
          clean_counts == {"runs": 0, "tool_calls": 0, "events": 0},
          str(clean_counts))

    # 2. 复制成独立工作库
    shutil.copy2(CLEAN, db)
    check("独立工作库由 clean_sample 复制而来", sha256(db) == clean_before)

    # 3. 自建文本，只放在沙箱里
    sample = sandbox / "p1_03_sample.txt"
    body_sentinel = "P1-03_真实只读任务_正文哨兵"
    sample.write_text(body_sentinel + "\n第二行\n" + "x" * 200 + "\n", encoding="utf-8")

    # 4. 真实任务
    before = counts(db)
    p = run_cli("read", "--file", sample, "--node", "1", "--db", db)
    check("真实任务退出码 0", p.returncode == 0, (p.stderr or "")[-200:])
    check("输出带 run/call/event", "event#" in p.stdout and "call#" in p.stdout,
          p.stdout.strip()[:160])

    after = counts(db)
    check("events 至少增加 1", after["events"] - before["events"] >= 1,
          f"{before['events']} -> {after['events']}")
    check("runs 至少增加 1", after["runs"] - before["runs"] >= 1)
    check("tool_calls 至少增加 1", after["tool_calls"] - before["tool_calls"] >= 1)

    # 5. 回溯三元组
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    ev = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT 1").fetchone()
    call = conn.execute("SELECT * FROM tool_calls WHERE id=?", (ev["call_id"],)).fetchone()
    run = conn.execute("SELECT * FROM runs WHERE id=?", (ev["run_id"],)).fetchone()
    node = conn.execute("SELECT * FROM nodes WHERE id=?", (ev["node_id"],)).fetchone()
    conn.close()
    check("事件能回溯到 call", call is not None)
    check("事件能回溯到 run", run is not None)
    check("事件能回溯到 node", node is not None)
    check("call 终态 success", call is not None and call["status"] == "success")
    check("事件 detail 不含文件正文", body_sentinel not in ev["detail"], ev["detail"])

    # 失败路径：命令本身成功收口，数据如实记 failed
    p2 = run_cli("read", "--file", sandbox / "nope.txt", "--node", "1", "--db", db)
    check("目标不存在：如实记 failed",
          p2.returncode == 0 and "ok=0" in p2.stdout, p2.stdout.strip()[:160])

    # 越界：请求被拒，库一行不写
    before_rej = counts(db)
    p3 = run_cli("read", "--file", ROOT / "CURRENT_STATE.md", "--node", "1", "--db", db)
    check("越界请求退出码 2", p3.returncode == 2, str(p3.returncode))
    check("越界请求不写库", counts(db) == before_rej, f"{before_rej} -> {counts(db)}")

    # 6. 基准库没被动过
    clean_after = sha256(CLEAN)
    check("clean_sample 哈希未变", clean_after == clean_before,
          f"{clean_before[:12]} -> {clean_after[:12]}")
    check("clean_sample 计数仍是空",
          counts(CLEAN) == {"runs": 0, "tool_calls": 0, "events": 0})

    # 7. 证据落盘
    meta = {
        "工作库": str(db),
        "命令": f'py 01_框架/pheromone_engine.py task read --file "{sample}" '
                f'--node 1 --db "{db}"',
        "退出码": p.returncode,
        "任务输出": p.stdout.strip(),
        "clean_sample sha256(before)": clean_before,
        "clean_sample sha256(after)": clean_after,
        "工作库计数 before": before,
        "工作库计数 after": after,
    }
    lines = [
        "# P1-03C 真实事件证据",
        "",
        f"> 生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"> 脚本：`tools/p1_03_c_real_task.py`（可复跑）",
        f"> 断言：通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项",
        "",
        "## 一、工作库与命令",
        "",
        f"- 工作库：`{db}`",
        f"- 沙箱：`{sandbox}`",
        f"- 命令：`{meta['命令']}`",
        f"- 退出码：`{p.returncode}`",
        "",
        "```text",
        p.stdout.strip(),
        "```",
        "",
        "## 二、事件增量",
        "",
        "| 表 | 跑之前 | 跑之后 |",
        "| --- | --- | --- |",
    ]
    for t in ("runs", "tool_calls", "events"):
        lines.append(f"| {t} | {before[t]} | {after[t]} |")
    lines += [
        "",
        "## 三、事件回溯",
        "",
        f"- event#{ev['id']} kind=`{ev['kind']}` scope=`{ev['scope']}`",
        f"- run#{ev['run_id']}：`{run['query'] if run else ''}`",
        f"- node#{ev['node_id']}：`{node['title'] if node else ''}`",
        f"- call#{ev['call_id']}：tool=`{call['tool']}` status=`{call['status']}`",
        f"- detail：`{ev['detail']}`",
        "",
        "## 四、基准库未改动",
        "",
        f"- 跑之前 sha256：`{clean_before}`",
        f"- 跑之后 sha256：`{clean_after}`",
        f"- 结论：{'一致，未被修改' if clean_after == clean_before else '不一致，需排查'}",
        "",
        "## 五、断言明细",
        "",
    ]
    for name in PASS:
        lines.append(f"- PASS {name}")
    for name in FAIL:
        lines.append(f"- FAIL {name}")
    lines += [
        "",
        "## 六、边界说明",
        "",
        "- 这一步证明的是“业务代码真的走完状态机并留下事件”，",
        "  不等于系统已经学会信息素权重：`events>=1` 只是账本有了记录。",
        "- `denied` / `expired` 两个态仍未实现；越界请求是直接拒绝、不入库。",
        "",
    ]
    if args.write_evidence:
        EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE.write_text("\n".join(lines), encoding="utf-8")
        print(f"\n证据: {EVIDENCE}")
    else:
        print("\n（默认只打印，不写证据文件；要落盘到 04_证据 就加 --write-evidence）")

    print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
