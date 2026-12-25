# -*- coding: utf-8 -*-
"""F2-ROUTE-04 任务指纹与路径复用（route_reuse_v1）契约红测：A1–A3 护栏 + R1–R17 + D4A-1~4 共 26 项。

红基线 e711a1a：Store 无 set_path_reuse / create_task_fingerprint / find_similar_paths / plan_replay，
模块无 SPEC_VERSION / ROUTE_REUSE_WEAK_FLOOR / READ_ONLY_ACTIONS_V1 / REUSE_KINDS 等常量，
SCHEMA_VERSION 仍 12 且 task_cards 无 fingerprint 列。失败必须来自缺接口 / 缺 schema13 / 缺开关与规则，
不能是导入或路径错。契约依据：规格_F2-ROUTE-04_20261224.md §4/§5。全部在临时库上跑，不碰默认库。
"""
from __future__ import annotations

import glob
import hashlib
import inspect
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import unicodedata
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import pheromone_engine as pe  # noqa: E402

TMP = ""
LINES = []
BUSINESS_TABLES = ("nodes", "runs", "run_steps", "drafts", "task_cards",
                   "task_card_runs", "attribution_ledger", "params")
IFACES = ("set_path_reuse", "create_task_fingerprint", "find_similar_paths", "plan_replay")
REUSE_KINDS = ("route_reuse_switch", "route_reuse_blocked", "route_reuse_candidate_listed",
               "route_reuse_refused", "route_reuse_no_hit", "route_reuse_replay_planned")
SPEC_VERSION = "route_reuse_v1"
GOLDEN_ROUTE_SHA = "3601e3d893a1d478f53a55d10a848e63d5e9962b491ad1fbf3df214da1fc896f"
GOLDEN_FIXTURE = (
    ("下载安装包并校验", "下载 软件 安装包 校验 安装"),
    ("整理归档资料目录", "整理 资料 目录 归档 文件"),
    ("剪辑并导出短视频", "剪辑 视频 导出 成片 字幕"),
)
GOLDEN_QUERY = "下载一个软件安装包并校验安装"
GOAL = "下载一个安装包"
BASE = {
    "objects": [{"type": "file", "name": "安装包"}],
    "env": {"os": "windows", "cwd": "d:/work", "runtime": "python", "network": "on"},
    "preconditions": [{"key": "disk", "kind": "must", "value": "free"}],
    "redlines": [{"key": "source", "kind": "must_not", "text": "非官网"}],
    "inputs": ["url"],
    "outputs": ["文件"],
}


def check(name, cond, detail=""):
    line = ("PASS " if cond else "FAIL ") + name + ("  | " + str(detail) if detail else "")
    print(line)
    LINES.append(line)
    return bool(cond)


def norm(text):
    s = unicodedata.normalize("NFKC", str(text)).strip()
    return re.sub(r"\s+", " ", s).lower()


def fp_kw(**over):
    kw = dict(BASE)
    kw.update(over)
    return kw


def fresh(sub):
    return pe.Store(os.path.join(TMP, sub + ".db"))


def fn_of(st, name):
    f = getattr(st, name, None)
    return f if callable(f) else None


def call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        return {"_exc": type(exc).__name__, "_msg": str(exc)[:200]}


def is_exc(result, etype=None):
    if not isinstance(result, dict) or "_exc" not in result:
        return False
    return etype is None or result["_exc"] == etype


def missing_ifaces(st, names=IFACES):
    return [n for n in names if fn_of(st, n) is None]


def switch_on(st):
    f = fn_of(st, "set_path_reuse")
    if f is None:
        return False, "缺接口 set_path_reuse"
    r = call(f, True)
    if not isinstance(r, dict) or r.get("ok") is not True:
        return False, "set_path_reuse(True) 未成功: %r" % (r,)
    return True, ""


def make_fp(st, goal=GOAL, **over):
    f = fn_of(st, "create_task_fingerprint")
    if f is None:
        return None, "缺接口 create_task_fingerprint"
    r = call(f, goal, **fp_kw(**over))
    if not isinstance(r, dict) or r.get("ok") is not True:
        return None, "create_task_fingerprint 未成功: %r" % (r,)
    if not isinstance(r.get("task_card_id"), int) or not isinstance(r.get("fp_sha"), str):
        return None, "返回缺 task_card_id/fp_sha: %r" % (r,)
    return r, ""


