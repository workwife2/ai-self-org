# -*- coding: utf-8 -*-
"""3.10 P1-08R 路由因果契约测试。

锁住这些行为：
  - known_only 只给对照实验用，不改变生产默认 route 的打分与排序；
  - 库外二元组不进 known-only 查询范数，加库外词不该拉低库内得分，但要单独计数；
  - 打乱蚂蚁票只切断「票与语义的对应」，键集合与总量不变；
  - 同一 seed 重复运行排序一致；
  - 同分破平局按内容定，换 id 不改谁在前；
  - route / record_feedback 不触发蒸发；
  - 干净样本库仍是 0 runs / 0 events / 0 tool_calls。

测试替身说明：tie 测试里替换了 TextIndex.similarity 的打分函数，因为要测的是
排序规则本身，不是打分。打分另有 test_route_status 覆盖。
"""
import contextlib
import hashlib
import io
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for p in (HERE, ROOT / "tools"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import pheromone_engine as m  # noqa: E402
import test_fixtures as fx  # noqa: E402

PASS, FAIL = [], []
CLEAN_DB = ROOT / "05_运行数据" / "clean_sample.db"
Q = "夹具节点 3 数据迁移"
Q_OOD = Q + " kubernetes pod rust borrow checker 量子色动力学"


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print(f"[PASS] {name}")
    else:
        FAIL.append(name)
        print(f"[FAIL] {name} {detail}")


def best_of(sim):
    return max(sim.values() or [0.0])


def main():
    tmp = Path(tempfile.mkdtemp(prefix="route_causality_"))
    try:
        db = tmp / "c.db"
        ids = fx.build_sample_db(db, n_nodes=20)
        st = m.Store(str(db))
        eng = m.Engine(st, seed=0)
        nodes, idx = eng._index()

        # 1. 生产默认 route 用全范数：best 与 TextIndex.similarity 默认档一致
        r_def = eng.route(Q)
        full = idx.similarity(Q)
        check("default_route_uses_full_norm",
              abs(r_def.best_similarity - best_of(full)) < 1e-12,
              f"{r_def.best_similarity} vs {best_of(full)}")

        # 2. 显式传 sim_mode="default" 与不传等价。
        #    每次比较都用新建引擎：Engine.rng 带状态，连调两次抽样会前进。
        r_def2 = m.Engine(m.Store(str(db)), seed=0).route(Q, sim_mode="default")
        check("default_and_explicit_default_equal",
              [n["id"] for n in r_def.nodes] == [n["id"] for n in r_def2.nodes]
              and abs(r_def.best_similarity - r_def2.best_similarity) < 1e-12)

        # 3. 库外词确实拉低默认档得分（污染存在，不是猜的）
        check("unknown_grams_dilute_default",
              best_of(idx.similarity(Q_OOD)) < best_of(full),
              f"{best_of(idx.similarity(Q_OOD))} !< {best_of(full)}")

        # 4. known-only 档不被库外词拉低
        ko_k = best_of(idx.similarity(Q, known_only=True))
        ko_x = best_of(idx.similarity(Q_OOD, known_only=True))
        check("known_only_ignores_unknown_grams", abs(ko_k - ko_x) < 1e-12,
              f"{ko_k} vs {ko_x}")

        # 5. 库外词单独计数，不悄悄丢
        prof = idx.query_profile(Q_OOD)
        prof_known = idx.query_profile(Q)
        check("known_only_counts_unknown_separately",
              prof["unknown"] > 0 and prof["known"] == prof_known["known"]
              and prof["known"] + prof["unknown"] == prof["grams"],
              f"{prof} vs {prof_known}")

        # 6. route 的 known_only 档与 TextIndex 的 known-only 打分一致
        r_ko = eng.route(Q, sim_mode="known_only")
        check("route_known_only_matches_index", abs(r_ko.best_similarity - ko_k) < 1e-12,
              f"{r_ko.best_similarity} vs {ko_k}")

        # 7-10. 打乱蚂蚁票：键集合不变、总量不变、同 seed 稳定、不同 seed 有差异
        base = {1: 3.0, 2: 5.0, 3: 2.0, 4: 1.0}
        s0 = m._shuffle_counts(base, 0)
        s0b = m._shuffle_counts(base, 0)
        s1 = m._shuffle_counts(base, 1)
        check("shuffle_keeps_keys", set(s0) == set(base))
        check("shuffle_keeps_total",
              abs(sum(s0.values()) - sum(base.values())) < 1e-12
              and sorted(s0.values()) == sorted(base.values()))
        check("shuffle_seed_stable", s0 == s0b)
        check("shuffle_seed_changes_assignment", s0 != s1)

        # 11. route 层：同一 seed、每次新建引擎，排序一致。
        #     只传 ant_shuffle_seed 不够：蚂蚁行走仍用会推进的 Engine.rng。
        r_a = m.Engine(m.Store(str(db)), seed=0).route(Q, ant_shuffle_seed=0)
        r_b = m.Engine(m.Store(str(db)), seed=0).route(Q, ant_shuffle_seed=0)
        check("route_same_seed_same_order",
              [n["id"] for n in r_a.nodes] == [n["id"] for n in r_b.nodes],
              f"{[n['id'] for n in r_a.nodes]} vs {[n['id'] for n in r_b.nodes]}")

        # 12. 破平局键只看内容，不看 id
        n1 = {"id": 1, "title": "甲节点", "trigger": "甲触发"}
        n2 = {"id": 999, "title": "甲节点", "trigger": "甲触发"}
        n3 = {"id": 1, "title": "乙节点", "trigger": "乙触发"}
        check("tie_key_content_only",
              m._tie_key(n1) == m._tie_key(n2) and m._tie_key(n1) != m._tie_key(n3))

        # 13. 同分时换 id 不固定偏向小 id
        title_first = tie_probe(tmp, [("甲节点", "甲触发"), ("乙节点", "乙触发")])
        title_first_swapped = tie_probe(tmp, [("乙节点", "乙触发"), ("甲节点", "甲触发")])
        check("tie_order_independent_of_id",
              title_first == title_first_swapped and title_first is not None,
              f"{title_first} vs {title_first_swapped}")

        # 14-15. route / record_feedback 不触发蒸发（eps 不变）
        eps0 = st.params()["eps"]
        r_f = eng.route(Q)
        eps1 = st.params()["eps"]
        eng.record_feedback(r_f.run_id, 1.0, used_ids=[n["id"] for n in r_f.nodes],
                            source="synthetic")
        eps2 = st.params()["eps"]
        check("no_evaporate_on_route", abs(eps0 - eps1) < 1e-12, f"{eps0} {eps1}")
        check("no_evaporate_on_feedback", abs(eps1 - eps2) < 1e-12, f"{eps1} {eps2}")
        st.close()

        # 16-22. 干净样本库：只读环境也要能读，源库一个字节都不许动
        check_source_db()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    return 0 if not FAIL else 1


SIDE_SUFFIXES = ("-wal", "-shm", "-journal")
DIRECT_CONNECT = re.compile(r"sqlite3\.connect\(\s*(str\()?\s*CLEAN_DB")


def _sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _side_files(db):
    return [Path(str(db) + s).name for s in SIDE_SUFFIXES if Path(str(db) + s).exists()]


def _copy_db_bytes(src, dst):
    """纯字节复制，不经 SQLite：源库不会被打开，也就不可能产生侧文件。"""
    shutil.copyfile(src, dst)
    for s in SIDE_SUFFIXES:
        if Path(str(src) + s).exists():
            shutil.copyfile(str(src) + s, str(dst) + s)


def _ro_uri(p):
    return f"file:{Path(p).as_posix()}?mode=ro&immutable=1"


def check_source_db():
    """源库只读可读、且一个字节都不动。

    只读检出（CI 挂载、光盘、只读盘）上 `sqlite3.connect(源库)` 会因 WAL/SHM
    侧文件写不进去而失败；正确做法是先纯字节复制，或 immutable 只读打开。
    """
    if not CLEAN_DB.exists():
        check("clean_sample_ledger_empty", False, "干净样本库不存在")
        return
    before_sha = _sha256(CLEAN_DB)
    before_mtime = CLEAN_DB.stat().st_mtime_ns
    before_side = _side_files(CLEAN_DB)

    # ① 副本上随便开：纯字节复制，不碰源库
    with tempfile.TemporaryDirectory(prefix="clean_copy_") as t:
        copy = Path(t) / "copy.db"
        _copy_db_bytes(CLEAN_DB, copy)
        conn = sqlite3.connect(str(copy))
        try:
            counts = {k: conn.execute(f"SELECT COUNT(*) FROM {k}").fetchone()[0]
                      for k in ("runs", "events", "tool_calls")}
        finally:
            conn.close()
    check("clean_sample_ledger_empty",
          counts == {"runs": 0, "events": 0, "tool_calls": 0}, str(counts))

    # ② immutable 只读打开源库：不加锁、不建侧文件
    try:
        conn = sqlite3.connect(_ro_uri(CLEAN_DB), uri=True)
        try:
            n_nodes = conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
        finally:
            conn.close()
        check("source_db_readonly_open", n_nodes > 0, f"nodes={n_nodes}")
    except Exception as e:
        check("source_db_readonly_open", False, f"{type(e).__name__}: {e}")

    # ③ 只读属性的副本（模拟只读检出的文件权限）
    with tempfile.TemporaryDirectory(prefix="clean_ro_") as t:
        ro = Path(t) / "ro.db"
        _copy_db_bytes(CLEAN_DB, ro)
        os.chmod(ro, 0o444)
        try:
            conn = sqlite3.connect(_ro_uri(ro), uri=True)
            try:
                n_ro = conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
            finally:
                conn.close()
            check("readonly_file_still_readable", n_ro == n_nodes, f"{n_ro} vs {n_nodes}")
        except Exception as e:
            check("readonly_file_still_readable", False, f"{type(e).__name__}: {e}")
        finally:
            os.chmod(ro, 0o644)

    after_side = _side_files(CLEAN_DB)
    check("source_db_untouched", _sha256(CLEAN_DB) == before_sha)
    check("source_db_mtime_untouched", CLEAN_DB.stat().st_mtime_ns == before_mtime)
    check("source_db_no_side_files", before_side == [] and after_side == [],
          f"before={before_side} after={after_side}")

    # ④ 静态扫描：不许再有直连源库的写法（防以后改回去）
    offenders = []
    for f in sorted(HERE.glob("test_*.py")):
        text = f.read_text(encoding="utf-8", errors="replace")
        for i, line in enumerate(text.splitlines(), 1):
            if DIRECT_CONNECT.search(line):
                offenders.append(f"{f.name}:{i}")
    check("no_direct_connect_to_clean_db", not offenders, "、".join(offenders) or "ok")


def tie_probe(tmp, contents):
    """两个节点、同分、cand_pool=1：返回排在最前的节点标题。"""
    db = tmp / f"tie_{abs(hash(tuple(contents))) % 10**8}.db"
    st = m.Store(str(db))
    try:
        st.set_param("cand_pool", 1)
        st.set_param("top_k", 1)
        for (title, trigger) in contents:
            st.add_node(title=title, trigger=trigger, body="同分测试正文")
        eng = m.Engine(st, seed=0)
        ids = [n["id"] for n in st.active_nodes()]
        orig = m.TextIndex.similarity

        def flat(self, query, known_only=False):
            return {i: 0.5 for i in ids}

        m.TextIndex.similarity = flat
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                r = eng.route("同分测试查询")
        finally:
            m.TextIndex.similarity = orig
        return r.nodes[0]["title"] if r.nodes else None
    finally:
        st.close()


if __name__ == "__main__":
    sys.exit(main())
