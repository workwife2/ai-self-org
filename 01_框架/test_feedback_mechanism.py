# -*- coding: utf-8 -*-
"""P2-03 学习信号接入契约测试（预注册，先红后绿）。

A 主判据：τ 放大 2 倍后 ant_vote 与 blend 都必须变化（当前窄库必红）
B 防饿死：τ 放大 2/5/10 倍时每个入选项票数都必须 > 0
C 回归：同种子两次完全一致；τ 放大不改变 Top-1

窄库 = 节点数 <= walk_len，此时蚂蚁 4 步正好踩满全部候选，
每只蚂蚁踩到的点集合相同，票数恒为 1/M，τ 只影响先踩谁、不影响踩谁。
"""
import json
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
QUERY = "夹具节点 3 数据迁移"
NARROW = 4
K_ALL = 50


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print(f"[PASS] {name}")
    else:
        FAIL.append(name)
        print(f"[FAIL] {name} {detail}")


def run_once(tmp, n_nodes, tag, amp=None, mult=1, walk_len=None, seed=0):
    db = tmp / f"{tag}.db"
    ids = fx.build_sample_db(db, n_nodes=n_nodes)
    st = m.Store(str(db))
    if amp is not None and mult != 1:
        cur = float(st.conn.execute("SELECT pheromone FROM nodes WHERE id=?", (amp,)).fetchone()[0])
        st.conn.execute("UPDATE nodes SET pheromone=? WHERE id=?", (cur * mult, amp))
    if walk_len is not None:
        st.conn.execute("UPDATE params SET v=? WHERE k='walk_len'", (float(walk_len),))
    st.conn.commit()
    eng = m.Engine(st, seed=seed)
    r = eng.route(QUERY, k=K_ALL)
    rec = st.get_run(r.run_id)
    st.conn.close()
    ev = json.loads(rec["evidence"] or "[]")
    return {
        "ids": ids,
        "candidates": r.candidates,
        "votes": {e["id"]: e["ant_vote"] for e in ev},
        "blend": {e["id"]: e["blend"] for e in ev},
        "order": [e["id"] for e in ev],
    }


def max_delta(a, b):
    keys = set(a) | set(b)
    return max(abs(a.get(k, 0.0) - b.get(k, 0.0)) for k in keys) if keys else 0.0


def main():
    tmp_ctx = tempfile.TemporaryDirectory(prefix="feedback_mech_")
    tmp = Path(tmp_ctx.name)
    print("P2-03 学习信号接入契约测试")
    print(f"窄库节点数={NARROW}  query={QUERY}")
    try:
        base = run_once(tmp, NARROW, "base")
        print(f"诊断：窄库候选数={base['candidates']} 票数={base['votes']}")
        anchor = base["ids"][0]

        amp2 = run_once(tmp, NARROW, "amp2", amp=anchor, mult=2)
        check("A1_tau_x2_changes_ant_vote",
              max_delta(amp2["votes"], base["votes"]) > 1e-9,
              f"Δvote={max_delta(amp2['votes'], base['votes']):.10f} "
              f"{base['votes']} -> {amp2['votes']}")
        check("A2_tau_x2_changes_blend",
              max_delta(amp2["blend"], base["blend"]) > 1e-9,
              f"Δblend={max_delta(amp2['blend'], base['blend']):.10f}")

        for mult in (2, 5, 10):
            r = run_once(tmp, NARROW, f"starve{mult}", amp=anchor, mult=mult)
            zero = {k: v for k, v in r["votes"].items() if v <= 0}
            check(f"B1_no_starvation_tau_x{mult}", not zero,
                  f"票数归零的节点={zero} 全部={r['votes']}")

        again = run_once(tmp, NARROW, "again")
        check("C1_same_seed_identical",
              again["order"] == base["order"] and again["votes"] == base["votes"],
              f"{base['order']} vs {again['order']}")
        check("C2_top1_invariant_under_tau_x2",
              amp2["order"][:1] == base["order"][:1],
              f"{base['order'][:1]} -> {amp2['order'][:1]}")
    finally:
        tmp_ctx.cleanup()

    print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
