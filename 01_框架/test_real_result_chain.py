# -*- coding: utf-8 -*-
"""P1-02 真实结果链契约：pending -> running -> success/failed，并留下可回溯事件。

旧行为（红）：
  tool_calls 只有 pending -> success/failed 两跳，没有 running；
  Store 没有 start_tool_call，settle 只认 pending，
  所以"真跑之前先标记执行中"这一步根本不存在，真实执行留下的只有事后回填；
  running 是 schema 7 里的枚举，却没有任何代码路径能写到它。

新契约（绿）：
  1. Store.start_tool_call：仅 pending 可转 running，重复开始被拒；
  2. settle_tool_call：pending 与 running 都可回填，其余四态一律拒绝；
  3. 回填后 events 恰增 1 行，kind=tool_settled，call_id/run_id/node_id 与 tool_calls 一致；
  4. 事件与 tool_calls 都带真实结果摘要（真实读取的行数/字节数，不写空话）；
  5. 重复回填被拒，状态与事件都不变；
  6. 工具真失败（ok=0）时 CLI 退出码仍为 0，只有数据状态变 failed；
  7. 写事件抛错时整体回滚，tool_calls 与 events 都不动；
  8. running 的调用不出现在 pending 列表里。

用法：python test_real_result_chain.py
"""
import contextlib
import io
import os
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import pheromone_engine as m  # noqa: E402

PASS, FAIL = [], []
SAMPLE = "第一行：真实内容\n第二行：用于验证结果链\n第三行：不是编的\n"


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print(f"PASS {name}")
    else:
        FAIL.append(name)
        print(f"FAIL {name}" + (f"  <- {detail}" if detail else ""))


def call_row(st, call_id):
    return dict(st.conn.execute(
        "SELECT * FROM tool_calls WHERE id=?", (call_id,)).fetchone())


def new_chain(st, tool="read_file", body="只读，不写，可重复"):
    nid = st.add_node("读取一个小文件", "读取 临时 文件 内容", body=body, tool=tool)
    rid = st.log_run("读取临时小文件核对内容", [nid], [0.5], 1, 0.0, False)
    st.log_tool_call(rid, nid, tool, False, "需求：读取 sample.txt 全文", status="pending")
    cid = st.conn.execute("SELECT MAX(id) FROM tool_calls").fetchone()[0]
    return rid, nid, cid


def cli(argv, db):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        code = m.main(["--db", db] + argv)
    return code, buf.getvalue()


