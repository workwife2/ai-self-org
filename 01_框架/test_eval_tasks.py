# -*- coding: utf-8 -*-
"""3.8 真实任务评测基础契约测试。

锁住这些行为：
  - 任务清单校验能定位到具体任务 id 与字段，非法清单不许静默通过；
  - 评测只在源库副本上跑，源库字节不变；
  - history 策略用评测开始前的 runs 快照，快照为空判 unknown 而非 0 分；
  - 三类分栏，合成任务不并入真实效果；
  - 同一清单重复运行判定一致（耗时字段除外）；
  - 空查询不抛异常；
  - 报告的失败案例条数与失败数一致，不许只报好看的部分。
"""
import hashlib
import io
import contextlib
import shutil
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
import eval_tasks as ev  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print(f"[PASS] {name}")
    else:
        FAIL.append(name)
        print(f"[FAIL] {name} {detail}")


def sha(path):
    h = hashlib.sha256()
    h.update(Path(path).read_bytes())
    return h.hexdigest()


def task(tid, cat, split, query, expect, ids, **kw):
    d = {"id": tid, "category": cat, "split": split, "query": query,
         "expect": expect, "expected_node_ids": ids,
         "evidence": f"夹具 {tid}", "annotator": "ALITA", "source": "契约测试"}
    d.update(kw)
    return d


def spec_of(tasks, db):
    counts = {}
    for t in tasks:
        counts[t["category"]] = counts.get(t["category"], 0) + 1
    return {"schema": "eval_tasks/v1", "db": str(db), "k": 5, "seed": 0,
            "categories": counts, "tasks": tasks}


