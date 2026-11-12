# -*- coding: utf-8 -*-
"""P3-02B 生产可达性守卫。

任务卡要求证明 add_run_step / set_run_outcome 不是只能被测试调用：
业务链（CLI task read -> task_runner -> Store）必须真的写检查点并落定结果。

静态断言三处调用点，动态断言 CLI 真跑一遍后库里确有 run_steps 行。
"""
from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import pheromone_engine as m  # noqa: E402
import task_runner as tr  # noqa: E402
import test_fixtures as fx  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))


def call_sites(path: Path, name: str) -> int:
    src = path.read_text(encoding="utf-8")
    return len(re.findall(rf"\.{name}\(", src))


def step_rows(db: Path, run_id: int) -> list:
    conn = sqlite3.connect(str(db))
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(
            "SELECT step_index, node_ids, tool_call_ids, validation, error "
            "FROM run_steps WHERE run_id=? ORDER BY step_index", (run_id,))]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def main() -> int:
    # 1. 静态：业务代码里真有调用点
    tr_path = HERE / "task_runner.py"
    check("1 task_runner 里有 add_run_step 的真实调用点",
          call_sites(tr_path, "add_run_step") >= 1,
          f"{call_sites(tr_path, 'add_run_step')} 处")
    check("2 task_runner 里有 set_run_outcome 的真实调用点",
          call_sites(tr_path, "set_run_outcome") >= 1,
          f"{call_sites(tr_path, 'set_run_outcome')} 处")
    mcp_src = (HERE / "mcp_server.py").read_text(encoding="utf-8")
    check("3 MCP get_run 返回体里有检查点字段",
          "steps" in mcp_src and "get_run" in mcp_src)

    # 2. 动态：CLI 业务链真跑一遍，检查点必须落库
    tmp = Path(tempfile.mkdtemp(prefix="reach_"))
    db = tmp / "work.db"
    ids = fx.build_sample_db(db, n_nodes=5)
    node = ids[0]
    payload = tmp / "沙箱" / "payload.txt"
    payload.parent.mkdir(parents=True, exist_ok=True)
    payload.write_text("生产可达性守卫\n" + "x" * 200, encoding="utf-8")

    p = subprocess.run([sys.executable, str(HERE / "pheromone_engine.py"),
                        "--db", str(db), "task", "read",
                        "--file", str(payload), "--node", str(node)],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=300)
    out = p.stdout or ""
    m_run = re.search(r"run\s*[#:：]?\s*(\d+)", out, re.I)
    check("4 CLI task read 真跑通（退出码 0 且报出 run id）",
          p.returncode == 0 and bool(m_run), f"exit={p.returncode} out={out.strip()[:80]}")
    run_id = int(m_run.group(1)) if m_run else -1

    rows = step_rows(db, run_id)
    check("5 CLI 跑完后库里确有 run_steps 行（不是测试自己写的）", len(rows) >= 1,
          f"rows={len(rows)}")
    check("6 检查点绑到本次工具调用与节点",
          bool(rows) and json.loads(rows[0]["tool_call_ids"])
          and json.loads(rows[0]["node_ids"]) == [node], str(rows[:1])[:120])

    st = m.Store(str(db))
    run = st.get_run(run_id) or {}
    check("7 结果已落定（不是 unknown）",
          run.get("outcome") in ("success", "partial", "failed") and run.get("verified_by") != "none",
          f"outcome={run.get('outcome')} by={run.get('verified_by')}")
    check("8 list_run_steps 与库内行数一致",
          len(st.list_run_steps(run_id)) == len(rows))

    # 3. 失败路径同样可达，且失败检查点必须带 error
    missing = tmp / "nope.txt"
    r = tr.read_task(st, missing, node_id=node)
    frows = step_rows(db, r["run_id"])
    check("9 失败路径也落检查点且带 error",
          len(frows) == 1 and frows[0]["validation"] == "failed" and bool(frows[0]["error"]),
          str(frows[:1])[:120])

    print("=" * 60)
    print(f"通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
