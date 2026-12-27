# -*- coding: utf-8 -*-
"""票 06A：自动学习与自动采用控制层 · 黑盒行为红（A/B/C/E/F + G1/G2/G3/G4）。

红阶段（HEAD 3d8c67f）只允许用四个现有公开 setter 开四旧开关：
set_path_reuse / set_node_creation / set_path_compress / set_attribution_shadow，
再走真实 task_runner.read_task。不得调用 set_auto_learn，不得跑 auto-learn CLI，
不得 import auto_learn（否则红因是 ImportError / AttributeError，不是行为失败）。
转绿后（01–05 落完）A/B/C/E/F 统一改用 store.set_auto_learn(True)。
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import shutil
import sqlite3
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

import mcp_server  # noqa: E402
import pheromone_engine as pe  # noqa: E402
import task_runner as tr  # noqa: E402
import test_fixtures as fx  # noqa: E402
from switch_gate import (SWITCH_ATTRIBUTION_SHADOW, SWITCH_NODE_CREATION,  # noqa: E402
                         SWITCH_PATH_COMPRESS, SWITCH_PATH_REUSE)

try:
    from mcp import Client, StdioServerParameters
except ModuleNotFoundError:
    print("MCP SDK 未安装：请用带 mcp 的 Python 环境执行（python -m pip install -r requirements-mcp.lock.txt）")
    raise SystemExit(2)

DEFAULT_DB = HERE / "pheromone.db"
DEFAULT_DB_SIZE = 143360
DEFAULT_DB_SHA = "3d9472ca257d6fe127eb7523de1618f7f223e9c2ea82b6d41b1abffea15a7e1f"
AUTO_KEY = "auto_learn_enabled"
TEMP_ROOT = Path(tempfile.gettempdir()).resolve()
SESSION_TIMEOUT = 60
PY_NAME = Path(sys.executable).name

PASS, FAIL = [], []
TMP = ""
USED_DBS = []
PY_BASELINE = set()
DEFAULT_BEFORE = None


def check(name, cond, detail=""):
    ok = bool(cond)
    line = ("PASS " if ok else "FAIL ") + name + ((" | " + str(detail)) if detail else "")
    print(line)
    (PASS if ok else FAIL).append(name)
    return ok


def brief(value):
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        text = str(value)
    return text[:300]


def under_temp(path):
    try:
        Path(path).resolve().relative_to(TEMP_ROOT)
        return True
    except ValueError:
        return False


def file_facts(path):
    return path.stat().st_size, hashlib_sha(path)


def hashlib_sha(path):
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest()


def python_pids():
    import csv
    try:
        p = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq %s" % PY_NAME, "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    except Exception:
        return set()
    pids = set()
    for row in csv.reader(io.StringIO(p.stdout or "")):
        if len(row) >= 2 and row[1].strip().isdigit():
            pids.add(int(row[1].strip()))
    return pids


def kill_pids(pids):
    for pid in pids:
        try:
            subprocess.run(["taskkill", "/PID", str(int(pid)), "/F"],
                           capture_output=True, timeout=15)
        except Exception:
            pass


def wait_no_new_python(before, timeout=15):
    deadline = time.time() + timeout
    while True:
        leftover = python_pids() - set(before)
        if not leftover or time.time() >= deadline:
            return leftover
        time.sleep(0.25)


class SessionRun:
    def __init__(self):
        self.result = None
        self.error = None
        self.leftover = set()
        self.seconds = 0.0


def run_clean(factory, timeout=SESSION_TIMEOUT):
    run = SessionRun()
    before = python_pids()
    t0 = time.time()
    try:
        async def guarded():
            return await asyncio.wait_for(factory(), timeout=timeout)
        run.result = asyncio.run(guarded())
    except Exception as exc:
        run.error = "%s: %s" % (type(exc).__name__, str(exc)[:240])
    finally:
        run.seconds = round(time.time() - t0, 2)
        leftover = wait_no_new_python(before)
        if leftover:
            kill_pids(leftover)
            leftover = wait_no_new_python(before, 5)
        run.leftover = leftover
    return run


async def call_tool(client, name, args):
    try:
        res = await client.call_tool(name, args)
    except Exception as exc:
        return True, {"exception": type(exc).__name__, "message": str(exc)[:200]}
    is_error = bool(getattr(res, "is_error", False))
    data = getattr(res, "structured_content", None)
    if data is None:
        data = getattr(res, "structuredContent", None)
    return is_error, data


def params(db, *flags):
    if not under_temp(db):
        raise RuntimeError("拒绝：--db 不在 %%TEMP%% 下：%s" % db)
    USED_DBS.append(str(Path(db).resolve()))
    return StdioServerParameters(
        command=sys.executable,
        args=[str(HERE / "mcp_server.py"), "--db", str(db), *flags],
        cwd=str(ROOT),
        encoding="utf-8",
        encoding_error_handler="strict",
    )


def mcp_health(db, flags):
    async def body():
        async with Client(params(db, *flags)) as client:
            return await call_tool(client, "health", {})
    return run_clean(body)


def new_ws(name, n_nodes=4, files=("sample.txt",)):
    d = Path(TMP) / name
    d.mkdir(parents=True, exist_ok=True)
    db = d / "workspace.db"
    ids = fx.build_sample_db(db, n_nodes=n_nodes)
    st0 = pe.Store(str(db))
    try:
        for nid in ids:
            st0.conn.execute(
                "UPDATE nodes SET tool='safe_read_file', status='active' WHERE id=?",
                (int(nid),))
        st0.conn.commit()
    finally:
        st0.close()
    box = d / "沙箱"
    box.mkdir(exist_ok=True)
    for fn in files:
        (box / fn).write_text("自动学习控制层红测样本\n第二行\n", encoding="utf-8")
    return db, ids, box


def open_store(db):
    return pe.Store(str(db))


def old_switches_on(st):
    """转绿后：A/B/C/E/F 统一用总开关开闸；红阶段原文见 04_执行回执 06A 证据。"""
    st.set_auto_learn(True)


def auto_drafts(db):
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM drafts ORDER BY id").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                origin = json.loads(d.get("origin") or "{}")
            except (ValueError, TypeError):
                origin = {}
            if isinstance(origin, dict) and origin.get("kind") == "auto_path_v1":
                out.append({"draft": d, "origin": origin})
        return out
    finally:
        conn.close()


def counts(db):
    conn = sqlite3.connect(str(db))
    try:
        return {t: int(conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0])
                for t in ("drafts", "nodes", "runs", "tool_calls", "run_steps", "events",
                          "task_cards", "task_card_runs")}
    finally:
        conn.close()


def last_run(db):
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        r = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def run_calls(db, run_id):
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT id, node_id, tool, status FROM tool_calls WHERE run_id=? ORDER BY id",
            (run_id,)).fetchall()]
    finally:
        conn.close()


def run_steps(db, run_id):
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT id, step_index, node_ids, tool_call_ids, validation FROM run_steps"
            " WHERE run_id=? ORDER BY step_index", (run_id,)).fetchall()]
    finally:
        conn.close()


def events_of(db, kind):
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM events WHERE kind=? ORDER BY id", (kind,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["_detail"] = json.loads(d.get("detail") or "{}")
            except (ValueError, TypeError):
                d["_detail"] = {}
            out.append(d)
        return out
    finally:
        conn.close()


def support_events(db, draft_id):
    out = []
    for e in events_of(db, "candidate_support"):
        d = e["_detail"]
        if isinstance(d, dict) and d.get("draft_id") == draft_id:
            out.append(e)
    return out


def node_row(db, nid):
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        r = conn.execute("SELECT * FROM nodes WHERE id=?", (nid,)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def read_ok(st, target, node_id):
    res = tr.read_task(st, Path(target).resolve(), node_id=node_id)
    return res


def task_ok_three(db, ids, box, n=3):
    """真实 read_task 连续 n 次同类任务（同名文件 → 同 goal → 同 fp_sha）。"""
    out = []
    st = open_store(db)
    try:
        for _ in range(n):
            res = read_ok(st, box / "sample.txt", ids[0])
            out.append(res)
    finally:
        st.close()
    return out


def before_of(res):
    b = res.get("before")
    return b if isinstance(b, dict) else {}


def adopt_of(res):
    a = before_of(res).get("auto_adopt")
    return a if isinstance(a, dict) else {}


def g_a():
    """A 组：干净隔离库 + 四旧开关全开（公开 setter）→ 连续 2 次同类任务自动候选并转正。"""
    db, ids, box = new_ws("a_group")
    st = open_store(db)
    try:
        old_switches_on(st)
        res1 = read_ok(st, box / "sample.txt", ids[0])
        d1 = auto_drafts(db)
        res2 = read_ok(st, box / "sample.txt", ids[0])
        d2 = auto_drafts(db)
        n_nodes = counts(db)["nodes"]
        promoted = events_of(db, "auto_learn_promoted")
    finally:
        st.close()
    first = d1[0] if d1 else None
    second = d2[0] if d2 else None
    out = []
    out.append((
        "A1 第 1 次同类任务成功 → 自动出现 auto_path_v1 候选（status=candidate、origin.path 非空、1 票）",
        res1.get("ok") == 1 and first is not None
        and first["draft"].get("status") == "candidate"
        and list(first["origin"].get("path") or []) == [ids[0]]
        and len(support_events(db, first["draft"]["id"])) >= 1,
        "ok=%s drafts=%d path=%s supports=%s" % (
            res1.get("ok"), len(d1),
            (first or {}).get("origin", {}).get("path"),
            len(support_events(db, first["draft"]["id"])) if first else 0),
    ))
    out.append((
        "A2 第 2 次同类任务（另一张任务卡）成功 → 自动转正（approved、nodes 出现 active 新节点、auto_learn_promoted 事件）",
        res2.get("ok") == 1 and second is not None
        and second["draft"].get("status") == "approved"
        and second["draft"].get("node_id") is not None
        and (node_row(db, second["draft"]["node_id"]) or {}).get("status") == "active"
        and len(promoted) >= 1 and n_nodes > len(ids),
        "status=%s node_id=%s nodes=%d promoted_events=%d" % (
            (second or {}).get("draft", {}).get("status"),
            (second or {}).get("draft", {}).get("node_id"),
            n_nodes, len(promoted)),
    ))
    return out


def g_b():
    """B 组：第 3 次同类任务自动采用已验证路径（runs.path / tool_calls / run_steps 都指向 P）。"""
    db, ids, box = new_ws("b_group")
    st = open_store(db)
    try:
        old_switches_on(st)
        for _ in range(2):
            read_ok(st, box / "sample.txt", ids[0])
        drafts = auto_drafts(db)
        approved = [x for x in drafts if x["draft"].get("status") == "approved"]
        res3 = read_ok(st, box / "sample.txt", ids[0])
        run = last_run(db)
        calls = run_calls(db, res3["run_id"])
        steps = run_steps(db, res3["run_id"])
        adopt = adopt_of(res3)
    finally:
        st.close()
    origin_path = list(approved[0]["origin"].get("path") or []) if approved else []
    anchor = approved[0]["draft"].get("node_id") if approved else None
    out = []
    out.append((
        "B1 第 3 次同类任务：before.auto_adopt.adopted=true，来源四项齐全（source_run_id / source_draft_id / source_node_id / path）",
        adopt.get("adopted") is True and adopt.get("path") == origin_path
        and adopt.get("source_node_id") == anchor
        and adopt.get("source_run_id") is not None
        and adopt.get("source_draft_id") is not None,
        "adopt=%s origin_path=%s anchor=%s" % (brief(adopt), origin_path, anchor),
    ))
    out.append((
        "B2 第 3 次同类任务：runs.path == origin.path，且 tool_calls 的 node_id 逐条等于 origin.path",
        run is not None and json.loads(run.get("path") or "[]") == origin_path
        and [c["node_id"] for c in calls] == origin_path,
        "runs.path=%s calls=%s origin=%s" % (
            json.loads(run.get("path") or "[]") if run else None,
            [c["node_id"] for c in calls], origin_path),
    ))
    step_nodes = [json.loads(s.get("node_ids") or "[]") for s in steps]
    out.append((
        "B3 第 3 次同类任务：run_steps 的 node_ids 顺序覆盖 origin.path（len(P) 条）",
        [n for sub in step_nodes for n in sub] == origin_path
        and len(steps) >= len(origin_path),
        "steps=%s origin=%s" % (step_nodes, origin_path),
    ))
    return out


def g_c():
    """C 组：失败 / 不匹配 / 查询出错 → 回原路径且不转正；采用后失败降级保留 node_id。"""
    out = []
    db, ids, box = new_ws("c_group", files=("sample.txt", "other.txt"))
    st = open_store(db)
    try:
        old_switches_on(st)
        for _ in range(2):
            read_ok(st, box / "sample.txt", ids[0])
        drafts = auto_drafts(db)
        approved = [x for x in drafts if x["draft"].get("status") == "approved"]
        draft_id = approved[0]["draft"]["id"] if approved else None
        anchor = approved[0]["draft"].get("node_id") if approved else None
        origin_path = list(approved[0]["origin"].get("path") or []) if approved else []
        n_before = counts(db)["nodes"]
        res_other = read_ok(st, box / "other.txt", ids[0])
        adopt_other = adopt_of(res_other)
        run_other = last_run(db)
        out.append((
            "C1 不匹配（不同文件名 → 不同 fp_sha）→ 回原路径 [node_id] 且不采用",
            res_other.get("ok") == 1 and adopt_other.get("adopted") is not True
            and json.loads((run_other or {}).get("path") or "[]") == [ids[0]],
            "adopt=%s path=%s" % (brief(adopt_other),
                                  json.loads((run_other or {}).get("path") or "[]") if run_other else None),
        ))
        (box / "sample.txt").unlink()
        res_fail = read_ok(st, box / "sample.txt", ids[0])
        adopt_fail = adopt_of(res_fail)
        out.append((
            "C2 采用后失败（样本文件被删）→ 该次 auto_adopt 曾指向 origin.path，drafts.status 降回 candidate，node_id 保留非 NULL，nodes 行数不变",
            adopt_fail.get("adopted") is True and adopt_fail.get("path") == origin_path
            and draft_id is not None
            and (auto_drafts(db)[0]["draft"].get("status") == "candidate")
            and (auto_drafts(db)[0]["draft"].get("node_id") == anchor)
            and counts(db)["nodes"] == n_before,
            "adopt=%s status=%s node_id=%s anchor=%s nodes=%s" % (
                brief(adopt_fail),
                (auto_drafts(db)[0]["draft"].get("status") if auto_drafts(db) else None),
                (auto_drafts(db)[0]["draft"].get("node_id") if auto_drafts(db) else None),
                anchor, counts(db)["nodes"]),
        ))
        demoted = events_of(db, "auto_learn_demoted")
        out.append((
            "C3 降级事件 auto_learn_demoted 存在，且本次未写 candidate_support（不加票）",
            len(demoted) >= 1 and draft_id is not None
            and len(support_events(db, draft_id)) == 2,
            "demoted=%d supports=%s" % (
                len(demoted), len(support_events(db, draft_id)) if draft_id else None),
        ))
        (box / "sample.txt").write_text("自动学习控制层红测样本\n第二行\n", encoding="utf-8")
        res_new1 = read_ok(st, box / "sample.txt", ids[0])
        d_after1 = auto_drafts(db)
        out.append((
            "C4 降级后只成功 1 次（1 张新卡）→ 仍是 candidate（旧票不算）",
            res_new1.get("ok") == 1 and d_after1 and d_after1[0]["draft"].get("status") == "candidate",
            "status=%s" % (d_after1[0]["draft"].get("status") if d_after1 else None),
        ))
        res_new2 = read_ok(st, box / "sample.txt", ids[0])
        d_after2 = auto_drafts(db)
        out.append((
            "C5 降级后再成功 1 次（第 2 张新卡）→ 复转 approved，node_id 与降级前同一个，nodes 行数不增",
            res_new2.get("ok") == 1 and d_after2
            and d_after2[0]["draft"].get("status") == "approved"
            and d_after2[0]["draft"].get("node_id") == anchor
            and counts(db)["nodes"] == n_before,
            "status=%s node_id=%s anchor=%s nodes=%s" % (
                d_after2[0]["draft"].get("status") if d_after2 else None,
                d_after2[0]["draft"].get("node_id") if d_after2 else None,
                anchor, counts(db)["nodes"]),
        ))
    finally:
        st.close()
    return out


def g_e():
    """E 组：A/B/C/F 全部走 task_runner.read_task 真实入口（这里核对入口形态）。"""
    out = []
    try:
        import inspect
        sig = inspect.signature(tr.read_task)
        out.append((
            "E1 真实入口 task_runner.read_task 存在且签名含 store/target/node_id/max_bytes/learning_write",
            all(k in sig.parameters for k in ("store", "target", "node_id", "max_bytes", "learning_write")),
            "sig=%s" % sig,
        ))
    except Exception as exc:
        out.append(("E1 真实入口可检查", False, "%s: %s" % (type(exc).__name__, exc)))
    db, ids, box = new_ws("e_group")
    st = open_store(db)
    try:
        old_switches_on(st)
        res = read_ok(st, box / "sample.txt", ids[0])
        run = last_run(db)
        out.append((
            "E2 真实 read_task 返回 run_id / before / ok，且该 run 落进 runs 表",
            res.get("ok") == 1 and res.get("run_id") is not None
            and isinstance(res.get("before"), dict) and run is not None
            and int(run["id"]) == int(res["run_id"]),
            "ok=%s run_id=%s" % (res.get("ok"), res.get("run_id")),
        ))
    finally:
        st.close()
    return out


def g_f():
    """F 组：总开关进 MCP health / shadow_write_gate（红阶段：四旧开关全开、不带 --allow-learning-write）。"""
    out = []
    db, ids, box = new_ws("f_group")
    st = open_store(db)
    try:
        old_switches_on(st)
    finally:
        st.close()
    run = mcp_health(db, [])
    err, health = run.result if isinstance(run.result, tuple) else (True, None)
    perms = health.get("permissions") if isinstance(health, dict) else None
    gate = health.get("shadow_write_gate") if isinstance(health, dict) else None
    out.append((
        "F1 不带 --allow-learning-write 建 MCP：health.permissions.learning_write=true（总开关开时学习写入等效允许）",
        run.error is None and not err and isinstance(perms, dict)
        and perms.get("learning_write") is True,
        "err=%s perms=%s" % (run.error, brief(perms)),
    ))
    out.append((
        "F2 health.permissions.auto_learn 字段存在且为 true",
        isinstance(perms, dict) and perms.get("auto_learn") is True,
        "perms=%s" % brief(perms),
    ))
    out.append((
        "F3 shadow_write_gate.allowed=true、blocked=false、switches 全 true",
        isinstance(gate, dict) and gate.get("allowed") is True
        and gate.get("blocked") is False
        and isinstance(gate.get("switches"), dict)
        and all(gate["switches"].get(k) is True for k in (
            SWITCH_PATH_REUSE, SWITCH_NODE_CREATION, SWITCH_PATH_COMPRESS, SWITCH_ATTRIBUTION_SHADOW)),
        "gate=%s" % brief(gate),
    ))
    return out


def g_g1():
    """G1（底层夹具，不算真实入口验收）：同指纹不同路径生成两个候选且互不加票。"""
    out = []
    db, ids, box = new_ws("g1_group", n_nodes=6)
    st = open_store(db)
    try:
        old_switches_on(st)
        n1, n2, n3 = ids[0], ids[1], ids[2]
        card = st.create_task_card(goal="只读任务：sample.txt")
        made = st.attach_task_fingerprint(card, objects=[], env={}, preconditions=[],
                                          redlines=[], inputs=[], outputs=[])
        fp_sha = made.get("fp_sha")
        run_a = st.log_run("只读任务：sample.txt", [n1, n2], [], 0, 0.0, 1)
        st.link_task_card_run(card, run_a)
        st.add_run_step(run_a, 1, node_ids=[n1], output_summary="ok", validation="success")
        st.add_run_step(run_a, 2, node_ids=[n2], output_summary="ok", validation="success")
        card2 = st.create_task_card(goal="只读任务：sample.txt")
        st.attach_task_fingerprint(card2, objects=[], env={}, preconditions=[],
                                   redlines=[], inputs=[], outputs=[])
        run_b = st.log_run("只读任务：sample.txt", [n1, n3], [], 0, 0.0, 1)
        st.link_task_card_run(card2, run_b)
        st.add_run_step(run_b, 1, node_ids=[n1], output_summary="ok", validation="success")
        st.add_run_step(run_b, 2, node_ids=[n3], output_summary="ok", validation="success")
        tr._seam_after_feedback(st, run_a, True, "ok", learning_write=True)
        tr._seam_after_feedback(st, run_b, True, "ok", learning_write=True)
        drafts = auto_drafts(db)
        paths = [list(x["origin"].get("path") or []) for x in drafts]
        out.append((
            "G1 同指纹不同路径 → 两条独立 auto_path_v1 候选，origin.path 分别逐项等于 [n1,n2] 与 [n1,n3]",
            fp_sha is not None and len(drafts) == 2
            and [n1, n2] in paths and [n1, n3] in paths,
            "fp_sha=%s drafts=%d paths=%s" % (fp_sha, len(drafts), paths),
        ))
        if len(drafts) == 2:
            sup = {d["draft"]["id"]: support_events(db, d["draft"]["id"]) for d in drafts}
            a_id = next(d["draft"]["id"] for d in drafts if list(d["origin"].get("path") or []) == [n1, n2])
            b_id = next(d["draft"]["id"] for d in drafts if list(d["origin"].get("path") or []) == [n1, n3])
            out.append((
                "G1 互不加票：两条候选各 1 票，且各自票的 run_id 只属于自己那条路径",
                len(sup[a_id]) == 1 and len(sup[b_id]) == 1
                and sup[a_id][0]["_detail"].get("run_id") == run_a
                and sup[b_id][0]["_detail"].get("run_id") == run_b,
                "a=%s b=%s" % (len(sup[a_id]), len(sup[b_id])),
            ))
        else:
            out.append(("G1 互不加票", False, "drafts=%d" % len(drafts)))
    finally:
        st.close()
    return out


def g_g2():
    """G2（真实入口）：不同任务卡走同一条路径才共同转正；不同路径各自 1 票不转正。"""
    out = []
    db, ids, box = new_ws("g2_group")
    st = open_store(db)
    try:
        old_switches_on(st)
        for _ in range(2):
            read_ok(st, box / "sample.txt", ids[0])
        drafts = auto_drafts(db)
        out.append((
            "G2 两张不同任务卡走同一路径 [n] → 落在同一条候选、凑够 2 票、自动转正 approved",
            len(drafts) == 1 and drafts[0]["draft"].get("status") == "approved"
            and list(drafts[0]["origin"].get("path") or []) == [ids[0]]
            and len(support_events(db, drafts[0]["draft"]["id"])) >= 2,
            "drafts=%d status=%s supports=%s" % (
                len(drafts), drafts[0]["draft"].get("status") if drafts else None,
                len(support_events(db, drafts[0]["draft"]["id"])) if drafts else None),
        ))
    finally:
        st.close()
    db2, ids2, box2 = new_ws("g2_group_diff", files=("sample.txt", "other.txt"))
    st2 = open_store(db2)
    try:
        old_switches_on(st2)
        read_ok(st2, box2 / "sample.txt", ids2[0])
        read_ok(st2, box2 / "other.txt", ids2[0])
        drafts2 = auto_drafts(db2)
        out.append((
            "G2 两张不同任务卡走不同路径（不同 fp_sha）→ 各自 1 票、都不转正",
            len(drafts2) == 2
            and all(x["draft"].get("status") == "candidate" for x in drafts2)
            and all(len(support_events(db2, x["draft"]["id"])) == 1 for x in drafts2),
            "drafts=%d statuses=%s" % (
                len(drafts2), [x["draft"].get("status") for x in drafts2]),
        ))
    finally:
        st2.close()
    return out


def g_g3():
    """G3（底层夹具，不算真实入口验收）：重复节点路径 [1,2,1] 原样保留，不去重。"""
    out = []
    db, ids, box = new_ws("g3_group", n_nodes=6)
    st = open_store(db)
    try:
        old_switches_on(st)
        n1, n2 = ids[0], ids[1]
        card = st.create_task_card(goal="只读任务：sample.txt")
        made = st.attach_task_fingerprint(card, objects=[], env={}, preconditions=[],
                                          redlines=[], inputs=[], outputs=[])
        run = st.log_run("只读任务：sample.txt", [n1, n2, n1], [], 0, 0.0, 1)
        st.link_task_card_run(card, run)
        st.add_run_step(run, 1, node_ids=[n1], output_summary="ok", validation="success")
        st.add_run_step(run, 2, node_ids=[n2], output_summary="ok", validation="success")
        st.add_run_step(run, 3, node_ids=[n1], output_summary="ok", validation="success")
        steps = st.list_run_steps(run)
        seq = [json.loads(s.get("node_ids") or "[]") for s in steps]
        out.append((
            "G3 底层夹具：list_run_steps 读回 node_ids 序列逐项等于 [[n1],[n2],[n1]]",
            seq == [[n1], [n2], [n1]],
            "seq=%s" % seq,
        ))
        tr._seam_after_feedback(st, run, True, "ok", learning_write=True)
        drafts = auto_drafts(db)
        paths = [list(x["origin"].get("path") or []) for x in drafts]
        out.append((
            "G3 底层夹具：出口展开出的 origin.path 必须 == [n1,n2,n1]（不得是 [n1,n2]）",
            made.get("fp_sha") is not None and paths == [[n1, n2, n1]],
            "paths=%s" % paths,
        ))
    finally:
        st.close()
    return out


def g_g4():
    """G4（真实入口）：降级后仅同指纹同路径的新成功票有效。"""
    out = []
    db, ids, box = new_ws("g4_group", files=("sample.txt", "other.txt"))
    st = open_store(db)
    try:
        old_switches_on(st)
        for _ in range(2):
            read_ok(st, box / "sample.txt", ids[0])
        drafts = auto_drafts(db)
        approved = [x for x in drafts if x["draft"].get("status") == "approved"]
        draft_id = approved[0]["draft"]["id"] if approved else None
        anchor = approved[0]["draft"].get("node_id") if approved else None
        (box / "sample.txt").unlink()
        read_ok(st, box / "sample.txt", ids[0])
        (box / "sample.txt").write_text("自动学习控制层红测样本\n第二行\n", encoding="utf-8")
        read_ok(st, box / "other.txt", ids[0])
        drafts_after_other = auto_drafts(db)
        target = next((x for x in drafts_after_other if x["draft"]["id"] == draft_id), None)
        out.append((
            "G4 降级后用「同 fp_sha、不同路径」成功 1 次 → 另建独立候选，该降级 draft 仍是 candidate 且票数不增",
            target is not None and target["draft"].get("status") == "candidate"
            and len(drafts_after_other) == 2
            and len(support_events(db, draft_id)) == 2,
            "drafts=%d status=%s supports=%s" % (
                len(drafts_after_other), target["draft"].get("status") if target else None,
                len(support_events(db, draft_id)) if draft_id else None),
        ))
        read_ok(st, box / "sample.txt", ids[0])
        read_ok(st, box / "sample.txt", ids[0])
        target2 = next((x for x in auto_drafts(db) if x["draft"]["id"] == draft_id), None)
        out.append((
            "G4 再用「同 fp_sha、同 origin.path」成功 2 次（两张不同任务卡）→ 该 draft 复转 approved，node_id 复用同一个",
            target2 is not None and target2["draft"].get("status") == "approved"
            and target2["draft"].get("node_id") == anchor,
            "status=%s node_id=%s anchor=%s" % (
                target2["draft"].get("status") if target2 else None,
                target2["draft"].get("node_id") if target2 else None,
                anchor),
        ))
    finally:
        st.close()
    return out


def g_hygiene():
    out = []
    bad = [x for x in USED_DBS if not under_temp(x)]
    out.append((
        "H1 全部 MCP 会话 --db 都在 %%TEMP%% 下（共 %d 次）且默认库 143360 字节 / SHA256 未变、无残留 python 子进程"
        % len(USED_DBS),
        bool(USED_DBS) and not bad
        and DEFAULT_BEFORE is not None and DEFAULT_DB.exists()
        and DEFAULT_BEFORE == (DEFAULT_DB_SIZE, DEFAULT_DB_SHA)
        and file_facts(DEFAULT_DB) == DEFAULT_BEFORE
        and not wait_no_new_python(PY_BASELINE, 5),
        "bad=%s before=%s after=%s leftover=%s" % (
            bad[:3], DEFAULT_BEFORE[0] if DEFAULT_BEFORE else None,
            file_facts(DEFAULT_DB)[0] if DEFAULT_DB.exists() else None,
            sorted(wait_no_new_python(PY_BASELINE, 0))),
    ))
    return out


GROUPS = [
    ("A", g_a), ("B", g_b), ("C", g_c), ("E", g_e), ("F", g_f),
    ("G1", g_g1), ("G2", g_g2), ("G3", g_g3), ("G4", g_g4),
    ("H", g_hygiene),
]


def main():
    global TMP, PY_BASELINE, DEFAULT_BEFORE
    TMP = tempfile.mkdtemp(prefix="auto_learn_ctl_")
    DEFAULT_BEFORE = file_facts(DEFAULT_DB) if DEFAULT_DB.exists() else None
    PY_BASELINE = python_pids()
    try:
        for gname, fn in GROUPS:
            try:
                results = fn()
            except Exception as exc:
                results = [("%s 执行异常" % gname, False,
                            "%s: %s" % (type(exc).__name__, str(exc)[:300]))]
            for name, ok, detail in results:
                check(name, ok, detail)
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    failed = len(FAIL)
    print("通过 %d 项 / 失败 %d 项" % (len(PASS), failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
