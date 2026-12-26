from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import os
import re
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

import attribution_ledger as al
import pheromone_engine as pe
import test_fixtures as fx

TOOL_NAMES = sorted([
    "knowledge_route", "knowledge_read", "record_feedback",
    "record_task_outcome", "task_read_file", "get_run", "health",
])
DEFAULT_DB = HERE / "pheromone.db"
DEFAULT_DB_SIZE = 143360
DEFAULT_DB_SHA = "3d9472ca257d6fe127eb7523de1618f7f223e9c2ea82b6d41b1abffea15a7e1f"
TEMP_ROOT = Path(tempfile.gettempdir()).resolve()
SESSION_TIMEOUT = 60
CHILD_EXIT_WAIT = 15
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
    return text[:200]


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
    (d / "outside.txt").write_text("越界", encoding="utf-8")
    return db, ids


def clone_db(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    s = sqlite3.connect(str(src))
    d = sqlite3.connect(str(dst))
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()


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


def as_list(raw):
    if isinstance(raw, list):
        return raw
    try:
        val = json.loads(raw or "[]")
    except (ValueError, TypeError):
        return []
    return val if isinstance(val, list) else []


def ledger_stats(db):
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT applied, voided FROM attribution_ledger").fetchall()
    finally:
        conn.close()
    return {
        "total": len(rows),
        "active": sum(1 for r in rows if int(r["voided"] or 0) == 0),
        "applied_nonzero": sum(1 for r in rows if int(r["applied"] or 0) != 0),
    }


def e_01():
    db, _ = sample_ws("e01")
    out = []

    async def body():
        async with Client(params(db, "--allow-context-read", "--allow-feedback",
                                 "--allow-file-read", "--seed", "7")) as client:
            listed = await client.list_tools()
            return sorted(t.name for t in listed.tools)

    run = run_clean(body)
    names = run.result if run.error is None else None
    out.append(("E-01 真 Client+StdioServerParameters 握手进入成功",
                run.error is None and isinstance(names, list),
                run.error or "%.2fs tools=%d" % (run.seconds, len(names or []))))
    out.append(("E-01 list_tools 排序后逐字等于 7 个工具",
                names == TOOL_NAMES, str(names)))
    out.append(("E-01 会话结束后临时 MCP 子进程无残留",
                not run.leftover, "leftover=%s" % sorted(run.leftover)))
    return out


def e_02():
    db, ids = sample_ws("e02")
    box = {}

    async def body():
        async with Client(params(db, "--allow-context-read", "--allow-feedback",
                                 "--allow-file-read", "--seed", "7")) as client:
            box["health"] = await call_tool(client, "health", {})
            box["route"] = await call_tool(client, "knowledge_route",
                                           {"query": "文件整理", "k": 3})
            e2, route = box["route"]
            rid = (route or {}).get("run_id") if isinstance(route, dict) else None
            cands = (route or {}).get("candidates") or [] if isinstance(route, dict) else []
            nid = int(cands[0].get("node_id")) if cands else int(ids[0])
            box["node_id"] = nid
            box["read"] = await call_tool(client, "knowledge_read",
                                          {"run_id": rid, "node_ids": [nid]})
            box["task"] = await call_tool(client, "task_read_file", {
                "relative_path": "sample.txt", "node_id": nid, "max_bytes": 1024})
            e4, task = box["task"]
            trid = (task or {}).get("run_id") if isinstance(task, dict) else None
            if trid:
                box["trace"] = await call_tool(client, "get_run", {"run_id": int(trid)})
            else:
                box["trace"] = (True, None)

    run = run_clean(body)
    out = []
    out.append(("E-02 真会话全链路执行无异常",
                run.error is None, run.error or "%.2fs" % run.seconds))

    e1, health = box.get("health", (True, None))
    out.append(("E-02 health 成功且 integrity=ok",
                (not e1) and isinstance(health, dict) and health.get("integrity") == "ok",
                brief({"err": e1, "integrity": (health or {}).get("integrity") if isinstance(health, dict) else None})))

    e2, route = box.get("route", (True, None))
    rid = (route or {}).get("run_id") if isinstance(route, dict) else None
    cands = ((route or {}).get("candidates") or []) if isinstance(route, dict) else []
    out.append(("E-02 knowledge_route status=matched 且有 run_id 与 candidates",
                (not e2) and isinstance(route, dict) and route.get("status") == "matched"
                and bool(rid) and bool(cands),
                brief({"err": e2, "status": (route or {}).get("status") if isinstance(route, dict) else None,
                       "run_id": rid, "candidates": len(cands)})))

    e3, read = box.get("read", (True, None))
    items = ((read or {}).get("items") or []) if isinstance(read, dict) else []
    out.append(("E-02 knowledge_read items[0].body 非空",
                (not e3) and bool(items) and bool(str(items[0].get("body") or "").strip()),
                brief({"err": e3, "items": len(items)})))

    e4, task = box.get("task", (True, None))
    task_ok = ((not e4) and isinstance(task, dict) and task.get("status") == "success"
               and bool(task.get("event_id")) and bool(task.get("run_id"))
               and bool(task.get("call_id")))
    out.append(("E-02 task_read_file status=success 且 event_id/run_id/call_id 非空",
                task_ok, brief({"err": e4, "task": task})))

    e5, trace = box.get("trace", (True, None))
    trace = trace if isinstance(trace, dict) else {}
    tcs = trace.get("tool_calls") or []
    evs = trace.get("events") or []
    steps = trace.get("steps") or []
    out.append(("E-02 get_run 的 tool_calls/events/steps 非空",
                (not e5) and bool(tcs) and bool(evs) and bool(steps),
                brief({"err": e5, "tool_calls": len(tcs), "events": len(evs), "steps": len(steps)})))

    call_id = task.get("call_id") if isinstance(task, dict) else None
    linked = any(call_id in as_list(s.get("tool_call_ids")) for s in steps) if call_id else False
    out.append(("E-02 某条 step 的 tool_call_ids 含该 call_id",
                linked, "call_id=%s" % call_id))

    raw = {
        "health": box.get("health", (None, None))[1],
        "route": box.get("route", (None, None))[1],
        "read": box.get("read", (None, None))[1],
        "task": box.get("task", (None, None))[1],
        "trace": box.get("trace", (None, None))[1],
    }
    target = os.environ.get("MCP_6B_RAW_JSON")
    raw_path = Path(target) if target else Path(TMP) / "E-02_原始返回.json"
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        raw_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2, default=str),
                            encoding="utf-8")
        wrote = raw_path.exists() and isinstance(json.loads(raw_path.read_text(encoding="utf-8")), dict) \
            and raw["task"] is not None
    except Exception as exc:
        wrote = False
        raw_path = "%s（%s）" % (raw_path, type(exc).__name__)
    out.append(("E-02 原始返回 JSON 落盘", wrote, str(raw_path)))
    out.append(("E-02 会话结束后无残留 python 子进程",
                not run.leftover, "leftover=%s" % sorted(run.leftover)))
    return out


