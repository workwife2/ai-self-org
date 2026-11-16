# -*- coding: utf-8 -*-
"""P2-03 post-hoc 诊断：把「归零」拆成基线自带 vs 机制引入。

预注册判据 B 用绝对归零数（zero_vote_total == 0），但 C0 基线自身在
世界 20 于 τ×1 时就有 627 次归零（轮盘赌 + walk_len=4 << M=20 的固有性质）。
本脚本只做诊断，不改变 机制选择.json 的预注册结论。
"""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent.parent / "自组织_skills_3.28" / "机制选择.json"
OUT = SRC.parent / "机制选择_诊断增量.json"


def main():
    d = json.loads(SRC.read_text(encoding="utf-8"))
    res = d["results"]
    worlds = d["worlds"]
    mults = d["mults"]
    report = {"来源": str(SRC.name), "性质": "post-hoc 诊断，非预注册判据，不改变选型结论",
              "说明": ("delta = 该机制 zero_vote_total - C0 同世界同倍数的 zero_vote_total。"
                       "negative 表示比基线更少归零，0 表示与基线完全相同，positive 表示机制额外加剧饿死。"),
              "worlds": {}}
    lines = ["P2-03 post-hoc 归零增量诊断（相对 C0 基线）", ""]
    for n in worlds:
        n = int(n) if isinstance(n, str) else n
        base = res[str(n)]["C0"]["by_mult"]
        cell = {}
        lines.append("世界 %d 节点  C0 基线归零(τ×1/%s): %d"
                     % (n, mults[0], base[str(mults[0])]["zero_vote_total"]))
        for mech in ("C1", "C2", "C3"):
            mm = res[str(n)][mech]["by_mult"]
            cell[mech] = {}
            parts = []
            for m in mults:
                delta = mm[str(m)]["zero_vote_total"] - base[str(m)]["zero_vote_total"]
                cell[mech][str(m)] = delta
                parts.append("τ×%-2d %+d" % (m, delta))
            lines.append("  %s  %s" % (mech, "  ".join(parts)))
        report["worlds"][str(n)] = {"C0_zero_vote": {m: base[str(m)]["zero_vote_total"] for m in mults},
                                    "delta_vs_C0": cell}
        lines.append("")

    # 汇总：每机制在全部世界是否增量恒为 0（=不额外加剧饿死）
    summary = {}
    for mech in ("C1", "C2", "C3"):
        deltas = [report["worlds"][str(w)]["delta_vs_C0"][mech][str(m)]
                  for w in worlds for m in mults]
        summary[mech] = {"max_delta": max(deltas), "min_delta": min(deltas),
                         "all_negative_or_zero": all(x <= 0 for x in deltas),
                         "all_zero": all(x == 0 for x in deltas)}
    report["summary"] = summary

    lines.append("=" * 70)
    for mech, s in summary.items():
        tag = "与基线完全相同（零额外饿死）" if s["all_zero"] else (
            "全部 ≤0（未加剧饿死）" if s["all_negative_or_zero"] else "额外加剧饿死")
        lines.append("%s  max=%+d min=%+d  -> %s" % (mech, s["max_delta"], s["min_delta"], tag))

    (HERE / "posthoc_zerodelta_out.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
