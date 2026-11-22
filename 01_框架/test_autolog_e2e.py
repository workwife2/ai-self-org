# -*- coding: utf-8 -*-
"""P0-03 端到端：autolog begin → end → 事件 → 权重 → undo → 复原。

约束：
  只用临时库与合成夹具，不读个人数据；
  每一步都过 CLI（和用户真敲的命令同一条路），不走内部捷径；
  权重必须逐节点精确比较，不靠「看起来变了」。

用法：python test_autolog_e2e.py
"""
import json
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
AUTOLOG = os.path.join(HERE, "autolog.py")
sys.path.insert(0, HERE)

import pheromone_engine as m  # noqa: E402
import test_fixtures as fx  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))


def run(script, db, *args):
    p = subprocess.run([sys.executable, script, "--db", db] + [str(a) for a in args],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=120)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def snap(st):
    nodes = {r["id"]: (r["pheromone"], r["reward_sum"], r["times_ok"], r["times_bad"])
             for r in st.conn.execute(
                 "SELECT id, pheromone, reward_sum, times_ok, times_bad FROM nodes").fetchall()}
    edges = {(r["src"], r["dst"]): r["weight"] for r in st.conn.execute(
        "SELECT src, dst, weight FROM edges").fetchall()}
    return nodes, edges


def parse_run(out):
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("RUN="):
            return int(s.split("=", 1)[1])
    return None


