#!/usr/bin/env python3
"""活动 WAL 并发读取压力测试：写入方持续写并 checkpoint，读取方反复取一致性快照。

用途：证明 eval_binding.open_ro 在活动 WAL 下既读得到最新数据，也不会撞文件锁、
不会抄到撕裂页。每次读取都做「库能打开 + 表在 + 行数可查 + 节点数不倒退」四项检查。

用法：
    python tools/wal_stress.py [轮数=200] [--json 输出文件]

退出码：0 全部读取成功且源 DB/WAL 未变、临时快照已清理；1 出现任一异常。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "01_框架"))
import eval_binding  # noqa: E402
import pheromone_engine as pe  # noqa: E402

SNAP_PREFIX = "evalbind_snap_"
QUIET_READS = 20


def sha256_file(p):
    p = Path(p)
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None


def deepest(exc):
    """剥到最里层异常，返回 (类型名, 消息头)，用来区分 WinError 33 与其他错误。"""
    seen = set()
    while True:
        if id(exc) in seen:
            return type(exc).__name__, str(exc)[:200]
        seen.add(id(exc))
        inner = getattr(exc, "orig", None) or exc.__cause__ or exc.__context__
        if inner is None:
            return type(exc).__name__, str(exc)[:200]
        exc = inner


def leftover_snapshots():
    tmp = Path(tempfile.gettempdir())
    return {str(p) for p in tmp.glob(SNAP_PREFIX + "*") if p.is_dir()}


def run(rounds):
    workdir = Path(tempfile.mkdtemp(prefix="wal_stress_"))
    db = workdir / "active.db"
    before_leftovers = leftover_snapshots()

    wcon = sqlite3.connect(db, timeout=10.0, check_same_thread=False)
    wcon.execute("PRAGMA journal_mode=WAL")
    wcon.execute("PRAGMA busy_timeout=10000")
    wcon.execute(f"PRAGMA user_version={pe.SCHEMA_VERSION}")
    wcon.execute("CREATE TABLE nodes (id INTEGER PRIMARY KEY, title TEXT, "
                 "trigger TEXT, status TEXT)")
    wcon.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY, query TEXT, path TEXT)")
    wcon.execute("INSERT INTO nodes (id, title, trigger, status) "
                 "VALUES (0, '种子节点', '种子', 'active')")
    wcon.commit()

    src_hashes_before = {
        "db": sha256_file(db),
        "wal": sha256_file(str(db) + "-wal"),
        "files": sorted(p.name for p in workdir.iterdir()),
    }

    stop = threading.Event()
    write_errors = []
    written = [1]

    def writer():
        i = 1
        while not stop.is_set():
            try:
                wcon.execute("INSERT INTO nodes (id, title, trigger, status) "
                             "VALUES (?, ?, ?, 'active')", (i, f"节点{i}", f"触发{i}"))
                wcon.execute("INSERT INTO runs (id, query, path) VALUES (?, ?, ?)",
                             (i, f"查询{i}", "[0]"))
                wcon.commit()
                written[0] = i + 1
                if i % 3 == 0:
                    wcon.execute("PRAGMA wal_checkpoint(PASSIVE)")
                i += 1
            except Exception as exc:  # noqa: BLE001
                write_errors.append(deepest(exc))
                time.sleep(0.001)
            time.sleep(0.001)

    th = threading.Thread(target=writer, daemon=True)
    th.start()
    time.sleep(0.05)

    errors = []
    counts = []
    integrity_checked = 0
    t0 = time.time()
    for n in range(rounds):
        try:
            con = eval_binding.open_ro(db)
            try:
                rows = con.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
                con.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
                ver = con.execute("PRAGMA user_version").fetchone()[0]
                if ver != pe.SCHEMA_VERSION:
                    raise AssertionError(f"user_version={ver}，快照不自洽")
                if n % 20 == 0:
                    res = con.execute("PRAGMA integrity_check").fetchone()[0]
                    integrity_checked += 1
                    if res != "ok":
                        raise AssertionError(f"integrity_check={res}")
            finally:
                con.close()
            counts.append(rows)
        except Exception as exc:  # noqa: BLE001
            kind, msg = deepest(exc)
            errors.append({"round": n, "type": kind, "msg": msg})
    elapsed = time.time() - t0
    stop.set()
    th.join(timeout=5)

    # 第二阶段：写入方已停，剩下的变化只可能来自读取方——用这一段判「源文件被读者改动」
    quiet_before = {
        "db": sha256_file(db),
        "wal": sha256_file(str(db) + "-wal"),
        "files": sorted(p.name for p in workdir.iterdir()),
    }
    quiet_ok = 0
    quiet_errors = []
    for n in range(QUIET_READS):
        try:
            con = eval_binding.open_ro(db)
            try:
                con.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
            finally:
                con.close()
            quiet_ok += 1
        except Exception as exc:  # noqa: BLE001
            kind, msg = deepest(exc)
            quiet_errors.append({"round": n, "type": kind, "msg": msg})
    quiet_after = {
        "db": sha256_file(db),
        "wal": sha256_file(str(db) + "-wal"),
        "files": sorted(p.name for p in workdir.iterdir()),
    }

    new_leftovers = leftover_snapshots() - before_leftovers
    regressions = sum(1 for a, b in zip(counts, counts[1:]) if b < a)
    wcon.close()
    shutil.rmtree(workdir, ignore_errors=True)

    return {
        "rounds": rounds,
        "ok": len(counts),
        "errors": len(errors),
        "error_types": sorted({e["type"] for e in errors}),
        "first_errors": errors[:5],
        "node_counts_first_last": [counts[0], counts[-1]] if counts else None,
        "count_regressions": regressions,
        "integrity_checked": integrity_checked,
        "written_rows": written[0],
        "write_errors": len(write_errors),
        "write_error_types": sorted({e[0] for e in write_errors}),
        "quiet_reads": QUIET_READS,
        "quiet_ok": quiet_ok,
        "quiet_errors": quiet_errors[:5],
        "src_db_unchanged": quiet_before["db"] == quiet_after["db"],
        "src_wal_unchanged": quiet_before["wal"] == quiet_after["wal"],
        "src_files_unchanged": quiet_before["files"] == quiet_after["files"],
        "src_hashes_before": quiet_before["db"],
        "src_hashes_after": quiet_after["db"],
        "sys_temp_leaked_snapshots": len(new_leftovers),
        "elapsed_s": round(elapsed, 3),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="活动 WAL 并发读取压力测试")
    ap.add_argument("rounds", nargs="?", type=int, default=200)
    ap.add_argument("--json", default=None, help="摘要写入该文件")
    args = ap.parse_args(argv)
    result = run(args.rounds)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    print(text)
    if args.json:
        Path(args.json).write_text(text + "\n", encoding="utf-8")
    bad = (result["errors"] or result["count_regressions"] or result["write_errors"]
           or result["quiet_errors"] or result["quiet_ok"] != QUIET_READS
           or not result["src_db_unchanged"] or not result["src_wal_unchanged"]
           or not result["src_files_unchanged"]
           or result["sys_temp_leaked_snapshots"])
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
