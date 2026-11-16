# -*- coding: utf-8 -*-
"""P2-03 学习信号接入机制对照研究（预注册 C0/C1/C2/C3）。

C0 基线：照抄生产（排除已访问、walk_len 步、blend=0.5*vote+0.5*sim）
C1 缩短游走：steps=min(walk_len-1, M-2)，保证至少一个候选踩不到
C2 允许重访：cand=ids 不排除，τ 每步都参与
C3 τ 入公式：游走同 C0，blend=0.5*vote+0.5*sim+w3*(tau/max_tau)

闸门一：C0 影子必须与生产 route 同种子逐位一致，否则中止、不出选型。
闸门二：四机制 × 4 档世界 × 100 种子 × τ×1/2/5/10，按 A/B/C 判据顺序排除。
"""
import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FRAME = ROOT / "01_框架"
for _p in (FRAME, HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import pheromone_engine as pe  # noqa: E402
import test_fixtures as fx  # noqa: E402

OUT_DIR = ROOT.parent / "自组织_skills_3.28"
WORLDS = [4, 5, 7, 20]
MULTS = [1, 2, 5, 10]
SEEDS = list(range(100))
QUERY = "夹具节点 3 数据迁移"
W3 = 0.25


def build(n_nodes, tag):
    db = OUT_DIR / f"study_{tag}.db"
    if db.exists():
        db.unlink()
    ids = fx.build_sample_db(db, n_nodes=n_nodes)
    return db, ids


def shadow(store, query, seed, mech, mult=1, amp_id=None):
    """复刻 Engine.route 的池构造/游走/blend，只把机制差异点参数化。"""
    p = store.params()
    nodes = store.active_nodes()
    idx = pe.TextIndex({n["id"]: f'{n["title"]} {n["trigger"]}' for n in nodes})
    sim = idx.similarity(query)
    by_id = {n["id"]: n for n in nodes}
    rng = random.Random(seed)
    ranked = sorted(nodes, key=lambda n: (-sim[n["id"]], pe._tie_key(n)))
    pool = ranked[: int(p["cand_pool"])]
    rest = [n for n in nodes if n["id"] not in {x["id"] for x in pool}]
    if rest:
        rng.shuffle(rest)
        pool += rest[: max(1, int(p["cand_pool"]) // 3)]
    ids = [n["id"] for n in pool]
    M = len(ids)
    edges = store.edge_map(ids)
    tau = {i: by_id[i]["pheromone"] for i in ids}
    if amp_id is not None and mult != 1:
        tau[amp_id] = tau[amp_id] * mult
    walk_len = int(p["walk_len"])
    if mech == "C1":
        steps = max(0, min(walk_len - 1, M - 2))
    else:
        steps = walk_len - 1
    counts = {i: 0.0 for i in ids}
    for _ in range(int(p["ants"])):
        w0 = [max(sim[i], 1e-6) ** p["beta"] for i in ids]
        cur = pe._sample(ids, w0, rng)
        seen = [cur]
        counts[cur] += 1.0
        for _s in range(steps):
            if mech == "C2":
                cand = list(ids)
            else:
                cand = [i for i in ids if i not in seen] or ids
            w = []
            for j in cand:
                t = tau[j] ** p["alpha"]
                s = max(sim[j], 1e-6) ** p["beta"]
                e = 1.0 + edges.get((cur, j), 0.0)
                w.append(t * s * (e ** p["gamma"]))
            nxt = pe._sample(cand, w, rng)
            counts[nxt] += 1.0
            seen.append(nxt)
            cur = nxt
    total = sum(counts.values()) or 1.0
    vote = {i: counts[i] / total for i in ids}
    maxtau = max(tau.values()) or 1.0
    if mech == "C3":
        blend = {i: 0.5 * vote[i] + 0.5 * sim[i] + W3 * (tau[i] / maxtau) for i in ids}
    else:
        blend = {i: 0.5 * vote[i] + 0.5 * sim[i] for i in ids}
    order = sorted(ids, key=lambda i: (-blend[i], pe._tie_key(by_id[i])))
    elig = [i for i in order if sim[i] > 0]
    return {"ids": ids, "vote": vote, "blend": blend, "order": order,
            "elig": elig, "sim": sim, "M": M, "steps": steps}


def prod_order(store, query, seed, k=50):
    eng = pe.Engine(store, seed=seed)
    r = eng.route(query, k=k)
    rec = store.get_run(r.run_id)
    ev = json.loads(rec["evidence"] or "[]")
    return [e["id"] for e in ev]


def main():
    lines = []
    def say(s=""):
        lines.append(str(s))
        print(s)

    say("P2-03 学习信号接入机制对照研究")
    say("世界=%s 种子=100 查询=%s 机制=C0/C1/C2/C3" % (WORLDS, QUERY))
    gate_rows = []
    for n in WORLDS:
        db, ids = build(n, f"w{n}")
        st = pe.Store(str(db))
        for seed in (0, 1, 2):
            prod = prod_order(st, QUERY, seed)
            sh = shadow(st, QUERY, seed, "C0")
            mine = sh["elig"][:3]
            gate_rows.append({"world": n, "seed": seed,
                              "prod": prod[:3], "shadow": mine,
                              "same": prod[:3] == mine})
        st.conn.close()
    ok = all(r["same"] for r in gate_rows)
    say("")
    say("闸门一 C0 影子 vs 生产逐位一致：%s" % ("PASS" if ok else "FAIL"))
    for r in gate_rows:
        say("  world=%-2d seed=%d prod=%s shadow=%s %s"
            % (r["world"], r["seed"], r["prod"], r["shadow"], "ok" if r["same"] else "MISMATCH"))
    if not ok:
        say("闸门失败：影子实现不可信，不产出选型结论。")
        (OUT_DIR / "机制选择.json").write_text(
            json.dumps({"gate": False, "gate_rows": gate_rows}, ensure_ascii=False, indent=2),
            encoding="utf-8")
        (OUT_DIR / "study_out.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return 2
    (OUT_DIR / "gate_consistency.json").write_text(
        json.dumps(gate_rows, ensure_ascii=False, indent=2), encoding="utf-8")

    def evaluate(st, mech):
        base = shadow(st, QUERY, 0, "C0")
        amp_id = min(base["ids"], key=lambda i: base["sim"][i])
        out = {"amp_id": amp_id, "M": base["M"], "steps": base["steps"],
               "seeds": len(SEEDS), "by_mult": {}}
        b1 = {s: shadow(st, QUERY, s, mech, 1, None) for s in SEEDS}
        for mult in MULTS:
            rows = b1 if mult == 1 else {s: shadow(st, QUERY, s, mech, mult, amp_id) for s in SEEDS}
            dv, db, rc, zv = [], [], 0, 0
            for s in SEEDS:
                a, b = b1[s], rows[s]
                dv.append(max(abs(a["vote"][k] - b["vote"][k]) for k in a["vote"]))
                db.append(max(abs(a["blend"][k] - b["blend"][k]) for k in a["blend"]))
                if a["order"] != b["order"]:
                    rc += 1
                zv += sum(1 for v in b["vote"].values() if v <= 0)
            out["by_mult"][str(mult)] = {
                "vote_delta_mean": round(sum(dv) / len(dv), 10),
                "blend_delta_mean": round(sum(db) / len(db), 10),
                "rank_changed_seeds": rc, "zero_vote_total": zv}
        return out

    results, verdicts = {}, {}
    for n in WORLDS:
        db, _ = build(n, f"e{n}")
        st = pe.Store(str(db))
        results[n] = {m: evaluate(st, m) for m in ("C0", "C1", "C2", "C3")}
        ref = {s: shadow(st, QUERY, s, "C0") for s in SEEDS}
        for mech in ("C1", "C2", "C3"):
            r = results[n][mech]
            b2 = r["by_mult"]["2"]
            A = (b2["vote_delta_mean"] > 1e-9 and b2["blend_delta_mean"] > 1e-9
                 and b2["rank_changed_seeds"] > 0)
            B = all(r["by_mult"][str(m)]["zero_vote_total"] == 0 for m in (2, 5, 10))
            same, rec = 0, 0.0
            for s in SEEDS:
                cur = shadow(st, QUERY, s, mech, 1, None)
                if cur["order"][:1] == ref[s]["order"][:1]:
                    same += 1
                a5, b5 = set(ref[s]["elig"][:5]), set(cur["elig"][:5])
                rec += len(a5 & b5) / max(1, min(5, len(a5)))
            top1, rec5 = same / len(SEEDS), rec / len(SEEDS)
            verdicts.setdefault(mech, {})[n] = {
                "A": A, "B": B, "C": top1 >= 0.95 and rec5 >= 1.0 - 1e-9,
                "top1_same_rate": round(top1, 4), "recall5_mean": round(rec5, 4),
                "steps": r["steps"], "M": r["M"]}
        st.conn.close()
        say("")
        say("世界 %d 节点：M=%d" % (n, results[n]["C0"]["M"]))
        for mech in ("C0", "C1", "C2", "C3"):
            r = results[n][mech]
            say("  %s steps=%d" % (mech, r["steps"]))
            for mult in MULTS:
                d = r["by_mult"][str(mult)]
                say("    τ×%-2d Δvote=%.8f Δblend=%.8f 名次变=%-3d 归零=%d"
                    % (mult, d["vote_delta_mean"], d["blend_delta_mean"],
                       d["rank_changed_seeds"], d["zero_vote_total"]))
        for mech in ("C1", "C2", "C3"):
            v = verdicts[mech][n]
            say("  判据 %s: A=%s B=%s C=%s top1=%.4f recall5=%.4f"
                % (mech, v["A"], v["B"], v["C"], v["top1_same_rate"], v["recall5_mean"]))

    reasons, chosen = {}, None
    for mech in ("C1", "C2", "C3"):
        vs = verdicts.get(mech, {})
        bad = [n for n in WORLDS
               if not (vs.get(n, {}).get("A") and vs.get(n, {}).get("B") and vs.get(n, {}).get("C"))]
        reasons[mech] = {"all_worlds_pass": not bad, "failed_worlds": bad}
        if not bad and chosen is None:
            chosen = mech

    payload = {"gate": True, "query": QUERY, "worlds": WORLDS, "mults": MULTS,
               "seeds": len(SEEDS), "w3": W3, "results": results,
               "verdicts": verdicts,
               "selection": {"chosen": chosen, "order": ["C1", "C2", "C3"], "reasons": reasons}}
    (OUT_DIR / "机制选择.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    say("")
    say("=" * 78)
    say("选型（按预注册顺序 C1 → C2 → C3，全档世界过 A/B/C 才入选）")
    for mech in ("C1", "C2", "C3"):
        r = reasons[mech]
        say("  %s: %s  未过世界=%s" % (mech, "全过" if r["all_worlds_pass"] else "被排除", r["failed_worlds"]))
    say("最终选中：%s" % (chosen or "无机制入选"))
    (OUT_DIR / "study_out.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0 if chosen else 1


if __name__ == "__main__":
    sys.exit(main())