def main():
    tmp = tempfile.mkdtemp(prefix="p102_")
    ws = os.path.join(tmp, "ws")
    os.makedirs(ws)
    real = os.path.join(ws, "sample.txt")
    with open(real, "w", encoding="utf-8", newline="\n") as f:
        f.write(SAMPLE)
    with open(real, "r", encoding="utf-8") as f:
        text = f.read()
    n_lines = len(text.splitlines())
    n_bytes = len(text.encode("utf-8"))
    real_summary = f"真实读取 sample.txt：{n_lines} 行 / {n_bytes} 字节"

    db = os.path.join(tmp, "chain.db")
    st = m.Store(db)

    check("R1 Store.start_tool_call 存在",
          callable(getattr(m.Store, "start_tool_call", None)),
          "没有 start_tool_call，running 无法写入")

    rid, nid, cid = new_chain(st)
    check("R2 初始状态是 pending", call_row(st, cid)["status"] == "pending",
          str(call_row(st, cid)["status"]))

    err, started = None, None
    try:
        started = st.start_tool_call(cid)
    except Exception as e:  # noqa: BLE001
        err = type(e).__name__ + ": " + str(e)
    check("R3 pending -> running 生效",
          bool(started) and call_row(st, cid)["status"] == "running",
          err or str(call_row(st, cid)["status"]))

    err2 = None
    try:
        st.start_tool_call(cid)
    except Exception as e:  # noqa: BLE001
        err2 = type(e).__name__
    check("R4 重复开始被拒", err2 == "ValueError", str(err2))

    ev_before = len(st.list_events())
    out, err3 = None, None
    try:
        out = st.settle_tool_call(cid, 1, real_summary)
    except Exception as e:  # noqa: BLE001
        err3 = type(e).__name__ + ": " + str(e)
    row = call_row(st, cid)
    check("R5 running 状态可回填为 success", row["status"] == "success", err3 or row["status"])
    check("R6 回填后事件恰增 1", len(st.list_events()) == ev_before + 1,
          f"{ev_before} -> {len(st.list_events())}")

    ev = st.list_events()[-1]
    check("R7 事件可回溯 run/node/call",
          ev["kind"] == "tool_settled" and ev["run_id"] == rid
          and ev["node_id"] == nid and ev["call_id"] == cid,
          f"{ev['kind']} run={ev['run_id']} node={ev['node_id']} call={ev['call_id']}")
    check("R8 事件带时间", float(ev["created_at"] or 0) > 0, str(ev["created_at"]))
    check("R9 事件与记录都含真实结果摘要",
          real_summary in (ev["detail"] or "") and real_summary in row["detail"],
          f"事件={ev['detail']!r} 记录={row['detail']!r}")

    n_ev = len(st.list_events())
    err4 = None
    try:
        st.settle_tool_call(cid, 0, "第二次回填")
    except Exception as e:  # noqa: BLE001
        err4 = type(e).__name__
    check("R10 重复回填被拒且数据不变",
          err4 == "ValueError" and call_row(st, cid)["status"] == "success"
          and len(st.list_events()) == n_ev and real_summary in call_row(st, cid)["detail"],
          f"{err4} status={call_row(st, cid)['status']}")

    rid2, nid2, cid2 = new_chain(st)
    st.start_tool_call(cid2)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        m.cmd_pending(type("A", (), {"db": db, "run": None, "limit": 50})())
    shown = buf.getvalue()
    check("R11 running 不出现在 pending 列表", f"call#{cid2}" not in shown,
          shown.strip().splitlines()[:3])

    rid3, nid3, cid3 = new_chain(st)
    st.start_tool_call(cid3)
    code_fail, out_fail = cli(["settle", "--call", str(cid3), "--ok", "0",
                               "--detail", "真实失败：目标文件不存在（ENOENT）"], db)
    check("R12 工具真失败时 CLI 仍返回 0", code_fail == 0, f"exit={code_fail}")
    check("R13 失败只改数据状态为 failed", call_row(st, cid3)["status"] == "failed",
          call_row(st, cid3)["status"])

    rid4, nid4, cid4 = new_chain(st)
    st.start_tool_call(cid4)
    before_row = call_row(st, cid4)
    before_ev = len(st.list_events())
    orig = st.add_event
    st.add_event = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("注入失败"))
    err5 = None
    try:
        st.settle_tool_call(cid4, 1, "这次应当整体回滚")
    except Exception as e:  # noqa: BLE001
        err5 = type(e).__name__
    finally:
        st.add_event = orig
    after_row = call_row(st, cid4)
    check("R14 写事件抛错时整体回滚",
          err5 == "RuntimeError" and after_row == before_row
          and len(st.list_events()) == before_ev,
          f"{err5} status={after_row['status']} events={len(st.list_events())}")

    rid5, nid5, cid5 = new_chain(st)
    code_start, _ = cli(["start", "--call", str(cid5)], db)
    code_start2, _ = cli(["start", "--call", str(cid5)], db)
    check("R15 CLI start 成功返回 0、重复 start 返回 2",
          code_start == 0 and code_start2 == 2, f"{code_start}/{code_start2}")
    code_settle, _ = cli(["settle", "--call", str(cid5), "--ok", "1",
                          "--detail", real_summary], db)
    check("R16 CLI 走完 running -> success 并返回 0",
          code_settle == 0 and call_row(st, cid5)["status"] == "success",
          f"exit={code_settle} status={call_row(st, cid5)['status']}")

    check("R17 全库 integrity ok", st.integrity_check() == "ok", st.integrity_check())
    st.close()

    print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
