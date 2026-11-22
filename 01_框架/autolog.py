"""把干完活的痕迹回填成一次真实反馈。

引擎的学习入口只有 feedback，但 feedback 要人手动敲、还得知道 run_id 和 used。
这个脚本把"路由"和"回填"各压成一条命令，让回填不再靠记性。

  python autolog.py begin "要办的事"
  python autolog.py end 7 --used 12,45 --rework no --tool ok,ok --adopt yes
  python autolog.py stats

打分四维（预注册，跑后不改）：
  结果正确 0.40 · 工具成功 0.25 · 显式采纳 0.15 · 路径相关 0.20
缺省值 0.5 表示"没有观测到"，不是"中等偏好"，它既不奖励也不惩罚。
"""
import argparse
import json
import sys
from pathlib import Path

from pheromone_engine import Engine, SCOPE_AUTOLOG, Store

WEIGHTS = {"ok": 0.40, "tool": 0.25, "adopt": 0.15, "path": 0.20}


def _out(s=""):
    print(s)


def _store(db):
    return Store(db)


def cmd_begin(args):
    store = _store(args.db)
    eng = Engine(store)
    before = store.conn.execute("SELECT COALESCE(MAX(id),0) m FROM runs").fetchone()["m"]
    eng.route(args.query, args.k)
    row = store.conn.execute(
        "SELECT * FROM runs WHERE id > ? ORDER BY id DESC LIMIT 1", (before,)).fetchone()
    if not row:
        _out("路由没有产生 run 记录，换一句更具体的描述重试")
        return 2
    path = json.loads(row["path"] or "[]")
    _out(f"RUN={row['id']}")
    if not path:
        _out("  路径为空：召回池里没有相关节点，本轮不该计入学习")
        return 0
    for i, nid in enumerate(path, 1):
        n = store.get_node(nid)
        if n:
            _out(f"  {i}. [{nid}] {n['title']}  tool={n['tool'] or '-'}")
    _out("")
    _out(f'干完回填：python autolog.py end {row["id"]} --used 上面的id --rework no')
    return 0


def cmd_end(args):
    store = _store(args.db)
    eng = Engine(store)
    run = store.get_run(args.run)
    if not run:
        _out(f"run {args.run} 不存在")
        return 2
    if run["fed"]:
        _out(f"run {args.run} 已由 {run['feedback_scope'] or '?'} 反馈过，不重复打分")
        return 3

    path = json.loads(run["path"] or "[]")
    if args.used == "all":
        used = list(path)
    elif args.used:
        used = [int(x) for x in args.used.split(",") if x.strip()]
    else:
        used = []
    outside = [u for u in used if u not in path]

    s1 = {"yes": 0.0, "no": 1.0, "unknown": 0.5}[args.rework]

    if args.tool:
        vals = [1.0 if t.strip().lower() in ("ok", "1", "true") else 0.0
                for t in args.tool.split(",") if t.strip()]
        s2 = sum(vals) / len(vals) if vals else 0.5
        tool_src = "命令行"
    else:
        rows = store.conn.execute(
            "SELECT ok FROM tool_calls WHERE run_id=?", (args.run,)).fetchall()
        s2 = (sum(int(r["ok"]) for r in rows) / len(rows)) if rows else 0.5
        tool_src = f"tool_calls 表 {len(rows)} 条" if rows else "无工具调用"

    s3 = {"yes": 1.0, "no": 0.0, "unknown": 0.5}[args.adopt]

    if not used:
        s4 = 0.2
    elif outside:
        s4 = max(0.0, 1.0 - len(outside) / len(used))
    else:
        s4 = 1.0

    score = (WEIGHTS["ok"] * s1 + WEIGHTS["tool"] * s2
             + WEIGHTS["adopt"] * s3 + WEIGHTS["path"] * s4)

    detail = (f"s1={s1} s2={s2}({tool_src}) s3={s3} s4={s4} "
              f"used={len(used)} outside={len(outside)} note={args.note}")
    store.add_event(args.run, None, "autolog", SCOPE_AUTOLOG, score, detail, commit=False)

    in_path = [u for u in used if u in path]
    ok = eng.record_feedback(args.run, score, used_ids=in_path, source=SCOPE_AUTOLOG)
    if not ok:
        store.conn.rollback()
        _out("回填被拒：该 run 已被反馈过")
        return 3
    store.conn.commit()

    _out(f"run {args.run} 已回填  score={score:.3f}  source=autolog")
    _out(f"  结果正确 {s1:.2f}×0.40 · 工具 {s2:.2f}×0.25 · 采纳 {s3:.2f}×0.15 · 路径 {s4:.2f}×0.20")
    if outside:
        _out(f"  警告：{outside} 不在本次路径里，s4 已按比例扣减")
    if not used:
        _out("  提示：used 为空，整条路径按 0.2 分降权——确实没用上才这样填")
    _out("")
    _out("看变化：python autolog.py stats")
    return 0


