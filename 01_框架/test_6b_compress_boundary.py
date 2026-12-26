# -*- coding: utf-8 -*-
"""6B F 组（2026-12-26 重定）：宏压缩「展示-only」边界。

判据见 6B 规格 §5.2（F-01..F-07）；只断言现状，不改产品代码，全部在临时库跑。
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import launcher  # noqa: E402
import pheromone_engine as pe  # noqa: E402

try:
    import path_compress as pc  # noqa: E402
    PC_ERR = ""
except Exception as _exc:  # noqa: BLE001
    pc = None
    PC_ERR = "%s: %s" % (type(_exc).__name__, str(_exc)[:160])

TMP = ""
LINES: list[str] = []
GOAL = "下载一个安装包"
BASE = {
    "objects": [{"type": "file", "name": "安装包"}],
    "env": {"os": "windows", "cwd": "d:/work", "runtime": "python", "network": "on"},
    "preconditions": [{"key": "disk", "kind": "must", "value": "free"}],
    "redlines": [{"key": "source", "kind": "must_not", "text": "非官网"}],
    "inputs": ["url"],
    "outputs": ["文件"],
}
BIZ = ("runs", "run_steps", "tool_calls", "task_cards", "nodes", "attribution_ledger")
DEFAULT_DB = HERE / "pheromone.db"
DEFAULT_SHA = "3d9472ca257d6fe127eb7523de1618f7f223e9c2ea82b6d41b1abffea15a7e1f"
DEFAULT_SIZE = 143360


def check(name: str, cond, detail: str = "") -> bool:
    line = ("PASS " if cond else "FAIL ") + name + ((" | " + detail) if detail else "")
    print(line)
    LINES.append(line)
    return bool(cond)


def call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        return {"_exc": type(exc).__name__, "_msg": str(exc)[:200]}


def fresh(sub: str):
    return pe.Store(os.path.join(TMP, sub + ".db"))


def ready(st):
    if pc is None:
        return "缺 path_compress 模块：%s" % PC_ERR
    miss = [n for n in ("set_path_compress", "find_shortcut_candidates", "plan_compressed_path")
            if not callable(getattr(st, n, None))]
    return ("缺接口：%s" % miss) if miss else ""


def boot(st):
    e = ready(st)
    if e:
        return e
    r = call(st.set_path_reuse, True)
    if not (isinstance(r, dict) and r.get("ok") is True):
        return "set_path_reuse(True) 未成功：%r" % (r,)
    r = call(st.set_path_compress, True)
    if not (isinstance(r, dict) and r.get("ok") is True):
        return "set_path_compress(True) 未成功：%r" % (r,)
    return ""


def table_hash(st, table):
    try:
        rows = st.conn.execute("SELECT * FROM %s ORDER BY rowid" % table).fetchall()
    except Exception:  # noqa: BLE001
        return "NO_TABLE"
    h = hashlib.sha256()
    for r in rows:
        d = {k: r[k] for k in r.keys()}
        h.update(json.dumps(d, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def biz_hashes(st):
    return {t: table_hash(st, t) for t in BIZ}


def max_event_id(st):
    return int(st.conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0])


def events_after(st, after_id):
    return [dict(r) for r in st.conn.execute(
        "SELECT * FROM events WHERE id > ? ORDER BY id", (after_id,)).fetchall()]


def detail_of(row):
    try:
        d = json.loads(row.get("detail") or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def f_plan(st, *args, **kw):
    return call(st.plan_compressed_path, *args, **kw)


def mk_nodes(st, n, prefix):
    return [st.add_node("%s节点%d" % (prefix, i + 1), "%s 触发 %d" % (prefix, i + 1))
            for i in range(n)]


def make_card(st):
    r = call(st.create_task_fingerprint, GOAL, **BASE)
    return r if isinstance(r, dict) and r.get("ok") is True else None


def stp(node, index, tools, in_, out):
    return {"node": node, "tools": tools, "in": in_, "out": out, "val": "success",
            "err": "", "dur": 10, "fix": 0, "risk": None, "evidence": "user_confirm",
            "index": index}


def add_run(st, card_id, steps):
    nodes = [s["node"] for s in steps]
    run_id = int(st.log_run(GOAL, nodes, [0.9] * len(nodes), len(nodes), 0.0, False))
    step_ids, call_ids = [], []
    for s in steps:
        tids = []
        for tl in s.get("tools", ()):
            cid = int(st.log_tool_call(run_id, s["node"], str(tl), True, "fixture", "pending"))
            tids.append(cid)
            call_ids.append(cid)
        sid = int(st.add_run_step(run_id, s["index"], node_ids=[s["node"]], tool_call_ids=tids,
                                  input_summary=s["in"], output_summary=s["out"],
                                  validation=s["val"], error=s["err"],
                                  evidence=json.dumps(s["evidence"], ensure_ascii=False),
                                  duration_ms=s["dur"], fix_count=s["fix"], risk_flag=s["risk"]))
        step_ids.append(sid)
    call(st.set_run_outcome, run_id, "success", "user")
    st.link_task_card_run(card_id, run_id)
    return {"run_id": run_id, "step_ids": step_ids, "call_ids": call_ids}


def pair_run(st, card_id, a, b, tools):
    return add_run(st, card_id, [
        stp(a, 1, tools[0], "开始", "中间结果"),
        stp(b, 2, tools[1], "中间结果", "完成结果"),
    ])


def plan_fixture(st, sub):
    e = boot(st)
    if e:
        return None, e
    a, b = mk_nodes(st, 2, sub)
    c1, c2 = make_card(st), make_card(st)
    if c1 is None or c2 is None:
        return None, "task_card 夹具失败"
    r = pair_run(st, c1["task_card_id"], a, b, (("read", "edit"), ("write",)))
    pair_run(st, c2["task_card_id"], a, b, (("read", "edit"), ("write",)))
    q = make_card(st)
    if q is None:
        return None, "查询卡夹具失败"
    return {"a": a, "b": b, "run": r, "card": q["task_card_id"]}, ""


def prod_files():
    return [p for p in sorted(HERE.glob("*.py")) if not p.name.startswith("test_")]


def f_01_show_only():
    name = "F-01 只出计划永不执行：返回与事件 executed 恒 False、生产代码无 executed=True 与压缩执行入口"
    st = fresh("f01")
    try:
        fx, e = plan_fixture(st, "f01")
        if e:
            return check(name, False, e)
        n0 = max_event_id(st)
        pl = f_plan(st, fx["run"]["run_id"], fx["card"])
        ev = events_after(st, n0)
        ok_ret = isinstance(pl, dict) and pl.get("ok") is True and pl.get("executed") is False
        ok_ev = (len(ev) == 1 and ev[0]["kind"] == "route_compress_planned"
                 and detail_of(ev[0]).get("executed") is False)
        det_ret = pl.get("executed") if isinstance(pl, dict) else pl
        det_ev = detail_of(ev[0]).get("executed") if len(ev) == 1 else None
    finally:
        st.close()

    bad = []
    for p in prod_files():
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"))
        except SyntaxError as exc:
            bad.append("%s 语法错 %s" % (p.name, exc))
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.FunctionDef) and (
                    n.name.startswith("execute_compressed") or n.name.startswith("compress_exec")):
                bad.append("%s:%d 定义压缩执行入口 %s" % (p.name, n.lineno, n.name))
            if isinstance(n, ast.Dict):
                for k, v in zip(n.keys, n.values):
                    if (isinstance(k, ast.Constant) and k.value == "executed"
                            and isinstance(v, ast.Constant) and v.value is True):
                        bad.append("%s:%d dict 写 executed=True" % (p.name, n.lineno))
            if isinstance(n, ast.Assign):
                for t in n.targets:
                    if (isinstance(t, ast.Attribute) and t.attr == "executed"
                            and isinstance(n.value, ast.Constant) and n.value.value is True):
                        bad.append("%s:%d 属性写 executed=True" % (p.name, n.lineno))
    ok_entry = (not hasattr(pe.Store, "execute_compressed_path")
                and not hasattr(pe.Store, "execute_compressed"))
    ok = ok_ret and ok_ev and not bad and ok_entry
    return check(name, ok, "返回executed=%r 事件executed=%r 静态问题=%d %s 执行入口方法=%s"
                 % (det_ret, det_ev, len(bad), bad[:3], not ok_entry))


def f_02_zero_side_effect():
    name = "F-02 计划零副作用：六表逐行哈希全等、events 只多 1 条 planned、原 run path 不变"
    st = fresh("f02")
    try:
        fx, e = plan_fixture(st, "f02")
        if e:
            return check(name, False, e)
        rid = fx["run"]["run_id"]
        path0 = st.conn.execute("SELECT path FROM runs WHERE id=?", (rid,)).fetchone()["path"]
        h0 = biz_hashes(st)
        n0 = max_event_id(st)
        pl = f_plan(st, rid, fx["card"])
        h1 = biz_hashes(st)
        ev = events_after(st, n0)
        path1 = st.conn.execute("SELECT path FROM runs WHERE id=?", (rid,)).fetchone()["path"]
        ok = (isinstance(pl, dict) and pl.get("ok") is True and h0 == h1 and path0 == path1
              and len(ev) == 1 and ev[0]["kind"] == "route_compress_planned")
        changed = [t for t in BIZ if h0.get(t) != h1.get(t)]
        return check(name, ok, "plan_ok=%s 变的表=%s 新事件=%s path一致=%s"
                     % (pl.get("ok") if isinstance(pl, dict) else pl, changed,
                        [x["kind"] for x in ev], path0 == path1))
    finally:
        st.close()


def f_03_no_macro_consumer():
    name = "F-03 真执行走正常任务入口：无代码消费 macro_step.expand[*].tool_call_ids 去建记录"
    hits = {}
    for p in prod_files():
        text = p.read_text(encoding="utf-8")
        if "macro_step" in text:
            hits[p.name] = hits.get(p.name, 0) + 1
        if '"expand"' in text and p.name != "path_compress.py":
            hits[p.name] = hits.get(p.name, 0) + 1
    st = fresh("f03")
    try:
        fx, e = plan_fixture(st, "f03")
        if e:
            return check(name, False, e)
        pl = f_plan(st, fx["run"]["run_id"], fx["card"])
        exp = ((pl.get("macro_step") or {}).get("expand") or []) if isinstance(pl, dict) else []
        exp_calls = [cid for s in exp for cid in (s.get("tool_call_ids") or [])]
        ok_disp = exp_calls == list(fx["run"]["call_ids"])
        ok_static = set(hits) == {"path_compress.py"} and hits["path_compress.py"] == 1
        ok = ok_disp and ok_static
        return check(name, ok, "expand tool_call_ids 仅展示旧 id=%s 静态命中=%s" % (ok_disp, hits))
    finally:
        st.close()


def f_04_off_is_blocked():
    name = "F-04 关闭即拒：switch 关时 plan 返 route_compress_disabled，events 只多 1 条 blocked，六表不变"
    st = fresh("f04")
    try:
        e = ready(st)
        if e:
            return check(name, False, e)
        h0 = biz_hashes(st)
        n0 = max_event_id(st)
        r = f_plan(st, 1, 1)
        h1 = biz_hashes(st)
        ev = events_after(st, n0)
        ok = (isinstance(r, dict) and r.get("ok") is False
              and r.get("reason") == "route_compress_disabled"
              and h0 == h1 and len(ev) == 1 and ev[0]["kind"] == "route_compress_blocked")
        return check(name, ok, "reason=%s 事件=%s 表一致=%s"
                     % (r.get("reason") if isinstance(r, dict) else r,
                        [x["kind"] for x in ev], h0 == h1))
    finally:
        st.close()


def f_05_refusal_surface():
    name = "F-05 拒绝面回归：缺 task_card_id 抛 ValueError；不存在的卡/源 run 返回拒绝原因"
    st = fresh("f05")
    try:
        fx, e = plan_fixture(st, "f05")
        if e:
            return check(name, False, e)
        r_none = f_plan(st, fx["run"]["run_id"], None)
        r_card = f_plan(st, fx["run"]["run_id"], 999999)
        r_run = f_plan(st, 999999, fx["card"])
        ok = ((isinstance(r_none, dict) and r_none.get("_exc") == "ValueError")
              and isinstance(r_card, dict) and r_card.get("ok") is False
              and r_card.get("reason") == "missing_target_task_card"
              and isinstance(r_run, dict) and r_run.get("ok") is False
              and r_run.get("reason") == "source_run_missing")
        return check(name, ok, "none=%s card=%s run=%s"
                     % (r_none.get("_exc") if isinstance(r_none, dict) else r_none,
                        r_card.get("reason") if isinstance(r_card, dict) else r_card,
                        r_run.get("reason") if isinstance(r_run, dict) else r_run))
    finally:
        st.close()


def _nc_atomic_order():
    src = (HERE / "node_creation.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = None
    for n in ast.walk(tree):
        if isinstance(n, ast.FunctionDef) and n.name == "_nc_atomic":
            fn = n
            break
    if fn is None:
        return None, "缺 _nc_atomic"
    seen = {}
    for n in ast.walk(fn):
        if isinstance(n, ast.Call):
            f = n.func
            nm = f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else "")
            if nm in ("_nc_begin", "_nc_consumed_ids", "_nc_write_consumed") and nm not in seen:
                seen[nm] = n.lineno
    if set(seen) != {"_nc_begin", "_nc_consumed_ids", "_nc_write_consumed"}:
        return None, "调用不全 %s" % seen
    ok = seen["_nc_begin"] < seen["_nc_consumed_ids"] < seen["_nc_write_consumed"]
    begin_src = ""
    for n in ast.walk(tree):
        if isinstance(n, ast.FunctionDef) and n.name == "_nc_begin":
            begin_src = ast.get_source_segment(src, n) or ""
            break
    has_bi = "BEGIN IMMEDIATE" in begin_src
    return (bool(ok and has_bi),
            "行号=%s BEGIN_IMMEDIATE=%s" % (seen, has_bi))


def _race_promote(db, token, did, eid):
    barrier = threading.Barrier(2)
    results = [None, None]

    def worker(i):
        s = None
        try:
            pe.register_app_token(str(db), token)
            s = pe.Store(str(db))
            s.conn.execute("PRAGMA busy_timeout=5000")
            barrier.wait(timeout=30)
            results[i] = s.promote_candidate(did, user_confirm_event_id=eid)
        except Exception as exc:  # noqa: BLE001
            results[i] = {"_exc": type(exc).__name__, "_msg": str(exc)[:160]}
        finally:
            try:
                if s is not None:
                    if s.conn.in_transaction:
                        s.conn.rollback()
                    s.close()
            except Exception:  # noqa: BLE001
                pass

    ts = [threading.Thread(target=worker, args=(i,), name="f06-race-%d" % i) for i in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=90)
    alive = [t.is_alive() for t in ts]
    return results, alive


def _consumed_count(st, eid):
    n = 0
    for r in st.conn.execute("SELECT detail FROM events WHERE kind='user_confirm_consumed'").fetchall():
        try:
            d = json.loads(r["detail"] or "{}")
        except ValueError:
            d = {}
        if isinstance(d, dict) and d.get("confirm_event_id") == eid:
            n += 1
    return n


def _candidate_and_confirm(sub):
    d = Path(TMP) / sub
    d.mkdir(parents=True, exist_ok=True)
    db = d / "nc.db"
    state = launcher.AppState(db, base=d)
    st = pe.Store(str(db))
    st.set_node_creation(True)
    run = st.log_run("候选查询", [], [], 0, 0.0, False)
    cid = st.log_tool_call(run, 0, "tool-x", True, "执行成功", status="success")
    sid = st.add_run_step(run, 1, node_ids=[], tool_call_ids=[cid],
                          input_summary="查到 A", output_summary="输出 A",
                          validation="success", error="",
                          evidence=json.dumps(["tool_call:%d" % cid]), duration_ms=1500,
                          fix_count=0, risk_flag="low")
    res = st.propose_from_step(run, sid, "边界候选 " + sub, "边界 候选 " + sub, "tester-1",
                               body="候选正文", tool="tool-x")
    did = res.get("draft_id")
    eid = st.record_user_confirm(run, content="确认转正 " + sub, app_token=state.token)
    return db, state, st, did, eid


def f_06_consumer_tx():
    name = "F-06 消费者事务规则：_nc_atomic 内 BEGIN IMMEDIATE 先于二次查 consumed；预检后被拒；同一 eid 并发恰一成功"
    ok_order, det_order = _nc_atomic_order()
    d = Path(TMP) / "f06"
    d.mkdir(parents=True, exist_ok=True)
    db = d / "pre.db"
    state = launcher.AppState(db, base=d)
    st = pe.Store(str(db))
    try:
        st.set_node_creation(True)
        run = st.log_run("候选查询", [], [], 0, 0.0, False)
        cid = st.log_tool_call(run, 0, "tool-x", True, "执行成功", status="success")
        sid = st.add_run_step(run, 1, node_ids=[], tool_call_ids=[cid],
                              input_summary="查到 A", output_summary="输出 A",
                              validation="success", error="",
                              evidence=json.dumps(["tool_call:%d" % cid]), duration_ms=1500,
                              fix_count=0, risk_flag="low")
        did = st.propose_from_step(run, sid, "预检候选", "预检 候选", "tester-1",
                                   body="候选正文", tool="tool-x").get("draft_id")
        eid = st.record_user_confirm(run, content="确认转正 预检", app_token=state.token)
        pe.register_app_token(str(db), state.token)
        st_a = pe.Store(str(db))
        pre_ok, _ = st_a._nc_confirm(eid)
        st_b = pe.Store(str(db))
        rb = st_b.promote_candidate(did, user_confirm_event_id=eid)
        ra = st_a.promote_candidate(did, user_confirm_event_id=eid)
        cons = _consumed_count(st, eid)
        nodes_after = int(st.conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0])
        ok_pre = (pre_ok is True and isinstance(rb, dict) and rb.get("ok") is True
                  and isinstance(ra, dict) and ra.get("ok") is False
                  and cons == 1 and nodes_after == 1)
        st_a.close()
        st_b.close()
    finally:
        st.close()

    db2, state2, st2, did2, eid2 = _candidate_and_confirm("f06race")
    token2 = state2.token
    st2.close()
    results, alive = _race_promote(db2, token2, did2, eid2)
    chk = pe.Store(str(db2))
    try:
        ok_true = sum(1 for r in results if isinstance(r, dict) and r.get("ok") is True)
        cons2 = _consumed_count(chk, eid2)
        nodes2 = int(chk.conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0])
        integ = str(chk.conn.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        chk.close()
    ok_race = (ok_true == 1 and cons2 == 1 and nodes2 == 1 and integ == "ok"
               and not any(alive))
    ok = ok_order and ok_pre and ok_race
    return check(name, ok, "顺序=%s 预检后被拒=%s 并发恰一=%s(ok_true=%d consumed=%d nodes=%d integrity=%s)"
                 % (det_order, ok_pre, ok_race, ok_true, cons2, nodes2, integ))


def f_07_boundary():
    name = "F-07 6B 边界：默认库 SHA256/字节不变、四开关出厂默认关、不改 schema"
    h = hashlib.sha256(DEFAULT_DB.read_bytes()).hexdigest() if DEFAULT_DB.exists() else "MISSING"
    size = DEFAULT_DB.stat().st_size if DEFAULT_DB.exists() else -1
    ok_db = (h == DEFAULT_SHA and size == DEFAULT_SIZE)
    from switch_gate import switch_on
    st = fresh("f07")
    try:
        offs = [getattr(st, "get_param")(k) for k in ("path_reuse_enabled", "node_creation_enabled",
                                                      "path_compress_enabled", "attribution_shadow")]
        ok_off = all(switch_on(v) is False for v in offs)
    finally:
        st.close()
    ok_schema = (pe.SCHEMA_VERSION == 13)
    ok = ok_db and ok_off and ok_schema
    return check(name, ok, "默认库sha=%s size=%d 默认参数=%s schema=%s"
                 % (h[:12] + "..." + h[-6:], size, offs, pe.SCHEMA_VERSION))


CHECKS = [
    ("F-01", f_01_show_only),
    ("F-02", f_02_zero_side_effect),
    ("F-03", f_03_no_macro_consumer),
    ("F-04", f_04_off_is_blocked),
    ("F-05", f_05_refusal_surface),
    ("F-06", f_06_consumer_tx),
    ("F-07", f_07_boundary),
]


def main():
    global TMP
    TMP = tempfile.mkdtemp(prefix="compress_boundary_")
    try:
        for nm, fn in CHECKS:
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                check(nm, False, "异常：%s: %s" % (type(exc).__name__, str(exc)[:160]))
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    n_pass = sum(1 for x in LINES if x.startswith("PASS "))
    n_fail = len(LINES) - n_pass
    verdict = "PASS" if (n_fail == 0 and len(LINES) == len(CHECKS)) else "FAIL"
    print("合计: 共 %d 项 / 通过 %d / 失败 %d / 期望 %d → %s"
          % (len(LINES), n_pass, n_fail, len(CHECKS), verdict))
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
