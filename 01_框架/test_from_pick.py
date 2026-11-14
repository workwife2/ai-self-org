#!/usr/bin/env python3
"""feedback --from-pick 的黑盒回归：只走 CLI + 查库状态，不 import 内部函数。

库与评测文件由 test_fixtures 现场合成，全程不读任何个人数据。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE = HERE / "pheromone_engine.py"
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import test_fixtures  # noqa: E402

MAIN_DB = HERE / "pheromone.db"
MAIN_DB_FILES = (
    MAIN_DB,
    Path(str(MAIN_DB) + "-wal"),
    Path(str(MAIN_DB) + "-shm"),
    Path(str(MAIN_DB) + "-journal"),
)

PASS = []
FAIL = []


def main_db_snapshot() -> dict:
    """个人主库及侧车文件的前后指纹。"""
    snap = {}
    for p in MAIN_DB_FILES:
        if p.exists():
            st = p.stat()
            snap[p.name] = {
                "exists": True,
                "size": st.st_size,
                "mtime_ns": st.st_mtime_ns,
                "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
            }
        else:
            snap[p.name] = {"exists": False, "size": None,
                            "mtime_ns": None, "sha256": None}
    return snap


def main_db_diff(before: dict, after: dict) -> list:
    """空列表表示个人主库前后没动。"""
    problems = []
    for name, b in before.items():
        a = after[name]
        if not b["exists"] and a["exists"]:
            problems.append(f"{name} 开跑前不存在，结束后出现")
        elif b["exists"] and not a["exists"]:
            problems.append(f"{name} 开跑前存在，结束后消失")
        elif b["exists"] and (b["size"] != a["size"]
                              or b["mtime_ns"] != a["mtime_ns"]
                              or b["sha256"] != a["sha256"]):
            problems.append(f"{name} 被改写（{b['sha256'][:12]} -> {a['sha256'][:12]}）")
    return problems


def ok(name: str, cond: bool, info: str = ""):
    (PASS if cond else FAIL).append(f"{name}{(' :: ' + info) if info and not cond else ''}")
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}{'' if cond else '  << ' + info}")


def run(args, db: Path):
    cmd = [sys.executable, str(ENGINE), "--db", str(db)] + args
    p = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def counts(db: Path):
    c = sqlite3.connect(db)
    try:
        return {
            "nodes": c.execute("select count(*) from nodes").fetchone()[0],
            "edges": c.execute("select count(*) from edges").fetchone()[0],
            "runs": c.execute("select count(*) from runs").fetchone()[0],
            "ev_user": c.execute(
                "select count(*) from events where scope='user'").fetchone()[0],
            "ev_pick": c.execute(
                "select count(*) from events where kind='pick_batch'").fetchone()[0],
            "fed_user": c.execute(
                "select count(*) from runs where feedback_scope='user'").fetchone()[0],
            "tau_sum": round(sum(r[0] for r in c.execute(
                "select pheromone from nodes")), 6),
        }
    finally:
        c.close()


def make_map(items, picks, path: Path, mutate_query_at: int = 0):
    answers = []
    for i, it in enumerate(items, 1):
        q = it["query"]
        if mutate_query_at and i == mutate_query_at:
            q = q + " 篡改"
        answers.append({"idx": i, "query": q, "pick": picks[i - 1]})
    path.write_text(json.dumps({"revision": 1, "by": "test",
                                "answers": answers}, ensure_ascii=False, indent=2),
                    encoding="utf-8")


def main() -> int:
    main_db_before = main_db_snapshot()

    work = Path(tempfile.mkdtemp(prefix="phero-pick-"))
    db = work / "t.db"
    unc = work / "uncertain_fixture.json"

    ids = test_fixtures.build_sample_db(db, n_nodes=40)
    test_fixtures.build_uncertain(unc, ids, n_items=30, k=5)

    raw = json.loads(unc.read_text(encoding="utf-8"))
    items = raw["items"]
    n = len(items)
    base = counts(db)

    print(f"起点：{n} 条待判，节点={base['nodes']} 边={base['edges']} "
          f"runs={base['runs']} user事件={base['ev_user']}")

    # 1 缺 --pick-map
    rc, out = run(["feedback", "--from-pick", str(unc)], db)
    ok("缺 --pick-map 被拒（exit 2）", rc == 2, f"rc={rc} {out.strip()[:80]}")
    ok("缺参数时库不变", counts(db) == base, str(counts(db)))

    # 2 --expect 与 uncertain 文件的条目数不符（不是答案数）
    m = work / "wrong_count.json"
    make_map(items, ["A"] * n, m)
    rc, out = run(["feedback", "--from-pick", str(unc),
                   "--pick-map", str(m), "--expect", str(n - 1)], db)
    ok("--expect 条数不符被拒（exit 2）", rc == 2, f"rc={rc} {out.strip()[:80]}")
    ok("条数不符时库不变", counts(db) == base, str(counts(db)))

    # 3 非法 pick
    m = work / "bad_pick.json"
    picks = ["A"] * n
    picks[3] = "X"
    make_map(items, picks, m)
    rc, out = run(["feedback", "--from-pick", str(unc),
                   "--pick-map", str(m), "--expect", str(n)], db)
    ok("pick=X 整批拒绝（exit 1）", rc == 1, f"rc={rc} {out.strip()[:120]}")
    ok("非法 pick 时一条都不写", counts(db) == base, str(counts(db)))
    ok("非法 pick 的报错点名第几条", "#4" in out, out.strip()[:160])

    # 4 query 对不上
    m = work / "mismatch.json"
    make_map(items, ["A"] * n, m, mutate_query_at=7)
    rc, out = run(["feedback", "--from-pick", str(unc),
                   "--pick-map", str(m), "--expect", str(n)], db)
    ok("query 对不上整批拒绝（exit 1）", rc == 1, f"rc={rc} {out.strip()[:120]}")
    ok("query 不符时一条都不写", counts(db) == base, str(counts(db)))

    # 5 未作答
    m = work / "partial.json"
    make_map(items[:10], ["A"] * 10, m)
    rc, out = run(["feedback", "--from-pick", str(unc),
                   "--pick-map", str(m)], db)
    ok("只答 10 条被拒（exit 1）", rc == 1, f"rc={rc} {out.strip()[:120]}")
    ok("未答满时一条都不写", counts(db) == base, str(counts(db)))

    # 6 dry-run 不写
    m = work / "dry.json"
    make_map(items, ["A"] * n, m)
    rc, out = run(["feedback", "--from-pick", str(unc),
                   "--pick-map", str(m), "--expect", str(n), "--dry-run"], db)
    ok("--dry-run 退出 0", rc == 0, f"rc={rc} {out.strip()[:120]}")
    ok("--dry-run 库不变", counts(db) == base, str(counts(db)))
    ok("--dry-run 报出预演条数", "预演" in out, out.strip()[:120])

    # 7 正常回灌（A 20 条 + B 8 条 + S 2 条）
    m = work / "real.json"
    picks = ["A"] * 20 + ["B"] * 8 + ["S"] * 2
    make_map(items, picks, m)
    rc, out = run(["feedback", "--from-pick", str(unc),
                   "--pick-map", str(m), "--expect", str(n)], db)
    ok("正常回灌退出 0", rc == 0, f"rc={rc} {out.strip()[:160]}")
    after = counts(db)
    ok("runs 增加 = 已答条数(28)", after["runs"] == base["runs"] + 28,
       f"{base['runs']} -> {after['runs']}")
    ok("events scope=user = 28", after["ev_user"] == base["ev_user"] + 28,
       f"{base['ev_user']} -> {after['ev_user']}")
    ok("feedback_scope=user 的 run = 28", after["fed_user"] == 28,
       f"{after['fed_user']}")
    ok("弃权 2 条没写 run", "弃权=2" in out, out.strip()[:160])
    ok("节点数没变", after["nodes"] == base["nodes"],
       f"{base['nodes']} -> {after['nodes']}")
    ok("信息素确实分化了", abs(after["tau_sum"] - base["tau_sum"]) > 1e-9,
       f"{base['tau_sum']} -> {after['tau_sum']}")

    # 8 重复回灌被拦
    rc, out = run(["feedback", "--from-pick", str(unc),
                   "--pick-map", str(m), "--expect", str(n)], db)
    ok("同一份选择表重复回灌被拦（exit 2）", rc == 2, f"rc={rc} {out.strip()[:120]}")
    ok("被拦时没有重复加权", counts(db) == after, str(counts(db)))

    # 9 --force 可强制重来
    rc, out = run(["feedback", "--from-pick", str(unc),
                   "--pick-map", str(m), "--expect", str(n), "--force"], db)
    ok("--force 放行且退出 0", rc == 0 and "已回灌" in out, f"rc={rc} {out.strip()[:120]}")
    ok("--force 后 runs 再增 28", counts(db)["runs"] == after["runs"] + 28,
       f"{after['runs']} -> {counts(db)['runs']}")

    # 10 单条路径原语义没被破坏
    rc, out = run(["feedback"], db)
    ok("只给 feedback 不给 --run 被拒（exit 2）", rc == 2, f"rc={rc} {out.strip()[:100]}")

    # 11 全程没碰任何个人主库：前后指纹必须一字不差
    main_db_after = main_db_snapshot()
    main_db_problems = main_db_diff(main_db_before, main_db_after)
    ok("全程未创建或改写个人主库", not main_db_problems,
       "；".join(main_db_problems) or "主库前后一致")
    had = [k for k, v in main_db_before.items() if v["exists"]]
    print(f"  个人主库开跑前已存在：{had or '无'}")

    shutil.rmtree(work, ignore_errors=True)

    print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：")
        for f in FAIL:
            print("  -", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
