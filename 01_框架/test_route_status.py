# -*- coding: utf-8 -*-
"""G1-P0-04 路由三态：matched / insufficient / empty。

约束：
  全零相似度必须拒答，不得硬塞 k 条伪路径；
  部分候选可靠时只返回可靠的，不补齐；
  旧字段（run_id/nodes/scores/epsilon/cold/candidates）保持不变。

用法：python test_route_status.py
"""
import os
import subprocess
import sys
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE = os.path.join(HERE, "pheromone_engine.py")
sys.path.insert(0, HERE)

import pheromone_engine as m  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))


def cli(db, *args):
    p = subprocess.run([sys.executable, ENGINE, "--db", db] + [str(a) for a in args],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=120)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def make_store(tmp, tag, nodes):
    st = m.Store(os.path.join(tmp, tag + ".db"))
    for title, trigger in nodes:
        st.add_node(title, trigger, "", "")
    return st


def main():
    tmp = tempfile.mkdtemp(prefix="route_")
    try:
        # 1 空库：empty，不写 run
        st1 = make_store(tmp, "empty", [])
        r1 = m.Engine(st1).route("随便问点什么")
        check("空库：status=empty", r1.status == "empty", f"status={r1.status}")
        check("空库：不返回节点", r1.nodes == [] and r1.run_id == 0,
              f"nodes={r1.nodes} run={r1.run_id}")
        st1.close()

        # 2 全零相似度：insufficient，拒答
        st2 = make_store(tmp, "zero", [("价格核查", "价格 比价 历史价"),
                                       ("认识论划界", "康德 认识论 先天 经验")])
        eng2 = m.Engine(st2)
        r2 = eng2.route("qqqzzz")
        check("全零相似度：status=insufficient", r2.status == "insufficient",
              f"status={r2.status}")
        check("全零相似度：不返回节点", r2.nodes == [] and r2.scores == [],
              f"nodes={r2.nodes}")
        run2 = st2.get_run(r2.run_id) if r2.run_id else None
        check("全零相似度：run 留下空路径", run2 is not None and run2["path"] == "[]",
              f"run={run2}")
        check("全零相似度：不触碰节点 visits",
              all(r[0] == 0 for r in st2.conn.execute("SELECT visits FROM nodes")),
              "visits 非零")

        # 3 部分匹配：只返回命中的，不补齐 k
        r3 = eng2.route("价格", k=5)
        check("部分匹配：status=matched", r3.status == "matched", f"status={r3.status}")
        check("部分匹配：只返回 1 条不补齐", len(r3.nodes) == 1,
              f"n={len(r3.nodes)} titles={[n['title'] for n in r3.nodes]}")
        check("部分匹配：命中节点相似度>0", all(s > 0 for s in r3.scores), str(r3.scores))

        # 4 全匹配：正常返回，k 仍生效
        r4 = eng2.route("价格 比价", k=1)
        check("正常匹配：status=matched", r4.status == "matched", f"status={r4.status}")
        check("正常匹配：k=1 生效", len(r4.nodes) == 1, f"n={len(r4.nodes)}")

        # 5 旧字段向后兼容
        for attr in ("run_id", "nodes", "scores", "epsilon", "cold", "candidates"):
            check(f"旧字段仍在：{attr}", hasattr(r4, attr))
        check("旧字段候选数>0", r4.candidates > 0, f"candidates={r4.candidates}")
        st2.close()

        # 6 CLI：拒答与正常两种输出
        db6 = os.path.join(tmp, "cli.db")
        st6 = m.Store(db6)
        st6.add_node("价格核查", "价格 比价 历史价", "", "")
        st6.close()
        c6, o6 = cli(db6, "route", "qqqzzz", "-k", "3")
        check("CLI 拒答：退出码 0", c6 == 0, o6.strip()[:120])
        check("CLI 拒答：输出含 status=insufficient", "status=insufficient" in o6,
              o6.strip()[:160])
        check("CLI 拒答：输出明确说没有匹配",
              "没有匹配" in o6 and "拒绝" in o6, o6.strip()[:200])
        check("CLI 拒答：不打印伪路径", "  1. [" not in o6, o6.strip()[:200])
        c7, o7 = cli(db6, "route", "价格", "-k", "3")
        check("CLI 正常：status=matched", "status=matched" in o7, o7.strip()[:160])
        check("CLI 正常：首行仍以 run# 开头", "run#" in o7.splitlines()[0],
              o7.splitlines()[0][:80])
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 60)
    print(f"通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
