import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import attribution_ledger as al
import pheromone_engine as pe
import task_runner as tr
from switch_gate import (SWITCH_ATTRIBUTION_SHADOW, SWITCH_KEYS,
                         SWITCH_NODE_CREATION, SWITCH_PATH_COMPRESS,
                         SWITCH_PATH_REUSE)

try:
    import switch_matrix as sm
    SM_ERR = ""
except Exception as exc:
    sm = None
    SM_ERR = "%s: %s" % (type(exc).__name__, str(exc)[:160])

QUERY = "只读任务：notes.txt"
SIX = ("events", "task_cards", "task_card_runs", "drafts", "attribution_ledger", "nodes")
N = 1 << len(SWITCH_KEYS)
TMP = ""
TALLY = {"ok": 0, "bad": 0}


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ("  | " + str(detail) if detail else ""))
    if cond:
        TALLY["ok"] += 1
    else:
        TALLY["bad"] += 1
    return bool(cond)


def flags_for(mask):
    return {key: bool((mask >> i) & 1) for i, key in enumerate(SWITCH_KEYS)}


def expect_before(flags):
    reuse = flags[SWITCH_PATH_REUSE]
    compress = flags[SWITCH_PATH_COMPRESS]
    on = reuse or compress
    return {"skipped": None if on else "switches_off", "task_card": on,
            "reuse": reuse, "compress": compress}


def expect_after(flags):
    node = flags[SWITCH_NODE_CREATION]
    shadow = flags[SWITCH_ATTRIBUTION_SHADOW]
    on = node or shadow
    return {"skipped": None if on else "switches_off",
            "attribution": shadow, "candidate": node}


def table_counts(st):
    return {t: int(st.conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]) for t in SIX}


def delta(hi, lo):
    return {t: hi[t] - lo[t] for t in SIX}


def values_of(obj, key):
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key:
                out.append(v)
            out.extend(values_of(v, key))
    elif isinstance(obj, (list, tuple)):
        for x in obj:
            out.extend(values_of(x, key))
    return out


