# -*- coding: utf-8 -*-
"""3.33 自检数据安全契约：默认临时库、非空库拒绝、force 显式放行、临时目录清理。

判定口径只看黑盒行为：退出码、自检结果 JSON、目标库六表逐行内容、磁盘残留。
不读 selftest 内部实现细节，也不改任何生产参数。
"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
for p in (HERE, HERE.parent / "tools"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import launcher as L  # noqa: E402

TABLES = ("nodes", "edges", "runs", "events", "tool_calls", "run_steps")
PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        PASS.append(name)
    else:
        FAIL.append(name)
        print(f"  FAIL {name} {detail}")


def snapshot(db: Path) -> dict:
    conn = sqlite3.connect(db)
    try:
        rows = {}
        for t in TABLES:
            try:
                rows[t] = [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY rowid")]
            except sqlite3.Error:
                rows[t] = []
        schema = conn.execute("PRAGMA user_version").fetchone()[0]
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        return {"rows": rows, "schema": schema, "integrity": integrity}
    finally:
        conn.close()


def temp_dirs() -> set[str]:
    return {p.name for p in Path(tempfile.gettempdir()).glob(L.SELFTEST_DIR_PREFIX + "*")}


def backup_files(base: Path) -> int:
    d = base / "备份"
    if not d.exists():
        return 0
    return len([p for p in d.iterdir() if p.is_file()])


def seed(db: Path, base: Path, n: int = 5) -> None:
    state = L.AppState(db, base=base)
    for i in range(n):
        state.add_node(f"知识{i + 1}", f"触发词{i + 1}", f"内容{i + 1}", "")


def read_result(base: Path) -> dict:
    return json.loads((base / "自检结果.json").read_text(encoding="utf-8"))


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        fake = tmp / "fake_install"
        (fake / "work").mkdir(parents=True)
        db = fake / "work" / "workspace.db"
        seed(db, fake, 5)

        before = snapshot(db)
        size0, mtime0 = db.stat().st_size, db.stat().st_mtime_ns
        backups0 = backup_files(fake)
        work0 = sorted(p.name for p in (fake / "work").iterdir())

        # A/B/C 默认自检
        dirs0 = temp_dirs()
        code = L.selftest(None, False, base=fake)
        res = read_result(fake)
        leftover = temp_dirs() - dirs0
        db_path = Path(res["db"]).resolve()
        temp_root = Path(tempfile.gettempdir()).resolve()
        after = snapshot(db)

        check("DEF_1_exit_zero", code == 0, f"code={code}")
        check("DEF_2_temp_flag_true", res.get("temp") is True, str(res.get("temp")))
        check("DEF_3_db_under_temp", temp_root in db_path.parents, str(db_path))
        check("DEF_4_db_not_install_work", db_path != db.resolve(), str(db_path))
        check("DEF_5_result_ok", res.get("ok") is True, str(res.get("ok")))
        check("DEF_6_version_current", res.get("version") == L.APP_VERSION, str(res.get("version")))
        check("DEF_7_forced_false", res.get("forced") is False, str(res.get("forced")))

        check("B_1_size_same", db.stat().st_size == size0)
        check("B_2_mtime_same", db.stat().st_mtime_ns == mtime0)
        check("B_3_tables_same", before["rows"] == after["rows"])
        check("B_4_schema_same", before["schema"] == after["schema"])
        check("B_5_integrity_same", before["integrity"] == after["integrity"] == "ok")
        check("B_6_no_backup_added", backup_files(fake) == backups0)
        check("B_7_work_dir_unchanged",
              sorted(p.name for p in (fake / "work").iterdir()) == work0,
              str(sorted(p.name for p in (fake / "work").iterdir())))

        check("C_1_no_temp_leftover", leftover == set(), str(sorted(leftover)))
        check("C_2_result_dir_removed", not db_path.parent.exists())

        # D 非空库拒绝
        dirs1 = temp_dirs()
        code2 = L.selftest(db, False, base=fake)
        res2 = read_result(fake)
        after2 = snapshot(db)
        check("D_1_exit_code_2", code2 == 2, f"code={code2}")
        check("D_2_refused_flag", res2.get("refused") is True, str(res2.get("refused")))
        check("D_3_reason_has_counts", "nodes=5" in str(res2.get("reason")), str(res2.get("reason")))
        check("D_4_db_size_same", db.stat().st_size == size0)
        check("D_5_db_tables_same", after2["rows"] == before["rows"])
        check("D_6_no_backup_added", backup_files(fake) == backups0)
        check("D_7_no_temp_leftover", temp_dirs() - dirs1 == set())

        # E force 只对指定库生效
        code3 = L.selftest(db, True, base=fake)
        res3 = read_result(fake)
        after3 = snapshot(db)
        check("E_1_exit_zero", code3 == 0, f"code={code3}")
        check("E_2_forced_flag", res3.get("forced") is True, str(res3.get("forced")))
        check("E_3_temp_false", res3.get("temp") is False, str(res3.get("temp")))
        check("E_4_nodes_6", len(after3["rows"]["nodes"]) == 6,
              f"nodes={len(after3['rows']['nodes'])}")
        check("E_5_target_db_is_named", Path(res3["db"]).resolve() == db.resolve())

        # F 异常退出清理
        dirs2 = temp_dirs()
        orig_route = L.AppState.route
        raised = False
        try:
            L.AppState.route = lambda self, q, k=5: (_ for _ in ()).throw(RuntimeError("boom"))
            try:
                L.selftest(None, False, base=fake)
            except RuntimeError:
                raised = True
        finally:
            L.AppState.route = orig_route
        check("F_1_exception_propagates", raised)
        check("F_2_no_temp_leftover_exception", temp_dirs() - dirs2 == set(),
              str(sorted(temp_dirs() - dirs2)))

        # G main() 端到端（install_dir 指向临时目录，绝不碰真安装目录）
        G_dir = tmp / "g_install"
        G_dir.mkdir()
        orig_install = L.install_dir
        try:
            L.install_dir = lambda: G_dir
            code4 = L.main(["--selftest"])
            res4 = read_result(G_dir)
        finally:
            L.install_dir = orig_install
        check("G_1_main_default_rc_zero", code4 == 0, f"code={code4}")
        check("G_2_main_db_in_temp",
              Path(res4["db"]).resolve() != (G_dir / "work" / "workspace.db").resolve(),
              str(res4["db"]))
        check("G_3_main_no_work_dir", not (G_dir / "work").exists())

        # H 空库允许、force 参数走 main 生效
        H_db = tmp / "empty.db"
        H_db.write_bytes(b"")
        orig_install2 = L.install_dir
        try:
            L.install_dir = lambda: fake
            code5 = L.main(["--selftest", "--db", str(H_db)])
            L.main(["--selftest", "--db", str(H_db)])
        finally:
            L.install_dir = orig_install2
        check("H_1_empty_db_allowed", code5 == 0, f"code={code5}")
        check("H_2_empty_db_got_one_node", len(snapshot(H_db)["rows"]["nodes"]) == 1)

        N_db = tmp / "named_force.db"
        orig_install3 = L.install_dir
        try:
            L.install_dir = lambda: fake
            code6 = L.main(["--selftest", "--db", str(N_db), "--force-selftest-write"])
            res6 = read_result(fake)
        finally:
            L.install_dir = orig_install3
        check("H_3_main_force_rc_zero", code6 == 0, f"code={code6}")
        check("H_4_main_force_flag_seen", res6.get("forced") is True, str(res6.get("forced")))

        # I 拒绝路径不得写入节点、run、event
        check("I_1_refuse_wrote_nothing",
              before["rows"] == after2["rows"])

    print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + ", ".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
