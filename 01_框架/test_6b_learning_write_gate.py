from __future__ import annotations

import asyncio
import csv
import hashlib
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

try:
    from mcp import Client, StdioServerParameters
except ModuleNotFoundError:
    print("MCP SDK 未安装：请用带 mcp 的 Python 环境执行（python -m pip install -r requirements-mcp.lock.txt）")
    raise SystemExit(2)

import attribution_ledger as al  # noqa: E402
import mcp_server  # noqa: E402
import pheromone_engine as pe  # noqa: E402
import task_runner as tr  # noqa: E402
import test_fixtures as fx  # noqa: E402
from switch_gate import (SWITCH_ATTRIBUTION_SHADOW, SWITCH_KEYS,  # noqa: E402
                         SWITCH_NODE_CREATION, SWITCH_PATH_COMPRESS,
                         SWITCH_PATH_REUSE)

DEFAULT_DB = HERE / "pheromone.db"
DEFAULT_DB_SIZE = 143360
DEFAULT_DB_SHA = "3d9472ca257d6fe127eb7523de1618f7f223e9c2ea82b6d41b1abffea15a7e1f"
TEMP_ROOT = Path(tempfile.gettempdir()).resolve()
SESSION_TIMEOUT = 60
CHILD_EXIT_WAIT = 15
PY_NAME = Path(sys.executable).name
QUERY = "只读任务：sample.txt"
SIX = ("events", "task_cards", "task_card_runs", "drafts", "attribution_ledger", "nodes")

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


def under_temp(path):
    try:
        Path(path).resolve().relative_to(TEMP_ROOT)
        return True
    except ValueError:
        return False


def file_facts(path):
    return path.stat().st_size, hashlib.sha256(path.read_bytes()).hexdigest()


def brief(value):
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        text = str(value)
    return text[:300]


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


def sample_ws(name):
    d = Path(TMP) / name
    d.mkdir(parents=True, exist_ok=True)
    db = d / "workspace.db"
    ids = fx.build_sample_db(db, n_nodes=12)
    box = d / "沙箱"
    box.mkdir(exist_ok=True)
    (box / "sample.txt").write_text("MCP 真实读取\n第二行\n", encoding="utf-8")
    return db, ids


def python_pids():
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


def wait_no_new_python(before, timeout=CHILD_EXIT_WAIT):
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


def set_switches(db, on):
    st = pe.Store(str(db))
    try:
        for k in SWITCH_KEYS:
            st.set_param(k, 1.0 if k in on else 0.0)
    finally:
        st.close()


def snap(db):
    conn = sqlite3.connect(str(db))
    try:
        out = {t: int(conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]) for t in SIX}
        out["shadow_events"] = int(conn.execute(
            "SELECT COUNT(*) FROM events WHERE scope=?", (al.SCOPE_SHADOW,)).fetchone()[0])
        out["attr_events"] = int(conn.execute(
            "SELECT COUNT(*) FROM events WHERE kind IN"
            " ('attribution_recorded','attribution_rejected')").fetchone()[0])
    finally:
        conn.close()
    return out


def delta(hi, lo):
    return {k: hi[k] - lo[k] for k in hi}


def last_run_facts(db):
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT id, path, outcome FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        applied_bad = int(conn.execute(
            "SELECT COUNT(*) FROM attribution_ledger WHERE applied != 0").fetchone()[0])
        rec_events = int(conn.execute(
            "SELECT COUNT(*) FROM events WHERE kind='attribution_recorded'").fetchone()[0])
        exec_true = int(conn.execute(
            "SELECT COUNT(*) FROM events WHERE detail LIKE '%\"executed\":true%'").fetchone()[0])
        run = dict(row) if row is not None else None
        path = json.loads(run.get("path") or "[]") if run else []
        return {"id": run["id"] if run else None, "path": path,
                "outcome": run.get("outcome") if run else None,
                "applied_bad": applied_bad, "recorded_events": rec_events,
                "executed_true": exec_true}
    finally:
        conn.close()


def mcp_task(db, flags, nid):
    async def body():
        out = {}
        async with Client(params(db, *flags)) as client:
            out["health"] = await call_tool(client, "health", {})
            out["task"] = await call_tool(client, "task_read_file", {
                "relative_path": "sample.txt", "node_id": nid, "max_bytes": 4096})
        return out

    return run_clean(body)


