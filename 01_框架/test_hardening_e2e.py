# -*- coding: utf-8 -*-
"""产品硬化 · 6A 端到端：临时库上跑通一张任务卡的闭合回路。

链路：建卡→run_steps→反馈→归属→转正→安全复用/折叠计划→执行→结果回写。
默认全关时一行都不写；开着也只记影子账、不自动改路（runs.path 不变）。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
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
import task_runner as tr  # noqa: E402
import launcher  # noqa: E402

TMP = tempfile.mkdtemp(prefix="h6a_")
LINES = []
GOAL = "整理下载的安装包"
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


def fresh(sub):
    return pe.Store(os.path.join(TMP, sub + ".db"))


def sandbox(sub, body="hello 123\n第二行\n"):
    d = os.path.join(TMP, "box_" + sub)
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "notes.txt")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(body)
    return Path(p)


def counts(st):
    c = st.conn
    return {
        "cards": c.execute("SELECT COUNT(*) FROM task_cards").fetchone()[0],
        "attr": c.execute("SELECT COUNT(*) FROM attribution_ledger").fetchone()[0],
        "drafts": c.execute("SELECT COUNT(*) FROM drafts").fetchone()[0],
        "runs": c.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
    }


def snapshot_world(st):
    nodes = st.conn.execute(
        "SELECT id, pheromone, status FROM nodes ORDER BY id").fetchall()
    runs = st.conn.execute("SELECT id, path, outcome FROM runs ORDER BY id").fetchall()
    steps = st.conn.execute(
        "SELECT COUNT(*) AS n FROM run_steps").fetchone()[0]
    return (
        [(int(r["id"]), round(float(r["pheromone"] or 0.0), 6), r["status"]) for r in nodes],
        [(int(r["id"]), r["path"], r["outcome"]) for r in runs],
        int(steps),
    )


def e1_default_off():
    st = fresh("e1")
    try:
        target = sandbox("e1")
        nid = st.add_node("读笔记", "读 笔记", "只读文本", "read")
        res = tr.read_task(st, target, node_id=nid)
        ok = res.get("ok") == 1
        before = res.get("before") or {}
        seam = res.get("seam") or {}
        cnt = counts(st)
        return check(
            "E1 默认全关：任务照常成功且一行影子数据都不写",
            ok and before.get("skipped") == "switches_off"
            and seam.get("skipped") == "switches_off"
            and cnt["cards"] == 0 and cnt["attr"] == 0 and cnt["drafts"] == 0,
            "ok=%s before=%s seam=%s counts=%s" % (
                ok, before.get("skipped"), seam.get("skipped"), cnt))
    finally:
        st.close()


def e2_loop_single_card():
    dbp = os.path.join(TMP, "e2.db")
    st = pe.Store(dbp)
    out = []
    try:
        target = sandbox("e2")
        old_nid = int(st.add_node("读笔记", "读 笔记", "只读文本", "read"))

        st.set_attribution_shadow(True)
        card = st.create_task_card(GOAL, redlines=["非官网"])
        att_off = st.attach_task_fingerprint(card, **BASE)
        st.set_path_compress(True)
        att = st.attach_task_fingerprint(card, **BASE)
        st.set_path_compress(False)
        blocked = st.create_task_fingerprint(GOAL, **BASE)
        out.append(check(
            "E2-1 建卡+挂指纹：全关拒绝；⑤开可挂、④入口仍 blocked",
            isinstance(card, int) and att_off.get("ok") is False
            and att_off.get("reason") == "switches_off"
            and att.get("ok") is True
            and blocked.get("ok") is False
            and st.get_task_card(card).get("fingerprint"),
            "card=%s off=%s att=%s blocked=%s" % (
                card, att_off.get("reason"), att.get("ok"), blocked.get("reason"))))

        st.set_node_creation(True)
        rx = st.log_run("解压安装包文件", [], [], 0, 0.0, True)
        cx = st.log_tool_call(rx, 0, "unzip", True, "执行成功", status="success")
        sx = st.add_run_step(
            rx, 1, node_ids=None, tool_call_ids=[cx],
            input_summary="下载包", output_summary="解压完成 12 个文件",
            validation="success", error="",
            evidence=json.dumps(["tool_call:%d" % cx], ensure_ascii=False),
            duration_ms=800, fix_count=0, risk_flag="low")
        seam = tr._seam_after_feedback(st, rx, True, "解压完成 12 个文件")
        cand = (seam.get("candidate") or [{}])[0]
        did = cand.get("draft_id")
        sup = st.conn.execute(
            "SELECT COUNT(*) FROM events WHERE kind='candidate_support'").fetchone()[0]
        out.append(check(
            "E2-2 任务结束接缝：成功步骤提候选证据（1 票，影子）",
            isinstance(did, int) and cand.get("ok") is True and sup >= 1
            and st.get_draft(did).get("status") == "candidate"
            and not seam.get("errors"),
            "draft=%s sup=%s errors=%s" % (did, sup, seam.get("errors"))))

        state = launcher.AppState(Path(dbp), base=Path(TMP))
        eid = st.record_user_confirm(rx, content="确认转正", app_token=state.token)
        pr = st.promote_candidate(did, user_confirm_event_id=eid)
        node_id = pr.get("node_id")
        out.append(check(
            "E2-3 用户确认后转正：draft approved + 节点 active",
            pr.get("ok") is True and isinstance(node_id, int)
            and st.get_draft(did).get("status") == "approved"
            and (st.get_node(node_id) or {}).get("status") == "active",
            "pr=%s node=%s" % (pr, node_id)))

        res = tr.read_task(st, target, node_id=node_id)
        run2 = res.get("run_id")
        rows = st.list_attribution(run2)
        steps = st.list_run_steps(run2)
        run_row = st.get_run(run2) or {}
        out.append(check(
            "E2-4 执行转正节点：反馈+归属只记影子（applied=0）",
            res.get("ok") == 1 and run_row.get("outcome") == "success"
            and len(rows) == 1 and rows[0].get("node_id") == node_id
            and rows[0].get("applied") == 0 and rows[0].get("state") == "used"
            and len(steps) == 1 and steps[0].get("validation") == "success",
            "run=%s outcome=%s attr=%s" % (
                run2, run_row.get("outcome"),
                [(r.get("state"), r.get("applied")) for r in rows])))

        link = st.link_task_card_run(card, run2)
        snap_runs = snapshot_world(st)[1]
        path_before = next((r[1] for r in snap_runs if r[0] == run2), None)

        st.set_path_reuse(True)
        qcard = st.create_task_card(GOAL, redlines=["非官网"])
        st.attach_task_fingerprint(qcard, **BASE)
        sim = st.find_similar_paths(task_card_id=qcard)
        cands = sim.get("candidates") or []
        hit = [c for c in cands if int(c.get("run_id", -1)) == int(run2)]
        gov = (hit[0].get("governance") or {}) if hit else {}
        plan = st.plan_replay(run2, qcard) if hit else {}
        snap_after = snapshot_world(st)[1]
        path_after = next((r[1] for r in snap_after if r[0] == run2), None)
        out.append(check(
            "E2-5 安全复用：④给出已转正候选（带治理），计划不执行、不改路",
            bool(hit) and gov.get("verified") is True
            and plan.get("ok") is True and plan.get("plan", {}).get("executed") is False
            and path_before == path_after
            and len(snap_runs) == len(snap_after),
            "hit=%d gov=%s plan_ok=%s executed=%s path_same=%s" % (
                len(hit), gov.get("verified"), plan.get("ok"),
                plan.get("plan", {}).get("executed"), path_before == path_after)))

        n2 = int(st.add_node("归档解压文件", "归档 解压 文件", "归档", "read"))
        pair = [node_id, n2]

        gov_cards = []

        def comp_run(run_path, tag):
            r = st.log_run("整理并归档 " + tag, run_path, [], 0, 0.0, True)
            c1 = st.log_tool_call(r, node_id, "read", True, "执行成功", status="success")
            c2 = st.log_tool_call(r, n2, "read", True, "执行成功", status="success")
            ev1 = json.dumps(["tool_call:%d" % c1], ensure_ascii=False)
            ev2 = json.dumps(["tool_call:%d" % c2], ensure_ascii=False)
            st.add_run_step(
                r, 1, node_ids=[node_id], tool_call_ids=[c1],
                input_summary="下载包", output_summary="解压完成 12 个文件",
                validation="success", error="", evidence=ev1,
                duration_ms=800, fix_count=0, risk_flag="low")
            st.add_run_step(
                r, 2, node_ids=[n2], tool_call_ids=[c2],
                input_summary="解压完成 12 个文件", output_summary="归档完成",
                validation="success", error="", evidence=ev2,
                duration_ms=500, fix_count=0, risk_flag="low")
            c = st.create_task_card(GOAL, redlines=["非官网"])
            st.attach_task_fingerprint(c, **BASE)
            st.link_task_card_run(c, r)
            s3 = st.add_run_step(
                r, 3, node_ids=None, tool_call_ids=[c1],
                input_summary="归档完成", output_summary="comp-close " + tag,
                validation="success", error="", evidence=ev1,
                duration_ms=100, fix_count=0, risk_flag="low")
            cand2 = st.propose_from_step(
                r, int(s3), title="comp-action-%s-%d" % (tag, r),
                trigger="comp-step-%s-%d" % (tag, r), proposed_by="task_runner",
                body="comp-close " + tag, tool="read")
            did2 = cand2.get("draft_id")
            approved = False
            nid2 = None
            if isinstance(did2, int):
                e2id = st.record_user_confirm(
                    r, content="确认转正 " + tag, app_token=state.token)
                pr2 = st.promote_candidate(did2, user_confirm_event_id=e2id)
                approved = (
                    pr2.get("ok") is True
                    and (st.get_draft(did2) or {}).get("status") == "approved"
                    and (st.get_node(pr2.get("node_id")) or {}).get("status") == "active")
                nid2 = pr2.get("node_id")
            gov_cards.append({"tag": tag, "card_id": c, "run_id": r,
                              "approved": approved, "node_id": nid2})
            st.set_run_outcome(r, "success", "tool")
            return r

        rc1 = comp_run(pair, "甲")
        rc2 = comp_run(pair, "乙")
        st.set_path_compress(True)
        snap_c = snapshot_world(st)
        short = st.find_shortcut_candidates(task_card_id=qcard)
        sc = [c for c in (short.get("candidates") or [])
              if list(c.get("node_pair") or []) == pair]
        cplan = st.plan_compressed_path(rc1, qcard)
        snap_c2 = snapshot_world(st)
        gov_ok = (len(gov_cards) == 2
                  and all(g["approved"] for g in gov_cards)
                  and len({g["card_id"] for g in gov_cards}) == 2)
        out.append(check(
            "E2-6 折叠计划：两张不同任务卡均经用户确认转正，2 票命中宏压缩计划，不执行、不改库",
            gov_ok and bool(sc) and int(sc[0].get("votes", 0)) >= 2
            and cplan.get("ok") is True and cplan.get("executed") is False
            and cplan.get("macro_step", {}).get("node_ids") == pair
            and snap_c == snap_c2,
            "gov=%s sc=%d votes=%s plan_ok=%s exec=%s unchanged=%s" % (
                [(g["tag"], g["card_id"], g["approved"]) for g in gov_cards],
                len(sc), sc[0].get("votes") if sc else None,
                cplan.get("ok"), cplan.get("executed"), snap_c == snap_c2)))

        ev_run = st.conn.execute(
            "SELECT COUNT(*) FROM events WHERE run_id=?", (run2,)).fetchone()[0]

        st.conn.commit()
        entry_dir = Path(TMP) / "沙箱"
        entry_dir.mkdir(parents=True, exist_ok=True)
        ef = entry_dir / "entry.txt"
        ef.write_text("三入口接缝校验\n", encoding="utf-8")
        e_read = tr.read_task(st, ef, node_id=node_id)
        e_api = tr.read_task_request(st, str(ef), [entry_dir], node_id=node_id)
        max_before_cli = int(st.conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM runs").fetchone()[0])
        cli_proc = subprocess.run(
            [sys.executable, "-B", str(HERE / "pheromone_engine.py"),
             "--db", dbp, "task", "read", "--file", str(ef),
             "--node", str(node_id)],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120)
        cli_run = int(st.conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM runs").fetchone()[0])

        def entry_trace(run_id):
            link = st.conn.execute(
                "SELECT COUNT(*) FROM task_card_runs WHERE run_id=?",
                (run_id,)).fetchone()[0]
            attr = st.conn.execute(
                "SELECT COUNT(*) FROM attribution_ledger WHERE run_id=?",
                (run_id,)).fetchone()[0]
            prow = st.conn.execute(
                "SELECT path FROM runs WHERE id=?", (run_id,)).fetchone()
            path = json.loads(prow["path"] or "[]") if prow else None
            return int(link), int(attr), path

        l1, a1, p1 = entry_trace(e_read.get("run_id"))
        l2, a2, p2 = entry_trace(e_api.get("run_id"))
        l3, a3, p3 = entry_trace(cli_run)
        three_ok = (
            e_read.get("ok") == 1 and e_api.get("ok") == 1
            and cli_proc.returncode == 0 and "ok=1" in (cli_proc.stdout or "")
            and bool((e_read.get("before") or {}).get("task_card_id"))
            and bool((e_api.get("before") or {}).get("task_card_id"))
            and cli_run > max_before_cli
            and min(l1, l2, l3) >= 1 and min(a1, a2, a3) >= 1
            and p1 == p2 == p3 == [node_id])

        ecard = (e_read.get("before") or {}).get("task_card_id")
        run_from_card = st.conn.execute(
            "SELECT COUNT(*) FROM task_card_runs WHERE task_card_id=?",
            (ecard,)).fetchone()[0]
        ev_entry = st.conn.execute(
            "SELECT COUNT(*) FROM events WHERE run_id=? AND detail IS NOT NULL AND detail<>''",
            (e_read.get("run_id"),)).fetchone()[0]
        gov_rows = st.conn.execute(
            "SELECT COUNT(*) FROM drafts WHERE node_id=? AND status='approved'",
            (node_id,)).fetchone()[0]
        trace_ok = (int(run_from_card) >= 1 and int(ev_entry) >= 1
                    and int(gov_rows) >= 1)
        out.append(check(
            "E2-7 完整轨迹可重建 + 三入口(read_task/read_task_request/CLI task)都经接缝、runs.path 未写",
            ev_run >= 2 and len(steps) == 1
            and int(steps[0]["id"]) == int(rows[0]["step_id"])
            and three_ok and trace_ok,
            "events=%d step=%s three=%s trace=%s links=%s attr=%s cli_rc=%s" % (
                ev_run, steps[0]["id"], three_ok, trace_ok,
                [l1, l2, l3], [a1, a2, a3],
                cli_proc.returncode)))
        return out
    finally:
        st.close()


def main():
    res = [e1_default_off()]
    res.extend(e2_loop_single_card())
    ok = sum(1 for x in res if x)
    fails = len(res) - ok
    print("通过 %d 失败 %d 总计 %d" % (ok, fails, len(res)))
    if fails:
        sys.exit(1)
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    main()