def main():
    td = Path(tempfile.mkdtemp(prefix="eval_contract_"))
    try:
        db = td / "sample.db"
        ids = fx.build_sample_db(db, n_nodes=40)
        node_ids = set(ids)

        base = [
            task("T-1", "project", "train", "夹具节点 3：单元测试", "answer", [ids[2]]),
            task("T-2", "project", "dev", "夹具节点 11：日志排查", "answer", [ids[10]]),
            task("T-3", "personal_masked", "test", "夹具节点 21：文件整理", "answer", [ids[20]]),
            task("T-4", "synthetic", "test", "zzz 完全不相关的越界问题 qqq", "refuse", []),
            task("T-5", "synthetic", "test", "", "refuse", []),
        ]
        spec = spec_of(base, db)

        errs = ev.validate(spec, node_ids)
        check("V1 合法清单校验通过", errs == [], errs)

        s2 = ev.validate(spec_of([{k: v for k, v in base[0].items() if k != "evidence"}]
                                 + base[1:], db), node_ids)
        check("V2 缺字段报错且能定位到任务 id",
              any("T-1" in e and "evidence" in e for e in s2), s2)

        s3 = ev.validate(spec_of([dict(base[0], category="bogus")] + base[1:], db), node_ids)
        check("V3 非法 category 被拒", any("category" in e for e in s3), s3)

        s4 = ev.validate(spec_of([dict(base[0], split="holdout")] + base[1:], db), node_ids)
        check("V4 非法 split 被拒", any("split" in e for e in s4), s4)

        s5 = ev.validate(spec_of([dict(base[0], expected_node_ids=[])] + base[1:], db), node_ids)
        check("V5 answer 任务无期望节点被拒",
              any("expected_node_ids 为空" in e for e in s5), s5)

        s6 = ev.validate(spec_of([dict(base[3], expected_node_ids=[ids[0]])] + base[:3] + base[4:], db), node_ids)
        check("V6 refuse 任务却给期望节点被拒",
              any("refuse" in e for e in s6), s6)

        dup = base + [dict(base[0])]
        s7 = ev.validate(spec_of(dup, db), node_ids)
        check("V7 id 重复被拒", any("id 重复" in e for e in s7), s7)

        s8 = ev.validate(dict(spec, categories={"project": 9, "personal_masked": 1, "synthetic": 2}), node_ids)
        check("V8 categories 声明数与实际不符被拒",
              any("spec.categories" in e for e in s8), s8)

        s9 = ev.validate(spec_of([dict(base[0], expected_node_ids=[99999])] + base[1:], db), node_ids)
        check("V9 期望节点不在库里被拒", any("不存在" in e for e in s9), s9)

        s10 = ev.validate(spec, node_ids=None)
        check("V10 空查询合法（不因 query 为空报错）",
              not any("query" in e for e in s10), s10)

        h_before = sha(db)
        work = td / "w1"
        work.mkdir()
        res = ev.evaluate(spec, ROOT, work)
        h_after = sha(db)
        check("E1 评测不写源库（字节不变）", h_before == h_after, f"{h_before[:12]} vs {h_after[:12]}")

        r0 = res["tasks"][0]
        check("E2 每条任务三种策略字段齐全",
              all(s in r0 for s in ("lexical", "route", "history"))
              and "judge" in r0["route"], list(r0.keys()))

        check("E3 runs 快照为空时 history 判 unknown",
              all(r["history"]["status"] == "unknown" for r in res["tasks"]),
              [r["history"]["status"] for r in res["tasks"]])

        empty = [r for r in res["tasks"] if r["id"] == "T-5"][0]
        check("E4 空查询不抛异常且判 insufficient",
              empty["route"]["status"] == "insufficient" and empty["route"]["top"] == [],
              f"{empty['route']['status']} {empty['route']['top']}")

        work2 = td / "w2"
        work2.mkdir()
        res2 = ev.evaluate(spec, ROOT, work2)
        same = all(
            a["lexical"]["top"] == b["lexical"]["top"]
            and a["route"]["top"] == b["route"]["top"]
            and a["route"]["status"] == b["route"]["status"]
            and a["lexical"]["judge"] == b["lexical"]["judge"]
            and a["route"]["judge"] == b["route"]["judge"]
            for a, b in zip(res["tasks"], res2["tasks"])
        )
        check("E5 同一清单重复运行判定一致（忽略耗时）", same, "top/status/judge 有差异")

        st = m.Store(str(work / "eval_copy.db"))
        try:
            n_runs = st.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        finally:
            st.close()
        check("E6 route 真的写了运行记录（副本内 runs>0）", n_runs >= 4, n_runs)

        summary = ev.summarize(res)
        check("S1 三类都有汇总", set(summary.keys()) == set(ev.CATEGORIES), list(summary.keys()))
        check("S2 合成任务单独成栏，不并入其他类",
              summary["synthetic"]["n"] == 2 and summary["project"]["n"] == 2
              and summary["personal_masked"]["n"] == 1,
              {k: v["n"] for k, v in summary.items()})

        lex_p = summary["project"]["strategies"]["lexical"]
        check("S3 拒答任务不进 Recall 分母",
              lex_p["n_refuse"] == 0 and lex_p["n_answer"] == 2,
              f"answer={lex_p['n_answer']} refuse={lex_p['n_refuse']}")

        md = ev.render_md(res, summary)
        metrics = ["Recall@5", "任务成功率", "正文打开率", "工具成功率",
                   "人工修正次数", "完成时间", "token", "拒答准确率"]
        check("R1 报告包含 8 项指标口径", all(x in md for x in metrics),
              [x for x in metrics if x not in md])
        check("R2 报告三类分栏标题齐全",
              all(ev.CATEGORY_CN[c] in md for c in ev.CATEGORIES),
              [ev.CATEGORY_CN[c] for c in ev.CATEGORIES if ev.CATEGORY_CN[c] not in md])

        n_fail = sum(1 for r in res["tasks"] if not r["route"]["judge"]["success"])
        listed = sum(1 for r in res["tasks"] if f"- **{r['id']}**" in md)
        check("R3 失败案例全部保留，条数与失败数一致",
              listed == n_fail, f"报告列 {listed}，实际失败 {n_fail}")

        ans_rows = [r for r in res["tasks"] if r["expect"] == "answer"]
        ref_rows = [r for r in res["tasks"] if r["expect"] == "refuse"]
        check("L1 answer 任务都有泄漏自查分数",
              all(isinstance(r["query_gold_overlap"], float) for r in ans_rows),
              [r["query_gold_overlap"] for r in ans_rows])
        check("L2 refuse 任务不参与泄漏计分",
              all(r["query_gold_overlap"] is None for r in ref_rows),
              [r["query_gold_overlap"] for r in ref_rows])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = ev.main(["--tasks", str(td / "nonexistent.json")])
        check("C1 清单缺失时退出码 2 且不崩",
              code == 2, f"exit={code}")

        bad = td / "bad.json"
        bad.write_text('{"schema":"wrong","tasks":[]}', encoding="utf-8")
        with contextlib.redirect_stdout(buf):
            code_bad = ev.main(["--tasks", str(bad)])
        check("C2 非法清单退出码 1", code_bad == 1, f"exit={code_bad}")

        # --- P1-07：v2 契约、泄漏判定、best_similarity、稳健性单列 ---
        v2 = dict(spec)
        v2["schema"] = "eval_tasks/v2"
        v2["tasks"] = [dict(t, kind="robustness" if not t["query"].strip() else "core")
                       for t in base]
        check("G1 v2 清单显式标 kind 后校验通过",
              ev.validate(v2, node_ids) == [], ev.validate(v2, node_ids))

        no_kind = dict(spec, schema="eval_tasks/v2")
        no_kind["tasks"] = [dict(t) for t in base]
        g2 = ev.validate(no_kind, node_ids)
        check("G2 v2 缺 kind 被拒", any("kind" in x for x in g2), g2)

        bad_empty = dict(v2)
        bad_empty["tasks"] = [dict(t, kind="core") for t in v2["tasks"]]
        g3 = ev.validate(bad_empty, node_ids)
        check("G3 v2 空查询未标 robustness 被拒",
              any("robustness" in x for x in g3), g3)

        rob_ans = dict(v2)
        rob_ans["tasks"] = [dict(t, kind="robustness", expect="answer",
                                 expected_node_ids=[ids[0]]) if not t["query"].strip() else t
                            for t in v2["tasks"]]
        g4 = ev.validate(rob_ans, node_ids)
        check("G4 robustness 的 expect 必须是 refuse",
              any("robustness" in x for x in g4), g4)

        docs = {i: f"夹具节点 {i}" for i in ids}
        mk = lambda q: {"schema": "eval_tasks/v2", "tasks": [
            {"id": "LK-1", "category": "project", "split": "train", "kind": "core",
             "query": q, "expect": "answer", "expected_node_ids": [ids[2]],
             "evidence": "x", "annotator": "A", "source": "s"}]}
        g5 = ev.check_leakage(mk(f"夹具节点 {ids[2]}"), docs)
        check("G5 照节点标题抄的题面判超标",
              bool(g5) and g5[0]["verdict"] == "超标", g5)
        g6 = ev.check_leakage(mk("完全无关的一句话 zzz"), docs)
        check("G6 无关题面判达标", bool(g6) and g6[0]["verdict"] == "达标", g6)
        check("G7 泄漏阈值常量 0.20 / 0.25",
              (ev.LEAK_TARGET, ev.LEAK_HARD) == (0.20, 0.25),
              (ev.LEAK_TARGET, ev.LEAK_HARD))

        st2 = m.Store(str(db))
        try:
            eng = m.Engine(st2, seed=0)
            r = eng.route("夹具节点 3：单元测试")
            row = st2.conn.execute("SELECT best_similarity FROM runs WHERE id=?",
                                   (r.run_id,)).fetchone()
            check("G8 runs 落库的 best_similarity 与 RouteResult 一致",
                  row is not None and abs(float(row[0]) - r.best_similarity) < 1e-9,
                  (row[0] if row else None, r.best_similarity))
            check("G9 params 默认 refuse_floor=0.0",
                  float(st2.params().get("refuse_floor")) == 0.0,
                  st2.params().get("refuse_floor"))
            r_oob = eng.route("zzz 一点都不相关的越界查询 qqq")
            check("G10 默认阈值下判定与旧规则一致：仅当 best<=0.0 才判 insufficient",
                  (r_oob.status == "insufficient") == (r_oob.best_similarity <= 0.0),
                  (r_oob.status, r_oob.best_similarity))
            check("G10b 命中路径的 best_similarity 为正数",
                  r.status == "matched" and r.best_similarity > 0.0,
                  (r.status, r.best_similarity))
        finally:
            st2.close()

        w = td / "w"
        w.mkdir(exist_ok=True)
        v2res = dict(v2, db=str(db))
        out2 = ev.evaluate(v2res, td, w)
        sm2 = ev.summarize(out2)
        ra = sm2["synthetic"]["strategies"]["route"]
        check("G11 robustness 单列计数", ra["n_robustness"] == 1, ra["n_robustness"])
        check("G12 拒答准确率分母不含 robustness", ra["n_refuse"] == 1, ra["n_refuse"])
        md2 = ev.compare_results(out2, out2)
        check("G13 并列报告含三类分栏与泄漏行",
              all(k in md2 for k in ("项目任务", "脱敏个人任务", "合成任务", "泄漏达标")),
              md2[:60])

        # P1-08 v3：越界对抗与空输入鲁棒性分栏，旧 v2 清单行为不动
        v3base = [
            task("X-1", "project", "train", "夹具节点 3：单元测试", "answer", [ids[2]], kind="core"),
            task("X-2", "synthetic_adversarial", "test", "zzz 完全不相关的越界问题 qqq", "refuse", [], kind="core"),
            task("X-3", "robustness", "test", "", "refuse", [], kind="robustness"),
        ]
        v3spec = dict(spec_of(v3base, db), schema="eval_tasks/v3",
                      categories={"project": 1, "synthetic_adversarial": 1, "robustness": 1})
        x1 = ev.validate(v3spec, node_ids)
        check("X1 v3 合法清单（越界对抗 + 空输入鲁棒性）校验通过", x1 == [], x1)

        x2 = ev.validate(dict(v3spec, tasks=[v3base[0],
                                             dict(v3base[1], category="synthetic"),
                                             v3base[2]]), node_ids)
        check("X2 v3 拒收未拆分的旧类别 synthetic",
              any("category" in e for e in x2), x2)

        x3 = ev.validate(dict(v3spec, tasks=[v3base[0], v3base[1],
                                             dict(v3base[2], kind="core")]), node_ids)
        check("X3 v3 空查询必须标 kind=robustness",
              any("kind" in e for e in x3), x3)

        x4 = ev.validate(dict(v3spec, tasks=[{k: v for k, v in v3base[0].items() if k != "kind"},
                                             v3base[1], v3base[2]]), node_ids)
        check("X4 v3 缺 kind 报错且能定位到任务 id",
              any("X-1" in e and "kind" in e for e in x4), x4)

        x5 = ev.validate({"schema": "eval_tasks/v2", "db": str(db),
                          "categories": {"project": 1, "robustness": 1},
                          "tasks": [dict(base[0], kind="core"),
                                    dict(base[3], category="robustness", kind="robustness")]},
                         node_ids)
        check("X5 v2 行为未变：仍拒收 robustness 类别",
              any("category" in e for e in x5), x5)

        check("X6 类别集合按 schema 分派",
              ev.categories_for("eval_tasks/v2") == ("project", "personal_masked", "synthetic")
              and ev.categories_for("eval_tasks/v3")
              == ("project", "personal_masked", "synthetic_adversarial", "robustness"),
              (ev.categories_for("eval_tasks/v2"), ev.categories_for("eval_tasks/v3")))

        w3 = td / "w3"
        w3.mkdir()
        out3 = ev.evaluate(dict(v3spec, db=str(db)), td, w3)
        sm3 = ev.summarize(out3)
        ra3 = sm3["synthetic_adversarial"]["strategies"]["route"]
        check("X7 v3 拒答率分母不含 robustness", ra3["n_refuse"] == 1, ra3["n_refuse"])
        check("X8 v3 按四类分栏且空查询单列",
              set(sm3) == {"project", "personal_masked", "synthetic_adversarial", "robustness"}
              and sm3["robustness"]["strategies"]["route"]["n_robustness"] == 1,
              (sorted(sm3), sm3["robustness"]["strategies"]["route"]["n_robustness"]))
        md3 = ev.compare_results(out3, out3)
        check("X9 并列报告含越界对抗与空输入两栏",
              all(k in md3 for k in ("越界对抗任务", "空输入鲁棒性")), md3[:80])

        import refusal_study as rs  # noqa: E402
        check("X10 拒答研究只把 robustness 排除出分母",
              rs.EXCLUDED == {"robustness"}, rs.EXCLUDED)
        rl = rs.rules()
        check("X11 对照规则不少于 4 种且含生产判据族",
              len(rl) >= 4 and any("best" in n for n, _, _, _ in rl), [r[0] for r in rl])
        rows = rs.collect(dict(v3spec, db=str(db)), td)
        feats = ("best", "second", "margin", "ratio", "doc_cov", "title_cov", "trig_cov")
        check("X12 特征采集：空查询单列跳过，其余条目标齐全",
              [r["skipped"] for r in rows] == [False, False, True]
              and all(f in rows[0] for f in feats),
              [r["skipped"] for r in rows])

        print(f"\n通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
        if FAIL:
            print("失败项：" + "；".join(FAIL))
        return 0 if not FAIL else 1
    finally:
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