def e_03():
    db_on, ids_on = sample_ws("e03_on")
    st = pe.Store(str(db_on))
    try:
        al.set_shadow(st, True)
    finally:
        st.close()
    db_off, ids_off = sample_ws("e03_off")
    nid_on, nid_off = int(ids_on[0]), int(ids_off[0])

    async def session(db, nid, extra=()):
        async with Client(params(db, "--allow-context-read", "--allow-feedback",
                                 "--allow-file-read", "--seed", "7",
                                 *extra)) as client:
            e1, task = await call_tool(client, "task_read_file", {
                "relative_path": "sample.txt", "node_id": nid, "max_bytes": 1024})
            box = {"task_err": e1, "task": task}
            trid = (task or {}).get("run_id") if isinstance(task, dict) else None
            if trid:
                e2, trace = await call_tool(client, "get_run", {"run_id": int(trid)})
                box["trace_err"] = e2
                box["trace"] = trace
            else:
                box["trace_err"] = True
                box["trace"] = None
            return box

    run_on = run_clean(lambda: session(db_on, nid_on, ("--allow-learning-write",)))
    res_on = run_on.result or {}
    task_on = res_on.get("task") or {}
    trace_on = res_on.get("trace") or {}
    events_on = trace_on.get("events") or [] if isinstance(trace_on, dict) else []
    recorded_on = [e for e in events_on if e.get("kind") == "attribution_recorded"]
    path_on = (trace_on.get("run") or {}).get("path") if isinstance(trace_on, dict) else None
    stats_on = ledger_stats(db_on)

    run_off = run_clean(lambda: session(db_off, nid_off))
    res_off = run_off.result or {}
    task_off = res_off.get("task") or {}
    trace_off = res_off.get("trace") or {}
    events_off = trace_off.get("events") or [] if isinstance(trace_off, dict) else []
    recorded_off = [e for e in events_off if e.get("kind") == "attribution_recorded"]
    path_off = (trace_off.get("run") or {}).get("path") if isinstance(trace_off, dict) else None
    stats_off = ledger_stats(db_off)

    out = []
    out.append(("E-03 影子开：真会话 task_read_file status=success",
                run_on.error is None and isinstance(task_on, dict) and task_on.get("status") == "success",
                run_on.error or brief({"status": task_on.get("status") if isinstance(task_on, dict) else None})))
    out.append(("E-03 影子开：get_run events 出现 attribution_recorded",
                bool(recorded_on),
                "kinds=%s" % sorted({str(e.get("kind")) for e in events_on})))
    out.append(("E-03 影子开：attribution_ledger 活跃行>=1 且 applied 全为 0",
                stats_on["active"] >= 1 and stats_on["applied_nonzero"] == 0,
                brief(stats_on)))
    out.append(("E-03 影子开：run.path == [node_id] 且与影子关对照组路径一致",
                path_on == [nid_on] and path_off == [nid_off],
                "on=%s off=%s" % (path_on, path_off)))
    out.append(("E-03 影子关对照：attribution_ledger 0 行且无 attribution_recorded",
                stats_off["total"] == 0 and not recorded_off,
                brief({"ledger": stats_off, "events": len(events_off),
                       "task_status": task_off.get("status") if isinstance(task_off, dict) else None})))
    out.append(("E-03 两次真会话结束后无残留 python 子进程",
                not run_on.leftover and not run_off.leftover,
                "on=%s off=%s" % (sorted(run_on.leftover), sorted(run_off.leftover))))
    return out


