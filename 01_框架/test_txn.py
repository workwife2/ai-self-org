"""P1(11) 事务与迁移回归测试：WAL / 批量反馈单事务 / 幂等 / schema 迁移。

用临时库跑，绝不碰主库。用法：
    python test_txn.py
"""
import hashlib
import os
import shutil
import sys
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
MAIN_DB = os.path.join(HERE, "pheromone.db")
sys.path.insert(0, HERE)

import pheromone_engine as m  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))


def fresh(tmp, name):
    p = os.path.join(tmp, name + ".db")
    return p


def main():
    tmp = tempfile.mkdtemp(prefix="txn_")
    try:
        # 1 WAL 生效
        st = m.Store(fresh(tmp, "wal"))
        mode = str(st.conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        check("WAL 已启用", mode == "wal", f"mode={mode}")
        st.close()

        # 2 schema 版本与默认阈值
        db1 = fresh(tmp, "ver")
        st = m.Store(db1)
        check("schema 版本与引擎常量一致", st.schema_version() == m.SCHEMA_VERSION,
              f"v={st.schema_version()}")
        check("合并阈值为 0.72", abs(st.get_param("merge_threshold") - 0.72) < 1e-9,
              f"{st.get_param('merge_threshold')}")
        st.close()

        # 3 旧默认 0.85 自动迁移，用户自定义值不动
        st = m.Store(db1)
        st.set_param("merge_threshold", 0.85)
        st.close()
        st = m.Store(db1)
        check("旧默认 0.85 迁移到 0.72",
              abs(st.get_param("merge_threshold") - 0.72) < 1e-9,
              f"{st.get_param('merge_threshold')}")
        st.set_param("merge_threshold", 0.66)
        st.close()
        st = m.Store(db1)
        check("用户自定义阈值不被覆盖",
              abs(st.get_param("merge_threshold") - 0.66) < 1e-9,
              f"{st.get_param('merge_threshold')}")
        st.close()

        # 4 批量反馈原子性：中途异常整体回滚
        db2 = fresh(tmp, "atomic")
        st = m.Store(db2)
        ids = [st.add_node(f"节点{i}", f"触发{i}", body=f"正文{i}") for i in range(3)]
        e = m.Engine(st)
        rid = st.log_run("测试查询", ids, [0.5, 0.4, 0.3], 3, 0.0, False)
        st.add_run_step(rid, 1, node_ids=ids)
        st.set_run_outcome(rid, "success", "user")
        before = {i: st.get_node(i)["pheromone"] for i in ids}

        orig = st.bump_edge

        def boom(*a, **k):
            raise RuntimeError("injected failure")

        st.bump_edge = boom
        raised = False
        try:
            e.record_feedback(rid, 1.0, used_ids=ids)
        except RuntimeError:
            raised = True
        finally:
            st.bump_edge = orig

        after = {i: st.get_node(i)["pheromone"] for i in ids}
        check("注入异常被抛出", raised)
        check("异常后权重全部回滚", all(abs(after[i] - before[i]) < 1e-12 for i in ids),
              f"before={before} after={after}")
        check("异常后 run 未标记已反馈", st.get_run(rid)["fed"] == 0,
              f"fed={st.get_run(rid)['fed']}")

        # 5 正常反馈：写入生效且幂等
        ok = e.record_feedback(rid, 1.0, used_ids=ids)
        check("正常反馈返回 True", ok is True)
        check("反馈后权重上涨",
              all(st.get_node(i)["pheromone"] > before[i] for i in ids),
              f"{[round(st.get_node(i)['pheromone'], 3) for i in ids]}")
        check("反馈后 run 标记已反馈", st.get_run(rid)["fed"] == 1)
        check("重复反馈返回 False", e.record_feedback(rid, 1.0, used_ids=ids) is False)
        st.close()

        # 6 不存在的 run
        st = m.Store(db2)
        check("不存在的 run 返回 False",
              m.Engine(st).record_feedback(999999, 1.0, used_ids=[1]) is False)
        st.close()

        # 7 连接不得改写库文件：同一份对象，跑前跑后 sha256 必须相等
        def sha256(p):
            h = hashlib.sha256()
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            return h.hexdigest()

        pure = os.path.join(tmp, "connect_pure.db")
        # 源库取上一项刚关闭的那个：干净基线下本就没有个人主库，这一项不能依赖它存在
        shutil.copy2(db2, pure)
        before_sha = sha256(pure)
        st = m.Store(pure)
        st.close()
        after_sha = sha256(pure)
        check("连接不改写库文件（sha256 前后相等）", before_sha == after_sha,
              f"{before_sha[:12]}->{after_sha[:12]}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 60)
    print(f"通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
