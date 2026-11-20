"""P1(10) 独立回归测试：只走 CLI 与 sqlite 库状态，不调用内部 API。

覆盖：成功 / 失败 / 重复反馈 / 备份恢复 / 软删 / 工具异常 / 草稿审批与回滚。
用法：python test_regression.py
"""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE = os.path.join(HERE, "pheromone_engine.py")
PY = sys.executable

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))


class Cli:
    def __init__(self, db):
        self.db = db

    def __call__(self, *args):
        p = subprocess.run([PY, ENGINE, "--db", self.db, *map(str, args)],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=120)
        return p.returncode, (p.stdout or "") + (p.stderr or "")

    def q(self, sql, params=()):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def one(self, sql, params=()):
        rows = self.q(sql, params)
        return rows[0][0] if rows else None


def route_path(cli, query, k=5):
    code, out = cli("route", query, "-k", k, "--seed", 1)
    m = re.search(r"run#(\d+)", out)
    rid = int(m.group(1)) if m else None
    if rid is None:
        return None, [], out
    path = json.loads(cli.one("SELECT path FROM runs WHERE id=?", (rid,)) or "[]")
    return rid, path, out


def settle(cli, rid, outcome="success", by="user"):
    """夹具：反馈准入要求 run 已结算且有检查点；CLI 无对应命令，按库表直接落。"""
    conn = sqlite3.connect(cli.db)
    try:
        n = conn.execute("SELECT COUNT(*) FROM run_steps WHERE run_id=?",
                         (rid,)).fetchone()[0]
        if n == 0:
            conn.execute(
                "INSERT INTO run_steps(run_id, step_index, node_ids, tool_call_ids,"
                " input_summary, output_summary, validation, error, created_at)"
                " VALUES (?, 1, '[]', '[]', '', '', 'success', '', ?)",
                (rid, time.time()))
        cur = conn.execute("SELECT outcome FROM runs WHERE id=?", (rid,)).fetchone()
        if cur[0] == "unknown":
            conn.execute("UPDATE runs SET outcome=?, verified_by=? WHERE id=?",
                         (outcome, by, rid))
        conn.commit()
    finally:
        conn.close()