def e_04():
    out = []
    db, _ = sample_ws("e04_off")
    got = {}

    async def body_off():
        async with Client(params(db)) as client:
            got["health"] = await call_tool(client, "health", {})
            got["read"] = await call_tool(client, "knowledge_read", {"run_id": 1, "node_ids": [1]})
            got["feedback"] = await call_tool(client, "record_feedback",
                                              {"run_id": 1, "score": 1.0, "used_ids": [1]})
            got["file"] = await call_tool(client, "task_read_file",
                                          {"relative_path": "sample.txt", "node_id": 1})
            got["outcome"] = await call_tool(client, "record_task_outcome", {
                "run_id": 1, "outcome": "success", "verified_by": "user",
                "evidence": "未授权", "used_ids": [1]})

    run_off = run_clean(body_off)
    e_h, health = got.get("health", (True, None))
    perms = (health or {}).get("permissions") or {} if isinstance(health, dict) else {}
    four_off = ((not e_h) and perms.get("context_read") is False
                and perms.get("feedback") is False and perms.get("file_read") is False
                and perms.get("learning_write") is False)
    out.append(("E-04 无 flag：health.permissions 四闸全 False", four_off, brief(perms)))

    for key, label in (("read", "knowledge_read"), ("feedback", "record_feedback"),
                       ("file", "task_read_file"), ("outcome", "record_task_outcome")):
        ekey, data = got.get(key, (False, None))
        out.append(("E-04 无 flag：%s 被拒 is_error" % label, bool(ekey), brief(data)))

    db2, _ = sample_ws("e04_lw")
    got2 = {}

    async def body_lw():
        async with Client(params(db2, "--allow-learning-write")) as client:
            got2["health"] = await call_tool(client, "health", {})

    run_lw = run_clean(body_lw)
    e_h2, health2 = got2.get("health", (True, None))
    perms2 = (health2 or {}).get("permissions") or {} if isinstance(health2, dict) else {}
    out.append(("E-04 带 --allow-learning-write：learning_write True 且其余三闸仍 False",
                (not e_h2) and perms2.get("learning_write") is True
                and perms2.get("context_read") is False and perms2.get("feedback") is False
                and perms2.get("file_read") is False,
                brief(perms2)))
    out.append(("E-04 两次会话结束后无残留 python 子进程",
                run_off.error is None and run_lw.error is None
                and not run_off.leftover and not run_lw.leftover,
                "err=%s/%s leftover=%s/%s" % (run_off.error, run_lw.error,
                                             sorted(run_off.leftover), sorted(run_lw.leftover))))
    return out


