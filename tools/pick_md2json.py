"""把 01_框架/picks_待填.md 里人手填的 A/B/S 转成 feedback --pick-map 需要的 JSON。

用法:
  python tools/pick_md2json.py --md 01_框架/picks_待填.md \
      --uncertain 01_框架/uncertain_30.json --out 01_框架/pick_map.json

规则:
  - 每条 `## N. <query>` 块里，形如 `选择：A`（也认 `选择: A`、`- 选择：A`）的行即为答案
  - 只认 A/B/S 三个字母，大小写不限，其它字符视为未答
  - 任何一条未答或 query 对不上，整份不写，退出码 2（不留半份）
"""
import argparse
import json
import re
import sys
from pathlib import Path

HEAD = re.compile(r"^##\s+(\d+)\.\s*(.+?)\s*$")
PICK = re.compile(r"^\s*[-*]?\s*选择\s*[:：]\s*([A-Za-z])\s*$")
VALID = ("A", "B", "S")


def parse_md(text):
    """返回 {idx: (query, pick|None)}；后出现的答案覆盖前面的空位。"""
    out, cur = {}, None
    for line in text.splitlines():
        m = HEAD.match(line)
        if m:
            cur = int(m.group(1))
            out[cur] = (m.group(2).strip(), None)
            continue
        if cur is None:
            continue
        p = PICK.match(line)
        if p:
            out[cur] = (out[cur][0], p.group(1).upper())
    return out


def main():
    ap = argparse.ArgumentParser(description="picks_待填.md -> pick_map.json")
    ap.add_argument("--md", required=True)
    ap.add_argument("--uncertain", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--expect", type=int, default=0, help="期望条数，0 表示按 uncertain 文件自动取")
    a = ap.parse_args()

    md_path, unc_path = Path(a.md), Path(a.uncertain)
    for p in (md_path, unc_path):
        if not p.exists():
            print(f"未转换：找不到 {p}")
            return 2

    items = json.loads(unc_path.read_text(encoding="utf-8")).get("items") or []
    expect = a.expect or len(items)
    parsed = parse_md(md_path.read_text(encoding="utf-8"))

    problems = []
    if len(parsed) != len(items):
        problems.append(f"md 里解析到 {len(parsed)} 条，uncertain 有 {len(items)} 条")

    answers = []
    for i, item in enumerate(items, 1):
        got = parsed.get(i)
        if got is None:
            problems.append(f"#{i} md 里没有这一条")
            continue
        q_md, pick = got
        q_ref = str(item.get("query", "")).strip()
        if q_md != q_ref:
            problems.append(f"#{i} query 对不上：md={q_md[:24]!r} uncertain={q_ref[:24]!r}")
            continue
        if pick is None:
            problems.append(f"#{i} 未答")
            continue
        if pick not in VALID:
            problems.append(f"#{i} 填的是 {pick!r}，只认 A/B/S")
            continue
        answers.append({"idx": i, "query": q_ref, "pick": pick})

    if problems:
        print(f"未转换：校验没通过，一个问题都不放过（{len(problems)} 处）")
        for p in problems[:40]:
            print("  - " + p)
        if len(problems) > 40:
            print(f"  ... 还有 {len(problems) - 40} 处")
        print("提示：整份不写，填完再跑一次；半份答案不进库。")
        return 2

    if len(answers) != expect:
        print(f"未转换：答了 {len(answers)} 条，与 --expect {expect} 不符")
        return 2

    cnt = {k: sum(1 for x in answers if x["pick"] == k) for k in VALID}
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"answers": answers}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"已转换：{out}  共 {len(answers)} 条  A={cnt['A']} B={cnt['B']} S={cnt['S']}")
    print("下一步：python 01_框架/pheromone_engine.py feedback --from-pick "
          f"{unc_path} --pick-map {out} --expect {expect}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
