# -*- coding: utf-8 -*-
"""负面反馈「这条不对」UI 契约测试（F2-03F）。

口径：静态 HTML 断言 + Node DOM 桩执行 + 真实 HTTP 接口联调；真实浏览器渲染未验。
不依赖任何浏览器依赖包。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.dont_write_bytecode = True
FW = Path(__file__).resolve().parent
if str(FW) not in sys.path:
    sys.path.insert(0, str(FW))

import launcher  # noqa: E402
import pheromone_engine as pe  # noqa: E402

STUB = FW / "node_dom_stub.mjs"
TOL = 1e-12
LINES: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    line = ("PASS " if cond else "FAIL ") + name + ((" " + detail) if detail else "")
    print(line)
    LINES.append(line)
    return bool(cond)


def node_row(store, nid: int):
    n = store.get_node(nid)
    return [float(n["pheromone"]), float(n["reward_sum"]),
            int(n["times_ok"]), int(n["times_bad"])]


def layer1() -> None:
    html = launcher.HTML
    check("T01 有「这条有用」按钮", "这条有用" in html)
    check("T02 有「这条不对」按钮", "这条不对" in html)
    check("T03 两个按钮分别传 score=1 与 score=0",
          "feedback(n.id,1" in html and "feedback(n.id,0" in html)
    check("T04 有反馈锁与全禁函数",
          "feedbackLocked" in html and "setFeedbackButtons" in html)


def layer2() -> None:
    if not STUB.exists():
        check("S0 Node DOM 桩在盘上", False, str(STUB))
        return
    tmp = Path(tempfile.mkdtemp(prefix="neg_fb_dom_"))
    try:
        hp = tmp / "launcher.html"
        hp.write_text(launcher.HTML, encoding="utf-8")
        p = subprocess.run(["node", str(STUB), str(hp)], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=180)
        out = (p.stdout or "") + (p.stderr or "")
        lines = [l.strip() for l in out.splitlines()
                 if l.strip().startswith("PASS ") or l.strip().startswith("FAIL ")]
        for line in lines:
            print(line)
            LINES.append(line)
        if not lines:
            check("S0 Node DOM 桩有输出", False, f"退出码 {p.returncode}：{out.strip()[:200]}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def layer3() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="neg_fb_http_"))
    db = tmp / "neg.db"
    srv = None
    store = None
    try:
        state = launcher.AppState(db, base=tmp)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), launcher.Handler)
        srv.app = state
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_port}"

        def post(path, payload):
            req = urllib.request.Request(
                base + path, data=json.dumps(payload).encode("utf-8"), method="POST",
                headers={"X-App-Token": state.token, "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))

        for i in range(3):
            post("/api/add", {"title": f"负面反馈节点{i}", "trigger": f"负面反馈 测试 路径 {i}",
                              "body": f"正文{i}", "tool": ""})
        routed = post("/api/route", {"query": "负面反馈 测试 路径", "k": 3})
        run_id = int(routed["run_id"])
        path = [int(n["id"]) for n in routed["nodes"]]
        check("T05 route 返回 3 条结果", len(path) == 3, f"run_id={run_id} path={path}")
        store = pe.Store(str(db))
        store.add_run_step(run_id, 1, node_ids=path)
        store.set_run_outcome(run_id, "success", "user")
        before = {i: node_row(store, i) for i in path}
        edges_before = store.edge_map(path)
        target = path[1]

        resp = post("/api/feedback", {"run_id": run_id, "score": 0, "used_ids": [target]})
        run = store.get_run(run_id)
        check("T06 POST /api/feedback score=0 返回 ok:true 且 runs 四字段落定",
              resp.get("ok") is True and int(run["fed"]) == 1
              and run["score"] is not None and abs(float(run["score"])) <= TOL
              and run["feedback_scope"] == "user"
              and json.loads(run["used_ids"]) == [target],
              f"resp={resp} fed={run['fed']} score={run['score']} scope={run['feedback_scope']} used={run['used_ids']}")

        params = store.params()
        n = len(path)
        pos_w = 1.0 - 0.5 * (path.index(target) / n)
        exp_target = max(params["tau_min"],
                         before[target][0] - params["eta"] * 0.5 * pos_w * params["neg_factor"])
        got_target = float(store.get_node(target)["pheromone"])
        check("T07 目标节点 tau 按公式下降（误差≤1e-12）",
              abs(got_target - exp_target) <= TOL,
              f"tau={got_target!r} 期望={exp_target!r} 差={abs(got_target - exp_target):.3e}")

        others_ok = True
        detail = []
        for pos, nid in enumerate(path):
            if nid == target:
                continue
            w = 1.0 - 0.5 * (pos / n)
            exp = max(params["tau_min"], before[nid][0] - params["eta"] * 0.2 * w)
            got = float(store.get_node(nid)["pheromone"])
            if abs(got - exp) > TOL:
                others_ok = False
            detail.append(f"#{nid}:{got:.6f}/{exp:.6f}")
        check("T08 同路径其他节点 tau 按公式下降（误差≤1e-12）", others_ok, " ".join(detail))

        evs = store.list_events(run_id)
        applied = [e for e in evs if e["kind"] == "feedback_applied"]
        det = json.loads(applied[0]["detail"] or "{}") if applied else {}
        check("T09 feedback_applied 事件 1 条且 score=0/used_ids/source=user",
              len(applied) == 1 and abs(float(applied[0]["weight"])) <= TOL
              and det.get("score") == 0.0 and det.get("used_ids") == [target]
              and det.get("source") == "user",
              f"条数={len(applied)} detail={det}")

        eng = pe.Engine(store)
        undo = eng.undo_feedback(run_id)
        nodes_ok = all(
            abs(node_row(store, nid)[0] - before[nid][0]) <= TOL
            and abs(node_row(store, nid)[1] - before[nid][1]) <= TOL
            and node_row(store, nid)[2] == before[nid][2]
            and node_row(store, nid)[3] == before[nid][3]
            for nid in path)
        edges_ok = store.edge_map(path) == edges_before
        run_after = store.get_run(run_id)
        fields_ok = (int(run_after["fed"]) == 0 and run_after["score"] is None
                     and run_after["feedback_scope"] == ""
                     and json.loads(run_after["used_ids"]) == [])
        evs2 = store.list_events(run_id)
        kinds = [e["kind"] for e in evs2]
        events_ok = "feedback_applied" in kinds and "undo" in kinds
        check("T10 undo 后节点/边/runs 四字段精确复原且原事件与 undo 事件都在",
              undo.get("ok") is True and undo.get("already") is False
              and nodes_ok and edges_ok and fields_ok and events_ok,
              f"undo={undo} 节点={nodes_ok} 边={edges_ok} 四字段={fields_ok} 事件={kinds}")

        undo2 = eng.undo_feedback(run_id)
        evs3 = store.list_events(run_id)
        same_state = all(abs(node_row(store, nid)[0] - before[nid][0]) <= TOL
                         and node_row(store, nid)[2] == before[nid][2]
                         and node_row(store, nid)[3] == before[nid][3] for nid in path)
        check("T11 二次 undo 返回 ok=true/already=true 且状态不再变化",
              undo2.get("ok") is True and undo2.get("already") is True
              and len(evs3) == len(evs2) and same_state,
              f"undo2={undo2} 事件数={len(evs2)}->{len(evs3)} 状态不变={same_state}")
    except Exception as exc:  # noqa: BLE001
        check("T00 HTTP 层执行", False, f"{type(exc).__name__}: {exc}")
    finally:
        if store is not None:
            store.close()
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    layer1()
    layer2()
    layer3()
    passed = sum(1 for l in LINES if l.startswith("PASS"))
    failed = sum(1 for l in LINES if l.startswith("FAIL"))
    print(f"通过 {passed} 失败 {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