def gate_of(run):
    if run.error is not None or not isinstance(run.result, dict):
        return None
    err, health = run.result.get("health", (True, None))
    if err or not isinstance(health, dict):
        return None
    gate = health.get("shadow_write_gate")
    return gate if isinstance(gate, dict) else None


def sw_of(gate):
    sw = gate.get("switches") if isinstance(gate, dict) else None
    return sw if isinstance(sw, dict) else {}


def g_01_shadow_off():
    db, ids = sample_ws("g01")
    set_switches(db, {SWITCH_ATTRIBUTION_SHADOW})
    b = snap(db)
    run = mcp_task(db, ["--allow-context-read", "--allow-file-read"], ids[0])
    a = snap(db)
    d = delta(a, b)
    task_err, task = (run.result or {}).get("task", (True, None)) if run.error is None else (True, None)
    gate = gate_of(run)
    sw = sw_of(gate)
    out = []
    out.append((
        "G-01 learning_write关+shadow开：MCP task_read_file 任务本身照常成功（ok=1/status=success）",
        run.error is None and not task_err and isinstance(task, dict)
        and task.get("ok") == 1 and task.get("status") == "success",
        "err=%s task=%s" % (run.error, brief(task)),
    ))
    out.append((
        "G-02 learning_write关+shadow开：attribution_ledger 行数不增",
        d["attribution_ledger"] == 0,
        "attribution_ledger+%s（%s→%s）" % (d["attribution_ledger"],
                                            b["attribution_ledger"], a["attribution_ledger"]),
    ))
    out.append((
        "G-03 learning_write关+shadow开：attribution_recorded/attribution_rejected 及 shadow 事件一条不增",
        d["attr_events"] == 0 and d["shadow_events"] == 0,
        "attr_events+%s shadow_events+%s" % (d["attr_events"], d["shadow_events"]),
    ))
    out.append((
        "G-04 learning_write关+shadow开：health.shadow_write_gate 准确（learning_write=False、any_switch_on=True、shadow 开关 True、allowed=False、blocked=True）",
        isinstance(gate, dict) and gate.get("learning_write") is False
        and gate.get("any_switch_on") is True
        and sw.get(SWITCH_ATTRIBUTION_SHADOW) is True
        and gate.get("allowed") is False and gate.get("blocked") is True,
        "gate=%s" % brief(gate),
    ))
    return out


def g_02_shadow_on():
    db, ids = sample_ws("g02")
    set_switches(db, {SWITCH_ATTRIBUTION_SHADOW})
    b = snap(db)
    run = mcp_task(db, ["--allow-context-read", "--allow-file-read",
                        "--allow-learning-write"], ids[0])
    a = snap(db)
    d = delta(a, b)
    facts = last_run_facts(db)
    gate = gate_of(run)
    out = []
    out.append((
        "G-05 learning_write开+shadow开：attribution_ledger +1 且 attribution_recorded 出现（原行为保持）",
        run.error is None and d["attribution_ledger"] == 1
        and facts["recorded_events"] >= 1,
        "ledger+%s recorded=%s err=%s" % (d["attribution_ledger"],
                                          facts["recorded_events"], run.error),
    ))
    out.append((
        "G-06 learning_write开+shadow开：health 显示 learning_write=True、allowed=True、blocked=False",
        isinstance(gate, dict) and gate.get("learning_write") is True
        and gate.get("any_switch_on") is True
        and gate.get("allowed") is True and gate.get("blocked") is False,
        "gate=%s" % brief(gate),
    ))
    out.append((
        "G-07 learning_write开+shadow开：runs.path 仍为 [node_id] 且 applied 全 0（影子不改路、不更新权重）",
        facts["path"] == [ids[0]] and facts["applied_bad"] == 0,
        "path=%s applied_nonzero=%s" % (facts["path"], facts["applied_bad"]),
    ))
    return out


