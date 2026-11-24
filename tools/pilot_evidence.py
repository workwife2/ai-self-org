"""PILOT-LEARN-01 试点库取证：route -> outcome -> 权重变化 -> undo。

只操作试点副本库，绝不打开正式 D/E 库（只读计算 SHA-256）。

用法：
    python tools/pilot_evidence.py --pilot-db <试点源库> --work-db <工作副本> \
        --formal-db <正式库，只算哈希> --out <输出 JSON>

所有路径由命令行给出，脚本内不写死本机绝对路径。
"""
import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "01_框架"))

import pheromone_engine as pe  # noqa: E402


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def snapshot(st, node_ids):
    return {str(n): st.get_node(n)["pheromone"] for n in node_ids}


def count_nodes(con):
    return con.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pilot-db", required=True)
    ap.add_argument("--work-db", required=True)
    ap.add_argument("--formal-db", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--task", default="合同签完后扫描件转 PDF 按年份归档并登记台账")
    ap.add_argument("--evidence",
                    default="扫描件已转 PDF 并按年份归档，台账登记编号、日期、负责人齐全")
    args = ap.parse_args()

    PILOT_DB = Path(args.pilot_db).resolve()
    WORK_DB = Path(args.work_db).resolve()
    FORMAL_DB = Path(args.formal_db).resolve()
    OUT = Path(args.out).resolve()

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "formal_db": {"path": str(FORMAL_DB), "sha256_before": sha256(FORMAL_DB)},
        "pilot_db_source": {"path": str(PILOT_DB), "sha256": sha256(PILOT_DB),
                            "note": "源库只读，哈希为复制前状态"},
    }

    if WORK_DB.exists():
        WORK_DB.unlink()
    shutil.copy2(PILOT_DB, WORK_DB)
    report["pilot_work_db"] = {
        "path": str(WORK_DB),
        "sha256_at_copy": sha256(WORK_DB),
        "note": "复制瞬间的哈希，与源库应一致",
    }

    con = sqlite3.connect(str(WORK_DB))
    try:
        integ = con.execute("PRAGMA integrity_check").fetchone()[0]
        ver = con.execute("PRAGMA user_version").fetchone()[0]
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        nodes_total = count_nodes(con)
    finally:
        con.close()
    report["pilot_integrity"] = {"integrity_check": integ,
                                 "user_version": ver,
                                 "tables": tables}
    report["nodes_total"] = nodes_total

    st = pe.Store(WORK_DB)
    eng = pe.Engine(st, seed=7)
    try:
        task = args.task
        r = eng.route(task, k=3)
        run_id = r.run_id
        path = [int(x) for x in json.loads(st.get_run(run_id)["path"] or "[]")]
        report["route"] = {
            "task": task, "run_id": run_id, "path": path,
            "outcome_after_route": st.get_run(run_id).get("outcome"),
            "run_steps_after_route": len(st.list_run_steps(run_id)),
            "weights_after_route": snapshot(st, path),
        }

        if not path:
            raise SystemExit("route 返回空路径，试点库无匹配节点，无法取证")
        used = path[:1]
        before = snapshot(st, path)
        res = eng.record_task_outcome(
            run_id, "success", "tool",
            evidence=args.evidence,
            used_ids=used, duration_ms=1200, corrections=0)
        after = snapshot(st, path)
        steps = st.list_run_steps(run_id)
        report["record_success"] = {
            "used_ids": used,
            "result": res,
            "before_weights": before,
            "after_weights": after,
            "delta": {k: round(after[k] - before[k], 6) for k in before},
            "final_step": steps[-1] if steps else None,
            "run_outcome": st.get_run(run_id).get("outcome"),
        }

        undo = eng.undo_feedback(run_id)
        restored = snapshot(st, path)
        report["undo"] = {
            "result": undo,
            "weights_after_undo": restored,
            "restored_exactly": restored == before,
            "max_abs_diff": max(abs(restored[k] - before[k]) for k in before),
        }

        con = sqlite3.connect(str(WORK_DB))
        try:
            ev = con.execute(
                "SELECT id, run_id, node_id, kind, weight, detail FROM events "
                "WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
        finally:
            con.close()
        report["events_still_present"] = [
            {"id": e[0], "run_id": e[1], "node_id": e[2], "kind": e[3],
             "weight": e[4], "detail": e[5]} for e in ev]
    finally:
        st.close()

    # 所有写入结束后再算一次，这才是试点库的最终状态哈希
    report["pilot_work_db"]["sha256_final"] = sha256(WORK_DB)
    report["pilot_work_db"]["sha256_changed_by_run"] = (
        report["pilot_work_db"]["sha256_at_copy"] != report["pilot_work_db"]["sha256_final"])

    report["formal_db"]["sha256_after"] = sha256(FORMAL_DB)
    report["formal_db"]["unchanged"] = (
        report["formal_db"]["sha256_before"] == report["formal_db"]["sha256_after"])

    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "ok": True,
        "out": str(OUT),
        "nodes_total": report["nodes_total"],
        "route_run_id": report["route"]["run_id"],
        "outcome_after_route": report["route"]["outcome_after_route"],
        "before": report["record_success"]["before_weights"],
        "after": report["record_success"]["after_weights"],
        "delta": report["record_success"]["delta"],
        "undo_restored_exactly": report["undo"]["restored_exactly"],
        "events_still_present": len(report["events_still_present"]),
        "pilot_sha256_final": report["pilot_work_db"]["sha256_final"],
        "pilot_sha256_changed_by_run": report["pilot_work_db"]["sha256_changed_by_run"],
        "formal_unchanged": report["formal_db"]["unchanged"],
        "integrity": report["pilot_integrity"]["integrity_check"],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
