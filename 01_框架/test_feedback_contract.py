# -*- coding: utf-8 -*-
"""G1-P0-01 反馈契约：未指定 used 时不得奖励整条路径。

把「用了哪几个节点」拆成三种可区分状态：
  未传      —— 不知道该奖励谁，不更新任何权重
  显式空    —— 确认一个都没用上，同样不更新权重
  all / ids —— 整条路径，或指定的那几个

用法：python test_feedback_contract.py
"""
import json
import os
import subprocess
import sys
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE = os.path.join(HERE, "pheromone_engine.py")
sys.path.insert(0, HERE)

import pheromone_engine as m  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))


def taus(st, ids):
    return {i: st.get_node(i)["pheromone"] for i in ids}


def unchanged(before, after):
    return all(abs(after[i] - before[i]) < 1e-12 for i in before)


def make_run(st, n=3, seed_ids=True):
    ids = [st.add_node(f"节点{i}", f"触发{i}", body=f"正文{i}") for i in range(n)]
    rid = st.log_run("测试查询", ids, [0.5, 0.4, 0.3][:n], n, 0.0, False)
    st.add_run_step(rid, 1, node_ids=ids)
    st.set_run_outcome(rid, "success", "user")
    return ids, rid


def cli(db, *args):
    p = subprocess.run([sys.executable, ENGINE, "--db", db, *map(str, args)],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=120)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def main():
    tmp = tempfile.mkdtemp(prefix="fb_")
    try:
        # 1 未传 used：不更新任何权重
        st = m.Store(os.path.join(tmp, "none.db"))
        ids, rid = make_run(st)
        before = taus(st, ids)
        ok = m.Engine(st).record_feedback(rid, 1.0)
        after = taus(st, ids)
        check("未传 used：反馈被接受", ok is True)
        check("未传 used：全部节点信息素不变", unchanged(before, after),
              f"before={before} after={after}")

        # 2 显式空 used：同样不更新
        st2 = m.Store(os.path.join(tmp, "empty.db"))
        ids2, rid2 = make_run(st2)
        b2 = taus(st2, ids2)
        ok2 = m.Engine(st2).record_feedback(rid2, 1.0, used_ids=[])
        a2 = taus(st2, ids2)
        check("显式空 used：反馈被接受", ok2 is True)
        check("显式空 used：全部节点信息素不变", unchanged(b2, a2),
              f"before={b2} after={a2}")

        # 3 all：整条路径上涨
        st3 = m.Store(os.path.join(tmp, "all.db"))
        ids3, rid3 = make_run(st3)
        b3 = taus(st3, ids3)
        m.Engine(st3).record_feedback(rid3, 1.0, used_all=True)
        a3 = taus(st3, ids3)
        check("used_all：整条路径都上涨", all(a3[i] > b3[i] for i in ids3),
              f"{[round(a3[i], 3) for i in ids3]}")

        # 4 具体 ids：只有这几个上涨，其余下降
        st4 = m.Store(os.path.join(tmp, "ids.db"))
        ids4, rid4 = make_run(st4)
        keep = ids4[0]
        b4 = taus(st4, ids4)
        m.Engine(st4).record_feedback(rid4, 1.0, used_ids=[keep])
        a4 = taus(st4, ids4)
        check("具体 ids：命中的上涨", a4[keep] > b4[keep], f"{a4[keep]:.3f}")
        check("具体 ids：未命中的不被奖励", all(a4[i] < b4[i] for i in ids4 if i != keep),
              f"{[round(a4[i], 3) for i in ids4 if i != keep]}")

        # 5 无使用信号仍标记已反馈，幂等不被绕过
        st5 = m.Store(os.path.join(tmp, "fed.db"))
        ids5, rid5 = make_run(st5)
        eng5 = m.Engine(st5)
        eng5.record_feedback(rid5, 1.0)
        check("未传 used：run 仍标记为已反馈", st5.get_run(rid5)["fed"] == 1,
              f"fed={st5.get_run(rid5)['fed']}")
        check("未传 used：重复反馈返回 False",
              eng5.record_feedback(rid5, 1.0) is False)

        # 6 无使用信号留事件，供事后审计
        kinds = [e["kind"] for e in st5.list_events(rid5)]
        check("未传 used：写入 no_used_signal 事件", "no_used_signal" in kinds, f"{kinds}")

        # 7 CLI --used all
        db7 = os.path.join(tmp, "cli_all.db")
        st7 = m.Store(db7)
        ids7, rid7 = make_run(st7)
        b7 = taus(st7, ids7)
        st7.close()
        code7, out7 = cli(db7, "feedback", "--run", rid7, "--score", 1.0, "--used", "all")
        st7 = m.Store(db7)
        a7 = taus(st7, ids7)
        st7.close()
        check("CLI --used all：退出码 0", code7 == 0, f"code={code7} out={out7.strip()[:80]}")
        check("CLI --used all：整条路径上涨", all(a7[i] > b7[i] for i in ids7))

        # 8 CLI --used none
        db8 = os.path.join(tmp, "cli_none.db")
        st8 = m.Store(db8)
        ids8, rid8 = make_run(st8)
        b8 = taus(st8, ids8)
        st8.close()
        code8, out8 = cli(db8, "feedback", "--run", rid8, "--score", 1.0, "--used", "none")
        st8 = m.Store(db8)
        a8 = taus(st8, ids8)
        st8.close()
        check("CLI --used none：退出码 0", code8 == 0, f"code={code8} out={out8.strip()[:80]}")
        check("CLI --used none：全部节点信息素不变", unchanged(b8, a8),
              f"before={b8} after={a8}")

        # 9 未指定 --used 时 CLI 不再声称按整条路径分摊
        db9 = os.path.join(tmp, "cli_bare.db")
        st9 = m.Store(db9)
        ids9, rid9 = make_run(st9)
        b9 = taus(st9, ids9)
        st9.close()
        code9, out9 = cli(db9, "feedback", "--run", rid9, "--score", 1.0)
        st9 = m.Store(db9)
        a9 = taus(st9, ids9)
        st9.close()
        check("CLI 未给 --used：退出码 0", code9 == 0, f"code={code9}")
        check("CLI 未给 --used：权重不变", unchanged(b9, a9))
        check("CLI 未给 --used：输出提示需显式指定", "used" in out9.lower(),
              out9.strip()[:100])

        # 10 G1-P0-02：score=0.5 是中性点，节点与边权重逐项不变
        def edge_weights(st):
            return {(r[0], r[1]): r[2] for r in
                    st.conn.execute("SELECT src, dst, weight FROM edges")}

        st10 = m.Store(os.path.join(tmp, "neutral_all.db"))
        ids10, rid10 = make_run(st10)
        b10, eb10 = taus(st10, ids10), edge_weights(st10)
        m.Engine(st10).record_feedback(rid10, 0.5, used_all=True)
        a10, ea10 = taus(st10, ids10), edge_weights(st10)
        check("score=0.5(used all)：节点权重逐项不变", unchanged(b10, a10),
              f"before={b10} after={a10}")
        check("score=0.5(used all)：每个节点变化量恰为 0",
              all(a10[i] - b10[i] == 0.0 for i in ids10),
              f"{[(i, a10[i] - b10[i]) for i in ids10]}")
        check("score=0.5(used all)：边权重逐项不变", ea10 == eb10,
              f"before={eb10} after={ea10}")

        st11 = m.Store(os.path.join(tmp, "neutral_ids.db"))
        ids11, rid11 = make_run(st11)
        b11, eb11 = taus(st11, ids11), edge_weights(st11)
        m.Engine(st11).record_feedback(rid11, 0.5, used_ids=[ids11[0]])
        a11, ea11 = taus(st11, ids11), edge_weights(st11)
        check("score=0.5(指定 ids)：节点权重逐项不变", unchanged(b11, a11),
              f"before={b11} after={a11}")
        check("score=0.5(指定 ids)：边权重逐项不变", ea11 == eb11,
              f"before={eb11} after={ea11}")

        # 11 0.0 / 1.0 的幅度与旧式逐项一致，未被中性化改宽
        st12 = m.Store(os.path.join(tmp, "amp_1.db"))
        ids12, rid12 = make_run(st12)
        eta12 = float(st12.get_param("eta"))
        n12 = len(ids12)
        b12 = taus(st12, ids12)
        m.Engine(st12).record_feedback(rid12, 1.0, used_all=True)
        a12 = taus(st12, ids12)
        exp12 = {nid: b12[nid] + eta12 * (1.0 - 0.5 * (pos / n12))
                 for pos, nid in enumerate(ids12)}
        check("score=1.0：正幅度与旧式一致",
              all(abs(a12[nid] - exp12[nid]) < 1e-12 for nid in ids12),
              f"after={[round(a12[i], 4) for i in ids12]} exp={[round(exp12[i], 4) for i in ids12]}")

        st13 = m.Store(os.path.join(tmp, "amp_0.db"))
        ids13, rid13 = make_run(st13)
        eta13 = float(st13.get_param("eta"))
        neg13 = float(st13.get_param("neg_factor"))
        n13 = len(ids13)
        b13 = taus(st13, ids13)
        keep13 = ids13[0]
        m.Engine(st13).record_feedback(rid13, 0.0, used_ids=[keep13])
        a13 = taus(st13, ids13)
        exp13 = {}
        for pos, nid in enumerate(ids13):
            pos_w = 1.0 - 0.5 * (pos / n13)
            if nid == keep13:
                exp13[nid] = b13[nid] - eta13 * 0.5 * neg13 * pos_w
            else:
                exp13[nid] = b13[nid] - eta13 * 0.2 * pos_w
        check("score=0.0：负幅度与旧式一致",
              all(abs(a13[nid] - exp13[nid]) < 1e-12 for nid in ids13),
              f"after={[round(a13[i], 4) for i in ids13]} exp={[round(exp13[i], 4) for i in ids13]}")

        # 12 G1-P0-03：布尔反馈可解析，越界与非法值拒收
        p14 = os.path.join(tmp, "bool_true.db")
        st14 = m.Store(p14)
        ids14, rid14 = make_run(st14)
        st14.close()
        code14, out14 = cli(p14, "feedback", "--run", rid14, "--score", "true",
                            "--used", "all")
        st14 = m.Store(p14)
        a14 = taus(st14, ids14)
        check("CLI --score true：退出码 0", code14 == 0, out14.strip()[:120])
        check("CLI --score true：等价于 1.0（逐节点上涨）",
              all(a14[i] > 1.0 for i in ids14), str(a14))

        p15 = os.path.join(tmp, "bool_false.db")
        st15 = m.Store(p15)
        ids15, rid15 = make_run(st15)
        st15.close()
        code15, out15 = cli(p15, "feedback", "--run", rid15, "--score", "false",
                            "--used", "all")
        st15 = m.Store(p15)
        a15 = taus(st15, ids15)
        check("CLI --score false：退出码 0", code15 == 0, out15.strip()[:120])
        check("CLI --score false：等价于 0.0（逐节点下降）",
              all(a15[i] < 1.0 for i in ids15), str(a15))

        p16 = os.path.join(tmp, "score_2.db")
        st16 = m.Store(p16)
        ids16, rid16 = make_run(st16)
        b16 = taus(st16, ids16)
        st16.close()
        code16, out16 = cli(p16, "feedback", "--run", rid16, "--score", "2.0",
                            "--used", "all")
        st16 = m.Store(p16)
        a16 = taus(st16, ids16)
        check("CLI --score 2.0：退出码非 0", code16 != 0, f"code={code16} out={out16.strip()[:120]}")
        check("CLI --score 2.0：报错里写明 0..1", "0" in out16 and "1" in out16,
              out16.strip()[:160])
        check("CLI --score 2.0：权重不变", unchanged(b16, a16), f"after={a16}")

        p17 = os.path.join(tmp, "score_abc.db")
        st17 = m.Store(p17)
        ids17, rid17 = make_run(st17)
        st17.close()
        code17, out17 = cli(p17, "feedback", "--run", rid17, "--score", "abc",
                            "--used", "all")
        check("CLI --score abc：退出码非 0", code17 != 0, f"code={code17} out={out17.strip()[:120]}")

        p18 = os.path.join(tmp, "api_bool.db")
        st18 = m.Store(p18)
        ids18, rid18 = make_run(st18)
        eng18 = m.Engine(st18)
        raised = False
        try:
            eng18.record_feedback(rid18, 2.0, used_all=True)
        except ValueError:
            raised = True
        check("API score=2.0：抛 ValueError", raised)
        check("API score=2.0：权重未动",
              unchanged({i: 1.0 for i in ids18}, taus(st18, ids18)), str(taus(st18, ids18)))

        p19 = os.path.join(tmp, "api_bool2.db")
        st19 = m.Store(p19)
        ids19, rid19 = make_run(st19)
        ok19 = m.Engine(st19).record_feedback(rid19, True, used_all=True)
        a19 = taus(st19, ids19)
        check("API score=True：按 1.0 加权",
              ok19 is True and all(a19[i] > 1.0 for i in ids19), str(a19))

        # 13 G1-P0-03：scope 常量单一来源，CLI 与 events 同词表
        for name in ("user", "implicit", "pick", "tool", "autolog", "mcp",
                     "synthetic", "unspecified"):
            check(f"scope 常量含 {name}", name in m.SCOPES, str(m.SCOPES))

        p20 = os.path.join(tmp, "scope_cli.db")
        st20 = m.Store(p20)
        ids20, rid20 = make_run(st20)
        st20.close()
        c20, o20 = cli(p20, "feedback", "--run", rid20, "--score", "1.0",
                       "--used", "none", "--source", "implicit")
        check("CLI --source implicit：退出码 0", c20 == 0, o20.strip()[:120])
        c21, o21 = cli(p20, "events", "--scope", "implicit")
        check("events --scope implicit：可过滤（退出码 0）", c21 == 0, o21.strip()[:120])
        check("events --scope implicit：能查到刚写的事件", "no_used_signal" in o21,
              o21.strip()[:160])
        c22, o22 = cli(p20, "events", "--scope", "user")
        check("events --scope user：可过滤（退出码 0）", c22 == 0, o22.strip()[:120])
        c23, o23 = cli(p20, "events", "--scope", "explicit")
        check("events --scope explicit：拒收未使用的旧词", c23 != 0,
              f"code={c23} out={o23.strip()[:100]}")
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 60)
    print(f"通过 {len(PASS)} 项 / 失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
