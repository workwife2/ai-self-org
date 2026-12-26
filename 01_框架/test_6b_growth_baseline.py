# -*- coding: utf-8 -*-
"""6B G 组：事件与账本增长基线（G-01..G-05），判据见 6B 规格 §6。

只断言现状，不改产品代码；全部在临时库跑；基线 JSON 落仓库外 04_执行回执。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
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

import attribution_ledger as al  # noqa: E402
import pheromone_engine as pe  # noqa: E402
import task_runner as tr  # noqa: E402
from switch_gate import (SWITCH_ATTRIBUTION_SHADOW, SWITCH_KEYS,  # noqa: E402
                         SWITCH_NODE_CREATION, SWITCH_PATH_COMPRESS,
                         SWITCH_PATH_REUSE)

TMP = ""
LINES: list[str] = []
DEFAULT_DB = HERE / "pheromone.db"
DEFAULT_SHA = "3d9472ca257d6fe127eb7523de1618f7f223e9c2ea82b6d41b1abffea15a7e1f"
DEFAULT_SIZE = 143360
EV_DIR = Path(os.environ.get("SELF_ORG_6B_EV") or
              r"D:\ai_自组织\01_版本迭代\自组织_skills_4.0\04_执行回执\开关口径统一_20261226")
BASELINE_JSON = EV_DIR / "6b_增长基线_20261226.json"

ALL_TABLES = ("events", "attribution_ledger", "task_card_runs", "task_cards", "runs",
              "run_steps", "drafts", "nodes", "node_versions", "tool_calls")
GROWTH_TABLES = ("events", "attribution_ledger", "task_card_runs", "task_cards",
                 "runs", "run_steps", "drafts", "tool_calls")
PLATFORM_TABLES = ("nodes", "node_versions")
N_BIG = 200
N_SMALL = 100
SAMPLE_EVERY = 20
SLOW_LIMIT_MS = 5000.0
Q = "只读任务：notes.txt"
FULL = (1 << len(SWITCH_KEYS)) - 1


def check(name: str, cond, detail: str = "") -> bool:
    line = ("PASS " if cond else "FAIL ") + name + ((" | " + detail) if detail else "")
    print(line)
    LINES.append(line)
    return bool(cond)


def mask_flags(mask: int) -> dict:
    return {k: bool((mask >> i) & 1) for i, k in enumerate(SWITCH_KEYS)}


def new_store(fname: str, mask: int):
    st = pe.Store(os.path.join(TMP, fname))
    for k, v in mask_flags(mask).items():
        st.set_param(k, 1.0 if v else 0.0)
    return st


def counts(st) -> dict:
    return {t: int(st.conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0])
            for t in ALL_TABLES}


def kinds(st) -> dict:
    return {r[0]: int(r[1]) for r in st.conn.execute(
        "SELECT kind, COUNT(*) FROM events GROUP BY kind").fetchall()}


def diff(a: dict, b: dict) -> dict:
    return {k: b.get(k, 0) - a.get(k, 0) for k in sorted(set(a) | set(b))
            if b.get(k, 0) - a.get(k, 0) != 0}


def window(st, node_id: int, q: str = Q):
    before = tr._seam_before_run(st, node_id, q)
    run_id = st.log_run(q, [node_id], [], 0, 0.0, 1)
    if before.get("task_card_id"):
        st.link_task_card_run(before["task_card_id"], run_id)
    c1 = st.log_tool_call(run_id, node_id, tr.TOOL_NAME, True, "ok1", status="success")
    c2 = st.log_tool_call(run_id, node_id, tr.TOOL_NAME, True, "ok2", status="success")
    st.add_run_step(run_id, 1, node_ids=[node_id], tool_call_ids=[c1],
                    output_summary="读成功1", validation="success")
    st.add_run_step(run_id, 2, node_ids=None, tool_call_ids=[c2],
                    output_summary="读成功2", validation="success")
    after = tr._seam_after_feedback(st, run_id, True, "读成功")
    return before, after, run_id


def expected_kinds(mask: int) -> dict:
    f = mask_flags(mask)
    k = {}
    if f[SWITCH_PATH_REUSE]:
        k["route_reuse_no_hit"] = 1
    if f[SWITCH_PATH_COMPRESS]:
        k["route_compress_no_hit"] = 1
    if f[SWITCH_ATTRIBUTION_SHADOW] or f[SWITCH_NODE_CREATION]:
        if f[SWITCH_ATTRIBUTION_SHADOW]:
            k["attribution_recorded"] = 1
        if f[SWITCH_NODE_CREATION]:
            k["candidate_support"] = 1
        else:
            k["node_creation_blocked"] = 1
    return k


G1 = {}


def g_01_event_ledger():
    problems = []
    rows = {}
    for mask in range(1 << len(SWITCH_KEYS)):
        f = mask_flags(mask)
        st = new_store("g01_c%d.db" % mask, mask)
        try:
            nid = st.add_node("读笔记", "读笔记", "只读文本", "read")
            c0, k0 = counts(st), kinds(st)
            before, after, _rid = window(st, nid)
            c1, k1 = counts(st), kinds(st)
            d, dk = diff(c0, c1), diff(k0, k1)
            exp_k = expected_kinds(mask)
            before_on = bool(f[SWITCH_PATH_REUSE] or f[SWITCH_PATH_COMPRESS])
            after_on = bool(f[SWITCH_ATTRIBUTION_SHADOW] or f[SWITCH_NODE_CREATION])
            exp_d = {
                "events": sum(exp_k.values()),
                "task_cards": 1 if before_on else 0,
                "task_card_runs": 1 if before_on else 0,
                "attribution_ledger": 1 if f[SWITCH_ATTRIBUTION_SHADOW] else 0,
                "runs": 1, "run_steps": 2, "tool_calls": 2,
                "drafts": 1 if f[SWITCH_NODE_CREATION] else 0,
                "nodes": 0, "node_versions": 0,
            }
            applied_bad = int(st.conn.execute(
                "SELECT COUNT(*) FROM attribution_ledger WHERE applied<>0").fetchone()[0])
            if tr._seam_on(st) != f:
                problems.append("C%d 开关读回不一致" % mask)
            if before.get("errors") or after.get("errors"):
                problems.append("C%d errors %r %r" % (mask, before.get("errors"),
                                                      after.get("errors")))
            b_skip = None if before_on else "switches_off"
            if before.get("skipped") != b_skip:
                problems.append("C%d before.skipped=%r 应 %r" % (mask, before.get("skipped"), b_skip))
            a_skip = None if after_on else "switches_off"
            if after.get("skipped") != a_skip:
                problems.append("C%d after.skipped=%r 应 %r" % (mask, after.get("skipped"), a_skip))
            if dk != exp_k:
                problems.append("C%d 事件 kind %r 应 %r" % (mask, dk, exp_k))
            exp_nz = {k: v for k, v in exp_d.items() if v}
            if d != exp_nz:
                problems.append("C%d 表增量 %r 应 %r" % (mask, d, exp_nz))
            if applied_bad:
                problems.append("C%d applied 非 0 行 %d" % (mask, applied_bad))
            rows["C%d" % mask] = {"d": d, "dk": dk}
        finally:
            st.close()
    G1["rows"] = rows
    ok = not problems
    check("G-01 16 组合单窗口事件账逐组对账", ok,
          "16/16 组一致（events=前钩子+后钩子事件、ledger==attribution_recorded、applied 全 0、nodes 不变）"
          if ok else "; ".join(problems[:4]))
    return ok


def g_02_same_window_idempotent():
    st = new_store("g02.db", FULL)
    try:
        nid = st.add_node("读笔记", "读笔记", "只读文本", "read")
        before, after, rid = window(st, nid)
        did1 = (after.get("candidate") or [{}])[0].get("draft_id")
        c1, k1 = counts(st), kinds(st)
        a2 = tr._seam_after_feedback(st, rid, True, "读成功")
        c2, k2 = counts(st), kinds(st)
        d2, dk2 = diff(c1, c2), diff(k1, k2)
        dup = st.conn.execute(
            "SELECT run_id, COALESCE(step_id,-1), node_id, policy, COUNT(*) c"
            " FROM attribution_ledger WHERE voided=0 GROUP BY 1,2,3,4 HAVING c>1").fetchall()
        cand_id2 = (a2.get("candidate") or [{}])[0].get("draft_id")
        s1 = st.conn.execute("SELECT status FROM drafts WHERE id=?", (did1,)).fetchone()
        r2 = st.conn.execute("SELECT origin FROM drafts WHERE id=?", (cand_id2,)).fetchone()
        s2 = st.conn.execute("SELECT status FROM drafts WHERE id=?", (cand_id2,)).fetchone()
    finally:
        st.close()
    problems = []
    attr2 = a2.get("attribution") or []
    if not attr2 or any(x.get("status") != "already" for x in attr2):
        problems.append("第二次 attribution 应全 already，实 %r"
                        % ([x.get("status") for x in attr2],))
    if d2.get("attribution_ledger"):
        problems.append("attribution_ledger 增行 +%d" % d2["attribution_ledger"])
    if dup:
        problems.append("重复 active 账本行 %r" % ([tuple(r) for r in dup],))
    cand2 = a2.get("candidate") or []
    one = cand2[0] if len(cand2) == 1 else {}
    want = "#%d" % did1 if isinstance(did1, int) else None
    mark = None
    if r2 is not None:
        try:
            mark = json.loads(r2[0] or "{}").get("possible_duplicate_of")
        except Exception:  # noqa: BLE001
            mark = None
    if not (one.get("ok") is True and one.get("action") == "new"
            and one.get("draft_id") != did1 and one.get("possible_duplicate_of") == want):
        problems.append("第二次 candidate 应 action=new 且标 possible_duplicate_of=%r，实 %r"
                        % (want, cand2))
    if mark != want:
        problems.append("新 draft origin.possible_duplicate_of=%r 应 %r" % (mark, want))
    if not (s1 is not None and s1[0] == "candidate" and s2 is not None and s2[0] == "candidate"):
        problems.append("两张草稿应同为 candidate（只标不改状态），实 %r / %r" % (s1, s2))
    if d2.get("drafts") != 1:
        problems.append("drafts 应恰好 +1（只标不合并），实 +%r" % d2.get("drafts"))
    if dk2.get("candidate_support") != 1 or dk2.get("possible_duplicate") != 1:
        problems.append("第二次事件应 candidate_support+1、possible_duplicate+1，实 %r" % dk2)
    if d2.get("nodes") or d2.get("node_versions"):
        problems.append("nodes/node_versions 变了 %r" % d2)
    if a2.get("errors"):
        problems.append("errors %r" % (a2.get("errors"),))
    ok = not problems
    check("G-02 同窗口重复跑：账本幂等，candidate 只标不改", ok,
          "attribution 全 already、ledger +0、无重复 active 行；candidate action=new 标 %s，drafts+1、candidate_support+1、possible_duplicate+1，两张草稿均 candidate"
          % want if ok else "; ".join(problems[:4]))
    return ok


def g_02b_stale_revive():
    st = new_store("g02b.db", FULL)
    try:
        nid = st.add_node("读笔记", "读笔记", "只读文本", "read")
        before, after, rid = window(st, nid)
        cand1 = after.get("candidate") or []
        did = cand1[0].get("draft_id") if cand1 else None
        c1, k1 = counts(st), kinds(st)
        st.conn.execute("UPDATE drafts SET status='stale' WHERE id=?", (did,))
        st.conn.commit()
        a2 = tr._seam_after_feedback(st, rid, True, "读成功")
        c2, k2 = counts(st), kinds(st)
        d2, dk2 = diff(c1, c2), diff(k1, k2)
        status = st.conn.execute("SELECT status FROM drafts WHERE id=?", (did,)).fetchone()
    finally:
        st.close()
    cand2 = a2.get("candidate") or []
    one = cand2[0] if len(cand2) == 1 else {}
    ok = (isinstance(did, int) and one.get("ok") is True and one.get("action") == "revived"
          and one.get("draft_id") == did and not d2.get("drafts")
          and dk2.get("candidate_support") == 1 and not dk2.get("possible_duplicate")
          and status is not None and status[0] == "candidate")
    check("G-02b 命中 stale 草稿时 revived 复用、drafts 不新建", ok,
          "draft#%s 复活为 candidate，drafts +0，candidate_support +1，无 possible_duplicate" % did
          if ok else "cand=%r drafts+%s dk=%r status=%r"
          % (cand2, d2.get("drafts"), dk2, status))


def _run_scale(n: int, fname: str) -> dict:
    st = new_store(fname, FULL)
    try:
        nid = st.add_node("读笔记", "读笔记", "只读文本", "read")
        c0, k0 = counts(st), kinds(st)
        after_first = None
        samples = []
        errs = []
        t_start = time.perf_counter()
        for i in range(1, n + 1):
            t0 = time.perf_counter()
            before = tr._seam_before_run(st, nid, Q)
            t1 = time.perf_counter()
            run_id = st.log_run(Q, [nid], [], 0, 0.0, 1)
            if before.get("task_card_id"):
                st.link_task_card_run(before["task_card_id"], run_id)
            c_1 = st.log_tool_call(run_id, nid, tr.TOOL_NAME, True, "ok1", status="success")
            c_2 = st.log_tool_call(run_id, nid, tr.TOOL_NAME, True, "ok2", status="success")
            st.add_run_step(run_id, 1, node_ids=[nid], tool_call_ids=[c_1],
                            output_summary="读成功1", validation="success")
            st.add_run_step(run_id, 2, node_ids=None, tool_call_ids=[c_2],
                            output_summary="读成功2", validation="success")
            t2 = time.perf_counter()
            after = tr._seam_after_feedback(st, run_id, True, "读成功")
            t3 = time.perf_counter()
            if before.get("errors") or after.get("errors"):
                errs.append(i)
            if i % SAMPLE_EVERY == 0:
                ts = time.perf_counter()
                al.summary(st)
                ts2 = time.perf_counter()
                trr = time.perf_counter()
                st.get_run(run_id)
                trr2 = time.perf_counter()
                samples.append({
                    "window": i,
                    "before_ms": round((t1 - t0) * 1000, 3),
                    "after_ms": round((t3 - t2) * 1000, 3),
                    "summary_ms": round((ts2 - ts) * 1000, 3),
                    "get_run_ms": round((trr2 - trr) * 1000, 3),
                })
            if i == 1:
                after_first = counts(st)
        total_ms = round((time.perf_counter() - t_start) * 1000, 1)
        integrity = st.conn.execute("PRAGMA integrity_check").fetchone()[0]
        c_end, k_end = counts(st), kinds(st)
    finally:
        st.close()
    return {"n": n, "after_first": after_first, "counts": c_end, "kinds": k_end,
            "delta": diff(c0, c_end), "kdelta": diff(k0, k_end), "samples": samples,
            "total_ms": total_ms, "integrity": integrity, "errs": errs}


G3 = {}


def _ensure_g3():
    if not G3:
        G3["big"] = _run_scale(N_BIG, "g03_n200.db")
        G3["small"] = _run_scale(N_SMALL, "g03_n100.db")
    return G3


LINEAR_KINDS = ("route_reuse_no_hit", "route_compress_no_hit",
                "attribution_recorded", "candidate_support")
COND_KINDS = ("possible_duplicate",)


def g_03_growth():
    g = _ensure_g3()
    big, small = g["big"], g["small"]
    w1 = G1["rows"]["C15"]["d"]
    k1 = G1["rows"]["C15"]["dk"]
    problems = []
    for t in GROWTH_TABLES:
        if t == "events":
            continue
        w = w1.get(t, 0)
        if big["delta"].get(t, 0) != w * N_BIG:
            problems.append("%s(N=200)=%d 应 %d" % (t, big["delta"].get(t, 0), w * N_BIG))
        if small["delta"].get(t, 0) != w * N_SMALL:
            problems.append("%s(N=100)=%d 应 %d" % (t, small["delta"].get(t, 0), w * N_SMALL))
        if big["delta"].get(t, 0) - small["delta"].get(t, 0) != w * (N_BIG - N_SMALL):
            problems.append("%s 斜率 %d 应 %d" % (t, big["delta"].get(t, 0) - small["delta"].get(t, 0),
                                                  w * (N_BIG - N_SMALL)))
    lin_sum = sum(k1.get(k, 0) for k in LINEAR_KINDS)
    for tag, run, n in (("N=200", big, N_BIG), ("N=100", small, N_SMALL)):
        got = run["delta"].get("events", 0)
        cond = sum(run["kdelta"].get(k, 0) for k in COND_KINDS)
        if got != lin_sum * n + cond:
            problems.append("events(%s)=%d 应 固定kind×N+条件kind = %d+%d"
                            % (tag, got, lin_sum * n, cond))
        if got != sum(run["kdelta"].values()):
            problems.append("events(%s)=%d ≠ 各 kind 增量之和 %d"
                            % (tag, got, sum(run["kdelta"].values())))
    for k in LINEAR_KINDS:
        w = k1.get(k, 0)
        if w != 1:
            problems.append("固定 kind %s 单窗口=%r 应 1" % (k, w))
        if big["kdelta"].get(k, 0) != w * N_BIG:
            problems.append("kind %s(N=200)=%d 应 %d" % (k, big["kdelta"].get(k, 0), w * N_BIG))
        if small["kdelta"].get(k, 0) != w * N_SMALL:
            problems.append("kind %s(N=100)=%d 应 %d" % (k, small["kdelta"].get(k, 0), w * N_SMALL))
    for k in COND_KINDS:
        cb, cs = big["kdelta"].get(k, 0), small["kdelta"].get(k, 0)
        if not (0 <= cs <= N_SMALL and 0 <= cb <= N_BIG and cb >= cs):
            problems.append("条件 kind %s 越界或倒退：N100=%d N200=%d" % (k, cs, cb))
    known = set(LINEAR_KINDS) | set(COND_KINDS) | set(k1)
    extra_k = sorted((set(big["kdelta"]) | set(small["kdelta"])) - known)
    if extra_k:
        problems.append("出现计划外 kind：%r" % (extra_k,))
    ok = not problems
    check("G-03① 增长表斜率（N=200 对 N=100）与 kind 分类", ok,
          "8 张增长表斜率=100×w；4 个固定 kind 斜率=100；条件 kind possible_duplicate N100=%d N200=%d（0<=c<=N 且不倒退）"
          % (small["kdelta"].get("possible_duplicate", 0), big["kdelta"].get("possible_duplicate", 0))
          if ok else "; ".join(problems[:4]))
    return ok


def g_03_platform():
    g = _ensure_g3()
    big, small = g["big"], g["small"]
    problems = []
    for t in PLATFORM_TABLES:
        a = big["after_first"].get(t)
        b100 = small["counts"].get(t)
        b200 = big["counts"].get(t)
        if not (a == b100 == b200):
            problems.append("%s 首窗后=%s N=100=%s N=200=%s" % (t, a, b100, b200))
    d_big = big["counts"].get("drafts", 0) - big["after_first"].get("drafts", 0)
    d_small = small["counts"].get("drafts", 0) - small["after_first"].get("drafts", 0)
    if d_big != N_BIG - 1 or d_small != N_SMALL - 1:
        problems.append("drafts 每窗 +1（只标不合并）：N=200 增量 %d 应 %d，N=100 增量 %d 应 %d"
                        % (d_big, N_BIG - 1, d_small, N_SMALL - 1))
    ok = not problems
    check("G-03② 平台表不随窗口增长（nodes/node_versions）；drafts 每窗 +1", ok,
          "nodes/node_versions rows(200)==rows(100)==首窗后值；drafts 首窗后=1，N=100 时 %s，N=200 时 %s"
          % (small["counts"].get("drafts"), big["counts"].get("drafts"))
          if ok else "; ".join(problems[:4]))
    return ok


def g_03_timing():
    g = _ensure_g3()
    big, small = g["big"], g["small"]
    problems = []
    if len(big["samples"]) != N_BIG // SAMPLE_EVERY:
        problems.append("N=200 采样 %d 个，应 %d" % (len(big["samples"]), N_BIG // SAMPLE_EVERY))
    if len(small["samples"]) != N_SMALL // SAMPLE_EVERY:
        problems.append("N=100 采样 %d 个，应 %d" % (len(small["samples"]), N_SMALL // SAMPLE_EVERY))
    for tag, run in (("N=200", big), ("N=100", small)):
        for s in run["samples"]:
            for key in ("before_ms", "after_ms", "summary_ms", "get_run_ms"):
                v = s.get(key)
                if not isinstance(v, (int, float)) or v < 0:
                    problems.append("%s 窗%s %s 非法值 %r" % (tag, s.get("window"), key, v))
                elif v > SLOW_LIMIT_MS:
                    problems.append("%s 窗%s %s=%.1fms 超 %.0fms"
                                    % (tag, s.get("window"), key, v, SLOW_LIMIT_MS))
        if not isinstance(run.get("total_ms"), (int, float)) or run["total_ms"] <= 0:
            problems.append("%s total_ms 非法 %r" % (tag, run.get("total_ms")))
    ok = not problems
    check("G-03③ 查询耗时采样齐全且无单次超时", ok,
          "N=200 采 %d 个、N=100 采 %d 个；四类耗时均非负且 <= %.0fms；总耗时 %.1f / %.1f ms"
          % (len(big["samples"]), len(small["samples"]), SLOW_LIMIT_MS,
             big["total_ms"], small["total_ms"])
          if ok else "; ".join(problems[:4]))
    return ok


def g_03_integrity():
    g = _ensure_g3()
    big, small = g["big"], g["small"]
    ok = (big["integrity"] == "ok" and small["integrity"] == "ok"
          and not big["errs"] and not small["errs"])
    check("G-03④ 两库 integrity_check=ok 且全程无接缝报错", ok,
          "N=200 integrity=%s errs=%d；N=100 integrity=%s errs=%d"
          % (big["integrity"], len(big["errs"]), small["integrity"], len(small["errs"])))


def _git(args):
    try:
        p = subprocess.run(["git"] + args, cwd=str(ROOT), capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=30)
        return (p.stdout or "").strip()
    except Exception:
        return ""


def g_04_baseline_json():
    g = _ensure_g3()
    big, small = g["big"], g["small"]
    w1 = G1["rows"]["C15"]["d"]
    head = _git(["rev-parse", "HEAD"])
    branch = _git(["rev-parse", "--abbrev-ref", "HEAD"])
    payload = {
        "group": "6B-G",
        "date": "2026-12-26",
        "git_branch": branch,
        "git_head": head,
        "command": "python 01_框架\\test_6b_growth_baseline.py",
        "argv": [sys.executable] + sys.argv,
        "source_db": "临时新建库（tempfile），非默认库；默认库只读校验 sha=%s size=%d"
                     % (DEFAULT_SHA, DEFAULT_SIZE),
        "fixture": "mask=15 四开关全开；每窗：_seam_before_run + 1 run（2 steps：step1 node_ids=[n]、step2 node_ids=[] 带 tool_call_ids）+ _seam_after_feedback(ok=True)",
        "n_windows": {"big": N_BIG, "small": N_SMALL},
        "classify": {
            "growth_tables": {t: w1.get(t, 0) for t in GROWTH_TABLES},
            "platform_tables": list(PLATFORM_TABLES),
            "linear_kinds": {k: w1.get(k, 0) for k in LINEAR_KINDS},
            "conditional_kinds": {k: {"N100": small["kdelta"].get(k, 0),
                                      "N200": big["kdelta"].get(k, 0),
                                      "how": "命中相似（sim>=merge_threshold）才写，每窗至多 1 条，随内容数字碰撞非严格线性"}
                                 for k in COND_KINDS},
            "notes": ["candidate_support 是 events.kind，不是表；归入 events 的 kind 斜率（每窗 1 条）",
                      "drafts 实测每窗 +1（candidate 态草稿不复用，只标 possible_duplicate_of；仅 stale 才 revived），归增长表 w=1"],
        },
        "tables": {"after_first": big["after_first"], "N100": small["counts"],
                   "N200": big["counts"]},
        "table_delta": {"N100": small["delta"], "N200": big["delta"]},
        "kind_delta": {"per_window_mask15": G1["rows"]["C15"]["dk"],
                       "N100": small["kdelta"], "N200": big["kdelta"]},
        "kinds_final": {"N100": small["kinds"], "N200": big["kinds"]},
        "timings": {"samples_N200": big["samples"], "samples_N100": small["samples"],
                    "total_ms_N200": big["total_ms"], "total_ms_N100": small["total_ms"],
                    "slow_limit_ms": SLOW_LIMIT_MS},
        "integrity_check": {"N200": big["integrity"], "N100": small["integrity"]},
        "default_db": {"sha256": DEFAULT_SHA, "size": DEFAULT_SIZE,
                       "path": str(DEFAULT_DB)},
    }
    EV_DIR.mkdir(parents=True, exist_ok=True)
    BASELINE_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    problems = []
    if not BASELINE_JSON.exists():
        problems.append("基线 JSON 未落盘 %s" % BASELINE_JSON)
    else:
        try:
            back = json.loads(BASELINE_JSON.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            problems.append("JSON 解析失败 %s" % type(exc).__name__)
            back = {}
        for key in ("git_head", "tables", "kind_delta", "timings", "integrity_check",
                    "command", "n_windows"):
            if key not in back:
                problems.append("缺字段 %s" % key)
        if back.get("git_head") != head or not head:
            problems.append("git_head=%r 与当前 HEAD %r 不一致" % (back.get("git_head"), head))
        if back.get("n_windows", {}).get("big") != N_BIG:
            problems.append("n_windows.big=%r" % (back.get("n_windows"),))
    if str(BASELINE_JSON.resolve()).lower().startswith(str(ROOT.resolve()).lower()):
        problems.append("基线 JSON 落在仓库内 %s" % BASELINE_JSON)
    ok = not problems
    check("G-04 基线 JSON 落盘（仓库外、字段齐全、HEAD 对齐）", ok,
          "落盘 %s，含 git_head=%s、六表+账本行数、kind 计数、耗时、integrity_check、命令原文"
          % (BASELINE_JSON, head[:7]) if ok else "; ".join(problems[:4]))
    return ok


def _db_fp():
    if not DEFAULT_DB.exists():
        return ("", -1)
    return (hashlib.sha256(DEFAULT_DB.read_bytes()).hexdigest(), DEFAULT_DB.stat().st_size)


def g_05_default_db(fp0):
    fp1 = _db_fp()
    ok = fp0 == fp1 == (DEFAULT_SHA, DEFAULT_SIZE)
    check("G-05 默认库只读（哈希/字节不变）", ok,
          "sha256=%s…%s size=%d（跑前=跑后=常量）" % (fp1[0][:12], fp1[0][-6:], fp1[1])
          if ok else "跑前=%r 跑后=%r 常量=%r" % (fp0, fp1, (DEFAULT_SHA, DEFAULT_SIZE)))
    return ok


CHECKS = [
    ("G-01", g_01_event_ledger),
    ("G-02", g_02_same_window_idempotent),
    ("G-02b", g_02b_stale_revive),
    ("G-03-growth", g_03_growth),
    ("G-03-platform", g_03_platform),
    ("G-03-timing", g_03_timing),
    ("G-03-integrity", g_03_integrity),
    ("G-04", g_04_baseline_json),
]
N_CHECKS = len(CHECKS) + 1


def main():
    global TMP
    TMP = tempfile.mkdtemp(prefix="6b_growth_")
    fp0 = _db_fp()
    try:
        for nm, fn in CHECKS:
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                check(nm + " 异常", False, "异常：%s: %s" % (type(exc).__name__, str(exc)[:200]))
        try:
            g_05_default_db(fp0)
        except Exception as exc:  # noqa: BLE001
            check("G-05 异常", False, "异常：%s: %s" % (type(exc).__name__, str(exc)[:200]))
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    n_pass = sum(1 for x in LINES if x.startswith("PASS "))
    n_fail = len(LINES) - n_pass
    verdict = "PASS" if (n_fail == 0 and len(LINES) == N_CHECKS) else "FAIL"
    print("合计: 共 %d 项 / 通过 %d / 失败 %d / 期望 %d → %s"
          % (len(LINES), n_pass, n_fail, N_CHECKS, verdict))
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