def e_05():
    out = []
    base_db, _ = sample_ws("e05_base")
    in_db = Path(TMP) / "e05_in" / "workspace.db"
    cli_db = Path(TMP) / "e05_cli" / "workspace.db"
    mcp_db = Path(TMP) / "e05_mcp" / "workspace.db"
    clone_db(base_db, in_db)
    clone_db(base_db, cli_db)
    clone_db(base_db, mcp_db)

    st = pe.Store(str(in_db))
    try:
        res = pe.Engine(st, seed=7).route("文件整理", k=3)
        in_status = str(res.status)
        in_ids = sorted(int(n["id"]) for n in res.nodes)
    finally:
        st.close()

    p = subprocess.run(
        [sys.executable, str(HERE / "pheromone_engine.py"), "--db", str(cli_db),
         "route", "文件整理", "-k", "3", "--seed", "7"],
        cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=90)
    cli_out = p.stdout or ""
    m = re.search(r"status=(\w+)", cli_out)
    cli_status = m.group(1) if m else ""
    cli_ids = sorted(int(x) for x in re.findall(r"^\s*\d+\.\s*\[\s*(\d+)\]", cli_out, flags=re.M))

    got = {}

    async def body():
        async with Client(params(mcp_db, "--seed", "7")) as client:
            got["err"], got["route"] = await call_tool(client, "knowledge_route",
                                                       {"query": "文件整理", "k": 3})

    run = run_clean(body)
    route = got.get("route") if isinstance(got.get("route"), dict) else {}
    mcp_status = str(route.get("status") or "")
    mcp_ids = sorted(int(c.get("node_id")) for c in (route.get("candidates") or []))

    out.append(("E-05 真会话 knowledge_route 的 status 等于进程内同参数 route",
                run.error is None and not got.get("err", True) and mcp_status == in_status,
                "mcp=%s inproc=%s err=%s" % (mcp_status, in_status, got.get("err"))))
    out.append(("E-05 真会话候选节点集合等于进程内候选集合",
                mcp_ids == in_ids, "mcp=%s inproc=%s" % (mcp_ids, in_ids)))
    out.append(("E-05 CLI route 的 status 与候选集合等于进程内",
                p.returncode == 0 and cli_status == in_status and cli_ids == in_ids,
                "exit=%s status=%s ids=%s inproc=%s" % (p.returncode, cli_status, cli_ids, in_ids)))

    integs = {}
    for tag, db in (("inproc", in_db), ("cli", cli_db), ("mcp", mcp_db)):
        conn = sqlite3.connect(str(db))
        try:
            integs[tag] = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        finally:
            conn.close()
    out.append(("E-05 跑完三库 PRAGMA integrity_check == ok",
                all(v == "ok" for v in integs.values()), brief(integs)))
    out.append(("E-05 会话结束后临时 MCP 子进程退出、无残留 python 进程",
                run.error is None and not run.leftover,
                "err=%s leftover=%s" % (run.error, sorted(run.leftover))))
    return out


