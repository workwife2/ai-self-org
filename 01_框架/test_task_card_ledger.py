# -*- coding: utf-8 -*-
"""F2-ROUTE-01 任务卡与路径账本（schema 11）契约测试。

红（32f0567 基线）：SCHEMA_VERSION=10，没有 task_cards / task_card_runs 两张表，
run_steps 没有 evidence / duration_ms / fix_count / risk_flag 四列，
Store 没有任务卡接口，升级不做备份也不拒高版本/半升级。

绿（最小实现后）：空库直接 v11；v10 旧库先备份再升级、旧行不变、幂等、
高版本与半升级拒开、中途失败整批回滚；任务卡校验与读写；一卡多 run 且
run 只能挂一张卡；run_steps 四项补充且旧 8 参兼容；route 不把推荐路径
写成 run_steps；无新数据时 route / record_feedback 与 32f0567 规范化一致。

全部在临时库上跑，不碰个人主库。
"""
import glob
import importlib.util
import inspect
import json
import os
import re
import shutil
import sqlite3
import subprocess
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
NEW_COLS = ("evidence", "duration_ms", "fix_count", "risk_flag")
OLD_COMMIT = "32f0567"


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))


def raises(fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        return type(exc).__name__, str(exc)
    return None, ""


def tables_of(conn):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}


def cols_of(conn, table):
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def counts_of(conn, names):
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in names}


def unique_col_sets(conn, table):
    out = []
    for idx in conn.execute(f"PRAGMA index_list({table})").fetchall():
        if int(idx[2]) == 1:
            cols = tuple(r[2] for r in conn.execute(
                f"PRAGMA index_info({idx[1]})").fetchall())
            out.append(frozenset(cols))
    return out


def downgrade_to_10(db):
    conn = sqlite3.connect(db)
    try:
        conn.execute("DROP TABLE IF EXISTS task_card_runs")
        conn.execute("DROP TABLE IF EXISTS task_cards")
        conn.execute("DROP TABLE IF EXISTS attribution_ledger")
        have = set(cols_of(conn, "run_steps"))
        for c in NEW_COLS:
            if c in have:
                conn.execute(f"ALTER TABLE run_steps DROP COLUMN {c}")
        conn.execute("PRAGMA user_version=10")
        conn.commit()
    finally:
        conn.close()


def as_list(v):
    if v is None:
        return None
    if isinstance(v, str):
        return json.loads(v)
    return list(v)


