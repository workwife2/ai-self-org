"""构建干净样本库：剔除个人画像/偏好节点与全部使用痕迹，保留算法参数与技术节点。

用法: python tools/make_clean_sample.py [--force]
产出: 05_运行数据/clean_sample.db + 05_运行数据/clean_sample_manifest.json
"""
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "01_框架" / "pheromone.db"
DST = ROOT / "05_运行数据" / "clean_sample.db"
MANIFEST = ROOT / "05_运行数据" / "clean_sample_manifest.json"

PERSONAL_PREFIX = {
    "他-": "个人身份画像",
    "他在做-": "个人在办事项",
    "反感-": "个人偏好：反感",
    "协作-": "个人协作偏好",
    "跨设备-": "个人设备标识（含用户名/盘符/卷标）",
}
PERSONAL_TITLE_MARKERS = ["他纠正"]
DROP_TABLES = ["runs", "tool_calls", "events", "drafts", "merge_conflicts", "node_versions"]
MACHINE_MARKERS = ["XIAOMI", "ESD-USB", "YZ\\", "C:\\Users"]


def reason_of(title):
    for p, why in PERSONAL_PREFIX.items():
        if title.startswith(p):
            return p, why
    for m in PERSONAL_TITLE_MARKERS:
        if m in title:
            return m, "个人特征描述"
    return None, None


def main():
    if not SRC.exists():
        print(f"missing: {SRC}")
        return 2
    if DST.exists():
        if "--force" not in sys.argv:
            print(f"exists, use --force: {DST}")
            return 2
        DST.unlink()
    for side in ("-wal", "-shm"):
        p = Path(str(DST) + side)
        if p.exists():
            p.unlink()

    src = sqlite3.connect(str(SRC))
    dst = sqlite3.connect(str(DST))
    try:
        schema = [r[0] for r in src.execute(
            "select sql from sqlite_master where sql is not null and name not like 'sqlite_%'")]
        for stmt in schema:
            dst.execute(stmt)

        n_src = src.execute("select count(*) from nodes").fetchone()[0]
        excluded = []
        kept = []
        for nid, title in src.execute("select id,title from nodes order by id"):
            pre, why = reason_of(title or "")
            (excluded if pre else kept).append(
                {"id": nid, "title": title, "reason": why} if pre else (nid, title))

        kept_ids = [k[0] for k in kept]
        ncols = [c[1] for c in src.execute("pragma table_info(nodes)")]
        q = "insert into nodes (%s) values (%s)" % (",".join(ncols), ",".join("?" * len(ncols)))
        for row in src.execute("select %s from nodes order by id" % ",".join(ncols)):
            if row[0] in kept_ids:
                dst.execute(q, row)

        ecols = [c[1] for c in src.execute("pragma table_info(edges)")]
        eq = "insert into edges (%s) values (%s)" % (",".join(ecols), ",".join("?" * len(ecols)))
        edges_in = edges_out = 0
        for row in src.execute("select %s from edges" % ",".join(ecols)):
            d = dict(zip(ecols, row))
            ends = [d.get("src"), d.get("dst"), d.get("a"), d.get("b")]
            ends = [e for e in ends if e is not None]
            if len(ends) == 2 and all(e in kept_ids for e in ends):
                dst.execute(eq, row)
                edges_in += 1
            else:
                edges_out += 1

        pcols = [c[1] for c in src.execute("pragma table_info(params)")]
        pq = "insert into params (%s) values (%s)" % (",".join(pcols), ",".join("?" * len(pcols)))
        pcount = 0
        for row in src.execute("select %s from params" % ",".join(pcols)):
            dst.execute(pq, row)
            pcount += 1

        dst.execute("pragma user_version=%d" % src.execute("pragma user_version").fetchone()[0])
        dst.commit()
    finally:
        src.close()

    dst.execute("vacuum")
    dst.commit()

    integrity = dst.execute("pragma integrity_check").fetchone()[0]
    kept_rows = dst.execute("select id,title from nodes order by id").fetchall()
    holes = []
    for t in ("nodes", "edges", "params"):
        text_cols = [c[1] for c in dst.execute("pragma table_info(%s)" % t)
                     if c[2].upper().startswith("TEXT")]
        for col in text_cols:
            for nid, val in dst.execute("select rowid,%s from %s" % (col, t)):
                if not isinstance(val, str):
                    continue
                for m in MACHINE_MARKERS:
                    if m in val:
                        holes.append({"table": t, "column": col, "rowid": nid, "marker": m})
    dst.close()

    manifest = {
        "source": str(SRC), "output": str(DST),
        "schema_version": sqlite3.connect(str(DST)).execute("pragma user_version").fetchone()[0],
        "integrity": integrity,
        "nodes_source": n_src, "nodes_kept": len(kept_rows), "nodes_excluded": len(excluded),
        "edges_in": edges_in, "edges_out": edges_out,
        "params": pcount,
        "dropped_tables": DROP_TABLES, "machine_marker_hits": holes,
        "excluded": excluded,
    }
    MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in manifest.items() if k != "excluded"},
                     ensure_ascii=False, indent=2))
    print("excluded sample:", [{"id": e["id"], "title": e["title"]} for e in excluded[:5]], "...")
    ok = integrity == "ok" and len(holes) == 0
    print("verdict:", "CLEAN" if ok else "NEEDS_REVIEW")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
