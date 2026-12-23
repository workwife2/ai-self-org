# -*- coding: utf-8 -*-
"""P2-01 任务结果字段契约：runs 增加 outcome / verified_by / duration_ms / corrections。

旧行为（红）：
  runs 表只有路径、分数、是否反馈，没有任务结果；
  工具调用成功被当成整个任务成功；
  未知的时长和修正次数无处表达。

新契约（绿）：
  schema 9；四个结果字段；
  outcome=unknown 只能配 verified_by=none，非 unknown 必须给出验证来源；
  duration_ms / corrections 只接受非负整数或 NULL，NULL 表示未知，不得写成 0；
  结果写入与审计事件同事务，事件写失败整体回滚；
  重复写入相同结果幂等，不产生重复事件；
  已定最终结果不得被静默覆盖，改判必须带原因并另记事件；
  工具成功不自动把 run 记成 success。

全部在临时库上跑，不碰个人主库。
"""
import os
import shutil
import sqlite3
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import pheromone_engine as m  # noqa: E402

PASS, FAIL = [], []
CLEAN = os.path.join(ROOT, "05_运行数据", "clean_sample.db")


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))


def raises(fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        return type(exc).__name__, str(exc)
    return None, ""


def new_run(st, query="夹具查询：日志排查"):
    return st.log_run(query, [1], [0.1], 1, 0.0, False)


def downgrade_to_8(db, rows_check=True):
    """把已建的 v9 库退成 schema 8：去掉四个结果列、版本号回退。"""
    conn = sqlite3.connect(db)
    try:
        have = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
        for col in ("outcome", "verified_by", "duration_ms", "corrections"):
            if col in have:
                conn.execute(f"ALTER TABLE runs DROP COLUMN {col}")
        conn.execute("PRAGMA user_version=8")
        conn.commit()
        if rows_check:
            n = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
            return n
    finally:
        conn.close()


def main():
    tmp = tempfile.mkdtemp(prefix="run_outcome_")
    try:
        db = os.path.join(tmp, "base.db")
        st = m.Store(db)

        # 1 新 run 默认 unknown/none，时长与修正次数为 NULL
        rid = new_run(st)
        r = st.get_run(rid)
        check("1 新 run 默认 unknown/none 且时长修正为 NULL",
              r.get("outcome") == "unknown" and r.get("verified_by") == "none"
              and r.get("duration_ms") is None and r.get("corrections") is None,
              f"{r.get('outcome')}/{r.get('verified_by')}/{r.get('duration_ms')}/{r.get('corrections')}")

        # 2 旧 schema 8 库迁移：旧 run 全部 unknown/none，原字段不丢
        db8 = os.path.join(tmp, "v8.db")
        st8 = m.Store(db8)
        old_id = st8.log_run("旧库查询：接口联调", [1, 2], [0.3, 0.2], 2, 0.0, False)
        old_row = st8.get_run(old_id)
        st8.close()
        before = downgrade_to_8(db8)
        st8 = m.Store(db8)
        mig = st8.get_run(old_id)
        after = st8.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        check("2 旧 schema 8 迁移后旧 run 为 unknown/none 且原字段不丢",
              mig.get("outcome") == "unknown" and mig.get("verified_by") == "none"
              and mig.get("query") == old_row["query"]
              and mig.get("path") == old_row["path"]
              and before == after == 1 and st8.schema_version() == m.SCHEMA_VERSION,
              f"v={st8.schema_version()} rows={before}->{after}")
        st8.close()

        # 3 outcome=success 且 verified_by=none 必须拒绝
        kind, _ = raises(lambda: st.set_run_outcome(rid, "success", "none"))
        check("3 success+none 被拒绝", kind == "ValueError", kind or "未抛异常")

        # 4 outcome=unknown 且 verified_by=user 必须拒绝
        kind, _ = raises(lambda: st.set_run_outcome(rid, "unknown", "user"))
        check("4 unknown+user 被拒绝", kind == "ValueError", kind or "未抛异常")

        # 5 非法 outcome / verified_by 必须拒绝
        kind_a, _ = raises(lambda: st.set_run_outcome(rid, "done", "user"))
        kind_b, _ = raises(lambda: st.set_run_outcome(rid, "success", "boss"))
        check("5 非法 outcome 与 verified_by 被拒绝",
              kind_a == "ValueError" and kind_b == "ValueError", f"{kind_a}/{kind_b}")

        # 6 负 duration_ms / corrections 必须拒绝
        kind_a, _ = raises(lambda: st.set_run_outcome(rid, "partial", "user", duration_ms=-1))
        kind_b, _ = raises(lambda: st.set_run_outcome(rid, "partial", "user", corrections=-2))
        check("6 负时长与负修正次数被拒绝",
              kind_a == "ValueError" and kind_b == "ValueError", f"{kind_a}/{kind_b}")

        # 7 NULL 保持 NULL，不能被转成 0
        rid7 = new_run(st, "夹具查询：文档校对")
        st.add_run_step(rid7, 1, output_summary="预置检查点", validation="success")
        st.set_run_outcome(rid7, "success", "user", duration_ms=None, corrections=None)
        r7 = st.get_run(rid7)
        check("7 NULL 时长与修正保持 NULL",
              r7.get("duration_ms") is None and r7.get("corrections") is None,
              f"{r7.get('duration_ms')}/{r7.get('corrections')}")
        st.set_run_outcome(rid7, "success", "user", duration_ms=0, corrections=0, reason="显式零值合法")
        r7b = st.get_run(rid7)
        check("7b 显式 0 合法且与 NULL 可分",
              r7b.get("duration_ms") == 0 and r7b.get("corrections") == 0,
              f"{r7b.get('duration_ms')}/{r7b.get('corrections')}")

        # 8 结果写入与审计事件同事务
        rid8 = new_run(st, "夹具查询：依赖升级")
        st.add_run_step(rid8, 1, output_summary="预置检查点", validation="success")
        ev_before = len(st.list_events(rid8))
        st.set_run_outcome(rid8, "failed", "fact", duration_ms=1200, corrections=3)
        evs = st.list_events(rid8)
        check("8 结果写入同时留下审计事件",
              len(evs) == ev_before + 1 and evs[-1]["kind"].startswith("run_outcome")
              and evs[-1]["run_id"] == rid8 and evs[-1]["weight"] == 0.0,
              f"{ev_before}->{len(evs)} kind={evs[-1]['kind'] if evs else '-'}")

        # 9 强制事件写入失败时，run 结果整体回滚
        rid9 = new_run(st, "夹具查询：构建缓存")
        st.add_run_step(rid9, 1, output_summary="预置检查点", validation="success")
        original = st.add_event

        def boom(*a, **kw):
            raise RuntimeError("模拟事件写入失败")
        st.add_event = boom
        kind, _ = raises(lambda: st.set_run_outcome(rid9, "success", "user"))
        st.add_event = original
        r9 = st.get_run(rid9)
        check("9 事件写入失败时结果回滚",
              kind == "RuntimeError" and r9.get("outcome") == "unknown"
              and len(st.list_events(rid9)) == 0,
              f"{kind} outcome={r9.get('outcome')}")

        # 10 相同结果重复写入幂等，不产生重复事件
        rid10 = new_run(st, "夹具查询：编码转换")
        st.add_run_step(rid10, 1, output_summary="预置检查点", validation="success")
        st.set_run_outcome(rid10, "success", "user", duration_ms=800)
        ev_once = len(st.list_events(rid10))
        again = st.set_run_outcome(rid10, "success", "user", duration_ms=800)
        check("10 重复相同结果幂等",
              again.get("changed") is False and len(st.list_events(rid10)) == ev_once,
              f"changed={again.get('changed')} events={ev_once}->{len(st.list_events(rid10))}")

        # 11 已定最终结果不得被静默覆盖，改判必须带原因
        rid11 = new_run(st, "夹具查询：路径规范")
        st.add_run_step(rid11, 1, output_summary="预置检查点", validation="success")
        st.set_run_outcome(rid11, "success", "user")
        kind, _ = raises(lambda: st.set_run_outcome(rid11, "failed", "fact"))
        still = st.get_run(rid11)["outcome"]
        st.set_run_outcome(rid11, "failed", "fact", reason="复核发现产出不可用")
        changed = st.get_run(rid11)["outcome"]
        kinds = [e["kind"] for e in st.list_events(rid11)]
        check("11 最终结果不得静默覆盖，带原因才可改判",
              kind is not None and still == "success" and changed == "failed"
              and "run_outcome_corrected" in kinds,
              f"{kind} still={still} changed={changed} kinds={kinds}")

        # 12 引擎 get_run 返回四字段
        keys = set(st.get_run(rid).keys())
        need = {"outcome", "verified_by", "duration_ms", "corrections"}
        check("12 get_run 返回四个结果字段", need <= keys, str(sorted(need - keys)))

        # 13 工具成功但 run 未验证时，run 仍是 unknown
        rid13 = new_run(st, "夹具查询：单元测试")
        node_id = st.add_node("夹具工具节点", "夹具触发 单元测试", "合成正文")
        cid = st.log_tool_call(rid13, node_id, "read_text", True, "合成夹具", status="pending")
        st.settle_tool_call(cid, 1, "工具执行成功")
        r13 = st.get_run(rid13)
        call_status = st.conn.execute(
            "SELECT status FROM tool_calls WHERE id=?", (cid,)).fetchone()["status"]
        check("13 工具成功不自动把 run 记成 success",
              call_status == "success" and r13["outcome"] == "unknown"
              and r13["verified_by"] == "none",
              f"call={call_status} run={r13['outcome']}/{r13['verified_by']}")
        st.close()

        # 14 干净样本迁移后仍是 0 runs / 0 events / 0 tool_calls
        # 样本库会随版本一起升到最新，所以先退成 8 再打开，测的是真实迁移而不是版本号巧合
        if os.path.exists(CLEAN):
            dbc = os.path.join(tmp, "clean_copy.db")
            shutil.copy2(CLEAN, dbc)
            conn = sqlite3.connect(dbc)
            if conn.execute("PRAGMA user_version").fetchone()[0] >= m.SCHEMA_VERSION:
                conn.close()
                downgrade_to_8(dbc, rows_check=False)
                conn = sqlite3.connect(dbc)
            before_counts = {}
            for t in ("runs", "events", "tool_calls"):
                before_counts[t] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            v_before = conn.execute("PRAGMA user_version").fetchone()[0]
            conn.close()
            stc = m.Store(dbc)
            after_counts = {t: stc.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                            for t in ("runs", "events", "tool_calls")}
            v_after = stc.schema_version()
            stc.close()
            check("14 干净样本迁移后仍为空账本",
                  v_before < m.SCHEMA_VERSION and v_after == m.SCHEMA_VERSION
                  and after_counts == {"runs": 0, "events": 0, "tool_calls": 0}
                  and before_counts == after_counts,
                  f"v={v_before}->{v_after} {after_counts}")
        else:
            check("14 干净样本迁移后仍为空账本", False, "clean_sample.db 不存在")

        # 15 schema 9 迁移可重复执行
        db15 = os.path.join(tmp, "repeat.db")
        a = m.Store(db15)
        a.log_run("夹具查询：数据迁移", [1], [0.1], 1, 0.0, False)
        a.close()
        downgrade_to_8(db15, rows_check=False)
        versions, rows = [], []
        for _ in range(3):
            s = m.Store(db15)
            versions.append(s.schema_version())
            rows.append(s.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0])
            s.close()
        check("15 迁移可重复执行且不重复加列",
              versions == [m.SCHEMA_VERSION] * 3 and rows == [1, 1, 1], f"{versions}/{rows}")

        # 16 integrity_check=ok
        s = m.Store(db)
        ok = s.integrity_check()
        s.close()
        check("16 integrity_check=ok", ok == "ok", ok)

        # 17 门禁已登记本套件并给了期望数（防新测试静默不跑）
        sys_text = open(os.path.join(ROOT, "tools", "check_all.py"),
                        encoding="utf-8").read()
        has_suite = '"test_run_outcome.py"' in sys_text
        has_exp = '"test_run_outcome.py":' in sys_text
        check("17 check_all 已登记 test_run_outcome.py 与期望数",
              has_suite and has_exp,
              "登记缺失" if not has_suite else ("" if has_exp else "期望数缺失"))

        # 18 引擎只依赖标准库（全新克隆可跑的前提）
        import ast
        tree = ast.parse(open(os.path.join(HERE, "pheromone_engine.py"),
                              encoding="utf-8").read())
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module.split(".")[0])
        local = {os.path.splitext(f)[0] for f in os.listdir(HERE)
                 if f.endswith(".py") and not f.startswith("test_")}
        third = mods - set(sys.stdlib_module_names) - local - {"__future__"}
        check("18 引擎只依赖标准库与本仓模块", not third, str(sorted(third)))

    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