def main():
    tmp = tempfile.mkdtemp(prefix="autolog_e2e_")
    db = os.path.join(tmp, "e2e.db")
    fx.build_sample_db(db, 20)
    st = m.Store(db)
    try:
        # ---- 1 单一来源：autolog 进了 scope 白名单 ----
        check("常量：SCOPE_AUTOLOG 已定义", getattr(m, "SCOPE_AUTOLOG", None) == "autolog")
        check("常量：SCOPES 含 autolog", "autolog" in m.SCOPES, str(m.SCOPES))
        check("常量：旧取值一个没丢",
              all(k in m.SCOPES for k in ("user", "implicit", "pick", "tool",
                                          "synthetic", "unspecified")), str(m.SCOPES))

        # ---- 2 begin ----
        c, out = run(AUTOLOG, db, "begin", "整理一下今天的日志文件")
        rid = parse_run(out)
        check("begin：退出码 0", c == 0, out.strip()[:120])
        check("begin：输出 RUN=<id>", rid is not None, out.strip()[:60])
        r = st.get_run(rid) if rid else None
        check("begin：run 已落库且未反馈", bool(r) and r["fed"] == 0)
        path = json.loads(r["path"]) if r else []
        check("begin：路径非空（有可回填的节点）", len(path) > 0, f"{path}")
        check("begin：路由不写事件（events 只来自反馈，来源统计不被路由污染）",
              len(st.list_events(rid)) == 0 if rid else False)

        # ---- 3 end：四维打分与权重 ----
        st.add_run_step(rid, 1, node_ids=path)
        st.set_run_outcome(rid, "success", "user")
        before = snap(st)
        c, out = run(AUTOLOG, db, "end", rid, "--used", "all",
                     "--rework", "no", "--tool", "ok", "--adopt", "yes")
        check("end：退出码 0（原 bug 在这里抛 ValueError）", c == 0, out.strip()[:200])
        check("end：输出指明 source=autolog", "source=autolog" in out, out.strip()[:120])
        r = st.get_run(rid)
        check("end：run 标记为已反馈", r["fed"] == 1)
        check("end：feedback_scope=autolog", r["feedback_scope"] == "autolog",
              str(r["feedback_scope"]))
        check("end：used_ids 等于整条路径",
              json.loads(r["used_ids"]) == sorted(path), f"{r['used_ids']} vs {path}")
        check("end：score=1.00（no=一次过 0.40×1 + 0.25×1 + 0.15×1 + 0.20×1）",
              abs(r["score"] - 1.0) < 1e-9, f"{r['score']}")
        after = snap(st)
        check("end：路径上节点信息素全部上升",
              all(after[0][i][0] > before[0][i][0] for i in path),
              f"{[(round(before[0][i][0], 4), round(after[0][i][0], 4)) for i in path]}")
        others = [i for i in before[0] if i not in path]
        check("end：路径外节点一个没动",
              all(after[0][i] == before[0][i] for i in others), f"{others}")

        # ---- 4 事件：按来源可分开统计 ----
        evs = st.list_events(rid)
        auto_ev = [e for e in evs if e["kind"] == "autolog"]
        check("事件：autolog 事件恰好一条", len(auto_ev) == 1, f"{len(auto_ev)}")
        check("事件：scope=autolog", bool(auto_ev) and auto_ev[0]["scope"] == "autolog",
              str(auto_ev[0]["scope"]) if auto_ev else "-")
        check("事件：权重与 run.score 一致",
              bool(auto_ev) and abs(auto_ev[0]["weight"] - r["score"]) < 1e-9,
              str(auto_ev[0]["weight"]) if auto_ev else "-")
        check("事件：detail 记下四维取值",
              bool(auto_ev) and "s1=" in auto_ev[0]["detail"] and "s4=" in auto_ev[0]["detail"],
              (auto_ev[0]["detail"][:80] if auto_ev else "-"))

        # ---- 5 重复 end：拒绝且不重复加权 ----
        c, out = run(AUTOLOG, db, "end", rid, "--used", "all",
                     "--rework", "no", "--tool", "ok", "--adopt", "yes")
        check("重复 end：退出码 3（明确拒绝，不是静默成功）", c == 3, out.strip()[:120])
        check("重复 end：说明已被 autolog 反馈过", "已由 autolog 反馈过" in out,
              out.strip()[:120])
        check("重复 end：权重没被加第二次", snap(st) == after)

        # ---- 6 undo：精确复原 ----
        c, out = run(ENGINE, db, "undo-feedback", "--run", rid)
        check("undo：退出码 0", c == 0, out.strip()[:120])
        check("undo：权重逐节点精确复原", snap(st) == before)
        r = st.get_run(rid)
        check("undo：run 回到未反馈", r["fed"] == 0 and r["score"] is None
              and r["feedback_scope"] == "")
        evs = st.list_events(rid)
        check("undo：原 autolog 事件一条没删",
              [e["id"] for e in evs if e["kind"] == "autolog"] == [auto_ev[0]["id"]])
        undo_ev = [e for e in evs if e["kind"] == "undo"]
        check("undo：undo 事件沿用原来源",
              bool(undo_ev) and undo_ev[0]["scope"] == "autolog",
              str(undo_ev[0]["scope"]) if undo_ev else "-")
        check("undo：undo 事件记下被撤的分数",
              bool(undo_ev) and json.loads(undo_ev[0]["detail"])["cancelled_score"] == 1.0,
              undo_ev[0]["detail"][:80] if undo_ev else "-")

        # ---- 7 撤销后能重填 ----
        # undo 会清掉结算与检查点，重填前按契约重新结算
        st.add_run_step(rid, 1, node_ids=path)
        st.set_run_outcome(rid, "success", "user")
        c, out = run(AUTOLOG, db, "end", rid, "--used", "all",
                     "--rework", "no", "--tool", "ok", "--adopt", "yes")
        check("重填：撤销后可以再次 end，退出码 0", c == 0, out.strip()[:120])
        check("重填：权重再次生效", snap(st) == after)

        # ---- 7b 四维算术：三个非平凡取值同时出现 ----
        c, out = run(AUTOLOG, db, "begin", "文档校对和编码转换")
        rid3 = parse_run(out)
        st.add_run_step(rid3, 1, node_ids=json.loads(st.get_run(rid3)["path"]))
        st.set_run_outcome(rid3, "success", "user")
        c, out = run(AUTOLOG, db, "end", rid3, "--used", "all",
                     "--rework", "yes", "--tool", "ok,fail", "--adopt", "unknown")
        exp3 = 0.40 * 0.0 + 0.25 * 0.5 + 0.15 * 0.5 + 0.20 * 1.0
        r3 = st.get_run(rid3)
        check("算术：s1=0 s2=0.5 s3=0.5 s4=1 → 0.40",
              abs(r3["score"] - exp3) < 1e-9, f"{r3['score']} vs {exp3}")
        check("算术：输出逐维分解", "0.50×0.25" in out and "0.50×0.15" in out,
              out.strip()[:200])

        # ---- 8 路径外 id：s4 按比例扣减并警告 ----
        c, out = run(AUTOLOG, db, "begin", "接口联调和单元测试")
        rid2 = parse_run(out)
        path2 = json.loads(st.get_run(rid2)["path"]) if rid2 else []
        outside_id = [i for i in before[0] if i not in path2][0]
        used_mix = [path2[0], outside_id]
        st.add_run_step(rid2, 1, node_ids=path2)
        st.set_run_outcome(rid2, "success", "user")
        c, out = run(AUTOLOG, db, "end", rid2, "--used", ",".join(map(str, used_mix)),
                     "--rework", "yes", "--tool", "ok", "--adopt", "no")
        exp2 = 0.40 * 0.0 + 0.25 * 1.0 + 0.15 * 0.0 + 0.20 * 0.5
        r2 = st.get_run(rid2)
        check("混合：路径外 id 不放大工效", abs(r2["score"] - exp2) < 1e-9,
              f"{r2['score']} vs {exp2}")
        check("混合：输出警告路径外 id", "不在本次路径里" in out, out.strip()[:160])

        # ---- 9 stats / events --scope ----
        c, out = run(AUTOLOG, db, "stats")
        check("stats：退出码 0", c == 0, out.strip()[:100])
        check("stats：按 scope 列出 autolog", "autolog" in out, out.strip()[:200])
        c, out = run(ENGINE, db, "events", "--scope", "autolog")
        check("events --scope autolog：可过滤", c == 0 and "autolog" in out,
              out.strip()[:150])

        # ---- 10 边界：不存在的 run ----
        c, out = run(AUTOLOG, db, "end", 99999, "--used", "all")
        check("边界：不存在的 run 退出码 2", c == 2, out.strip()[:80])
    finally:
        st.close()
        print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
        if FAIL:
            print("失败项：" + "；".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