def g_03_reuse_off():
    db, ids = sample_ws("g03")
    set_switches(db, {SWITCH_PATH_REUSE})
    b = snap(db)
    run = mcp_task(db, ["--allow-context-read", "--allow-file-read"], ids[0])
    a = snap(db)
    d = delta(a, b)
    gate = gate_of(run)
    sw = sw_of(gate)
    out = []
    out.append((
        "G-08 learning_write关+reuse开：task_cards/task_card_runs 不增、shadow 事件不增（计划事件不写）",
        run.error is None and d["task_cards"] == 0 and d["task_card_runs"] == 0
        and d["shadow_events"] == 0,
        "task_cards+%s task_card_runs+%s shadow_events+%s err=%s"
        % (d["task_cards"], d["task_card_runs"], d["shadow_events"], run.error),
    ))
    out.append((
        "G-09 learning_write关+reuse开：health 显示 reuse 开关 True 且 blocked=True",
        isinstance(gate, dict) and sw.get(SWITCH_PATH_REUSE) is True
        and gate.get("any_switch_on") is True and gate.get("blocked") is True,
        "gate=%s" % brief(gate),
    ))
    return out


def g_04_reuse_on():
    db, ids = sample_ws("g04")
    set_switches(db, {SWITCH_PATH_REUSE})
    b = snap(db)
    run = mcp_task(db, ["--allow-context-read", "--allow-file-read",
                        "--allow-learning-write"], ids[0])
    a = snap(db)
    d = delta(a, b)
    out = [(
        "G-10 learning_write开+reuse开：task_cards +1 且 task_card_runs +1（原行为保持）",
        run.error is None and d["task_cards"] == 1 and d["task_card_runs"] == 1,
        "task_cards+%s task_card_runs+%s err=%s"
        % (d["task_cards"], d["task_card_runs"], run.error),
    )]
    return out


def g_05_compress_off():
    db, ids = sample_ws("g05")
    set_switches(db, {SWITCH_PATH_COMPRESS})
    b = snap(db)
    run = mcp_task(db, ["--allow-context-read", "--allow-file-read"], ids[0])
    a = snap(db)
    d = delta(a, b)
    out = [(
        "G-11 learning_write关+compress开：task_cards 不增、shadow 事件不增（计划事件不写）",
        run.error is None and d["task_cards"] == 0 and d["shadow_events"] == 0,
        "task_cards+%s shadow_events+%s err=%s"
        % (d["task_cards"], d["shadow_events"], run.error),
    )]
    return out


def seed_success_no_node_steps(st):
    n1 = st.add_node("读笔记", "读笔记", "只读文本", "read")
    run_id = st.log_run(QUERY, [n1], [], 0, 0.0, 1)
    c1 = st.log_tool_call(run_id, n1, tr.TOOL_NAME, True, "ok1", status="success")
    c2 = st.log_tool_call(run_id, n1, tr.TOOL_NAME, True, "ok2", status="success")
    st.add_run_step(run_id, 1, node_ids=[n1], tool_call_ids=[c1],
                    output_summary="读成功1", validation="success")
    st.add_run_step(run_id, 2, node_ids=None, tool_call_ids=[c2],
                    output_summary="读成功2", validation="success")
    return run_id


def seam_candidate(name, learning_write):
    d = Path(TMP) / name
    d.mkdir(parents=True, exist_ok=True)
    db = d / "seam.db"
    st = pe.Store(str(db))
    try:
        for k in SWITCH_KEYS:
            st.set_param(k, 1.0 if k == SWITCH_NODE_CREATION else 0.0)
        run_id = seed_success_no_node_steps(st)
        b = snap(db)
        res = tr._seam_after_feedback(st, run_id, True, "读成功",
                                      learning_write=learning_write)
        a = snap(db)
        return delta(a, b), res
    finally:
        st.close()


def g_06_candidate():
    out = []
    try:
        d, res = seam_candidate("g06a", False)
        out.append((
            "G-12 learning_write关+node_creation开：成功无节点步骤后 drafts 不增、shadow 事件不增",
            d["drafts"] == 0 and d["shadow_events"] == 0,
            "drafts+%s shadow_events+%s res=%s"
            % (d["drafts"], d["shadow_events"], brief(res)[:200]),
        ))
    except Exception as exc:
        out.append((
            "G-12 learning_write关+node_creation开：成功无节点步骤后 drafts 不增、shadow 事件不增",
            False, "%s: %s" % (type(exc).__name__, str(exc)[:200])))
    try:
        d, res = seam_candidate("g06b", True)
        out.append((
            "G-13 learning_write开+node_creation开：drafts +1 且出现候选 shadow 事件（原行为保持）",
            d["drafts"] == 1 and d["shadow_events"] >= 1,
            "drafts+%s shadow_events+%s" % (d["drafts"], d["shadow_events"]),
        ))
    except Exception as exc:
        out.append((
            "G-13 learning_write开+node_creation开：drafts +1 且出现候选 shadow 事件（原行为保持）",
            False, "%s: %s" % (type(exc).__name__, str(exc)[:200])))
    return out