def table_hash(st, table):
    try:
        rows = st.conn.execute("SELECT * FROM %s ORDER BY rowid" % table).fetchall()
    except sqlite3.Error:
        return "NO_TABLE"
    h = hashlib.sha256()
    for r in rows:
        d = {k: r[k] for k in r.keys()}
        h.update(json.dumps(d, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def business_hashes(st):
    return {t: table_hash(st, t) for t in BUSINESS_TABLES}


def max_event_id(st):
    return int(st.conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0])


def ev_rows(st, prefix="route_reuse_"):
    return [dict(r) for r in st.conn.execute(
        "SELECT * FROM events WHERE kind LIKE ? ORDER BY id", (prefix + "%",)).fetchall()]


def ev_since(st, after_id, prefix="route_reuse_"):
    return [dict(r) for r in st.conn.execute(
        "SELECT * FROM events WHERE kind LIKE ? AND id > ? ORDER BY id",
        (prefix + "%", after_id)).fetchall()]


def parse_detail(row):
    try:
        d = json.loads(row.get("detail") or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def detail_has_reason(det, reason):
    if det.get("reason") == reason:
        return True
    if isinstance(det.get("reasons"), (list, tuple)) and reason in det["reasons"]:
        return True
    return reason in json.dumps(det, ensure_ascii=False)


def mark_governed(st, nid):
    st.conn.execute(
        "INSERT INTO drafts(title, trigger, body, tool, origin, status, action,"
        " node_id, created_at, decided_at) VALUES (?, ?, '', '', 'fixture',"
        " 'approved', 'promote', ?, 0.0, 0.0)",
        ("执行步骤节点", "执行 步骤 节点", nid))
    st.conn.commit()
    return nid


def add_history(st, card_id, tools=("read",), validations=None, outcome="success",
                verified_by="user", query=GOAL):
    nid = mark_governed(st, st.add_node("执行步骤节点", "执行 步骤 节点"))
    run_id = st.log_run(query, [nid], [0.9], 1, 0.0, False)
    if validations is None:
        validations = ["success"] * max(1, len(tools) if tools is not None else 1)
    for i, val in enumerate(validations, 1):
        tids = []
        if tools is not None and i - 1 < len(tools) and tools[i - 1]:
            cid = st.log_tool_call(run_id, nid, tools[i - 1], True, "fixture", "pending")
            tids = [cid]
        extra = {"error": "fixture failed"} if val in ("failed", "partial") else {}
        st.add_run_step(run_id, i, node_ids=[nid], tool_call_ids=tids, validation=val, **extra)
    if outcome:
        st.set_run_outcome(run_id, outcome, verified_by)
    st.link_task_card_run(card_id, run_id)
    return run_id, nid


def cand0(result):
    cands = (result.get("candidates") if isinstance(result, dict) else None) or []
    return (cands[0] if cands else {}), cands


def c_a1_interfaces():
    st = fresh("a1")
    try:
        miss = missing_ifaces(st)
        return check("A1 四个新公开接口齐全", not miss, ("缺接口: %s" % miss) if miss else "4/4 存在")
    finally:
        st.close()


def c_a2_signatures():
    st = fresh("a2")
    try:
        miss = missing_ifaces(st)
        if miss:
            return check("A2 四个接口签名与规格 4.2 一致", False, "缺接口: %s" % miss)
        got = {}
        for n in IFACES:
            sig = inspect.signature(getattr(st, n))
            got[n] = [(p.name, p.kind.name) for p in sig.parameters.values() if p.name != "self"]
        want = {
            "set_path_reuse": [("enabled", "POSITIONAL_OR_KEYWORD")],
            "create_task_fingerprint": [(x, "POSITIONAL_OR_KEYWORD") for x in (
                "goal", "objects", "env", "preconditions", "redlines", "inputs", "outputs", "traits")],
            "find_similar_paths": [(x, "KEYWORD_ONLY") for x in ("task_card_id", "fp_sha", "limit")],
            "plan_replay": [("source_run_id", "POSITIONAL_OR_KEYWORD"),
                            ("task_card_id", "POSITIONAL_OR_KEYWORD")],
        }
        bad = [n for n in IFACES if got[n] != want[n]]
        return check("A2 四个接口签名与规格 4.2 一致", not bad,
                     ("不一致: %s" % {n: got[n] for n in bad}) if bad else "4/4 一致")
    finally:
        st.close()


def c_a3_constants_and_scopes():
    st = fresh("a3")
    try:
        names = ("SPEC_VERSION", "ROUTE_REUSE_WEAK_FLOOR", "ROUTE_REUSE_TEXT_HINT_KEY",
                 "ROUTE_REUSE_SWITCH_KEY", "REUSE_KINDS", "READ_ONLY_ACTIONS_V1")
        miss = [n for n in names if not hasattr(pe, n)]
        if miss:
            return check("A3 常量/阈值/SCOPES/DEFAULT_PARAMS 不动", False, "缺常量: %s" % miss)
        probs = []
        if pe.SPEC_VERSION != SPEC_VERSION:
            probs.append("SPEC_VERSION=%r" % (pe.SPEC_VERSION,))
        if abs(float(pe.ROUTE_REUSE_WEAK_FLOOR) - 0.30) > 1e-12:
            probs.append("WEAK_FLOOR=%r" % (pe.ROUTE_REUSE_WEAK_FLOOR,))
        if pe.ROUTE_REUSE_TEXT_HINT_KEY != "merge_threshold":
            probs.append("HINT_KEY=%r" % (pe.ROUTE_REUSE_TEXT_HINT_KEY,))
        if pe.ROUTE_REUSE_SWITCH_KEY != "path_reuse_enabled":
            probs.append("SWITCH_KEY=%r" % (pe.ROUTE_REUSE_SWITCH_KEY,))
        if tuple(pe.REUSE_KINDS) != REUSE_KINDS:
            probs.append("REUSE_KINDS=%r" % (pe.REUSE_KINDS,))
        if pe.READ_ONLY_ACTIONS_V1 != frozenset():
            probs.append("READ_ONLY_ACTIONS_V1=%r" % (pe.READ_ONLY_ACTIONS_V1,))
        if "path_reuse_enabled" in pe.DEFAULT_PARAMS:
            probs.append("path_reuse_enabled 进了 DEFAULT_PARAMS")
        if len(pe.DEFAULT_PARAMS) != 25:
            probs.append("DEFAULT_PARAMS=%d项" % len(pe.DEFAULT_PARAMS))
        if len(pe.SCOPES) != 10:
            probs.append("SCOPES=%d项" % len(pe.SCOPES))
        if any(str(s).startswith("route_reuse_") for s in pe.SCOPES):
            probs.append("SCOPES 含 route_reuse_*")
        return check("A3 常量/阈值/SCOPES/DEFAULT_PARAMS 不动", not probs,
                     "; ".join(probs) if probs else "全符")
    finally:
        st.close()


def c_r6_route_off_unchanged():
    name = "R6 开关默认关:route() 与 e711a1a 金标准逐项一致且无复用事件"
    st = fresh("r6")
    try:
        if "path_reuse_enabled" in pe.DEFAULT_PARAMS:
            return check(name, False, "默认参数含开关")
        for title, trig in GOLDEN_FIXTURE:
            st.add_node(title, trig)
        row_param = st.conn.execute("SELECT v FROM params WHERE k='path_reuse_enabled'").fetchone()
        eng = pe.Engine(st, seed=7)
        res = eng.route(GOLDEN_QUERY, ant_shuffle_seed=11)
        row = st.conn.execute("SELECT path, scores, evidence FROM runs WHERE id=?", (res.run_id,)).fetchone()
        payload = json.dumps([json.loads(row["path"]), json.loads(row["scores"]), json.loads(row["evidence"])],
                             ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        sha = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        n_ev = len(ev_rows(st))
        ok = sha == GOLDEN_ROUTE_SHA and n_ev == 0 and row_param is None
        return check(name, ok, "route_sha=%s 事件=%d params行=%s" % (sha[:16], n_ev, row_param))
    finally:
        st.close()


def c_r7_disabled_reject():
    name = "R7 关时三接口返 route_reuse_disabled 且 8 表哈希不变"
    st = fresh("r7")
    try:
        miss = missing_ifaces(st, ("create_task_fingerprint", "find_similar_paths", "plan_replay"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        h0 = business_hashes(st)
        e0 = max_event_id(st)
        r1 = call(st.create_task_fingerprint, GOAL, **BASE)
        r2 = call(st.find_similar_paths, task_card_id=1)
        r3 = call(st.plan_replay, 1, 1)
        rows = ev_since(st, e0)
        h1 = business_hashes(st)
        reasons = [r.get("reason") if isinstance(r, dict) else None for r in (r1, r2, r3)]
        oks = [r.get("ok") if isinstance(r, dict) else None for r in (r1, r2, r3)]
        kinds = [x["kind"] for x in rows]
        impl = all(x["scope"] == "shadow" and float(x["weight"] or 0) == 0.0
                   and x["run_id"] is None and x["node_id"] is None for x in rows)
        ok = (oks == [False, False, False] and reasons == ["route_reuse_disabled"] * 3
              and len(rows) == 3 and kinds.count("route_reuse_blocked") == 3 and impl and h0 == h1)
        return check(name, ok, "ok=%s reasons=%s kinds=%s shadow=%s hash_eq=%s"
                     % (oks, reasons, kinds, impl, h0 == h1))
    finally:
        st.close()


def c_r8_switch_toggle():
    name = "R8 开/关切换可翻回:非法值拒、开关事件合规、关后 route() 回原样"
    st = fresh("r8")
    try:
        if fn_of(st, "set_path_reuse") is None:
            return check(name, False, "缺接口 set_path_reuse")
        bads = [is_exc(call(st.set_path_reuse, v), "ValueError") for v in (1, 0, "true", None)]
        e0 = max_event_id(st)
        r_on = call(st.set_path_reuse, True)
        row_on = st.conn.execute("SELECT v FROM params WHERE k='path_reuse_enabled'").fetchone()
        ev_on = ev_since(st, e0)
        e1 = max_event_id(st)
        r_off = call(st.set_path_reuse, False)
        row_off = st.conn.execute("SELECT v FROM params WHERE k='path_reuse_enabled'").fetchone()
        ev_off = ev_since(st, e1)
        for title, trig in GOLDEN_FIXTURE:
            st.add_node(title, trig)
        eng = pe.Engine(st, seed=7)
        res = eng.route(GOLDEN_QUERY, ant_shuffle_seed=11)
        row = st.conn.execute("SELECT path, scores, evidence FROM runs WHERE id=?", (res.run_id,)).fetchone()
        payload = json.dumps([json.loads(row["path"]), json.loads(row["scores"]), json.loads(row["evidence"])],
                             ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        sha = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        on_ok = (isinstance(r_on, dict) and r_on.get("ok") is True and r_on.get("enabled") is True
                 and r_on.get("spec_version") == SPEC_VERSION and row_on is not None
                 and abs(float(row_on[0]) - 1.0) < 1e-12 and len(ev_on) == 1
                 and ev_on[0]["kind"] == "route_reuse_switch"
                 and parse_detail(ev_on[0]).get("enabled") is True)
        off_ok = (isinstance(r_off, dict) and r_off.get("ok") is True and r_off.get("enabled") is False
                  and r_off.get("spec_version") == SPEC_VERSION and row_off is not None
                  and abs(float(row_off[0])) < 1e-12 and len(ev_off) == 1
                  and ev_off[0]["kind"] == "route_reuse_switch"
                  and parse_detail(ev_off[0]).get("enabled") is False)
        ok = all(bads) and on_ok and off_ok and sha == GOLDEN_ROUTE_SHA
        return check(name, ok, "非法值拒=%s on=%s off=%s route_sha=%s" % (bads, on_ok, off_ok, sha[:16]))
    finally:
        st.close()


def c_r10_fp_validate_determinism():
    name = "R10 指纹校验(kind缺/非法→ValueError)与规范化确定性(同义变体同sha,kind变则变)"
    st = fresh("r10")
    try:
        miss = missing_ifaces(st, ("set_path_reuse", "create_task_fingerprint"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        ok_sw, msg = switch_on(st)
        if not ok_sw:
            return check(name, False, msg)
        bads = [
            is_exc(call(st.create_task_fingerprint, GOAL,
                        **fp_kw(preconditions=[{"key": "disk", "value": "free"}])), "ValueError"),
            is_exc(call(st.create_task_fingerprint, GOAL,
                        **fp_kw(preconditions=[{"key": "disk", "kind": "maybe", "value": "free"}])), "ValueError"),
            is_exc(call(st.create_task_fingerprint, "   ", **fp_kw()), "ValueError"),
            is_exc(call(st.create_task_fingerprint, GOAL,
                        **fp_kw(redlines=[{"key": "source", "kind": "must_not"}])), "ValueError"),
        ]
        e0 = max_event_id(st)
        r1 = call(st.create_task_fingerprint, "下载  安装包",
                  objects=[{"type": "FILE", "name": " 安装包 "}],
                  env={"os": " Windows ", "cwd": "D:/Work", "runtime": "PYTHON", "network": "on"},
                  preconditions=[{"key": "disk", "kind": "must", "value": "free"}],
                  redlines=[{"kind": "must_not", "key": "source", "text": "非官网"}],
                  inputs=["URL"], outputs=[" 文件 "], traits=None)
        r2 = call(st.create_task_fingerprint, "  下载 安装包 ",
                  objects=[{"name": "安装包", "type": "file"}],
                  env={"network": "on", "runtime": "python", "cwd": "d:/work", "os": "windows"},
                  preconditions=[{"value": "free", "kind": "must", "key": "disk"}],
                  redlines=[{"text": "非官网", "key": "source", "kind": "must_not"}],
                  inputs=["url"], outputs=["文件"], traits=["不同标签"])
        r3 = call(st.create_task_fingerprint, "下载  安装包",
                  **fp_kw(preconditions=[{"key": "disk", "kind": "must_not", "value": "free"}]))
        ok1 = isinstance(r1, dict) and r1.get("ok") is True
        ok2 = isinstance(r2, dict) and r2.get("ok") is True
        ok3 = isinstance(r3, dict) and r3.get("ok") is True
        sha1 = r1.get("fp_sha") if ok1 else None
        sha2 = r2.get("fp_sha") if ok2 else None
        sha3 = r3.get("fp_sha") if ok3 else None
        hex_ok = isinstance(sha1, str) and re.fullmatch(r"[0-9a-f]{64}", sha1 or "") is not None
        same = ok1 and ok2 and sha1 == sha2
        diff = same and ok3 and sha3 != sha1
        ev_ok = len(ev_since(st, e0)) == 0
        ver_ok = ok1 and r1.get("spec_version") == SPEC_VERSION
        ok = all(bads) and same and diff and hex_ok and ev_ok and ver_ok
        return check(name, ok, "非法拒=%s same=%s kind变sha变=%s hex=%s 成功不写事件=%s ver=%s"
                     % (bads, same, diff, hex_ok, ev_ok, ver_ok))
    finally:
        st.close()


def c_r14_traits_not_in_sha():
    name = "R14 traits 不进 fp_sha:只改 traits → fp_sha 不变、exact 判定不变"
    st = fresh("r14")
    try:
        miss = missing_ifaces(st, ("set_path_reuse", "create_task_fingerprint", "find_similar_paths"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        ok_sw, msg = switch_on(st)
        if not ok_sw:
            return check(name, False, msg)
        a, msg = make_fp(st, GOAL, traits=["下载"])
        if a is None:
            return check(name, False, msg)
        b, msg = make_fp(st, GOAL, traits=["下载", "另一个标签"])
        if b is None:
            return check(name, False, msg)
        run_id, _ = add_history(st, a["task_card_id"], tools=("read",))
        r = call(st.find_similar_paths, task_card_id=b["task_card_id"])
        c0, cands = cand0(r)
        ok = (a["fp_sha"] == b["fp_sha"] and len(cands) == 1
              and c0.get("level") == "exact" and isinstance(c0.get("score"), (int, float))
              and abs(float(c0["score"]) - 1.0) < 1e-9 and c0.get("run_id") == run_id)
        return check(name, ok, "sha_eq=%s cands=%d level=%s score=%s"
                     % (a["fp_sha"] == b["fp_sha"], len(cands), c0.get("level"), c0.get("score")))
    finally:
        st.close()


def c_r15_task_card_consistency():
    name = "R15 fingerprint 与 task_cards 同事务一致且读判定只读 fingerprint 列"
    st = fresh("r15")
    try:
        miss = missing_ifaces(st, ("set_path_reuse", "create_task_fingerprint", "find_similar_paths"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        cols = {r["name"] for r in st.conn.execute("PRAGMA table_info(task_cards)").fetchall()}
        if "fingerprint" not in cols:
            return check(name, False, "task_cards 缺 fingerprint 列(schema 未升 13)")
        ok_sw, msg = switch_on(st)
        if not ok_sw:
            return check(name, False, msg)
        over = dict(objects=[{"type": "FILE", "name": " 安装包 "}],
                    env={"os": " Windows ", "cwd": "D:/Work", "runtime": "Python", "network": "ON"},
                    preconditions=[{"key": "disk", "kind": "must", "value": "free"}],
                    redlines=[{"key": "source", "kind": "must_not", "text": " 非官网  下载 "}],
                    inputs=["URL"], outputs=["文件"], traits=["下载", "校验"])
        r = call(st.create_task_fingerprint, "  下载  安装包 ", **fp_kw(**over))
        if not isinstance(r, dict) or r.get("ok") is not True:
            return check(name, False, "create_task_fingerprint 未成功: %r" % (r,))
        cid, fp_sha = r["task_card_id"], r["fp_sha"]
        row = st.get_task_card(cid) or {}
        fp_raw = row.get("fingerprint")
        if not fp_raw:
            return check(name, False, "task_cards.fingerprint 为空")
        fp = json.loads(fp_raw)
        canon = json.dumps(fp, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        sha_calc = hashlib.sha256(canon.encode("utf-8")).hexdigest()
        sha_raw = hashlib.sha256(fp_raw.encode("utf-8")).hexdigest()
        fp_keys = {"v", "goal", "objects", "env", "preconditions", "redlines", "inputs", "outputs"}
        reds = json.loads(row.get("redlines") or "[]")
        traits = json.loads(row.get("traits") or "[]")
        base_ok = (sha_calc == fp_sha and sha_raw == fp_sha and set(fp.keys()) == fp_keys
                   and fp.get("v") == 1 and fp.get("goal") == "下载 安装包"
                   and norm(row.get("goal") or "") == fp.get("goal")
                   and reds == ["非官网 下载"] and traits == ["下载", "校验"]
                   and bool(fp.get("redlines")) and fp["redlines"][0].get("key") == "source")
        s, msg = make_fp(st, "  下载  安装包 ", **over)
        if s is None:
            return check(name, False, msg)
        add_history(st, s["task_card_id"], tools=("read",))
        st.conn.execute("UPDATE task_cards SET goal=?, redlines=? WHERE id=?",
                        ("完全不同的目标", '["别的底线"]', s["task_card_id"]))
        st.conn.commit()
        rr = call(st.find_similar_paths, task_card_id=cid)
        c0, cands = cand0(rr)
        read_ok = len(cands) == 1 and c0.get("level") == "exact"
        return check(name, base_ok and read_ok,
                     "sha_eq=%s keys=%s goal=%r reds=%r traits=%r 篡改旧列后level=%s"
                     % (sha_calc == fp_sha, set(fp.keys()) == fp_keys, row.get("goal"),
                        reds, traits, c0.get("level")))
    finally:
        st.close()


def c_r16_rollback():
    name = "R16 一致性失败整体回滚:ValueError 不落卡、旧 fingerprint IS NULL 行不动"
    st = fresh("r16")
    try:
        miss = missing_ifaces(st, ("set_path_reuse", "create_task_fingerprint"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        legacy_id = st.create_task_card("旧卡", redlines=["旧底线"])
        legacy_before = st.get_task_card(legacy_id)
        ok_sw, msg = switch_on(st)
        if not ok_sw:
            return check(name, False, msg)
        n0 = st.conn.execute("SELECT COUNT(*) FROM task_cards").fetchone()[0]
        fails = [
            call(st.create_task_fingerprint, GOAL,
                 **fp_kw(preconditions=[{"key": "disk", "value": "free"}])),
            call(st.create_task_fingerprint, GOAL,
                 **fp_kw(preconditions=[{"key": "disk", "kind": "maybe", "value": "free"}])),
            call(st.create_task_fingerprint, "   ", **fp_kw()),
            call(st.create_task_fingerprint, GOAL,
                 **fp_kw(redlines=[{"key": "source", "kind": "must_not"}])),
        ]
        n1 = st.conn.execute("SELECT COUNT(*) FROM task_cards").fetchone()[0]
        legacy_after = st.get_task_card(legacy_id) or {}
        legacy_ok = legacy_after == legacy_before and legacy_after.get("fingerprint") is None
        ok = all(is_exc(x, "ValueError") for x in fails) and n0 == n1 and legacy_ok
        return check(name, ok, "异常=%s rows %d->%d legacy_ok=%s"
                     % ([x.get("_exc") if isinstance(x, dict) else None for x in fails],
                        n0, n1, legacy_ok))
    finally:
        st.close()


def c_r11_schema_migration():
    name = "R11 schema v12→v13 迁移:备份 .bak-v12-*、旧行不变+fingerprint NULL、幂等、integrity ok、v14/半升级拒开"
    if int(getattr(pe, "SCHEMA_VERSION", 0)) != 13:
        return check(name, False, "SCHEMA_VERSION=%s，应为 13" % getattr(pe, "SCHEMA_VERSION", "缺"))
    sub = os.path.join(TMP, "mig")
    os.makedirs(sub, exist_ok=True)
    p = os.path.join(sub, "pheromone.db")
    st = pe.Store(p)
    cols = {r["name"] for r in st.conn.execute("PRAGMA table_info(task_cards)").fetchall()}
    if "fingerprint" not in cols:
        st.close()
        return check(name, False, "新库 task_cards 缺 fingerprint 列")
    cid = st.create_task_card("旧卡目标", redlines=["旧底线"], traits=["旧标签"])
    nid = st.add_node("迁移节点", "迁移 触发")
    rid = st.log_run("迁移查询", [nid], [0.5], 1, 0.0, False)
    st.add_run_step(rid, 1, node_ids=[nid], validation="success")
    old_row = st.get_task_card(cid)
    st.close()
    c = sqlite3.connect(p)
    c.execute("ALTER TABLE task_cards DROP COLUMN fingerprint")
    c.execute("PRAGMA user_version=12")
    c.commit()
    c.close()
    st2 = pe.Store(p)
    ver1 = st2.schema_version()
    integ1 = st2.integrity_check()
    row_after = st2.get_task_card(cid)
    st2.close()
    baks1 = sorted(glob.glob(p + ".bak-v12-*"))
    st3 = pe.Store(p)
    ver2 = st3.schema_version()
    st3.close()
    baks2 = sorted(glob.glob(p + ".bak-v12-*"))
    same_old = (bool(row_after) and all(row_after.get(k) == v for k, v in old_row.items())
                and row_after.get("fingerprint") is None)
    bak_name_ok = (len(baks1) == 1
                   and re.fullmatch(r".*\.bak-v12-\d{8}-\d{6}-\d{6}", os.path.basename(baks1[0])) is not None)
    c = sqlite3.connect(p)
    c.execute("PRAGMA user_version=14")
    c.commit()
    c.close()
    future_rejected = False
    try:
        pe.Store(p).close()
    except Exception:
        future_rejected = True
    c = sqlite3.connect(p)
    c.execute("PRAGMA user_version=13")
    c.execute("ALTER TABLE task_cards DROP COLUMN fingerprint")
    c.commit()
    c.close()
    half_rejected = False
    try:
        pe.Store(p).close()
    except Exception:
        half_rejected = True
    ok = (ver1 == 13 and ver2 == 13 and integ1 == "ok" and same_old and bak_name_ok
          and len(baks2) == 1 and future_rejected and half_rejected)
    return check(name, ok, "ver=%s,%s integ=%s 旧行不变=%s 备份=%s 二次=%d v14拒=%s 半升级拒=%s"
                 % (ver1, ver2, integ1, same_old, [os.path.basename(x) for x in baks1],
                    len(baks2), future_rejected, half_rejected))


def c_r1_objects_mismatch():
    name = "R1 对象错配:objects 不重合 → 不进候选、fallback=route、写 route_reuse_no_hit"
    st = fresh("r1")
    try:
        miss = missing_ifaces(st, ("set_path_reuse", "create_task_fingerprint", "find_similar_paths"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        ok_sw, msg = switch_on(st)
        if not ok_sw:
            return check(name, False, msg)
        src, msg = make_fp(st, GOAL, objects=[{"type": "file", "name": "视频素材"}])
        if src is None:
            return check(name, False, msg)
        add_history(st, src["task_card_id"], tools=("read",))
        q, msg = make_fp(st, GOAL)
        if q is None:
            return check(name, False, msg)
        h0 = business_hashes(st)
        e0 = max_event_id(st)
        r = call(st.find_similar_paths, task_card_id=q["task_card_id"])
        rows = ev_since(st, e0)
        h1 = business_hashes(st)
        cands = (r.get("candidates") if isinstance(r, dict) else None) or []
        ok = (cands == [] and r.get("fallback") == "route" and len(rows) == 1
              and rows[0]["kind"] == "route_reuse_no_hit" and h0 == h1)
        return check(name, ok, "cands=%d fallback=%s ev=%s hash_eq=%s"
                     % (len(cands), r.get("fallback") if isinstance(r, dict) else r,
                        [x["kind"] for x in rows], h0 == h1))
    finally:
        st.close()


def c_r2_cross_env():
    name = "R2 跨环境:env.os 不同 → 最高 structural 且 need_confirm=true、diff.env=changed"
    st = fresh("r2")
    try:
        miss = missing_ifaces(st, ("set_path_reuse", "create_task_fingerprint", "find_similar_paths"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        ok_sw, msg = switch_on(st)
        if not ok_sw:
            return check(name, False, msg)
        src, msg = make_fp(st, GOAL, env={"os": "linux", "cwd": "d:/work", "runtime": "python", "network": "on"})
        if src is None:
            return check(name, False, msg)
        add_history(st, src["task_card_id"], tools=("read",))
        q, msg = make_fp(st, GOAL)
        if q is None:
            return check(name, False, msg)
        r = call(st.find_similar_paths, task_card_id=q["task_card_id"])
        c0, cands = cand0(r)
        ok = (len(cands) == 1 and c0.get("level") == "structural"
              and c0.get("need_confirm") is True and (c0.get("diff") or {}).get("env") == "changed")
        return check(name, ok, "cands=%d level=%s need_confirm=%s diff.env=%s"
                     % (len(cands), c0.get("level"), c0.get("need_confirm"), (c0.get("diff") or {}).get("env")))
    finally:
        st.close()


def c_r3_missing_precondition():
    name = "R3 缺前提:一边缺 precondition key → need_confirm=true、不得 exact、记 precondition_mismatch"
    st = fresh("r3")
    try:
        miss = missing_ifaces(st, ("set_path_reuse", "create_task_fingerprint", "find_similar_paths"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        ok_sw, msg = switch_on(st)
        if not ok_sw:
            return check(name, False, msg)
        src, msg = make_fp(st, GOAL, preconditions=None)
        if src is None:
            return check(name, False, msg)
        add_history(st, src["task_card_id"], tools=("read",))
        q, msg = make_fp(st, GOAL)
        if q is None:
            return check(name, False, msg)
        r = call(st.find_similar_paths, task_card_id=q["task_card_id"])
        c0, cands = cand0(r)
        ckinds = [x.get("kind") for x in (c0.get("conflicts") or [])]
        ok = (len(cands) == 1 and c0.get("level") != "exact" and c0.get("need_confirm") is True
              and "precondition_mismatch" in ckinds)
        return check(name, ok, "cands=%d level=%s need_confirm=%s conflicts=%s"
                     % (len(cands), c0.get("level"), c0.get("need_confirm"), ckinds))
    finally:
        st.close()


def c_r4_redline_conflict():
    name = "R4 底线冲突:redlines 同 key 且 kind 相反 → refused redline_conflict、无候选、route_reuse_refused"
    st = fresh("r4")
    try:
        miss = missing_ifaces(st, ("set_path_reuse", "create_task_fingerprint", "find_similar_paths"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        ok_sw, msg = switch_on(st)
        if not ok_sw:
            return check(name, False, msg)
        src, msg = make_fp(st, GOAL, redlines=[{"key": "source", "kind": "must", "text": "官网下载"}])
        if src is None:
            return check(name, False, msg)
        run_id, _ = add_history(st, src["task_card_id"], tools=("read",))
        q, msg = make_fp(st, GOAL)
        if q is None:
            return check(name, False, msg)
        h0 = business_hashes(st)
        e0 = max_event_id(st)
        r = call(st.find_similar_paths, task_card_id=q["task_card_id"])
        rows = ev_since(st, e0)
        h1 = business_hashes(st)
        ref = (r.get("refused") if isinstance(r, dict) else None) or []
        cands = (r.get("candidates") if isinstance(r, dict) else None) or []
        hit = any(x.get("run_id") == run_id and x.get("reason") == "redline_conflict" for x in ref)
        ev_ok = (len(rows) == 1 and rows[0]["kind"] == "route_reuse_refused"
                 and detail_has_reason(parse_detail(rows[0]), "redline_conflict"))
        ok = hit and cands == [] and r.get("fallback") == "route" and ev_ok and h0 == h1
        return check(name, ok, "refused=%s cands=%d fallback=%s ev=%s hash_eq=%s"
                     % (ref, len(cands), r.get("fallback") if isinstance(r, dict) else r,
                        [x["kind"] for x in rows], h0 == h1))
    finally:
        st.close()


def c_r4b_precondition_conflict_vs_mismatch():
    name = "R4b 前提冲突:同 key 反 kind 硬拒 precondition_conflict;同 key 同 kind 值不同只 mismatch+封顶+需确认"
    st = fresh("r4ba")
    hard_ok = False
    try:
        miss = missing_ifaces(st, ("set_path_reuse", "create_task_fingerprint", "find_similar_paths"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        ok_sw, msg = switch_on(st)
        if not ok_sw:
            return check(name, False, msg)
        src, msg = make_fp(st, GOAL, preconditions=[{"key": "disk", "kind": "must_not", "value": "free"}])
        if src is None:
            return check(name, False, msg)
        run_a, _ = add_history(st, src["task_card_id"], tools=("read",))
        q, msg = make_fp(st, GOAL)
        if q is None:
            return check(name, False, msg)
        e0 = max_event_id(st)
        r = call(st.find_similar_paths, task_card_id=q["task_card_id"])
        rows = ev_since(st, e0)
        ref = (r.get("refused") if isinstance(r, dict) else None) or []
        cands = (r.get("candidates") if isinstance(r, dict) else None) or []
        hard_ok = (any(x.get("run_id") == run_a and x.get("reason") == "precondition_conflict" for x in ref)
                   and cands == [] and r.get("fallback") == "route"
                   and len(rows) == 1 and rows[0]["kind"] == "route_reuse_refused")
    finally:
        st.close()
    st2 = fresh("r4bb")
    try:
        ok_sw, msg = switch_on(st2)
        if not ok_sw:
            return check(name, False, msg)
        src, msg = make_fp(st2, GOAL, preconditions=[{"key": "disk", "kind": "must", "value": "20gb"}],
                           inputs=["url", "checksum"])
        if src is None:
            return check(name, False, msg)
        run_b, _ = add_history(st2, src["task_card_id"], tools=("read",))
        q, msg = make_fp(st2, GOAL)
        if q is None:
            return check(name, False, msg)
        r2 = call(st2.find_similar_paths, task_card_id=q["task_card_id"])
        c0, cands2 = cand0(r2)
        ck = [(x.get("kind"), x.get("key")) for x in (c0.get("conflicts") or [])]
        soft_ok = (len(cands2) == 1 and c0.get("run_id") == run_b and c0.get("level") == "structural"
                   and c0.get("need_confirm") is True and ("precondition_mismatch", "disk") in ck
                   and ((r2.get("refused") if isinstance(r2, dict) else None) or []) == [])
        return check(name, hard_ok and soft_ok, "hard=%s soft=%s level=%s need_confirm=%s conflicts=%s"
                     % (hard_ok, soft_ok, c0.get("level"), c0.get("need_confirm"), ck))
    finally:
        st2.close()


def c_r5_no_hit_fallback():
    name = "R5 无命中回退:空库 candidates=[]、fallback=route、仅 1 条 route_reuse_no_hit、8 表哈希不变"
    st = fresh("r5")
    try:
        miss = missing_ifaces(st, ("set_path_reuse", "create_task_fingerprint", "find_similar_paths"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        ok_sw, msg = switch_on(st)
        if not ok_sw:
            return check(name, False, msg)
        q, msg = make_fp(st, GOAL)
        if q is None:
            return check(name, False, msg)
        h0 = business_hashes(st)
        e0 = max_event_id(st)
        r = call(st.find_similar_paths, task_card_id=q["task_card_id"])
        rows = ev_since(st, e0)
        h1 = business_hashes(st)
        ev_ok = (len(rows) == 1 and rows[0]["kind"] == "route_reuse_no_hit"
                 and rows[0]["scope"] == "shadow" and float(rows[0]["weight"] or 0) == 0.0)
        ok = (isinstance(r, dict) and (r.get("candidates") or []) == [] and r.get("fallback") == "route"
              and r.get("spec_version") == SPEC_VERSION and ev_ok and h0 == h1)
        return check(name, ok, "cands=%s fallback=%s ev=%s hash_eq=%s"
                     % (r.get("candidates") if isinstance(r, dict) else r,
                        r.get("fallback") if isinstance(r, dict) else None,
                        [x["kind"] for x in rows], h0 == h1))
    finally:
        st.close()


def c_r8b_trace_invalid():
    name = "R8b 轨迹无效:全 failed 步配 success → trace_contradiction 拒候选留 refused;无 steps → trace_missing 不进候选"
    st = fresh("r8b")
    contrad_ok = False
    try:
        miss = missing_ifaces(st, ("set_path_reuse", "create_task_fingerprint", "find_similar_paths"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        ok_sw, msg = switch_on(st)
        if not ok_sw:
            return check(name, False, msg)
        src, msg = make_fp(st, GOAL)
        if src is None:
            return check(name, False, msg)
        run_id, _ = add_history(st, src["task_card_id"], tools=("read",), validations=["failed"])
        q, msg = make_fp(st, GOAL)
        if q is None:
            return check(name, False, msg)
        e0 = max_event_id(st)
        r = call(st.find_similar_paths, task_card_id=q["task_card_id"])
        rows = ev_since(st, e0)
        ref = (r.get("refused") if isinstance(r, dict) else None) or []
        cands = (r.get("candidates") if isinstance(r, dict) else None) or []
        contrad_ok = (cands == []
                      and any(x.get("run_id") == run_id and x.get("reason") == "trace_contradiction" for x in ref)
                      and len(rows) == 1 and rows[0]["kind"] == "route_reuse_refused"
                      and detail_has_reason(parse_detail(rows[0]), "trace_contradiction"))
    finally:
        st.close()
    st2 = fresh("r8b2")
    try:
        ok_sw, msg = switch_on(st2)
        if not ok_sw:
            return check(name, False, msg)
        src, msg = make_fp(st2, GOAL)
        if src is None:
            return check(name, False, msg)
        nid = st2.add_node("空轨迹节点", "空 轨迹")
        run_m = st2.log_run(GOAL, [nid], [0.9], 1, 0.0, False)
        st2.conn.execute("UPDATE runs SET outcome='success', verified_by='user' WHERE id=?", (run_m,))
        st2.conn.commit()
        st2.link_task_card_run(src["task_card_id"], run_m)
        q2, msg = make_fp(st2, GOAL)
        if q2 is None:
            return check(name, False, msg)
        r2 = call(st2.find_similar_paths, task_card_id=q2["task_card_id"])
        cands2 = (r2.get("candidates") if isinstance(r2, dict) else None) or []
        missing_ok = len(cands2) == 0
        return check(name, contrad_ok and missing_ok,
                     "contrad=%s trace_missing 不进候选=%s" % (contrad_ok, missing_ok))
    finally:
        st2.close()


def c_r9_side_effect_default():
    name = "R9 side_effect 安全默认:READ_ONLY_ACTIONS_V1 空表、read/query/search_web/缺调用一律 need_confirm=true、executed=false"
    st = fresh("r9")
    try:
        miss = missing_ifaces(st, ("set_path_reuse", "create_task_fingerprint", "find_similar_paths", "plan_replay"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        if not hasattr(pe, "READ_ONLY_ACTIONS_V1"):
            return check(name, False, "缺常量 READ_ONLY_ACTIONS_V1")
        ok_sw, msg = switch_on(st)
        if not ok_sw:
            return check(name, False, msg)
        src, msg = make_fp(st, GOAL)
        if src is None:
            return check(name, False, msg)
        run_id, nid = add_history(st, src["task_card_id"], tools=("read", "query", "search_web", None),
                                  validations=["success"] * 4)
        q, msg = make_fp(st, GOAL)
        if q is None:
            return check(name, False, msg)
        r = call(st.plan_replay, run_id, q["task_card_id"])
        if not isinstance(r, dict) or r.get("ok") is not True or not isinstance(r.get("plan"), dict):
            return check(name, False, "plan_replay 未返回 plan: %r" % (str(r)[:200],))
        plan = r["plan"]
        steps = plan.get("steps") or []
        acts = [a for s in steps for a in (s.get("actions") or [])]
        all_need = all(a.get("need_confirm") is True for a in acts) and all(s.get("need_confirm") is True for s in steps)
        bad_dg = [a for a in acts if a.get("downgraded_from") is True]
        step_actions = [s.get("action") for s in steps]
        last_act = (steps[-1].get("actions") or [{}])[0] if steps else {}
        ok = (pe.READ_ONLY_ACTIONS_V1 == frozenset()
              and plan.get("executed") is False and plan.get("need_confirm") is True
              and len(steps) == 4 and len(acts) == 4 and all_need and not bad_dg
              and step_actions[:3] == ["read", "query", "search_web"] and step_actions[3] == "unknown"
              and last_act.get("tool") == "unknown")
        return check(name, ok, "空表=%s steps=%d acts=%d need=%s actions=%s last_tool=%s"
                     % (pe.READ_ONLY_ACTIONS_V1 == frozenset(), len(steps), len(acts), all_need,
                        step_actions, last_act.get("tool")))
    finally:
        st.close()


def c_r12_event_contract():
    name = "R12 事件口径:每次 find_similar_paths 恰好 1 条 shadow 事件三选一、6 kind 合规、SCOPES 仍 10 项"
    st = fresh("r12")
    try:
        miss = missing_ifaces(st, ("set_path_reuse", "create_task_fingerprint", "find_similar_paths"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        if not hasattr(pe, "REUSE_KINDS"):
            return check(name, False, "缺常量 REUSE_KINDS")
        ok_sw, msg = switch_on(st)
        if not ok_sw:
            return check(name, False, msg)
        scopes_ok = len(pe.SCOPES) == 10 and all(not str(s).startswith("route_reuse_") for s in pe.SCOPES)
        q, msg = make_fp(st, GOAL)
        if q is None:
            return check(name, False, msg)
        e0 = max_event_id(st)
        call(st.find_similar_paths, task_card_id=q["task_card_id"])
        ev1 = ev_since(st, e0)
        src, msg = make_fp(st, GOAL)
        if src is None:
            return check(name, False, msg)
        add_history(st, src["task_card_id"], tools=("read",))
        e1 = max_event_id(st)
        call(st.find_similar_paths, task_card_id=q["task_card_id"])
        ev2 = ev_since(st, e1)
        qc, msg = make_fp(st, GOAL, redlines=[{"key": "source", "kind": "must", "text": "官网"}])
        if qc is None:
            return check(name, False, msg)
        e2 = max_event_id(st)
        call(st.find_similar_paths, task_card_id=qc["task_card_id"])
        ev3 = ev_since(st, e2)
        all_rows = ev_rows(st)
        contract_bad = []
        for row in all_rows:
            det = parse_detail(row)
            if row["kind"] not in REUSE_KINDS:
                contract_bad.append((row["kind"], "kind"))
            if row["scope"] != "shadow":
                contract_bad.append((row["kind"], "scope=%s" % row["scope"]))
            if float(row["weight"] or 0) != 0.0:
                contract_bad.append((row["kind"], "weight=%s" % row["weight"]))
            if row["run_id"] is not None or row["node_id"] is not None:
                contract_bad.append((row["kind"], "run/node"))
            if row["kind"] == "route_reuse_switch":
                if det.get("v") != 1 or not isinstance(det.get("enabled"), bool):
                    contract_bad.append((row["kind"], "detail=%s" % (row["detail"] or "")[:60]))
            elif det.get("v") != 1 or det.get("spec_version") != SPEC_VERSION:
                contract_bad.append((row["kind"], "detail=%s" % (row["detail"] or "")[:60]))
        three_ok = (len(ev1) == 1 and ev1[0]["kind"] == "route_reuse_no_hit"
                    and len(ev2) == 1 and ev2[0]["kind"] == "route_reuse_candidate_listed"
                    and len(ev3) == 1 and ev3[0]["kind"] == "route_reuse_refused")
        ok = scopes_ok and three_ok and not contract_bad
        return check(name, ok, "scopes=%s three=%s bad=%s"
                     % (scopes_ok, [len(ev1), len(ev2), len(ev3)], contract_bad[:4]))
    finally:
        st.close()


def c_r13_plan_replay_isolation():
    name = "R13 plan_replay 隔离:executed=false、8 表哈希全等、只多 1 条 route_reuse_replay_planned、不合格 run 被拒"
    st = fresh("r13")
    try:
        miss = missing_ifaces(st, ("set_path_reuse", "create_task_fingerprint", "find_similar_paths", "plan_replay"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        ok_sw, msg = switch_on(st)
        if not ok_sw:
            return check(name, False, msg)
        src, msg = make_fp(st, GOAL)
        if src is None:
            return check(name, False, msg)
        run_id, nid = add_history(st, src["task_card_id"], tools=("read",))
        q, msg = make_fp(st, GOAL)
        if q is None:
            return check(name, False, msg)
        h0 = business_hashes(st)
        e0 = max_event_id(st)
        r = call(st.plan_replay, run_id, q["task_card_id"])
        h1 = business_hashes(st)
        evs = ev_since(st, e0)
        plan = r.get("plan") if isinstance(r, dict) else None
        steps = (plan or {}).get("steps") or []
        det = parse_detail(evs[0]) if evs else {}
        plan_ok = (isinstance(r, dict) and r.get("ok") is True and isinstance(plan, dict)
                   and plan.get("executed") is False and plan.get("level") == "exact"
                   and plan.get("source_run_id") == run_id and plan.get("task_card_id") == q["task_card_id"]
                   and plan.get("spec_version") == SPEC_VERSION and plan.get("need_confirm") is True
                   and len(steps) == 1 and steps[0].get("step_index") == 1
                   and steps[0].get("node_id") == nid and steps[0].get("action") == "read"
                   and steps[0].get("need_confirm") is True)
        ev_ok = (len(evs) == 1 and evs[0]["kind"] == "route_reuse_replay_planned"
                 and evs[0]["scope"] == "shadow" and det.get("steps") == len(steps)
                 and isinstance(det.get("need_confirm_count"), int))
        iso_ok = h0 == h1
        src2, msg = make_fp(st, GOAL)
        if src2 is None:
            return check(name, False, msg)
        run2, _ = add_history(st, src2["task_card_id"], tools=("read",), outcome="partial")
        h2 = business_hashes(st)
        e2 = max_event_id(st)
        r2 = call(st.plan_replay, run2, q["task_card_id"])
        h3 = business_hashes(st)
        evs2 = ev_since(st, e2)
        inelig_ok = (isinstance(r2, dict) and r2.get("ok") is False
                     and r2.get("reason") == "route_reuse_not_eligible"
                     and not r2.get("plan") and len(evs2) == 1
                     and evs2[0]["kind"] == "route_reuse_refused"
                     and detail_has_reason(parse_detail(evs2[0]), "route_reuse_not_eligible")
                     and h2 == h3)
        return check(name, plan_ok and ev_ok and iso_ok and inelig_ok,
                     "plan=%s ev=%s iso=%s 不合格被拒=%s" % (plan_ok, ev_ok, iso_ok, inelig_ok))
    finally:
        st.close()


def c_r17_plan_replay_target_validation():
    name = "R17 目标卡不合法必拒:不传/None→ValueError;缺卡/无指纹/坏指纹三种 reason 各 1 条 refused 无计划 8 表不变"
    st = fresh("r17")
    try:
        miss = missing_ifaces(st, ("set_path_reuse", "create_task_fingerprint", "plan_replay"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        cols = {r["name"] for r in st.conn.execute("PRAGMA table_info(task_cards)").fetchall()}
        if "fingerprint" not in cols:
            return check(name, False, "task_cards 缺 fingerprint 列(schema 未升 13)")
        ok_sw, msg = switch_on(st)
        if not ok_sw:
            return check(name, False, msg)
        src, msg = make_fp(st, GOAL)
        if src is None:
            return check(name, False, msg)
        run_id, _ = add_history(st, src["task_card_id"], tools=("read",))
        try:
            st.plan_replay(run_id)
            no_arg = False
        except (TypeError, ValueError):
            no_arg = True
        none_val = is_exc(call(st.plan_replay, run_id, None), "ValueError")
        legacy = st.create_task_card("旧卡没有指纹")
        bad = st.create_task_card("坏指纹卡")
        st.conn.execute("UPDATE task_cards SET fingerprint=? WHERE id=?", ("{not-json", bad))
        st.conn.commit()
        cases = [
            ("missing_target_task_card", 999999),
            ("missing_target_fingerprint", legacy),
            ("invalid_target_fingerprint", bad),
        ]
        res = []
        for expect, cid in cases:
            h0 = business_hashes(st)
            e0 = max_event_id(st)
            r = call(st.plan_replay, run_id, cid)
            evs = ev_since(st, e0)
            h1 = business_hashes(st)
            det = parse_detail(evs[0]) if evs else {}
            ok = (isinstance(r, dict) and r.get("ok") is False and r.get("reason") == expect
                  and not r.get("plan") and len(evs) == 1
                  and evs[0]["kind"] == "route_reuse_refused" and evs[0]["scope"] == "shadow"
                  and det.get("reason") == expect and h0 == h1)
            res.append((expect, ok, len(evs), det.get("reason")))
        ok = no_arg and none_val and all(x[1] for x in res)
        return check(name, ok, "不传异常=%s None→ValueError=%s cases=%s" % (no_arg, none_val, res))
    finally:
        st.close()


def _seam_get(st):
    return getattr(st, "_rr_case_eligibility", None)


def _seam_spy(st, calls):
    orig = getattr(pe.PathReuseMixin, "_rr_case_eligibility", None)
    if orig is None:
        return None
    def wrapped(self, run_id, outcome):
        res = orig(self, run_id, outcome)
        calls.append((int(run_id), outcome, res))
        return res
    pe.PathReuseMixin._rr_case_eligibility = wrapped
    return orig


def _seam_unspy(orig):
    if orig is not None:
        pe.PathReuseMixin._rr_case_eligibility = orig


def _calls_for(calls, run_id):
    return [x for x in calls if x[0] == int(run_id)]


def _seam_status(calls, run_id):
    hits = _calls_for(calls, run_id)
    if not hits:
        return None
    res = hits[-1][2]
    return res.get("status") if isinstance(res, dict) else None


def c_d4a1_shared_seam():
    name = "D4A-1 交叉入口共享资格seam:两入口都调用同一内部seam且对合格run结论一致"
    st = fresh("d4a1")
    orig = None
    try:
        miss = missing_ifaces(st, ("set_path_reuse", "create_task_fingerprint", "find_similar_paths", "plan_replay"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        if _seam_get(st) is None:
            return check(name, False, "缺内部seam _rr_case_eligibility")
        ok_sw, msg = switch_on(st)
        if not ok_sw:
            return check(name, False, msg)
        src, msg = make_fp(st, GOAL)
        if src is None:
            return check(name, False, msg)
        run_id, _ = add_history(st, src["task_card_id"], tools=("read",))
        q, msg = make_fp(st, GOAL)
        if q is None:
            return check(name, False, msg)
        calls_f = []
        orig = _seam_spy(st, calls_f)
        rf = call(st.find_similar_paths, task_card_id=q["task_card_id"])
        _seam_unspy(orig)
        orig = None
        calls_p = []
        orig = _seam_spy(st, calls_p)
        rp = call(st.plan_replay, run_id, q["task_card_id"])
        _seam_unspy(orig)
        orig = None
        cands = (rf.get("candidates") if isinstance(rf, dict) else None) or []
        sf = _seam_status(calls_f, run_id)
        sp = _seam_status(calls_p, run_id)
        plan_ok = isinstance(rp, dict) and rp.get("ok") is True and isinstance(rp.get("plan"), dict)
        ok = (len(cands) == 1 and plan_ok and sf == "ok" and sp == "ok"
              and len(_calls_for(calls_f, run_id)) >= 1 and len(_calls_for(calls_p, run_id)) >= 1)
        return check(name, ok, "cands=%d plan=%s find_status=%s play_status=%s find_calls=%d play_calls=%d"
                     % (len(cands), plan_ok, sf, sp, len(_calls_for(calls_f, run_id)),
                        len(_calls_for(calls_p, run_id))))
    finally:
        _seam_unspy(orig)
        st.close()


def c_d4a2_outcome_not_success_diff():
    name = "D4A-2 保留差异:outcome!=success时find跳过(无refused/no_hit)、plan拒route_reuse_not_eligible,seam结论同"
    st = fresh("d4a2")
    orig = None
    try:
        miss = missing_ifaces(st, ("set_path_reuse", "create_task_fingerprint", "find_similar_paths", "plan_replay"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        if _seam_get(st) is None:
            return check(name, False, "缺内部seam _rr_case_eligibility")
        ok_sw, msg = switch_on(st)
        if not ok_sw:
            return check(name, False, msg)
        src, msg = make_fp(st, GOAL)
        if src is None:
            return check(name, False, msg)
        run_id, _ = add_history(st, src["task_card_id"], tools=("read",), outcome="partial")
        q, msg = make_fp(st, GOAL)
        if q is None:
            return check(name, False, msg)
        e0 = max_event_id(st)
        calls_f = []
        orig = _seam_spy(st, calls_f)
        rf = call(st.find_similar_paths, task_card_id=q["task_card_id"])
        _seam_unspy(orig)
        orig = None
        ev_f = ev_since(st, e0)
        find_ok = (isinstance(rf, dict) and rf.get("candidates") == [] and rf.get("refused") == []
                   and rf.get("fallback") == "route" and len(ev_f) == 1
                   and ev_f[0]["kind"] == "route_reuse_no_hit")
        e1 = max_event_id(st)
        calls_p = []
        orig = _seam_spy(st, calls_p)
        rp = call(st.plan_replay, run_id, q["task_card_id"])
        _seam_unspy(orig)
        orig = None
        ev_p = ev_since(st, e1)
        play_ok = (isinstance(rp, dict) and rp.get("ok") is False
                   and rp.get("reason") == "route_reuse_not_eligible" and not rp.get("plan")
                   and len(ev_p) == 1 and ev_p[0]["kind"] == "route_reuse_refused"
                   and detail_has_reason(parse_detail(ev_p[0]), "route_reuse_not_eligible"))
        sf = _seam_status(calls_f, run_id)
        sp = _seam_status(calls_p, run_id)
        ok = (find_ok and play_ok and sf == "outcome_not_success"
              and sp == "outcome_not_success")
        return check(name, ok, "find_ok=%s play_ok=%s seam_find=%s seam_play=%s"
                     % (find_ok, play_ok, sf, sp))
    finally:
        _seam_unspy(orig)
        st.close()


def c_d4a3_trace_diff():
    name = "D4A-3 保留差异:trace_missing/trace_contradiction时find分因refused、plan一律not_eligible,seam结论同"
    st1 = fresh("d4a3a")
    orig = None
    missing_ok = False
    try:
        miss = missing_ifaces(st1, ("set_path_reuse", "create_task_fingerprint", "find_similar_paths", "plan_replay"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        if _seam_get(st1) is None:
            return check(name, False, "缺内部seam _rr_case_eligibility")
        ok_sw, msg = switch_on(st1)
        if not ok_sw:
            return check(name, False, msg)
        src, msg = make_fp(st1, GOAL)
        if src is None:
            return check(name, False, msg)
        nid = st1.add_node("空轨迹节点", "空 轨迹")
        run_m = st1.log_run(GOAL, [nid], [0.9], 1, 0.0, False)
        st1.conn.execute("UPDATE runs SET outcome='success', verified_by='user' WHERE id=?", (run_m,))
        st1.conn.commit()
        st1.link_task_card_run(src["task_card_id"], run_m)
        q, msg = make_fp(st1, GOAL)
        if q is None:
            return check(name, False, msg)
        e0 = max_event_id(st1)
        calls_f = []
        orig = _seam_spy(st1, calls_f)
        rf = call(st1.find_similar_paths, task_card_id=q["task_card_id"])
        _seam_unspy(orig)
        orig = None
        ev_f = ev_since(st1, e0)
        ref_f = (rf.get("refused") if isinstance(rf, dict) else None) or []
        find_ok = (not ((rf.get("candidates") if isinstance(rf, dict) else None) or [])
                   and any(x.get("run_id") == run_m and x.get("reason") == "trace_missing" for x in ref_f)
                   and len(ev_f) == 1 and ev_f[0]["kind"] == "route_reuse_refused"
                   and detail_has_reason(parse_detail(ev_f[0]), "trace_missing"))
        e1 = max_event_id(st1)
        calls_p = []
        orig = _seam_spy(st1, calls_p)
        rp = call(st1.plan_replay, run_m, q["task_card_id"])
        _seam_unspy(orig)
        orig = None
        ev_p = ev_since(st1, e1)
        play_ok = (isinstance(rp, dict) and rp.get("ok") is False
                   and rp.get("reason") == "route_reuse_not_eligible" and not rp.get("plan")
                   and len(ev_p) == 1 and ev_p[0]["kind"] == "route_reuse_refused"
                   and detail_has_reason(parse_detail(ev_p[0]), "route_reuse_not_eligible"))
        missing_ok = (find_ok and play_ok
                      and _seam_status(calls_f, run_m) == "trace_missing"
                      and _seam_status(calls_p, run_m) == "trace_missing")
    except Exception as exc:
        return check(name, False, "trace_missing 子场景异常 %s: %s" % (type(exc).__name__, str(exc)[:120]))
    finally:
        _seam_unspy(orig)
        st1.close()
    st2 = fresh("d4a3b")
    orig = None
    try:
        ok_sw, msg = switch_on(st2)
        if not ok_sw:
            return check(name, False, msg)
        src2, msg = make_fp(st2, GOAL)
        if src2 is None:
            return check(name, False, msg)
        run_c, _ = add_history(st2, src2["task_card_id"], tools=("read",), validations=["failed"])
        q2, msg = make_fp(st2, GOAL)
        if q2 is None:
            return check(name, False, msg)
        e2 = max_event_id(st2)
        calls_f2 = []
        orig = _seam_spy(st2, calls_f2)
        rf2 = call(st2.find_similar_paths, task_card_id=q2["task_card_id"])
        _seam_unspy(orig)
        orig = None
        ev_f2 = ev_since(st2, e2)
        ref_f2 = (rf2.get("refused") if isinstance(rf2, dict) else None) or []
        find_ok2 = (not ((rf2.get("candidates") if isinstance(rf2, dict) else None) or [])
                    and any(x.get("run_id") == run_c and x.get("reason") == "trace_contradiction" for x in ref_f2)
                    and len(ev_f2) == 1 and ev_f2[0]["kind"] == "route_reuse_refused"
                    and detail_has_reason(parse_detail(ev_f2[0]), "trace_contradiction"))
        e3 = max_event_id(st2)
        calls_p2 = []
        orig = _seam_spy(st2, calls_p2)
        rp2 = call(st2.plan_replay, run_c, q2["task_card_id"])
        _seam_unspy(orig)
        orig = None
        ev_p2 = ev_since(st2, e3)
        play_ok2 = (isinstance(rp2, dict) and rp2.get("ok") is False
                    and rp2.get("reason") == "route_reuse_not_eligible" and not rp2.get("plan")
                    and len(ev_p2) == 1 and ev_p2[0]["kind"] == "route_reuse_refused"
                    and detail_has_reason(parse_detail(ev_p2[0]), "route_reuse_not_eligible"))
        contrad_ok = (find_ok2 and play_ok2
                      and _seam_status(calls_f2, run_c) == "trace_contradiction"
                      and _seam_status(calls_p2, run_c) == "trace_contradiction")
        return check(name, missing_ok and contrad_ok,
                     "missing=%s contrad=%s" % (missing_ok, contrad_ok))
    except Exception as exc:
        return check(name, False, "trace_contradiction 子场景异常 %s: %s" % (type(exc).__name__, str(exc)[:120]))
    finally:
        _seam_unspy(orig)
        st2.close()


def c_d4a4_seam_states_and_ok_path():
    name = "D4A-4 seam四态与合格路径不回归:四态判定正确,合格run仍进候选可回放"
    st = fresh("d4a4")
    try:
        miss = missing_ifaces(st, ("set_path_reuse", "create_task_fingerprint", "find_similar_paths", "plan_replay"))
        if miss:
            return check(name, False, "缺接口: %s" % miss)
        if _seam_get(st) is None:
            return check(name, False, "缺内部seam _rr_case_eligibility")
        ok_sw, msg = switch_on(st)
        if not ok_sw:
            return check(name, False, msg)
        c1, msg = make_fp(st, GOAL)
        if c1 is None:
            return check(name, False, msg)
        run1, _ = add_history(st, c1["task_card_id"], tools=("read",), outcome="partial")
        c2, msg = make_fp(st, GOAL)
        if c2 is None:
            return check(name, False, msg)
        nid2 = st.add_node("空轨迹节点二", "空 轨迹")
        run2 = st.log_run(GOAL, [nid2], [0.9], 1, 0.0, False)
        st.conn.execute("UPDATE runs SET outcome='success', verified_by='user' WHERE id=?", (run2,))
        st.conn.commit()
        st.link_task_card_run(c2["task_card_id"], run2)
        c3, msg = make_fp(st, GOAL)
        if c3 is None:
            return check(name, False, msg)
        run3, _ = add_history(st, c3["task_card_id"], tools=("read",), validations=["failed"])
        c4, msg = make_fp(st, GOAL)
        if c4 is None:
            return check(name, False, msg)
        run4, _ = add_history(st, c4["task_card_id"], tools=("read", "read"), validations=["failed", "success"])
        q, msg = make_fp(st, GOAL)
        if q is None:
            return check(name, False, msg)
        seam = getattr(st, "_rr_case_eligibility")
        r1 = call(seam, run1, "partial")
        r2 = call(seam, run2, "success")
        r3 = call(seam, run3, "success")
        r4 = call(seam, run4, "success")
        states_ok = (isinstance(r1, dict) and r1.get("status") == "outcome_not_success" and r1.get("eligible") is False
                     and isinstance(r2, dict) and r2.get("status") == "trace_missing" and r2.get("eligible") is False
                     and isinstance(r3, dict) and r3.get("status") == "trace_contradiction" and r3.get("eligible") is False
                     and isinstance(r4, dict) and r4.get("status") == "ok" and r4.get("eligible") is True
                     and len(r4.get("steps") or []) == 2)
        rf = call(st.find_similar_paths, task_card_id=q["task_card_id"])
        cands = (rf.get("candidates") if isinstance(rf, dict) else None) or []
        ref = (rf.get("refused") if isinstance(rf, dict) else None) or []
        find_ok = (len(cands) == 1 and cands[0].get("run_id") == run4
                   and any(x.get("run_id") == run2 and x.get("reason") == "trace_missing" for x in ref)
                   and any(x.get("run_id") == run3 and x.get("reason") == "trace_contradiction" for x in ref)
                   and not any(x.get("run_id") == run1 for x in ref))
        rp = call(st.plan_replay, run4, q["task_card_id"])
        play_ok = (isinstance(rp, dict) and rp.get("ok") is True
                   and isinstance(rp.get("plan"), dict) and rp["plan"].get("executed") is False)
        ok = states_ok and find_ok and play_ok
        return check(name, ok, "states=%s find=%s play=%s"
                     % (states_ok, find_ok, play_ok))
    finally:
        st.close()


CHECKS = [
    ("A1 四接口齐全", c_a1_interfaces),
    ("A2 签名冻结", c_a2_signatures),
    ("A3 常量与SCOPES", c_a3_constants_and_scopes),
    ("R6 默认关不变", c_r6_route_off_unchanged),
    ("R7 关时新接口拒", c_r7_disabled_reject),
    ("R8 开关切换", c_r8_switch_toggle),
    ("R10 指纹校验与确定性", c_r10_fp_validate_determinism),
    ("R14 traits不进fp_sha", c_r14_traits_not_in_sha),
    ("R15 卡与指纹一致", c_r15_task_card_consistency),
    ("R16 失败整体回滚", c_r16_rollback),
    ("R11 schema迁移", c_r11_schema_migration),
    ("R1 对象错配", c_r1_objects_mismatch),
    ("R2 跨环境", c_r2_cross_env),
    ("R3 缺前提", c_r3_missing_precondition),
    ("R4 底线冲突", c_r4_redline_conflict),
    ("R4b 前提冲突/不匹配", c_r4b_precondition_conflict_vs_mismatch),
    ("R5 无命中回退", c_r5_no_hit_fallback),
    ("R8b 轨迹矛盾/缺失", c_r8b_trace_invalid),
    ("R9 副作用安全默认", c_r9_side_effect_default),
    ("R12 事件口径", c_r12_event_contract),
    ("R13 回放隔离", c_r13_plan_replay_isolation),
    ("R17 目标卡不合法拒", c_r17_plan_replay_target_validation),
    ("D4A-1 交叉入口共享seam", c_d4a1_shared_seam),
    ("D4A-2 outcome非success差异", c_d4a2_outcome_not_success_diff),
    ("D4A-3 轨迹缺失与矛盾差异", c_d4a3_trace_diff),
    ("D4A-4 seam四态与合格路径", c_d4a4_seam_states_and_ok_path),
]


def main():
    global TMP
    TMP = tempfile.mkdtemp(prefix="path_reuse_red_")
    passed = 0
    failed = 0
    try:
        for name, fn in CHECKS:
            try:
                ok = fn()
            except Exception as exc:  # noqa: BLE001
                ok = check(name, False, "检查函数异常 %s: %s" % (type(exc).__name__, str(exc)[:160]))
            if ok:
                passed += 1
            else:
                failed += 1
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print("通过 %d 失败 %d 总计 %d" % (passed, failed, passed + failed))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
