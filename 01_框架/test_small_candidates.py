# -*- coding: utf-8 -*-
"""P2-04 小候选集与混合候选契约测试（预注册，先红后绿）。

覆盖 R1：
- M=2：全部正相似候选票数必须 > 0（现状：步数为 0，第二个节点饿死）
- M=3：票数必须分化；近似同分时反馈可提升；明显优势下 τ×2 不翻转
- 混合：零相似候选不得分走游走票；混合下 τ×2 必须能改变正相似票数
- 100 固定种子：Top-1 翻转、归零、确定性

判定口径全部来自 route() 写回的 evidence，不复算引擎内部公式。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for p in (HERE, ROOT / "tools"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import pheromone_engine as m  # noqa: E402

QUERY = "日志排查"
K_ALL = 50
N_SEEDS = 100

POS_STRONG = ("日志排查", "日志排查 触发", "说明")
POS_MID = ("日志记录", "日志 触发", "说明")
POS_WEAK = ("每日日志", "日志 触发", "说明")
ZERO_A = ("单元测试", "单测 触发", "说明")
ZERO_B = ("编码转换", "转码 触发", "说明")
ZERO_C = ("路径规范", "路径 触发", "说明")

S_M2_ONLY = [POS_STRONG, POS_MID]
S_M2_MIXED = [POS_STRONG, POS_MID, ZERO_A, ZERO_B, ZERO_C]
S_M3_ONLY = [POS_STRONG, POS_MID, POS_WEAK]
S_M3_MIXED = [POS_STRONG, POS_MID, POS_WEAK, ZERO_A, ZERO_B]

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print(f"[PASS] {name}")
    else:
        FAIL.append(name)
        print(f"[FAIL] {name} {detail}")


def build(db: Path, nodes):
    if db.exists():
        db.unlink()
    st = m.Store(str(db))
    try:
        return [st.add_node(title=t, trigger=g, body=b) for t, g, b in nodes]
    finally:
        st.close()


def measure(db: Path, seed: int = 0, amps=None):
    """每次都把信息素复位到 tau_init，保证各次对照只差 amps。"""
    st = m.Store(str(db))
    try:
        init = float(st.conn.execute(
            "SELECT v FROM params WHERE k='tau_init'").fetchone()[0])
        st.conn.execute("UPDATE nodes SET pheromone=?", (init,))
        for nid, mult in (amps or {}).items():
            st.conn.execute("UPDATE nodes SET pheromone=? WHERE id=?",
                            (init * mult, nid))
        st.conn.commit()
        eng = m.Engine(st, seed=seed)
        nodes, idx = eng._index()
        sim = idx.similarity(QUERY)
        r = eng.route(QUERY, k=K_ALL)
        rec = st.get_run(r.run_id)
        ev = json.loads(rec["evidence"] or "[]")
        votes = {e["id"]: e["ant_vote"] for e in ev}
        ids = [n["id"] for n in nodes]
        return {
            "ids": ids,
            "sim": {i: sim[i] for i in ids},
            "M": sum(1 for i in ids if sim[i] > 0),
            "votes": votes,
            "blend": {e["id"]: e["blend"] for e in ev},
            "order": [e["id"] for e in ev],
            "zero_share": 1.0 - sum(votes.values()),
            "starved": [i for i in ids if sim[i] > 0 and votes.get(i, 0.0) <= 0],
            "run_id": r.run_id,
        }
    finally:
        st.conn.close()


def positives(b):
    return [i for i in b["ids"] if b["sim"][i] > 0]


def max_delta(a, b):
    keys = set(a) | set(b)
    return max(abs(a.get(k, 0.0) - b.get(k, 0.0)) for k in keys) if keys else 0.0


def sweep(db: Path, mult: int, pick="weak", n=N_SEEDS):
    """n 个种子：放大最弱/最强正相似候选的 τ，统计翻转、归零、确定性。"""
    flips = zero_runs = starve_runs = det_fail = 0
    samples = []
    for seed in range(n):
        base = measure(db, seed=seed)
        pos = positives(base)
        target = min(pos, key=lambda i: base["sim"][i]) if pick == "weak" \
            else max(pos, key=lambda i: base["sim"][i])
        r = measure(db, seed=seed, amps={target: mult})
        if r["order"][:1] != base["order"][:1]:
            flips += 1
            if len(samples) < 3:
                samples.append({"seed": seed, "base": base["order"][:3],
                                "amp": r["order"][:3]})
        if r["zero_share"] > 1e-9:
            zero_runs += 1
        if r["starved"]:
            starve_runs += 1
        again = measure(db, seed=seed, amps={target: mult})
        if again["order"] != r["order"] or again["votes"] != r["votes"]:
            det_fail += 1
    return {"mult": mult, "n": n, "flips": flips, "zero_runs": zero_runs,
            "starve_runs": starve_runs, "det_fail": det_fail,
            "samples": samples}


def main():
    tmp_ctx = tempfile.TemporaryDirectory(prefix="p204_contract_")
    tmp = Path(tmp_ctx.name)
    print(f"P2-04 小候选集契约  query={QUERY}  种子数={N_SEEDS}")
    summary = {"query": QUERY, "n_seeds": N_SEEDS}
    try:
        # ---------- M=2 单库 ----------
        db = tmp / "m2.db"
        build(db, S_M2_ONLY)
        m2 = measure(db)
        print(f"\n[M=2] sim={ {k: round(v, 6) for k, v in m2['sim'].items()} }")
        print(f"      票数={m2['votes']} 饿死={m2['starved']}")
        summary["m2"] = {"votes": m2["votes"], "starved": m2["starved"]}
        check("M2_1_runs_without_feedback", m2["run_id"] > 0)
        check("M2_2_all_positive_have_votes",
              not m2["starved"], f"票数归零={m2['starved']} 票数={m2['votes']}")
        again = measure(db)
        check("M2_3_same_seed_identical",
              again["order"] == m2["order"] and again["votes"] == m2["votes"])
        m2_big = measure(db, amps={positives(m2)[-1]: 10})
        print(f"      τ最弱×10 顺序={m2_big['order']} 票数={m2_big['votes']}")
        check("M2_4_top1_invariant_under_tau_x10",
              m2_big["order"][:1] == m2["order"][:1],
              f"{m2['order'][:1]} -> {m2_big['order'][:1]}")

        # ---------- M=3 单库 ----------
        db = tmp / "m3.db"
        build(db, S_M3_ONLY)
        m3 = measure(db)
        print(f"\n[M=3] sim={ {k: round(v, 6) for k, v in m3['sim'].items()} }")
        print(f"      票数={m3['votes']} 顺序={m3['order']}")
        summary["m3"] = {"votes": m3["votes"], "order": m3["order"]}
        check("M3_1_votes_differentiated",
              len(set(round(v, 6) for v in m3["votes"].values())) > 1,
              f"票数全等={m3['votes']}")
        check("M3_2_all_positive_have_votes", not m3["starved"],
              f"票数归零={m3['starved']}")
        check("M3_3_same_seed_identical",
              measure(db)["order"] == m3["order"])

        # 近似同分：第二、三名 sim 完全相等，反馈把其中一个抬上来才算学到了
        tie = [i for i in m3["ids"]
               if m3["sim"][i] > 0 and abs(m3["sim"][i] - max(m3["sim"].values())) > 1e-9]
        tie_sims = [round(m3["sim"][i], 6) for i in tie]
        near_equal = len(set(tie_sims)) == 1
        print(f"      近似同分候选={tie} sim={tie_sims}")
        lift_target = m3["order"][-1]
        lifted = measure(db, amps={lift_target: 2})
        print(f"      放大末位({lift_target})×2 顺序={lifted['order']}")
        # 近似同分只要求同分者之间换位，不要求翻越文本相似度明显更高的第一名
        check("M3_4_near_tie_feedback_lifts_second",
              near_equal
              and lifted["order"].index(lift_target) < m3["order"].index(lift_target),
              f"近似同分={near_equal} {m3['order']} -> {lifted['order']}")

        # 明显文本优势：第一名 sim 远高于其余，τ×2 不得翻转
        strong = max(m3["ids"], key=lambda i: m3["sim"][i])
        gap = m3["sim"][strong] / max(m3["sim"][i] for i in positives(m3)
                                      if i != strong)
        print(f"      明显优势节点={strong} sim比={gap:.3f}")
        weak_amp = measure(db, amps={lift_target: 2})
        check("M3_5_dominant_top1_survives_tau_x2",
              gap >= 1.5 and weak_amp["order"][:1] == [strong],
              f"sim比={gap:.3f} {m3['order'][:1]} -> {weak_amp['order'][:1]}")

        # ---------- 混合候选 ----------
        db = tmp / "mix.db"
        build(db, S_M3_MIXED)
        mix = measure(db)
        print(f"\n[混合] sim={ {k: round(v, 6) for k, v in mix['sim'].items()} }")
        print(f"      票数={mix['votes']} 零相似占票={mix['zero_share']:.6f} "
              f"顺序={mix['order']}")
        summary["mix"] = {"votes": mix["votes"], "zero_share": mix["zero_share"],
                          "order": mix["order"]}
        check("MIX_1_zero_similarity_not_in_output",
              all(mix["sim"][i] > 0 for i in mix["order"]),
              f"输出含零相似节点={mix['order']}")
        check("MIX_2_zero_similarity_gets_no_votes",
              abs(mix["zero_share"]) < 1e-6,
              f"零相似占走游走票={mix['zero_share']:.6f}")
        pos = positives(mix)
        amp = measure(db, amps={pos[-1]: 2})
        d = max_delta(amp["votes"], mix["votes"])
        print(f"      放大末位正相似×2 Δvote={d:.6f} 顺序={amp['order']}")
        check("MIX_3_tau_x2_changes_positive_votes", d > 1e-9,
              f"Δvote={d:.10f} {mix['votes']} -> {amp['votes']}")
        check("MIX_4_dominant_top1_survives_tau_x2",
              amp["order"][:1] == mix["order"][:1],
              f"{mix['order'][:1]} -> {amp['order'][:1]}")

        # ---------- 100 固定种子 ----------
        db3 = tmp / "s_m3.db"
        build(db3, S_M3_ONLY)
        s3_2 = sweep(db3, 2)
        print(f"\n[100种子 M=3] τ×2 翻转={s3_2['flips']} 零相似占票={s3_2['zero_runs']} "
              f"正相似饿死={s3_2['starve_runs']} 确定性失败={s3_2['det_fail']}")
        summary["seed_m3_x2"] = s3_2
        check("SEED_1_dominant_no_flip_m3_tau_x2", s3_2["flips"] == 0,
              f"翻转={s3_2['flips']}/{N_SEEDS} 样例={s3_2['samples']}")
        check("SEED_2_deterministic_m3", s3_2["det_fail"] == 0,
              f"确定性失败={s3_2['det_fail']}")
        check("SEED_3_no_starvation_m3_tau_x2", s3_2["starve_runs"] == 0,
              f"饿死运行数={s3_2['starve_runs']}")

        s3_10 = sweep(db3, 10)
        print(f"[100种子 M=3] τ×10 翻转={s3_10['flips']} 饿死={s3_10['starve_runs']} "
              f"确定性失败={s3_10['det_fail']}")
        summary["seed_m3_x10"] = s3_10
        check("SEED_4_deterministic_m3_tau_x10", s3_10["det_fail"] == 0)

        dbm = tmp / "s_mix.db"
        build(dbm, S_M2_MIXED)
        sm_2 = sweep(dbm, 2)
        print(f"[100种子 混合] τ×2 翻转={sm_2['flips']} 零相似占票={sm_2['zero_runs']} "
              f"饿死={sm_2['starve_runs']} 确定性失败={sm_2['det_fail']}")
        summary["seed_mix_x2"] = sm_2
        check("SEED_5_zero_share_never_mix", sm_2["zero_runs"] == 0,
              f"零相似占票运行数={sm_2['zero_runs']}/{N_SEEDS}")
        check("SEED_6_no_starvation_mix", sm_2["starve_runs"] == 0,
              f"饿死运行数={sm_2['starve_runs']}")
        check("SEED_7_deterministic_mix", sm_2["det_fail"] == 0)
    finally:
        tmp_ctx.cleanup()

    # 默认写临时目录，避免每次跑门禁都改工作树；需要留证据时用 P204_SUMMARY 指到交付目录
    out = Path(os.environ.get(
        "P204_SUMMARY", str(Path(tempfile.gettempdir()) / "p204_smallset_summary.json")))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + ", ".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