def g_07_all_on_off():
    db, ids = sample_ws("g07")
    set_switches(db, set(SWITCH_KEYS))
    b = snap(db)
    run = mcp_task(db, ["--allow-context-read", "--allow-file-read"], ids[0])
    a = snap(db)
    d = delta(a, b)
    facts = last_run_facts(db)
    out = [(
        "G-14 四开关全开+learning_write关：MCP task_read_file 成功但 task_cards/drafts/attribution_ledger/shadow 事件全不增，executed=true 0 条，path 仍 [node_id]",
        run.error is None and d["task_cards"] == 0 and d["drafts"] == 0
        and d["attribution_ledger"] == 0 and d["shadow_events"] == 0
        and facts["executed_true"] == 0 and facts["path"] == [ids[0]]
        and facts["outcome"] == "success",
        "cards+%s drafts+%s ledger+%s shadow+%s exec_true=%s path=%s outcome=%s err=%s"
        % (d["task_cards"], d["drafts"], d["attribution_ledger"], d["shadow_events"],
           facts["executed_true"], facts["path"], facts["outcome"], run.error),
    )]
    return out


def g_08_hygiene():
    out = []
    bad = [x for x in USED_DBS if not under_temp(x)]
    out.append((
        "G-15 全部会话 --db 都在 %%TEMP%% 下（共 %d 次）且默认库 143360 字节 / SHA256 未变、无残留 python 子进程"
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


def fb_facts(db, run_id, node_id):
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        run = conn.execute(
            "SELECT fed, score, outcome FROM runs WHERE id=?", (run_id,)).fetchone()
        kinds = [r[0] for r in conn.execute(
            "SELECT kind FROM events WHERE run_id=? ORDER BY id", (run_id,)).fetchall()]
        w = conn.execute(
            "SELECT pheromone FROM nodes WHERE id=?", (node_id,)).fetchone()
        return {"fed": int(run["fed"]), "score": run["score"],
                "outcome": run["outcome"], "kinds": kinds,
                "weight": float(w[0])}
    finally:
        conn.close()


NO_FEEDBACK_KINDS = ("feedback_applied", "feedback", "no_used_signal")


def learning_case(name, learning_write, ok):
    d = Path(TMP) / name
    d.mkdir(parents=True, exist_ok=True)
    db = d / "fb.db"
    ids = fx.build_sample_db(db, n_nodes=4)
    box = d / "沙箱"
    box.mkdir(exist_ok=True)
    target = box / "sample.txt"
    if ok:
        target.write_text("学习写入闸反馈测试\n", encoding="utf-8")
    else:
        target = box / "missing.txt"
    st = pe.Store(str(db))
    try:
        w0 = float(st.get_node(ids[0])["pheromone"])
        res = tr.read_task(st, target.resolve(), node_id=ids[0],
                           learning_write=learning_write)
    finally:
        st.close()
    return res, fb_facts(db, res["run_id"], ids[0]), w0


def g_09_feedback_gate():
    out = []
    res0, f0, w0 = learning_case("g09_off_ok", False, True)
    out.append((
        "G-16 learning_write关：成功读取后 run.fed=0、无 feedback_applied/feedback 事件、result.fed=0",
        f0["fed"] == 0 and res0.get("fed") == 0
        and all(k not in f0["kinds"] for k in NO_FEEDBACK_KINDS),
        "fed=%s res.fed=%s kinds=%s" % (f0["fed"], res0.get("fed"), f0["kinds"]),
    ))
    out.append((
        "G-17 learning_write关：成功读取后节点信息素权重不变",
        abs(f0["weight"] - w0) < 1e-12,
        "w %.6f→%.6f" % (w0, f0["weight"]),
    ))
    res1, f1, w1 = learning_case("g09_off_fail", False, False)
    out.append((
        "G-18 learning_write关：失败读取后 run.fed=0、无 feedback_applied、权重不变、outcome=failed",
        f1["fed"] == 0 and f1["outcome"] == "failed"
        and all(k not in f1["kinds"] for k in NO_FEEDBACK_KINDS)
        and abs(f1["weight"] - w1) < 1e-12,
        "fed=%s outcome=%s w %.6f→%.6f kinds=%s"
        % (f1["fed"], f1["outcome"], w1, f1["weight"], f1["kinds"]),
    ))
    res2, f2, w2 = learning_case("g09_on_ok", True, True)
    out.append((
        "G-19 learning_write开：成功读取后 run.fed=1、出现 feedback_applied 事件、权重上升（原行为保持）",
        f2["fed"] == 1 and "feedback_applied" in f2["kinds"] and f2["weight"] > w2,
        "fed=%s w %.6f→%.6f kinds=%s" % (f2["fed"], w2, f2["weight"], f2["kinds"]),
    ))
    res3, f3, w3 = learning_case("g09_on_fail", True, False)
    out.append((
        "G-20 learning_write开：失败读取后 run.fed=1、出现 feedback_applied 事件、权重下降（原行为保持）",
        f3["fed"] == 1 and "feedback_applied" in f3["kinds"] and f3["weight"] < w3,
        "fed=%s w %.6f→%.6f kinds=%s" % (f3["fed"], w3, f3["weight"], f3["kinds"]),
    ))
    return out


def bad_params_db(name):
    d = Path(TMP) / name
    d.mkdir(parents=True, exist_ok=True)
    db = d / "bad.db"
    fx.build_sample_db(db, n_nodes=4)
    rows = {SWITCH_ATTRIBUTION_SHADOW: "abc", SWITCH_PATH_REUSE: "NaN",
            SWITCH_PATH_COMPRESS: 2.0, SWITCH_NODE_CREATION: -1.0}
    conn = sqlite3.connect(str(db))
    try:
        for k, v in rows.items():
            conn.execute("DELETE FROM params WHERE k=?", (k,))
            conn.execute("INSERT INTO params(k, v) VALUES(?, ?)", (k, v))
        conn.commit()
    finally:
        conn.close()
    return db


def mcp_health(db, flags):
    async def body():
        async with Client(params(db, *flags)) as client:
            return await call_tool(client, "health", {})
    return run_clean(body)


def g_10_bad_params():
    out = []
    db = bad_params_db("g10")
    try:
        gate = mcp_server._shadow_write_gate(db, False)
        sw = sw_of(gate)
        ok = (isinstance(gate, dict) and all(sw.get(k) is False for k in SWITCH_KEYS)
              and gate.get("any_switch_on") is False
              and gate.get("blocked") is False)
        detail = "gate=%s" % brief(gate)
    except Exception as exc:
        ok, detail = False, "%s: %s" % (type(exc).__name__, str(exc)[:200])
    out.append((
        "G-21 _shadow_write_gate 直接 switch_on(raw)：params 存 abc/NaN/越界(2.0,-1.0) 不抛错且四开关全判关",
        ok, detail,
    ))
    run = mcp_health(db, [])
    err, health = run.result if isinstance(run.result, tuple) else (True, None)
    gate = health.get("shadow_write_gate") if isinstance(health, dict) else None
    sw = sw_of(gate)
    ok2 = (run.error is None and not err and isinstance(gate, dict)
           and all(sw.get(k) is False for k in SWITCH_KEYS)
           and gate.get("any_switch_on") is False
           and gate.get("blocked") is False)
    out.append((
        "G-22 MCP health 在 params 含 abc/NaN/越界时不崩（非错误返回）且 shadow_write_gate 四开关全判关",
        ok2, "err=%s gate=%s" % (run.error, brief(gate)),
    ))
    return out


GROUPS = [
    ("G-01", g_01_shadow_off), ("G-02", g_02_shadow_on),
    ("G-03", g_03_reuse_off), ("G-04", g_04_reuse_on),
    ("G-05", g_05_compress_off), ("G-06", g_06_candidate),
    ("G-07", g_07_all_on_off), ("G-08", g_08_hygiene),
    ("G-09", g_09_feedback_gate), ("G-10", g_10_bad_params),
]


def main():
    global TMP, PY_BASELINE, DEFAULT_BEFORE
    TMP = tempfile.mkdtemp(prefix="lw_gate_")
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