def cmd_stats(args):
    store = _store(args.db)
    q = lambda s, a=(): store.conn.execute(s, a).fetchall()
    total, fed, ev = q("SELECT (SELECT COUNT(*) FROM runs),"
                       " (SELECT COUNT(*) FROM runs WHERE fed>0),"
                       " (SELECT COUNT(*) FROM events)")[0]
    nodes = q("SELECT COUNT(*) n, MIN(pheromone) lo, MAX(pheromone) hi,"
              " AVG(pheromone) av FROM nodes WHERE status='active'")[0]
    _out(f"runs={total}  已反馈={fed}  events={ev}")
    _out(f"节点={nodes['n']}  信息素 最低={nodes['lo']:.4f} 最高={nodes['hi']:.4f} 均值={nodes['av']:.4f}")
    if nodes["lo"] == nodes["hi"]:
        _out("  → 全部相等：还没有任何一次反馈真正改变了权重")
    else:
        _out("  → 已有分化：系统开始学到东西了")
    rows = q("SELECT scope, kind, COUNT(*) n FROM events GROUP BY scope, kind ORDER BY n DESC")
    if rows:
        _out("")
        _out("事件按来源分栏：")
        for r in rows:
            _out(f"  {r['scope']:<12} {r['kind']:<22} {r['n']}")
    recent = q("SELECT id, query, fed, score, feedback_scope FROM runs ORDER BY id DESC LIMIT 8")
    _out("")
    _out("最近 8 次运行：")
    for r in recent:
        mark = "已回填" if r["fed"] else "未回填"
        sc = f"{r['score']:.2f}" if r["score"] is not None else "-"
        _out(f"  #{r['id']:<3} {mark}  score={sc:<5} {r['feedback_scope'] or '-':<10} {r['query'][:38]}")
    return 0


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    db_default = str(Path(__file__).with_name("pheromone.db"))
    p = argparse.ArgumentParser(prog="autolog")
    p.add_argument("--db", default=db_default)
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("begin", help="路由一次，拿到 run_id 和路径")
    b.add_argument("query")
    b.add_argument("--k", type=int, default=None)
    b.set_defaults(fn=cmd_begin)

    e = sub.add_parser("end", help="干完活回填一次反馈")
    e.add_argument("run", type=int)
    e.add_argument("--used", default="", help="本次真正用上的节点 id，逗号分隔；all=整条路径")
    e.add_argument("--rework", choices=["yes", "no", "unknown"], default="unknown",
                   help="用户有没有让你返工：yes=返工了 no=一次过")
    e.add_argument("--tool", default="", help="工具结果，逗号分隔 ok/fail；不填读 tool_calls 表")
    e.add_argument("--adopt", choices=["yes", "no", "unknown"], default="unknown",
                   help="用户有没有明确认可")
    e.add_argument("--note", default="")
    e.set_defaults(fn=cmd_end)

    s = sub.add_parser("stats", help="看回填情况和信息素分布")
    s.set_defaults(fn=cmd_stats)

    args = p.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
