# -*- coding: utf-8 -*-
"""票 02 专项：总开关接入判定读点与 MCP 闸（红绿共用）。

全部走 store.set_auto_learn(True/False)，不直接改 params。
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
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
import mcp_server  # noqa: E402
import pheromone_engine as pe  # noqa: E402
import task_runner as tr  # noqa: E402
import test_fixtures as fx  # noqa: E402
from switch_gate import (SWITCH_ATTRIBUTION_SHADOW, SWITCH_KEYS,  # noqa: E402
                         SWITCH_NODE_CREATION, SWITCH_PATH_COMPRESS,
                         SWITCH_PATH_REUSE)

try:
    from mcp import Client, StdioServerParameters
except ModuleNotFoundError:
    print("MCP SDK 未安装：请用带 mcp 的 Python 环境执行")
    raise SystemExit(2)

PASS, FAIL = [], []
TMP = Path(tempfile.mkdtemp(prefix="al02_"))
USED_DBS = []
OLD_KEYS = (SWITCH_PATH_REUSE, SWITCH_NODE_CREATION, SWITCH_PATH_COMPRESS,
            SWITCH_ATTRIBUTION_SHADOW)


def check(name, cond, detail=""):
    ok = bool(cond)
    print(("PASS " if ok else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))
    (PASS if ok else FAIL).append(name)
    return ok


def brief(v):
    try:
        return json.dumps(v, ensure_ascii=False, default=str)[:300]
    except Exception:
        return str(v)[:300]


def new_ws(name, n_nodes=4, files=("sample.txt",)):
    d = TMP / name
    d.mkdir(parents=True, exist_ok=True)
    db = d / "workspace.db"
    ids = fx.build_sample_db(db, n_nodes=n_nodes)
    box = d / "沙箱"
    box.mkdir(exist_ok=True)
    for fn in files:
        (box / fn).write_text("票02 专项样本\n第二行\n", encoding="utf-8")
    return db, ids, box


def old_params(db):
    conn = sqlite3.connect(str(db))
    try:
        out = {}
        for k in OLD_KEYS:
            r = conn.execute("SELECT v FROM params WHERE k=?", (k,)).fetchone()
            out[k] = None if r is None else float(r[0])
        return out
    finally:
        conn.close()


def mcp_params(db, flags):
    USED_DBS.append(str(Path(db).resolve()))
    return StdioServerParameters(
        command=sys.executable,
        args=[str(HERE / "mcp_server.py"), "--db", str(db), *flags],
        cwd=str(ROOT), encoding="utf-8", encoding_error_handler="strict")


async def _call(client, name, args):
    res = await client.call_tool(name, args)
    data = getattr(res, "structured_content", None)
    if data is None:
        data = getattr(res, "structuredContent", None)
    return bool(getattr(res, "is_error", False)), data


def mcp_health(db, flags):
    async def body():
        async with Client(mcp_params(db, flags)) as client:
            return await _call(client, "health", {})
    try:
        return asyncio.run(asyncio.wait_for(body(), timeout=60))
    except Exception as exc:
        return True, {"exception": type(exc).__name__, "message": str(exc)[:200]}


def mcp_call(db, flags, name, args):
    async def body():
        async with Client(mcp_params(db, flags)) as client:
            return await _call(client, name, args)
    try:
        return asyncio.run(asyncio.wait_for(body(), timeout=60))
    except Exception as exc:
        return True, {"exception": type(exc).__name__, "message": str(exc)[:200]}


def main():
    # 1) 总开关关着：四读点全 false，health / gate 原值
    db1, ids1, _ = new_ws("off")
    st1 = pe.Store(str(db1))
    try:
        before_old = old_params(db1)
        seam_off = tr._seam_on(st1)
        check("T01 总开关关着时 _seam_on 四键全 false",
              all(seam_off.get(k) is False for k in OLD_KEYS), brief(seam_off))
        check("T02 总开关关着时四个读点 _rr_on/_nc_on/_rc_on 全 false",
              (st1._rr_on() is False and st1._nc_on() is False and st1._rc_on() is False),
              "%s/%s/%s" % (st1._rr_on(), st1._nc_on(), st1._rc_on()))
        check("T03 总开关关着时 attribution_ledger.record 返回 shadow_off",
              al.record(st1, 1, ids1[0], "success", "fact") == {"status": "shadow_off"})
        check("T04 总开关关着时 attribution_ledger.record_unused 返回 shadow_off",
              al.record_unused(st1, 1, ids1[0]) == {"status": "shadow_off"})
        check("T05 总开关关着时 attribution_ledger.undo 返回 shadow_off",
              al.undo(st1, 1, 1) == {"status": "shadow_off"})
        err, h = mcp_health(db1, [])
        perm = (h or {}).get("permissions") or {}
        gate = (h or {}).get("shadow_write_gate") or {}
        check("T06 总开关关着时 health.permissions.learning_write=false",
              perm.get("learning_write") is False, brief(perm))
        check("T07 总开关关着时 health.permissions.auto_learn=false 字段存在",
              perm.get("auto_learn") is False, brief(perm))
        check("T08 总开关关着时 shadow_write_gate.allowed=false blocked=false",
              gate.get("allowed") is False and gate.get("blocked") is False, brief(gate))
        check("T09 总开关关着时 shadow_write_gate.auto_learn_enabled=false 字段存在",
              gate.get("auto_learn_enabled") is False, brief(gate))
        check("T10 总开关关着时四旧开关存值未改", old_params(db1) == before_old,
              "%s -> %s" % (before_old, old_params(db1)))

        # 2) 总开关开着：四读点全 true，health / gate 一致，四旧存值未改
        res = st1.set_auto_learn(True)
        check("T11 set_auto_learn(True) 返回 ok", (res or {}).get("ok") is True, brief(res))
        seam_on = tr._seam_on(st1)
        check("T12 总开关开时 _seam_on 四键全 true",
              all(seam_on.get(k) is True for k in OLD_KEYS), brief(seam_on))
        check("T13 总开关开时 _rr_on/_nc_on/_rc_on 全 true",
              (st1._rr_on() is True and st1._nc_on() is True and st1._rc_on() is True),
              "%s/%s/%s" % (st1._rr_on(), st1._nc_on(), st1._rc_on()))
        check("T14 总开关开时四旧开关 params 存值未改", old_params(db1) == before_old,
              "%s -> %s" % (before_old, old_params(db1)))
        err, h2 = mcp_health(db1, [])
        perm2 = (h2 or {}).get("permissions") or {}
        gate2 = (h2 or {}).get("shadow_write_gate") or {}
        check("T15 总开关开时 health.permissions.learning_write=true（未带 --allow-learning-write）",
              perm2.get("learning_write") is True, brief(perm2))
        check("T16 总开关开时 health.permissions.auto_learn=true",
              perm2.get("auto_learn") is True, brief(perm2))
        check("T17 总开关开时 shadow_write_gate.allowed=true blocked=false",
              gate2.get("allowed") is True and gate2.get("blocked") is False, brief(gate2))
        check("T18 总开关开时 shadow_write_gate.auto_learn_enabled=true",
              gate2.get("auto_learn_enabled") is True, brief(gate2))
        check("T19 总开关开时 shadow_write_gate.switches 四键全 true",
              all((gate2.get("switches") or {}).get(k) is True for k in OLD_KEYS),
              brief(gate2.get("switches")))

        # 3) attribution_ledger 三处判定在总开关开时按开算
        run_id = st1.log_run(query="票02专项", path=[ids1[0], ids1[1]], scores=[], candidates=0,
                             epsilon=0.0, cold=1)
        st1.add_run_step(run_id, 1, node_ids=[ids1[0]], tool_call_ids=None,
                         output_summary="ok", validation="success", error="")
        rec = al.record(st1, run_id, ids1[0], "success", "fact", evidence="fact:t02")
        check("T20 总开关开时 attribution_ledger.record 不再 shadow_off",
              isinstance(rec, dict) and rec.get("status") != "shadow_off", brief(rec))
        unused = al.record_unused(st1, run_id, ids1[1])
        check("T21 总开关开时 attribution_ledger.record_unused 不再 shadow_off",
              isinstance(unused, dict) and unused.get("status") != "shadow_off", brief(unused))
        ev = st1.conn.execute(
            "SELECT id FROM events WHERE kind='attribution_recorded' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        undone = al.undo(st1, rec.get("id", 0), int(ev["id"]) if ev else 0)
        check("T22 总开关开时 attribution_ledger.undo 不再 shadow_off",
              isinstance(undone, dict) and undone.get("status") != "shadow_off", brief(undone))

        # 4) record_task_outcome 闸：不带 --allow-learning-write 也能过
        err, out = mcp_call(db1, [], "record_task_outcome",
                            {"run_id": run_id, "outcome": "success", "verified_by": "fact"})
        check("T23 总开关开时 record_task_outcome 闸放行（未带 --allow-learning-write）",
              not (isinstance(out, dict) and out.get("exception") == "ToolError"
                   and "PERMISSION_DENIED" in str(out.get("message", ""))),
              brief(out)[:200])

        # 5) task_read_file 入参：总开关开时 learning_write 有效为真
        err, rf = mcp_call(db1, ["--allow-file-read"], "task_read_file",
                           {"relative_path": "sample.txt", "node_id": ids1[0]})
        before_rf = ((rf or {}).get("before") or {}) if isinstance(rf, dict) else {}
        check("T24 总开关开时 task_read_file 有效 learning_write 为真（before.flags 全 true）",
              isinstance(rf, dict) and rf.get("ok") == 1
              and all((before_rf.get("flags") or {}).get(k) is True for k in OLD_KEYS)
              and before_rf.get("skipped") != "learning_write_off",
              brief({"ok": (rf or {}).get("ok"), "flags": before_rf.get("flags"),
                     "skipped": before_rf.get("skipped")}))

        # 6) 总开关关回去：全部回原值
        res2 = st1.set_auto_learn(False)
        check("T25 set_auto_learn(False) 返回 ok", (res2 or {}).get("ok") is True, brief(res2))
        seam_back = tr._seam_on(st1)
        check("T26 总开关关回后 _seam_on 四键全 false",
              all(seam_back.get(k) is False for k in OLD_KEYS), brief(seam_back))
        err, h3 = mcp_health(db1, [])
        perm3 = (h3 or {}).get("permissions") or {}
        gate3 = (h3 or {}).get("shadow_write_gate") or {}
        check("T27 总开关关回后 health.permissions.learning_write=false auto_learn=false",
              perm3.get("learning_write") is False and perm3.get("auto_learn") is False,
              brief(perm3))
        check("T28 总开关关回后 shadow_write_gate.allowed=false blocked=false",
              gate3.get("allowed") is False and gate3.get("blocked") is False, brief(gate3))
        check("T29 总开关关回后四旧开关存值仍未改", old_params(db1) == before_old,
              "%s -> %s" % (before_old, old_params(db1)))
        check("T30 总开关关回后 attribution_ledger.record 又 shadow_off",
              al.record(st1, run_id, ids1[0], "success", "fact") == {"status": "shadow_off"})
    finally:
        st1.close()

    print("通过 %d 项 / 失败 %d 项" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    raise SystemExit(main())