def has_key(obj, key):
    if isinstance(obj, dict):
        if key in obj:
            return True
        return any(has_key(v, key) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(has_key(x, key) for x in obj)
    return False


def _items(x):
    return x if isinstance(x, list) else []


class Spy:
    def __init__(self):
        self.calls = []
        self.saved = []

    def on_instance(self, obj, name):
        orig = getattr(obj, name)

        def fn(*a, **k):
            self.calls.append(name)
            return orig(*a, **k)
        setattr(obj, name, fn)

    def on_module(self, mod, name):
        orig = getattr(mod, name)

        def fn(*a, **k):
            self.calls.append(name)
            return orig(*a, **k)
        setattr(mod, name, fn)
        self.saved.append((mod, name, orig))

    def restore(self):
        while self.saved:
            mod, name, orig = self.saved.pop()
            setattr(mod, name, orig)


def run_group(mask):
    st = pe.Store(os.path.join(TMP, "m%02d.db" % mask))
    spy = Spy()
    try:
        flags = flags_for(mask)
        for k, v in flags.items():
            st.set_param(k, 1.0 if v else 0.0)
        seam_on = tr._seam_on(st)
        n1 = st.add_node("读笔记", "读笔记", "只读文本", "read")
        for nm in ("create_task_card", "attach_task_fingerprint",
                   "find_similar_paths", "find_shortcut_candidates",
                   "propose_from_step"):
            spy.on_instance(st, nm)
        spy.on_module(al, "record")
        c0 = table_counts(st)
        before = tr._seam_before_run(st, n1, QUERY)
        c1 = table_counts(st)
        calls_before = list(spy.calls)
        run_id = st.log_run(QUERY, [n1], [], 0, 0.0, 1)
        p0 = st.conn.execute("SELECT path FROM runs WHERE id=?", (run_id,)).fetchone()["path"]
        link_err = ""
        link_tried = False
        if before.get("task_card_id"):
            link_tried = True
            try:
                st.link_task_card_run(before["task_card_id"], run_id)
            except Exception as exc:
                link_err = "%s: %s" % (type(exc).__name__, str(exc)[:120])
        call1 = st.log_tool_call(run_id, n1, tr.TOOL_NAME, True, "ok1", status="success")
        call2 = st.log_tool_call(run_id, n1, tr.TOOL_NAME, True, "ok2", status="success")
        st.add_run_step(run_id, 1, node_ids=[n1], tool_call_ids=[call1],
                        output_summary="读成功1", validation="success")
        st.add_run_step(run_id, 2, node_ids=None, tool_call_ids=[call2],
                        output_summary="读成功2", validation="success")
        c2 = table_counts(st)
        link_delta = c2["task_card_runs"] - c1["task_card_runs"]
        p1 = st.conn.execute("SELECT path FROM runs WHERE id=?", (run_id,)).fetchone()["path"]
        after = tr._seam_after_feedback(st, run_id, True, "读成功")
        c3 = table_counts(st)
        p2 = st.conn.execute("SELECT path FROM runs WHERE id=?", (run_id,)).fetchone()["path"]
        calls_after = spy.calls[len(calls_before):]
        applied_bad = int(st.conn.execute(
            "SELECT COUNT(*) FROM attribution_ledger WHERE applied != 0").fetchone()[0])
        execs = values_of(before, "executed") + values_of(after, "executed")
        return {"mask": mask, "flags": flags, "seam_on": seam_on,
                "before": before, "after": after,
                "before_delta": delta(c1, c0), "after_delta": delta(c3, c2),
                "calls_before": calls_before, "calls_after": calls_after,
                "link_err": link_err, "link_tried": link_tried, "link_delta": link_delta,
                "path_created": p0, "path_mid": p1, "path_after": p2,
                "applied_bad": applied_bad, "execs": execs,
                "has_plan": has_key(before, "plan") or has_key(after, "plan")}
    finally:
        spy.restore()
        st.close()


def group_problems(g):
    flags = g["flags"]
    eb = expect_before(flags)
    ea = expect_after(flags)
    b, a = g["before"], g["after"]
    bd, ad = g["before_delta"], g["after_delta"]
    out = []
    if g["seam_on"] != flags:
        out.append("_seam_on=%r" % (g["seam_on"],))
    if b.get("errors") != []:
        out.append("before.errors=%r" % (b.get("errors"),))
    if a.get("errors") != []:
        out.append("after.errors=%r" % (a.get("errors"),))
    if b.get("skipped") != eb["skipped"]:
        out.append("before.skipped=%r!=%r" % (b.get("skipped"), eb["skipped"]))
    if a.get("skipped") != ea["skipped"]:
        out.append("after.skipped=%r!=%r" % (a.get("skipped"), ea["skipped"]))
    if eb["task_card"]:
        if not (isinstance(b.get("task_card_id"), int) and bd["task_cards"] == 1):
            out.append("before.task_card=%r task_cards+%s"
                       % (b.get("task_card_id"), bd["task_cards"]))
        elif g["link_err"] or not g["link_tried"] or g["link_delta"] != 1:
            out.append("生产入口 link 未成: err=%r tried=%s task_card_runs+%s"
                       % (g["link_err"], g["link_tried"], g["link_delta"]))
    elif (b.get("task_card_id") is not None or bd["task_cards"] != 0
          or g["link_tried"] or g["link_delta"] != 0):
        out.append("before.task_card 不该建 id=%r task_cards+%s link_tried=%s link_delta=%s"
                   % (b.get("task_card_id"), bd["task_cards"],
                      g["link_tried"], g["link_delta"]))
    r = b.get("reuse")
    if eb["reuse"]:
        if not (isinstance(r, dict) and all(k in r for k in ("candidates", "refused", "fallback"))):
            out.append("before.reuse 结构缺 %r" % (sorted(r) if isinstance(r, dict) else r,))
    elif r is not None:
        out.append("before.reuse 应为 None 实为 %s" % type(r).__name__)
    c = b.get("compress")
    if eb["compress"]:
        if not (isinstance(c, dict) and all(k in c for k in ("candidates", "refused", "fallback"))):
            out.append("before.compress 结构缺 %r" % (sorted(c) if isinstance(c, dict) else c,))
    elif c is not None:
        out.append("before.compress 应为 None 实为 %s" % type(c).__name__)
    attr = _items(a.get("attribution"))
    cand = _items(a.get("candidate"))
    if ea["skipped"] is not None:
        if attr or cand:
            out.append("after skipped 却产出 attr=%d cand=%d" % (len(attr), len(cand)))
    else:
        if ea["attribution"]:
            if len(attr) != 1 or ad["attribution_ledger"] != 1:
                out.append("attribution 应 1 条且账本 +1，实 n=%d 账本 +%s"
                           % (len(attr), ad["attribution_ledger"]))
            elif attr[0].get("status") != "written":
                out.append("attribution.status=%r" % (attr[0].get("status"),))
        else:
            if ad["attribution_ledger"] != 0:
                out.append("shadow 关却写账本 +%s" % ad["attribution_ledger"])
            if any(x.get("status") != "shadow_off" for x in attr):
                out.append("attribution 应全 shadow_off 实 %r" % ([x.get("status") for x in attr],))
        if ea["candidate"]:
            if (len(cand) != 1 or not cand[0].get("ok")
                    or cand[0].get("action") != "new" or ad["drafts"] != 1):
                out.append("candidate 应 1 条 ok/new 且 drafts +1，实 %r drafts +%s"
                           % (cand, ad["drafts"]))
        else:
            if ad["drafts"] != 0:
                out.append("node 关却新建 draft +%s" % ad["drafts"])
            if any(x.get("ok") is not False for x in cand):
                out.append("candidate 应全 ok=False 实 %r" % (cand,))
    if ad["nodes"] != 0:
        out.append("nodes 行数变了 +%s" % ad["nodes"])
    if g["path_mid"] != g["path_after"]:
        out.append("runs.path 被改写 %r -> %r" % (g["path_mid"], g["path_after"]))
    if g["applied_bad"] != 0:
        out.append("attribution_ledger.applied 非 0 行数 %s" % g["applied_bad"])
    if any(v is not False for v in g["execs"]):
        out.append("executed 出现非 False 值 %r" % (g["execs"],))
    return out


def sig_before(g):
    b = g["before"]
    r = b.get("reuse")
    c = b.get("compress")
    return json.dumps({
        "skipped": b.get("skipped"),
        "card": isinstance(b.get("task_card_id"), int),
        "reuse": None if not isinstance(r, dict) else [len(_items(r.get("candidates"))),
                                                       len(_items(r.get("refused"))),
                                                       r.get("fallback")],
        "compress": None if not isinstance(c, dict) else [len(_items(c.get("candidates"))),
                                                          len(_items(c.get("refused"))),
                                                          c.get("fallback")],
    }, ensure_ascii=False, sort_keys=True)


def sig_after(g):
    a = g["after"]
    return json.dumps({
        "skipped": a.get("skipped"),
        "attr": [x.get("status") for x in _items(a.get("attribution"))],
        "cand": [[x.get("ok"), x.get("action")] for x in _items(a.get("candidate"))],
    }, ensure_ascii=False, sort_keys=True)


def matrix_problems():
    if sm is None:
        return ["无法导入 switch_matrix：%s" % (SM_ERR or "模块缺失")]
    try:
        rows = sm.matrix()
    except Exception as exc:
        return ["switch_matrix.matrix() 抛异常 %s: %s" % (type(exc).__name__, str(exc)[:120])]
    if not isinstance(rows, list) or len(rows) != N:
        return ["matrix() 行数 %r != %d" % (len(rows) if isinstance(rows, list) else rows, N)]
    bad = []
    for mask in range(N):
        row = rows[mask] if isinstance(rows[mask], dict) else {}
        flags = flags_for(mask)
        if row.get("mask") != mask:
            bad.append("行 %d mask=%r" % (mask, row.get("mask")))
        if row.get("combo") != "C%d" % mask:
            bad.append("行 %d combo=%r" % (mask, row.get("combo")))
        if row.get("flags") != flags:
            bad.append("行 %d flags=%r" % (mask, row.get("flags")))
        if row.get("before") != expect_before(flags):
            bad.append("行 %d before=%r" % (mask, row.get("before")))
        if row.get("after") != expect_after(flags):
            bad.append("行 %d after=%r" % (mask, row.get("after")))
    return bad


def single_bit_problem():
    if sm is None:
        return ["无法导入 switch_matrix：%s" % (SM_ERR or "模块缺失")]
    try:
        rows = sm.matrix()
    except Exception as exc:
        return ["switch_matrix.matrix() 抛异常 %s: %s" % (type(exc).__name__, str(exc)[:120])]
    bad = []
    for attr in (SWITCH_PATH_REUSE, SWITCH_NODE_CREATION,
                 SWITCH_PATH_COMPRESS, SWITCH_ATTRIBUTION_SHADOW):
        if attr not in SWITCH_KEYS:
            bad.append("%s 不在 SWITCH_KEYS" % attr)
            continue
        mask = 1 << list(SWITCH_KEYS).index(attr)
        row = rows[mask] if (isinstance(rows, list) and mask < len(rows)) else {}
        flags = row.get("flags") if isinstance(row, dict) else None
        on = [k for k, v in (flags or {}).items() if v]
        if not isinstance(row, dict) or row.get("combo") != "C%d" % mask or on != [attr]:
            bad.append("C%d 应只开 %s，实 combo=%r 开=%r"
                       % (mask, attr, row.get("combo") if isinstance(row, dict) else row, on))
    return bad


def main():
    global TMP
    TMP = tempfile.mkdtemp(prefix="test_6b_switch_matrix_")
    results = {}
    errors = {}
    try:
        for mask in range(N):
            try:
                results[mask] = run_group(mask)
            except Exception as exc:
                errors[mask] = "%s: %s" % (type(exc).__name__, str(exc)[:200])

        ok16 = len(results) == N

        probs = matrix_problems()
        check("B-01 16 组枚举取自 SWITCH_KEYS 位序，逐组 flags/before/after 与独立期望一致",
              not probs, "; ".join(probs[:6])[:400])
        probs = single_bit_problem()
        check("B-01b 单开组合 C1/C2/C4/C8 只开对应一键（序号取自 SWITCH_KEYS）",
              not probs, "; ".join(probs[:6])[:400])

        mism = sorted(m for m, g in results.items() if g["seam_on"] != g["flags"])
        check("B-02 16 组 _seam_on(store) 逐键等于该组位序",
              ok16 and not mism,
              "跑挂=%r 不一致=%r" % ([("C%d" % m, errors[m]) for m in sorted(errors)],
                                ["C%d" % m for m in mism]))

        for mask in range(N):
            if mask in errors:
                check("B-03 真值表行 C%d" % mask, False, "组跑挂：%s" % errors[mask])
                continue
            g = results[mask]
            p = group_problems(g)
            ebs = expect_before(g["flags"])["skipped"]
            eas = expect_after(g["flags"])["skipped"]
            check("B-03 真值表行 C%d（before.skipped=%s / after.skipped=%s）"
                  % (mask, ebs, eas), not p, "; ".join(p[:6])[:400])

        det_b = []
        ok_b = ok16
        if ok16:
            buckets = {}
            for mask, g in results.items():
                fl = g["flags"]
                buckets.setdefault((fl[SWITCH_PATH_REUSE], fl[SWITCH_PATH_COMPRESS]), []).append(mask)
            for key, masks in sorted(buckets.items()):
                sigs = {sig_before(results[m]) for m in masks}
                if len(sigs) != 1:
                    ok_b = False
                    det_b.append("reuse/compress=%r 的 %r 产出不一致"
                                 % (key, ["C%d" % m for m in masks]))
        else:
            det_b.append("有组跑挂=%r" % (sorted(errors),))
        check("B-04a 前钩子输出只随 reuse/compress 两位变化（同组 4 组产出逐项相同）",
              ok_b, "; ".join(det_b)[:400])

        det_a = []
        ok_a = ok16
        if ok16:
            buckets = {}
            for mask, g in results.items():
                fl = g["flags"]
                buckets.setdefault((fl[SWITCH_NODE_CREATION], fl[SWITCH_ATTRIBUTION_SHADOW]), []).append(mask)
            for key, masks in sorted(buckets.items()):
                sigs = {sig_after(results[m]) for m in masks}
                if len(sigs) != 1:
                    ok_a = False
                    det_a.append("node/shadow=%r 的 %r 产出不一致"
                                 % (key, ["C%d" % m for m in masks]))
        else:
            det_a.append("有组跑挂=%r" % (sorted(errors),))
        check("B-04b 后钩子输出只随 node_creation/attribution_shadow 两位变化（同组 4 组产出逐项相同）",
              ok_a, "; ".join(det_a)[:400])

        bad_path, bad_applied, bad_nodes = [], [], []
        if ok16:
            for mask in range(N):
                g = results[mask]
                if g["path_mid"] != g["path_after"]:
                    bad_path.append("C%d" % mask)
                if g["applied_bad"] != 0:
                    bad_applied.append("C%d" % mask)
                if g["after_delta"]["nodes"] != 0:
                    bad_nodes.append("C%d" % mask)
        check("B-05a 影子不改路：16 组 runs.path 未改 / attribution_ledger.applied 全 0 / nodes 行数不变",
              ok16 and not bad_path and not bad_applied and not bad_nodes,
              "path改动=%r applied非0=%r nodes变动=%r%s"
              % (bad_path, bad_applied, bad_nodes, "" if ok16 else " 有组跑挂"))

        plan_groups = sorted("C%d" % m for m, g in results.items() if g["has_plan"])
        bad_exec = sorted("C%d" % m for m, g in results.items()
                          if any(v is not False for v in g["execs"]))
        check("B-05b 影子不改路：所有返回结构 executed 均为 False（本夹具产 plan 组数=%d）"
              % len(plan_groups), ok16 and not bad_exec,
              "非 False 的组=%r 出现 executed 键的组=%r" % (bad_exec, plan_groups))

        g0 = results.get(0)
        if g0 is None:
            check("B-06 全关静默 C0：六表 0 增量、两钩子 skipped、errors 为空", False,
                  "C0 跑挂：%s" % errors.get(0))
        else:
            ok6 = (not any(g0["flags"].values())
                   and g0["before"].get("skipped") == "switches_off"
                   and g0["after"].get("skipped") == "switches_off"
                   and all(v == 0 for v in g0["before_delta"].values())
                   and all(v == 0 for v in g0["after_delta"].values())
                   and g0["before"].get("errors") == [] and g0["after"].get("errors") == []
                   and not g0["calls_before"] and not g0["calls_after"]
                   and g0["path_created"] == g0["path_after"])
            check("B-06 全关静默 C0：六表 0 增量、两钩子 skipped、errors 为空", ok6,
                  "before_delta=%r after_delta=%r calls=%r/%r"
                  % (g0["before_delta"], g0["after_delta"],
                     g0["calls_before"], g0["calls_after"]))

        skip_before = [m for m, g in results.items() if expect_before(g["flags"])["skipped"]]
        bad7 = []
        for m in sorted(skip_before):
            g = results[m]
            if (g["before_delta"]["task_cards"] != 0 or g["before_delta"]["task_card_runs"] != 0
                    or g["before_delta"]["events"] != 0
                    or g["before"].get("errors") != [] or g["calls_before"]):
                bad7.append("C%d" % m)
        check("B-07 前钩子 skipped 的 4 组（C0/C2/C8/C10）不留 ON：不建卡挂指纹不查不建 run、events 0 增量、errors 空",
              ok16 and len(skip_before) == N // 4 and not bad7,
              "skipped 组数=%d 违例=%r" % (len(skip_before), bad7))

        skip_after = [m for m, g in results.items() if expect_after(g["flags"])["skipped"]]
        bad8 = []
        for m in sorted(skip_after):
            g = results[m]
            a = g["after"]
            calls_bad = [c for c in g["calls_after"] if c in ("record", "propose_from_step")]
            if (_items(a.get("attribution")) or _items(a.get("candidate"))
                    or g["after_delta"]["attribution_ledger"] != 0
                    or g["after_delta"]["drafts"] != 0 or calls_bad):
                bad8.append("C%d" % m)
        check("B-08 后钩子 skipped 的 4 组不调 record/propose：attribution/candidate 皆空、账本与 draft 0 增量",
              ok16 and len(skip_after) == N // 4 and not bad8,
              "skipped 组数=%d 违例=%r" % (len(skip_after), bad8))

        g_ok = sum(1 for m in range(N) if m in results and not group_problems(results[m]))
        g_bad = N - g_ok
        print("通过 %d 组 / 失败 %d 组 | 判据 %d 项通过 %d 项失败"
              % (g_ok, g_bad, TALLY["ok"], TALLY["bad"]))
        return 0 if TALLY["bad"] == 0 and not errors else 1
    finally:
        shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