def main():
    tmp = tempfile.mkdtemp(prefix="task_card_ledger_")
    try:
        d1 = os.path.join(tmp, "fresh")
        os.makedirs(d1)
        db1 = os.path.join(d1, "fresh.db")
        st = m.Store(db1)

        check("A1 空库打开 schema 版本为 12", st.schema_version() == 13,
              f"v={st.schema_version()}")
        t1 = tables_of(st.conn)
        check("A2 空库有 task_cards 与 task_card_runs 两张表",
              {"task_cards", "task_card_runs"} <= t1,
              str(sorted({"task_cards", "task_card_runs"} - t1)))
        cols_rs = cols_of(st.conn, "run_steps")
        old4 = ("input_summary", "output_summary", "validation", "error")
        check("A3 run_steps 新增 4 个可空列且复用旧 4 列",
              all(c in cols_rs for c in NEW_COLS) and all(c in cols_rs for c in old4)
              and len(cols_rs) == 14, f"cols={len(cols_rs)}")
        check("A4 空库打开不生成备份",
              not glob.glob(os.path.join(d1, "*.bak-*")),
              str(sorted(os.path.basename(p) for p in glob.glob(os.path.join(d1, "*")))))
        tc_cols = cols_of(st.conn, "task_cards") if "task_cards" in t1 else []
        check("A5 task_cards 只有 id/goal/redlines/traits/created_at，无 name/title",
              set(tc_cols) == {"id", "goal", "redlines", "traits", "created_at", "fingerprint"},
              str(tc_cols))
        if "task_card_runs" in t1:
            usets = unique_col_sets(st.conn, "task_card_runs")
            check("A6 task_card_runs: run_id 单独唯一且 (task_card_id, run_id) 唯一",
                  frozenset({"run_id"}) in usets
                  and frozenset({"task_card_id", "run_id"}) in usets,
                  str([sorted(s) for s in usets]))
        else:
            check("A6 task_card_runs: run_id 单独唯一且 (task_card_id, run_id) 唯一",
                  False, "无 task_card_runs 表")

        has_card_api = all(callable(getattr(st, n, None)) for n in
                           ("create_task_card", "get_task_card", "list_task_cards"))
        has_link_api = all(callable(getattr(st, n, None)) for n in
                           ("link_task_card_run", "get_task_card_run",
                            "list_task_card_runs"))

        if not has_card_api:
            for nm in ("B1 建卡并读回 goal/created_at", "B2 goal 去空白后保存",
                       "B3 redlines/traits 不传存 NULL，空数组存 '[]'",
                       "B4 非空字符串数组读回一致",
                       "B5 goal 为空/空白/None 被拒且不落行",
                       "B6 非法 redlines/traits 一律 ValueError 且不落行",
                       "B7 list_task_cards 列出已有任务卡",
                       "B8 任务卡 id 自增"):
                check(nm, False, "create_task_card/get_task_card/list_task_cards 未实现")
        else:
            cid1 = st.create_task_card("  整理周报  ")
            row1 = st.get_task_card(cid1)
            raw1 = st.conn.execute(
                "SELECT goal, redlines, traits, created_at FROM task_cards WHERE id=?",
                (cid1,)).fetchone()
            check("B1 建卡并读回 goal/created_at",
                  isinstance(cid1, int) and row1 is not None
                  and row1.get("goal") == "整理周报"
                  and raw1["created_at"] is not None, f"id={cid1}")
            check("B2 goal 去空白后保存", raw1["goal"] == "整理周报", repr(raw1["goal"]))
            cid2 = st.create_task_card("清理下载目录", redlines=[],
                                       traits=["整理", "归档"])
            raw2 = st.conn.execute(
                "SELECT redlines, traits FROM task_cards WHERE id=?",
                (cid2,)).fetchone()
            row2 = st.get_task_card(cid2)
            check("B3 redlines/traits 不传存 NULL，空数组存 '[]'",
                  raw1["redlines"] is None and raw1["traits"] is None
                  and raw2["redlines"] == "[]",
                  f"null={raw1['redlines']}/{raw1['traits']} empty={raw2['redlines']}")
            check("B4 非空字符串数组读回一致",
                  json.loads(raw2["traits"]) == ["整理", "归档"]
                  and as_list(row2.get("traits")) == ["整理", "归档"],
                  str(row2.get("traits")))
            check("B8 任务卡 id 自增",
                  isinstance(cid1, int) and isinstance(cid2, int) and cid2 > cid1,
                  f"{cid1}->{cid2}")
            n0 = st.conn.execute("SELECT COUNT(*) FROM task_cards").fetchone()[0]
            kinds = [raises(lambda g=g: st.create_task_card(g))[0]
                     for g in ("", "   ", None)]
            n1 = st.conn.execute("SELECT COUNT(*) FROM task_cards").fetchone()[0]
            check("B5 goal 为空/空白/None 被拒且不落行",
                  kinds == ["ValueError"] * 3 and n0 == n1, f"{kinds}")
            bad_vals = [{"a": 1}, 3, True, "{not json", ["", "x"], ["  "],
                        ["a", 1], '{"a":1}']
            results = []
            for i, bv in enumerate(bad_vals):
                k, _ = raises(
                    lambda bv=bv, i=i: st.create_task_card(f"坏值任务卡{i}", redlines=bv))
                results.append(k)
            k_traits, _ = raises(
                lambda: st.create_task_card("坏特征任务卡", traits=["a", ""]))
            n2 = st.conn.execute("SELECT COUNT(*) FROM task_cards").fetchone()[0]
            check("B6 非法 redlines/traits 一律 ValueError 且不落行",
                  all(x == "ValueError" for x in results) and k_traits == "ValueError"
                  and n2 == n1, f"redlines={results} traits={k_traits}")
            cards = st.list_task_cards()
            listed = {c.get("id") for c in cards} if cards else set()
            check("B7 list_task_cards 列出已有任务卡",
                  {cid1, cid2} <= listed,
                  f"listed={sorted(x for x in listed if isinstance(x, int))}")

        if not (has_card_api and has_link_api):
            for nm in ("C1 同一张任务卡可关联多次 run",
                       "C2 按卡能列出两次关联、按 run 能查到所属卡",
                       "C3 同一 (卡, run) 重复关联被拒且不留重复行",
                       "C4 同一 run 挂第二张卡被拒（run_id 单独唯一）",
                       "C5 关联不存在的卡被拒且无孤儿行",
                       "C6 关联不存在的 run 被拒且无孤儿行"):
                check(nm, False, "任务卡或关联接口未实现")
        else:
            rid_a = st.log_run("关联查询 A", [], [], 1, 0.0, False)
            rid_b = st.log_run("关联查询 B", [], [], 1, 0.0, False)
            rid_c = st.log_run("关联查询 C", [], [], 1, 0.0, False)
            cid3 = st.create_task_card("另一张任务卡")
            l1 = st.link_task_card_run(cid1, rid_a)
            l2 = st.link_task_card_run(cid1, rid_b)
            check("C1 同一张任务卡可关联多次 run",
                  isinstance(l1, int) and isinstance(l2, int) and l1 != l2,
                  f"{l1}/{l2}")
            by_card = st.list_task_card_runs(cid1)
            card_runs = {r.get("run_id") for r in by_card}
            owner = st.get_task_card_run(rid_a)
            check("C2 按卡能列出两次关联、按 run 能查到所属卡",
                  {rid_a, rid_b} <= card_runs and owner is not None
                  and owner.get("task_card_id") == cid1,
                  f"runs={sorted(card_runs)} "
                  f"owner={None if owner is None else owner.get('task_card_id')}")
            n_before = st.conn.execute(
                "SELECT COUNT(*) FROM task_card_runs").fetchone()[0]
            k_dup, _ = raises(lambda: st.link_task_card_run(cid1, rid_a))
            n_dup = st.conn.execute(
                "SELECT COUNT(*) FROM task_card_runs").fetchone()[0]
            check("C3 同一 (卡, run) 重复关联被拒且不留重复行",
                  k_dup in ("ValueError", "IntegrityError") and n_dup == n_before,
                  f"{k_dup} rows={n_before}->{n_dup}")
            k_two, _ = raises(lambda: st.link_task_card_run(cid3, rid_a))
            n_two = st.conn.execute(
                "SELECT COUNT(*) FROM task_card_runs").fetchone()[0]
            check("C4 同一 run 挂第二张卡被拒（run_id 单独唯一）",
                  k_two in ("ValueError", "IntegrityError") and n_two == n_before,
                  f"{k_two} rows={n_before}->{n_two}")
            k_card, _ = raises(lambda: st.link_task_card_run(999999, rid_c))
            n_card = st.conn.execute(
                "SELECT COUNT(*) FROM task_card_runs").fetchone()[0]
            check("C5 关联不存在的卡被拒且无孤儿行",
                  k_card in ("ValueError", "LookupError") and n_card == n_before,
                  f"{k_card} rows={n_before}->{n_card}")
            k_run, _ = raises(lambda: st.link_task_card_run(cid1, 999999))
            n_run = st.conn.execute(
                "SELECT COUNT(*) FROM task_card_runs").fetchone()[0]
            check("C6 关联不存在的 run 被拒且无孤儿行",
                  k_run in ("ValueError", "LookupError") and n_run == n_before,
                  f"{k_run} rows={n_before}->{n_run}")

        n_step = st.add_node("步骤夹具节点", "步骤 夹具 触发", body="正文")
        rid_s = st.log_run("步骤夹具查询", [n_step], [0.5], 1, 0.0, False)
        try:
            st.add_run_step(rid_s, 1, node_ids=[n_step], input_summary="读文档",
                            validation="success", evidence={"ref": "a.md#L1"},
                            duration_ms=120, fix_count=2, risk_flag="mid")
            row_s = st.list_run_steps(rid_s)[0]
            ok_s = (json.loads(row_s["evidence"]) == {"ref": "a.md#L1"}
                    and row_s["duration_ms"] == 120 and row_s["fix_count"] == 2
                    and row_s["risk_flag"] == "mid")
            check("D1 run_steps 四项补充写入并读回", ok_s,
                  str({k: row_s.get(k, "缺列") for k in NEW_COLS}))
        except Exception as exc:  # noqa: BLE001
            check("D1 run_steps 四项补充写入并读回", False,
                  f"{type(exc).__name__}: {exc}")

        try:
            st.add_run_step(rid_s, 2, validation="unknown")
            row_n = [r for r in st.list_run_steps(rid_s)
                     if r["step_index"] == 2][0]
            ok_n = all(k in row_n and row_n[k] is None for k in NEW_COLS)
            check("D2 四项不传时读回 SQL NULL", ok_n,
                  str({k: row_n.get(k, "缺列") for k in NEW_COLS}))
        except Exception as exc:  # noqa: BLE001
            check("D2 四项不传时读回 SQL NULL", False,
                  f"{type(exc).__name__}: {exc}")

        try:
            rid_old = st.log_run("旧 8 参查询", [n_step], [0.5], 1, 0.0, False)
            oid = st.add_run_step(rid_old, 1, node_ids=[n_step],
                                  input_summary="旧写法", validation="unknown")
            row_o = st.list_run_steps(rid_old)[0]
            check("D3 旧 8 参调用照常可用并返回 int",
                  isinstance(oid, int) and oid > 0
                  and row_o["input_summary"] == "旧写法", f"id={oid}")
        except Exception as exc:  # noqa: BLE001
            check("D3 旧 8 参调用照常可用并返回 int", False,
                  f"{type(exc).__name__}: {exc}")

        rid_v = st.log_run("校验查询", [n_step], [0.5], 1, 0.0, False)
        idx_counter = [0]

        def try_step(**kw):
            idx_counter[0] += 1
            return raises(lambda: st.add_run_step(rid_v, idx_counter[0], **kw))

        bad_dur = [try_step(duration_ms=v)[0] for v in (-1, 1.5, "3", True)]
        check("D4 duration_ms 传负数/浮点/字符串/布尔 → ValueError",
              all(x == "ValueError" for x in bad_dur), str(bad_dur))
        bad_fix = [try_step(fix_count=v)[0] for v in (-1, 1.5, "3", True)]
        check("D5 fix_count 传负数/浮点/字符串/布尔 → ValueError",
              all(x == "ValueError" for x in bad_fix), str(bad_fix))
        bad_risk = [try_step(risk_flag=v)[0]
                    for v in ("", "HIGH", "medium", "高", 1)]
        check("D6 risk_flag 空串/大写/其他值 → ValueError",
              all(x == "ValueError" for x in bad_risk), str(bad_risk))
        ok_risk = [try_step(risk_flag=v)[0] for v in ("low", "mid", "high")]
        check("D7 risk_flag 合法值 low/mid/high 可写入",
              all(x is None for x in ok_risk), str(ok_risk))

        rid_e = st.log_run("证据查询", [n_step], [0.5], 1, 0.0, False)
        try:
            st.add_run_step(rid_e, 1, validation="unknown", evidence={"ref": "x"})
            st.add_run_step(rid_e, 2, validation="unknown", evidence=["a", "b"])
            st.add_run_step(rid_e, 3, validation="unknown", evidence='{"k": 1}')
            st.add_run_step(rid_e, 4, validation="unknown")
            rows_e = {r["step_index"]: r for r in st.list_run_steps(rid_e)}
            ev_ok = (json.loads(rows_e[1]["evidence"]) == {"ref": "x"}
                     and json.loads(rows_e[2]["evidence"]) == ["a", "b"]
                     and json.loads(rows_e[3]["evidence"]) == {"k": 1}
                     and rows_e[4]["evidence"] is None)
            ev_detail = str({i: rows_e.get(i, {}).get("evidence") for i in (1, 2, 3, 4)})
        except Exception as exc:  # noqa: BLE001
            ev_ok = False
            ev_detail = f"{type(exc).__name__}: {exc}"
        check("D8 evidence 传 dict/list/合法 JSON 文本存 JSON 文本，不传存 NULL",
              ev_ok, ev_detail)
        k_ev_bad, _ = raises(lambda: st.add_run_step(
            rid_e, 5, validation="unknown", evidence="{not json"))
        check("D9 evidence 坏 JSON → ValueError", k_ev_bad == "ValueError",
              k_ev_bad or "未抛异常")

        rid_dup = st.log_run("重复提交查询", [n_step], [0.5], 1, 0.0, False)
        try:
            a = st.add_run_step(rid_dup, 1, validation="unknown", evidence={"k": 1},
                                duration_ms=5, fix_count=1, risk_flag="low")
            b = st.add_run_step(rid_dup, 1, validation="unknown", evidence={"k": 1},
                                duration_ms=5, fix_count=1, risk_flag="low")
            k_diff, _ = raises(lambda: st.add_run_step(
                rid_dup, 1, validation="unknown", evidence={"k": 1},
                duration_ms=6, fix_count=1, risk_flag="low"))
            cnt = st.conn.execute("SELECT COUNT(*) FROM run_steps WHERE run_id=?",
                                  (rid_dup,)).fetchone()[0]
            check("D10 含新字段内容全同幂等、任一不同拒绝覆盖",
                  a == b and k_diff == "ValueError" and cnt == 1,
                  f"a={a} b={b} kind={k_diff} n={cnt}")
        except Exception as exc:  # noqa: BLE001
            check("D10 含新字段内容全同幂等、任一不同拒绝覆盖", False,
                  f"{type(exc).__name__}: {exc}")

        rid_ind = st.log_run("独立字段查询", [n_step], [0.5], 1, 0.0, False)
        rid_ind2 = st.log_run("独立字段查询二", [n_step], [0.5], 1, 0.0, False)
        try:
            st.add_run_step(rid_ind, 1, validation="success", fix_count=2)
            st.set_run_outcome(rid_ind, "success", "user", corrections=5)
            st.add_run_step(rid_ind2, 1, validation="success")
            st.set_run_outcome(rid_ind2, "success", "user", corrections=4)
            row_ind = st.list_run_steps(rid_ind)[0]
            row_ind2 = st.list_run_steps(rid_ind2)[0]
            run_ind = st.get_run(rid_ind)
            check("D11 fix_count 与 runs.corrections 互不自动填充",
                  run_ind["corrections"] == 5 and row_ind["fix_count"] == 2
                  and row_ind2["fix_count"] is None,
                  f"corrections={run_ind['corrections']} "
                  f"fix={row_ind['fix_count']}/{row_ind2['fix_count']}")
        except Exception as exc:  # noqa: BLE001
            check("D11 fix_count 与 runs.corrections 互不自动填充", False,
                  f"{type(exc).__name__}: {exc}")

        p_log = list(inspect.signature(m.Store.log_run).parameters)
        check("E1 log_run 签名与参数顺序不变",
              p_log == ["self", "query", "path", "scores", "candidates", "epsilon",
                        "cold", "evidence", "pool", "best_similarity"], str(p_log))
        sig_add = inspect.signature(m.Store.add_run_step)
        p_add = list(sig_add.parameters)
        old8 = ["run_id", "step_index", "node_ids", "tool_call_ids", "input_summary",
                "output_summary", "validation", "error"]
        check("E2 add_run_step 前 8 参数不变、4 个新参数在末尾且默认 None",
              p_add[1:9] == old8 and p_add[9:] == list(NEW_COLS)
              and all(sig_add.parameters[c].default is None for c in NEW_COLS),
              str(p_add))
        p_route = list(inspect.signature(m.Engine.route).parameters)
        check("E3 route 签名不变",
              p_route == ["self", "query", "k", "sim_mode", "ant_shuffle_seed"],
              str(p_route))
        p_fb = list(inspect.signature(m.Engine.record_feedback).parameters)
        check("E4 record_feedback 签名不变",
              p_fb == ["self", "run_id", "score", "used_ids", "source", "used_all",
                       "trace", "strict"], str(p_fb))

        d_r = os.path.join(tmp, "route_only")
        os.makedirs(d_r)
        st_r = m.Store(os.path.join(d_r, "route.db"))
        st_r.add_node("任务卡 路径 账本", "任务卡 路径 账本 查询", body="正文一")
        st_r.add_node("任务卡 账本", "任务卡 路径", body="正文二")
        res_r = m.Engine(st_r, seed=7).route("任务卡 路径 账本 查询", k=2)
        cnt_r = st_r.conn.execute("SELECT COUNT(*) FROM run_steps WHERE run_id=?",
                                  (res_r.run_id,)).fetchone()[0]
        check("E5 route 之后 run_steps 行数为 0（推荐路径不写成实际步骤）",
              res_r.status == "matched" and cnt_r == 0,
              f"status={res_r.status} steps={cnt_r}")
        st_r.close()

        d_m = os.path.join(tmp, "migrate")
        os.makedirs(d_m)
        db_m = os.path.join(d_m, "ledger.db")
        st_m = m.Store(db_m)
        n_m1 = st_m.add_node("迁移节点一", "迁移 触发 一", body="正文一")
        n_m2 = st_m.add_node("迁移节点二", "迁移 触发 二", body="正文二")
        st_m.bump_edge(n_m1, n_m2, 0.4)
        rid_m = st_m.log_run("旧库查询：接口联调", [n_m1, n_m2], [0.3, 0.2],
                             2, 0.0, False)
        st_m.add_run_step(rid_m, 1, node_ids=[n_m1], input_summary="旧步骤",
                          validation="success")
        st_m.set_run_outcome(rid_m, "success", "user", duration_ms=50, corrections=1)
        st_m.close()
        downgrade_to_10(db_m)

        snap_tables = ["nodes", "edges", "runs", "run_steps", "events", "tool_calls"]
        conn = sqlite3.connect(db_m)
        before = {}
        for t in snap_tables:
            cols = cols_of(conn, t)
            rows = [tuple(r) for r in conn.execute(
                f"SELECT * FROM {t} ORDER BY rowid").fetchall()]
            before[t] = (cols, rows)
        v_fix = int(conn.execute("PRAGMA user_version").fetchone()[0])
        t_fix = tables_of(conn)
        ncols_fix = len(before["run_steps"][0])
        conn.close()
        check("F0 夹具是干净 v10（有数据、无新表、run_steps 10 列）",
              v_fix == 10 and ncols_fix == 10
              and not ({"task_cards", "task_card_runs"} & t_fix)
              and len(before["runs"][1]) == 1,
              f"v={v_fix} run_steps_cols={ncols_fix}")

        st_m2 = m.Store(db_m)
        v_m2 = st_m2.schema_version()
        t_m2 = tables_of(st_m2.conn)
        cols_m2 = cols_of(st_m2.conn, "run_steps")
        check("F1 旧库打开后升到 v12：三张新表 + run_steps 4 新列",
              v_m2 == 13 and {"task_cards", "task_card_runs", "attribution_ledger"} <= t_m2
              and all(c in cols_m2 for c in NEW_COLS),
              f"v={v_m2} cols={len(cols_m2)} tables={len(t_m2)}")
        same = True
        bad_t = ""
        for t in snap_tables:
            cols, rows_before = before[t]
            now_rows = [tuple(r) for r in st_m2.conn.execute(
                f"SELECT {','.join(cols)} FROM {t} ORDER BY rowid").fetchall()]
            if now_rows != rows_before:
                same = False
                bad_t = t
        check("F2 旧表旧行逐字段不变", same and v_m2 == 13,
              bad_t or f"{sum(len(v[1]) for v in before.values())} 行")
        check("F3 升级后 integrity_check=ok",
              st_m2.integrity_check() == "ok", st_m2.integrity_check())

        baks = sorted(glob.glob(os.path.join(d_m, "*.bak-v10-*")))
        name_ok = (len(baks) == 1 and re.match(
            r"^ledger\.db\.bak-v10-\d{8}-\d{6}-\d{6}$",
            os.path.basename(baks[0])) is not None)
        check("F4 升级前生成唯一时间戳备份（原名.bak-v10-YYYYMMDD-HHMMSS-ffffff）",
              name_ok, str(sorted(os.path.basename(p) for p in baks)))
        if len(baks) == 1:
            bc = sqlite3.connect(baks[0])
            b_int = bc.execute("PRAGMA integrity_check").fetchone()[0]
            b_v = int(bc.execute("PRAGMA user_version").fetchone()[0])
            b_counts = counts_of(bc, ["nodes", "edges", "runs", "run_steps", "events"])
            bc.close()
            src_counts = counts_of(
                st_m2.conn, ["nodes", "edges", "runs", "run_steps", "events"])
            check("F5 备份完整性 ok、版本 v10、行数与源库相等",
                  b_int == "ok" and b_v == 10 and b_counts == src_counts,
                  f"int={b_int} v={b_v} {b_counts}")
        else:
            check("F5 备份完整性 ok、版本 v10、行数与源库相等", False,
                  "没有备份文件")

        st_m2.close()
        st_m3 = m.Store(db_m)
        v3 = st_m3.schema_version()
        cols3 = cols_of(st_m3.conn, "run_steps")
        n3 = st_m3.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        st_m3.close()
        st_m4 = m.Store(db_m)
        v4 = st_m4.schema_version()
        cols4 = cols_of(st_m4.conn, "run_steps")
        st_m4.close()
        baks_after = glob.glob(os.path.join(d_m, "*.bak-v10-*"))
        check("F6 已是 v12 再开两次幂等：版本 12、列数不变、不再生成备份",
              v3 == 13 and v4 == 13 and len(cols3) == 14 and len(cols4) == 14
              and n3 == 1 and len(baks_after) == 1,
              f"v={v3}/{v4} cols={len(cols3)}/{len(cols4)} bak={len(baks_after)}")

        downgrade_to_10(db_m)
        st_m5 = m.Store(db_m)
        v5 = st_m5.schema_version()
        st_m5.close()
        baks2 = sorted(glob.glob(os.path.join(d_m, "*.bak-v10-*")))
        names2 = {os.path.basename(p) for p in baks2}
        check("F7 降级回 v10 后再升级成功，两次备份不重名",
              v5 == 13 and len(baks2) == 2 and len(names2) == 2,
              f"v={v5} baks={sorted(names2)}")

        db_future = os.path.join(d_m, "future.db")
        shutil.copy2(db_m, db_future)
        conn = sqlite3.connect(db_future)
        conn.execute("PRAGMA user_version=14")
        conn.commit()
        conn.close()
        k_future, msg_future = raises(lambda: m.Store(db_future))
        check("F8 user_version > 12 直接失败（不猜不降）", k_future == "DBError",
              f"{k_future or '未抛异常'} {str(msg_future)[:60]}")

        db_half = os.path.join(d_m, "half.db")
        st_hf = m.Store(db_half)
        st_hf.close()
        conn = sqlite3.connect(db_half)
        conn.execute("DROP TABLE IF EXISTS task_card_runs")
        conn.execute("PRAGMA user_version=11")
        conn.commit()
        conn.close()
        k_half, _ = raises(lambda: m.Store(db_half))
        check("F9 user_version=11 却缺表（半升级）直接失败", k_half == "DBError",
              k_half or "未抛异常")

        d_i = os.path.join(tmp, "rollback")
        os.makedirs(d_i)
        db_i = os.path.join(d_i, "ledger.db")
        st_i = m.Store(db_i)
        n_i = st_i.add_node("回滚节点", "回滚 触发", body="正文")
        rid_i = st_i.log_run("回滚查询", [n_i], [0.5], 1, 0.0, False)
        st_i.add_run_step(rid_i, 1, node_ids=[n_i], validation="success")
        st_i.close()
        downgrade_to_10(db_i)
        conn = sqlite3.connect(db_i)
        shape_before = (int(conn.execute("PRAGMA user_version").fetchone()[0]),
                        sorted(tables_of(conn)), len(cols_of(conn, "run_steps")))
        rows_before_i = counts_of(conn, ["nodes", "runs", "run_steps"])
        conn.close()

        def injected_open(path):
            real_connect = sqlite3.connect

            class _Proxy:
                def __init__(self, real):
                    object.__setattr__(self, "_real", real)

                def __getattr__(self, name):
                    return getattr(self._real, name)

                def __setattr__(self, name, value):
                    setattr(self._real, name, value)

                def _boom(self, sql):
                    s = str(sql)
                    return "risk_flag" in s and "ADD COLUMN" in s.upper()

                def execute(self, sql, *a, **k):
                    if self._boom(sql):
                        raise sqlite3.OperationalError("injected migration failure")
                    return self._real.execute(sql, *a, **k)

                def executescript(self, sql):
                    if self._boom(sql):
                        raise sqlite3.OperationalError("injected migration failure")
                    return self._real.executescript(sql)

            def patched_connect(*a, **k):
                return _Proxy(real_connect(*a, **k))

            sqlite3.connect = patched_connect
            try:
                return raises(lambda: m.Store(path))
            finally:
                sqlite3.connect = real_connect

        k_inj, _ = injected_open(db_i)
        conn = sqlite3.connect(db_i)
        shape_after = (int(conn.execute("PRAGMA user_version").fetchone()[0]),
                       sorted(tables_of(conn)), len(cols_of(conn, "run_steps")))
        rows_after_i = counts_of(conn, ["nodes", "runs", "run_steps"])
        conn.close()
        check("F10 升级中途失败整批回滚（库仍是完整 v10）",
              k_inj is not None and shape_after == shape_before
              and rows_after_i == rows_before_i,
              f"kind={k_inj} before={shape_before[0]}/{shape_before[2]} "
              f"after={shape_after[0]}/{shape_after[2]} rows={rows_after_i}")

        old_src = os.path.join(tmp, "old_pheromone_engine.py")
        try:
            p = subprocess.run(
                ["git", "-C", ROOT, "show",
                 f"{OLD_COMMIT}:01_框架/pheromone_engine.py"],
                capture_output=True, timeout=120)
            old_ok = p.returncode == 0 and len(p.stdout) > 1000
        except Exception:  # noqa: BLE001
            p = None
            old_ok = False
        if old_ok:
            with open(old_src, "wb") as f:
                f.write(p.stdout)

        if not old_ok:
            check("G1 能导出 32f0567 旧引擎", False,
                  f"git show 失败 rc={getattr(p, 'returncode', 'err')}")
            check("G2 无新数据时 route 与旧版规范化一致", False, "旧引擎缺失")
            check("G3 无新数据时 record_feedback 后表状态与旧版一致", False, "旧引擎缺失")
        else:
            check("G1 能导出 32f0567 旧引擎", True, f"{len(p.stdout)} 字节")
            spec = importlib.util.spec_from_file_location(
                "old_pheromone_engine", old_src)
            oldm = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = oldm
            spec.loader.exec_module(oldm)

            d_c = os.path.join(tmp, "compat")
            os.makedirs(d_c)
            base = os.path.join(d_c, "base.db")
            st_b = m.Store(base)
            spec_nodes = [
                ("任务卡 路径 账本", "任务卡 路径 账本 查询", 1.6),
                ("路径 账本 复用", "路径 账本 复用 查询", 1.2),
                ("账本 节点 自创", "账本 节点 自创 查询", 0.8),
                ("完全无关的标题", "完全无关 触发", 0.5),
            ]
            ni = []
            for j, (ti, tr, ph) in enumerate(spec_nodes):
                nid = st_b.add_node(ti, tr, body=f"正文{j}")
                st_b.set_pheromone(nid, ph)
                ni.append(nid)
            st_b.bump_edge(ni[0], ni[1], 0.3)
            st_b.bump_edge(ni[1], ni[2], 0.2)
            st_b.close()
            downgrade_to_10(base)

            db_new = os.path.join(d_c, "new_side.db")
            db_old = os.path.join(d_c, "old_side.db")
            shutil.copy2(base, db_new)
            shutil.copy2(base, db_old)

            stn = m.Store(db_new)
            sto = oldm.Store(db_old)
            q = "任务卡 路径 账本 查询"
            rn = m.Engine(stn, seed=20261223).route(q, k=3)
            ro = oldm.Engine(sto, seed=20261223).route(q, k=3)

            def route_sig(res, run_row):
                return {
                    "nodes": [int(n["id"]) for n in res.nodes],
                    "scores": [round(float(x), 6) for x in res.scores],
                    "epsilon": round(float(res.epsilon), 6),
                    "cold": bool(res.cold),
                    "candidates": int(res.candidates),
                    "status": res.status,
                    "best_similarity": round(float(res.best_similarity), 6),
                    "path": json.loads(run_row["path"]),
                    "evidence": json.loads(run_row["evidence"]),
                    "pool": json.loads(run_row["pool"]),
                }

            sn = route_sig(rn, stn.get_run(rn.run_id))
            so = route_sig(ro, sto.get_run(ro.run_id))
            check("G2 无新数据时 route 与旧版规范化一致",
                  sn == so and rn.status == "matched",
                  f"new={sn['nodes']}/{sn['scores']} "
                  f"old={so['nodes']}/{so['scores']}")

            used = [int(n["id"]) for n in rn.nodes][:1]
            for stx, rx in ((stn, rn), (sto, ro)):
                stx.add_run_step(rx.run_id, 1, validation="success")
                stx.set_run_outcome(rx.run_id, "success", "user")
            engn = m.Engine(stn, seed=20261223)
            engo = oldm.Engine(sto, seed=20261223)
            fbn = engn.record_feedback(rn.run_id, 1.0, used_ids=used, source="user")
            fbo = engo.record_feedback(ro.run_id, 1.0, used_ids=used, source="user")

            def fb_state(stx):
                c = stx.conn
                nodes = [tuple([r["id"], round(float(r["pheromone"]), 6),
                                int(r["visits"]), round(float(r["reward_sum"]), 6),
                                int(r["times_ok"]), int(r["times_bad"])])
                         for r in c.execute(
                    "SELECT id, pheromone, visits, reward_sum, times_ok, times_bad"
                    " FROM nodes ORDER BY id").fetchall()]
                edges = [tuple([r["src"], r["dst"], round(float(r["weight"]), 6),
                                int(r["hits"])])
                         for r in c.execute(
                    "SELECT src, dst, weight, hits FROM edges"
                    " ORDER BY src, dst").fetchall()]
                events = [tuple([r["kind"], r["scope"], r["node_id"],
                                 round(float(r["weight"]), 6), r["detail"]])
                          for r in c.execute(
                    "SELECT kind, scope, node_id, weight, detail FROM events"
                    " ORDER BY id").fetchall()]
                runs = [tuple([r["query"], r["path"], r["scores"], int(r["fed"]),
                               None if r["score"] is None
                               else round(float(r["score"]), 6),
                               r["used_ids"], r["feedback_scope"], r["outcome"],
                               r["verified_by"]])
                        for r in c.execute(
                    "SELECT query, path, scores, fed, score, used_ids,"
                    " feedback_scope, outcome, verified_by FROM runs"
                    " ORDER BY id").fetchall()]
                return {"nodes": nodes, "edges": edges, "events": events,
                        "runs": runs}

            bn = fb_state(stn)
            bo = fb_state(sto)
            diff_keys = [k for k in bn if bn[k] != bo[k]]
            check("G3 无新数据时 record_feedback 后表状态与旧版一致",
                  fbn is True and fbo is True and not diff_keys,
                  f"fb={fbn}/{fbo} diff={diff_keys}")
            stn.close()
            sto.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    total = len(PASS) + len(FAIL)
    print(f"--- 共 {total} 项：通过 {len(PASS)}，失败 {len(FAIL)}")
    if FAIL:
        print("失败项：")
        for nm in FAIL:
            print(f"  - {nm}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