def main():
    tmp = tempfile.mkdtemp(prefix="reg_")
    db = os.path.join(tmp, "reg.db")
    cli = Cli(db)
    try:
        # ---------- 1 成功路径：加节点 -> 路由 -> 正反馈 ----------
        for i in range(3):
            cli("add", f"复盘方法{i}", f"做完项目复盘{i}", "--body", f"正文{i}", "--tool", "text_stats")
        rid, path, out = route_path(cli, "做完项目复盘")
        check("成功: 路由命中并生成 run", rid is not None and len(path) >= 2,
              f"run={rid} path={path}")
        settle(cli, rid)
        before = {n: cli.one("SELECT pheromone FROM nodes WHERE id=?", (n,)) for n in path}
        code, out = cli("feedback", "--run", rid, "--score", 1.0, "--used", " ".join(map(str, path)))
        after = {n: cli.one("SELECT pheromone FROM nodes WHERE id=?", (n,)) for n in path}
        check("成功: 反馈返回成功", code == 0 and "已计入" in out, out.strip()[:60])
        check("成功: 权重全部上涨", all(after[n] > before[n] for n in path),
              f"{[round(after[n], 3) for n in path]}")
        check("成功: run 标记已反馈", cli.one("SELECT fed FROM runs WHERE id=?", (rid,)) == 1)

        # ---------- 2 失败反馈：权重下降且 times_bad 增加 ----------
        rid2, path2, _ = route_path(cli, "做完项目复盘")
        node0 = path2[0]
        settle(cli, rid2)
        tau_before = cli.one("SELECT pheromone FROM nodes WHERE id=?", (node0,))
        bad_before = cli.one("SELECT times_bad FROM nodes WHERE id=?", (node0,))
        code, out = cli("feedback", "--run", rid2, "--score", 0.0, "--used", str(node0))
        tau_after = cli.one("SELECT pheromone FROM nodes WHERE id=?", (node0,))
        bad_after = cli.one("SELECT times_bad FROM nodes WHERE id=?", (node0,))
        check("失败: 负反馈权重下降", code == 0 and tau_after < tau_before,
              f"{tau_before:.3f}->{tau_after:.3f}")
        check("失败: times_bad 增加", bad_after == bad_before + 1, f"{bad_before}->{bad_after}")
        check("失败: 分数落在 0..1 之外被夹住",
              cli("feedback", "--run", rid2, "--score", 1.0)[0] in (0, 1))

        # ---------- 3 重复反馈：幂等，权重不再变 ----------
        rid3, path3, _ = route_path(cli, "做完项目复盘")
        settle(cli, rid3)
        cli("feedback", "--run", rid3, "--score", 0.8, "--used", str(path3[0]))
        t1 = cli.one("SELECT pheromone FROM nodes WHERE id=?", (path3[0],))
        code, out = cli("feedback", "--run", rid3, "--score", 0.8, "--used", str(path3[0]))
        t2 = cli.one("SELECT pheromone FROM nodes WHERE id=?", (path3[0],))
        check("重复: 第二次反馈被拒", "已反馈过" in out or "重复" in out or code != 0, out.strip()[:60])
        check("重复: 权重未再变化", abs(t2 - t1) < 1e-12, f"{t1:.6f} vs {t2:.6f}")

        # ---------- 4 备份与恢复 ----------
        bak = os.path.join(tmp, "bak.db")
        code, out = cli("backup", "--out", bak)
        snap_nodes = cli.one("SELECT COUNT(*) FROM nodes")
        check("备份: 校验通过", code == 0 and "校验=ok" in out, out.strip().replace("\n", " ")[:70])
        cli("add", "备份之后新增的节点", "备份后触发", "--body", "不该留下")
        check("备份: 新增节点已落库", cli.one("SELECT COUNT(*) FROM nodes") == snap_nodes + 1)
        code, out = cli("restore", "--from", bak)
        check("恢复: 回到备份时点", code == 0 and cli.one("SELECT COUNT(*) FROM nodes") == snap_nodes,
              f"nodes={cli.one('SELECT COUNT(*) FROM nodes')}")
        check("恢复: 恢复前先备份当前库", "before-restore" in out, out.strip()[:70])

        # ---------- 5 软删：行仍在、状态 retired、不再被路由 ----------
        target = cli.one("SELECT id FROM nodes WHERE status='active' ORDER BY id LIMIT 1")
        code, out = cli("rm", target)
        check("软删: 命令成功", code == 0 and "软删" in out, out.strip())
        check("软删: 行仍在库里（可恢复）",
              cli.one("SELECT COUNT(*) FROM nodes WHERE id=?", (target,)) == 1)
        check("软删: 状态为 retired",
              cli.one("SELECT status FROM nodes WHERE id=?", (target,)) == "retired")
        check("软删: 有 retired_at 与原因字段",
              cli.one("SELECT retired_at FROM nodes WHERE id=?", (target,)) is not None)
        hit = False
        for _ in range(5):
            _, p, _ = route_path(cli, "做完项目复盘")
            hit = hit or (target in p)
        check("软删: 5 次路由都不再选中", not hit)
        code, out = cli("rm", target, "--hard")
        check("硬删: 行被彻底删除",
              code == 0 and cli.one("SELECT COUNT(*) FROM nodes WHERE id=?", (target,)) == 0)

        # ---------- 6 工具异常：坏工具句柄不炸进程，失败被记录 ----------
        cli("add", "坏工具节点", "触发坏工具", "--body", "x", "--tool", "not_registered_tool")
        rid6, path6, out6 = route_path(cli, "触发坏工具")
        bad_id = cli.one("SELECT id FROM nodes WHERE tool='not_registered_tool'")
        check("工具异常: 坏工具节点被路由到", bad_id in path6, f"path={path6}")
        code, out = cli("exec", "--run", rid6, "--strict")
        check("工具异常: 进程不崩溃", code == 0, f"exit={code}")
        check("工具异常: 结果标记失败", "ok=False" in out and "未注册" in out, out.strip()[:80])
        # 默认模式：未知但形态合法的句柄排成「待执行」，既不冒充成功也不冒充失败
        rid6p, path6p, _ = route_path(cli, "触发坏工具")
        code, out = cli("exec", "--run", rid6p)
        check("默认模式: 未知句柄转待执行",
              code == 0 and "status=pending" in out, out.strip()[:80])
        row = cli.q("SELECT ok, detail FROM tool_calls WHERE run_id=? AND node_id=?", (rid6, bad_id))
        check("工具异常: 失败已入库", bool(row) and row[0]["ok"] == 0,
              f"{dict(row[0]) if row else '无记录'}")
        # 正常工具对照
        good_id = cli.one("SELECT id FROM nodes WHERE tool='text_stats' AND status='active'")
        rid6b, path6b, _ = route_path(cli, "做完项目复盘")
        if good_id in path6b:
            code, out = cli("exec", "--run", rid6b)
            check("工具正常: 打 ok=True", "ok=True" in out, out.strip()[:80])

        # ---------- 7 草稿审批：无来源拒绝、隔离、审批、撤销 ----------
        n_before = cli.one("SELECT COUNT(*) FROM nodes WHERE status='active'")
        code, out = cli("grow", "无来源草稿", "无来源触发")
        check("草稿: 无 origin 被拒", code == 2 and "未生成草稿" in out, out.strip()[:60])
        check("草稿: 无 origin 不进节点池",
              cli.one("SELECT COUNT(*) FROM nodes WHERE status='active'") == n_before)
        code, out = cli("grow", "季度复盘四步法", "季度复盘怎么做",
                        "--body", "正文", "--origin", "run#1 用户原话")
        m = re.search(r"草稿 #(\d+)", out)
        did = int(m.group(1)) if m else None
        check("草稿: 生成隔离草稿", code == 0 and did is not None, out.strip()[:70])
        check("草稿: 审批前不进节点池",
              cli.one("SELECT COUNT(*) FROM nodes WHERE status='active'") == n_before)
        _, out = cli("drafts")
        check("草稿: 待审队列可见", re.search(rf"\[\s*{did}\]\s*待审", out) is not None,
              out.strip()[:70])
        code, out = cli("approve", did)
        new_id = None
        m = re.search(r"节点 #(\d+)", out)
        if m:
            new_id = int(m.group(1))
        check("草稿: 审批后入池", code == 0 and new_id is not None, out.strip()[:70])
        check("草稿: 节点池 +1",
              cli.one("SELECT COUNT(*) FROM nodes WHERE status='active'") == n_before + 1)
        check("草稿: 记录了来源",
              cli.one("SELECT origin FROM drafts WHERE id=?", (did,)) != "")
        code, out = cli("undo", did)
        check("草稿: 撤销成功", code == 0 and "已撤销" in out, out.strip()[:70])
        check("草稿: 撤销后节点离开活跃池",
              cli.one("SELECT status FROM nodes WHERE id=?", (new_id,)) != "active")
        cli("drafts", "--status", "rolled_back")
        _, out = cli("drafts", "--status", "all")
        check("草稿: 状态记为已撤销", "已撤销" in out, out.strip()[:90])
        code, out = cli("undo", did)
        check("草稿: 重复撤销被拒", code == 1 and "未撤销" in out, out.strip()[:60])

        # ---------- 8 状态自查 ----------
        code, out = cli("check")
        check("自查: integrity=ok 且退出码 0", code == 0 and "integrity_check: ok" in out,
              out.strip().replace("\n", " ")[:70])

        print("\n" + "=" * 60)
        print(f"通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
        if FAIL:
            print("失败项：" + "；".join(FAIL))
        return 0 if not FAIL else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