def e_06():
    out = []
    missing = Path(TMP) / "e06_missing" / "missing.db"
    missing.parent.mkdir(parents=True, exist_ok=True)
    p = subprocess.run(
        [sys.executable, str(HERE / "mcp_server.py"), "--db", str(missing)],
        cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=90)
    out.append(("E-06 不存在的 db：mcp_server.py 子进程退出码 == 2",
                p.returncode == 2,
                "exit=%s stdout=%s" % (p.returncode, (p.stdout or "").strip()[:80])))
    err_text = (p.stderr or "").strip()
    out.append(("E-06 不存在的 db：stderr 非空",
                bool(err_text), (err_text.splitlines()[-1] if err_text else "(empty)")[:160]))

    db, _ = sample_ws("e06")
    got = {}

    async def body():
        async with Client(params(db, "--seed", "7")) as client:
            got["unknown"] = await call_tool(client, "unknown_tool", {})
            got["missing_arg"] = await call_tool(client, "knowledge_route", {})

    run = run_clean(body)
    out.append(("E-06 会话内未知工具 is_error True",
                bool(got.get("unknown", (False, None))[0]), brief(got.get("unknown"))))
    out.append(("E-06 会话内缺必填参 is_error True",
                bool(got.get("missing_arg", (False, None))[0]), brief(got.get("missing_arg"))))
    out.append(("E-06 会话结束后无残留 python 子进程",
                run.error is None and not run.leftover,
                "err=%s leftover=%s" % (run.error, sorted(run.leftover))))
    return out


def e_07():
    out = []
    bad = [d for d in USED_DBS if not under_temp(d)]
    out.append(("E-07 所有会话 --db 都指向 %%TEMP%% 下的副本（共 %d 次）" % len(USED_DBS),
                bool(USED_DBS) and not bad,
                "temp_root=%s bad=%s" % (TEMP_ROOT, bad[:3])))
    after = file_facts(DEFAULT_DB) if DEFAULT_DB.exists() else None
    before = DEFAULT_BEFORE
    out.append(("E-07 默认库 143360 字节跑前跑后不变",
                before is not None and after is not None
                and before[0] == DEFAULT_DB_SIZE and after[0] == DEFAULT_DB_SIZE
                and before[0] == after[0],
                "before=%s after=%s" % (before[0] if before else None, after[0] if after else None)))
    out.append(("E-07 默认库 SHA256 跑前跑后不变且等于基线",
                before is not None and after is not None
                and before[1] == DEFAULT_DB_SHA and after[1] == DEFAULT_DB_SHA
                and before[1] == after[1],
                "before=%s after=%s" % (str(before[1])[:16] if before else None,
                                       str(after[1])[:16] if after else None)))
    leftover = wait_no_new_python(PY_BASELINE, 5)
    out.append(("E-07 全部会话结束后无残留 python 进程",
                not leftover, "leftover=%s" % sorted(leftover)))
    return out


GROUPS = [
    ("E-01", e_01), ("E-02", e_02), ("E-03", e_03),
    ("E-04", e_04), ("E-05", e_05), ("E-06", e_06), ("E-07", e_07),
]


def main():
    global TMP, PY_BASELINE, DEFAULT_BEFORE
    TMP = tempfile.mkdtemp(prefix="mcp_6b_")
    DEFAULT_BEFORE = file_facts(DEFAULT_DB) if DEFAULT_DB.exists() else None
    PY_BASELINE = python_pids()
    try:
        for gname, fn in GROUPS:
            try:
                results = fn()
            except Exception as exc:
                results = [("%s 执行异常" % gname, False,
                            "%s: %s" % (type(exc).__name__, str(exc)[:240]))]
            for name, ok, detail in results:
                check(name, ok, detail)
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    failed = len(FAIL)
    print("通过 %d 项 / 失败 %d 项" % (len(PASS), failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
