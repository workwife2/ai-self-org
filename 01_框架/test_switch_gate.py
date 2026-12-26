# -*- coding: utf-8 -*-
"""开关口径统一 · 单一开关判定守卫（票01：switch_gate.switch_on 纯函数面）。"""
from __future__ import annotations

import contextlib
import inspect
import io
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

import pheromone_engine as pe  # noqa: E402
import task_runner  # noqa: E402
import path_reuse as pr  # noqa: E402
import path_compress as pc  # noqa: E402
import node_creation as nc  # noqa: E402

TMP = ""

try:
    import switch_gate
    IMPORT_ERR = ""
except Exception as exc:  # noqa: BLE001
    switch_gate = None
    IMPORT_ERR = "%s: %s" % (type(exc).__name__, str(exc)[:160])


def check(name, cond, detail=""):
    line = ("PASS " if cond else "FAIL ") + name + ("  | " + str(detail) if detail else "")
    print(line)
    return bool(cond)


def sg_call(value):
    fn = getattr(switch_gate, "switch_on", None) if switch_gate is not None else None
    if fn is None:
        return None, False, "switch_gate.switch_on 不可用：%s" % (IMPORT_ERR or "缺少函数")
    try:
        return fn(value), True, ""
    except Exception as exc:  # noqa: BLE001
        return None, False, "抛异常 %s: %s" % (type(exc).__name__, str(exc)[:120])


TRUTH = [
    ("0", 0, False),
    ("0.3", 0.3, False),
    ("0.4999", 0.4999, False),
    ("0.5", 0.5, True),
    ("0.5001", 0.5001, True),
    ("1", 1, True),
    ("True", True, True),
    ("False", False, False),
    ("'abc'", "abc", False),
    ("None", None, False),
    ("NaN", float("nan"), False),
    ("-1", -1, False),
    ("2", 2, False),
    ("+Inf", float("inf"), False),
    ("-Inf", float("-inf"), False),
]
STRINGS = [("'1'", "1", True), ("'0.3'", "0.3", False), ("''", "", False), ("{}", {}, False)]


WANT_ALL = ["switch_on", "SWITCH_PATH_REUSE", "SWITCH_NODE_CREATION",
            "SWITCH_PATH_COMPRESS", "SWITCH_ATTRIBUTION_SHADOW", "SWITCH_KEYS"]
WANT_KEYS = ("path_reuse_enabled", "node_creation_enabled",
             "path_compress_enabled", "attribution_shadow")


def c_module_surface():
    if switch_gate is None:
        return check("SG-01 模块面 __all__ == 6 项有序清单",
                     False, "无法导入 switch_gate：%s" % IMPORT_ERR)
    own_public = sorted(
        n for n, v in vars(switch_gate).items()
        if not n.startswith("_") and callable(v)
        and getattr(v, "__module__", "") == switch_gate.__name__
    )
    ok = (list(getattr(switch_gate, "__all__", [])) == WANT_ALL
          and own_public == ["switch_on"] and callable(getattr(switch_gate, "switch_on", None)))
    return check("SG-01 模块面 __all__ == 6 项有序清单", ok,
                 "__all__=%r public=%s" % (getattr(switch_gate, "__all__", None), own_public))


def c_truth_table():
    fails = []
    for label, value, want in TRUTH:
        got, ok_call, err = sg_call(value)
        if not ok_call or got is not want:
            fails.append("%s got=%r(%s) want=%r" % (label, got, err or type(got).__name__, want))
    return check("SG-02 真值表 15 格", not fails, "; ".join(fails))


def c_numeric_strings():
    fails = []
    for label, value, want in STRINGS:
        got, ok_call, err = sg_call(value)
        if not ok_call or got is not want:
            fails.append("%s got=%r(%s) want=%r" % (label, got, err or type(got).__name__, want))
    return check("SG-03 数值字符串与非法容器（不抛异常）", not fails, "; ".join(fails))


def c_return_is_bool():
    fails = []
    for label, value, _want in TRUTH + STRINGS:
        got, ok_call, err = sg_call(value)
        if not ok_call or type(got) is not bool:
            fails.append("%s type=%s%s" % (label, type(got).__name__, (" " + err) if err else ""))
    return check("SG-04 返回值类型恰为 bool", not fails, "; ".join(fails))


def c_no_mutation():
    payload = {"k": 0.7}
    items = [0.7, "abc", None]
    sg_call(payload)
    sg_call(items)
    ok = payload == {"k": 0.7} and items == [0.7, "abc", None]
    return check("SG-05 调用不改入参", ok, "payload=%r items=%r" % (payload, items))


def c_silent():
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        for _label, value, _want in TRUTH + STRINGS:
            sg_call(value)
    out = buf.getvalue()
    return check("SG-06 调用不打印任何内容", out == "", "len=%d" % len(out))


def c_no_exception():
    weird = object()
    fails = []
    for label, value in (("object()", weird), ("[1]", [1]), ("set()", set())):
        got, ok_call, err = sg_call(value)
        if not ok_call or got is not False:
            fails.append("%s got=%r(%s)" % (label, got, err or type(got).__name__))
    return check("SG-07 任意对象不抛异常且关闭", not fails, "; ".join(fails))


BEHAVIOR_VALUES = [(0.0, False), (0.3, False), (0.5, True), (1.0, True),
                   (2.0, False), (float("inf"), False), (-1.0, False)]
SEAM_KEYS = ("path_reuse_enabled", "node_creation_enabled",
             "path_compress_enabled", "attribution_shadow")


def _store(tag):
    d = tempfile.mkdtemp(prefix="sg_" + tag + "_", dir=TMP)
    return pe.Store(os.path.join(d, "sg.db"))


class _FakeParamStore:
    def __init__(self, value):
        self._value = value

    def get_param(self, _k):
        return self._value


class _BadParamStore(pe.Store):
    bad_value = "abc"

    def get_param(self, _k):
        return self.bad_value


def c_seam_on():
    st = _store("seam")
    st2 = _store("seam_default")
    fails = []
    try:
        for raw, want in BEHAVIOR_VALUES:
            for k in SEAM_KEYS:
                st.set_param(k, raw)
            try:
                got = task_runner._seam_on(st)
            except Exception as exc:  # noqa: BLE001
                fails.append("%r 抛 %s" % (raw, type(exc).__name__))
                continue
            if not isinstance(got, dict) or set(got) != set(SEAM_KEYS):
                fails.append("%r 键不对 %r" % (raw, sorted(got) if isinstance(got, dict) else got))
                continue
            bad = [k for k in SEAM_KEYS if got[k] is not want]
            if bad:
                fails.append("%r -> %s" % (raw, {k: got[k] for k in bad}))
        got = task_runner._seam_on(st2)
        if not isinstance(got, dict) or set(got) != set(SEAM_KEYS) or any(v is not False for v in got.values()):
            fails.append("缺省 -> %r" % (got,))
        for bad_value in ("abc", None):
            got = task_runner._seam_on(_FakeParamStore(bad_value))
            if not isinstance(got, dict) or any(v is not False for v in got.values()):
                fails.append("非法 %r -> %r" % (bad_value, got))
    finally:
        st.close()
        st2.close()
    return check("SG-08 _seam_on 四键等价 switch_on（0/0.3/0.5/1/2/+Inf/-1/缺省/非法）",
                 not fails, "; ".join(fails[:6]))


def _mixin_on_check(name, attr, key):
    st = _store(attr.strip("_"))
    fails = []
    try:
        for raw, want in BEHAVIOR_VALUES:
            st.set_param(key, raw)
            try:
                got = getattr(st, attr)()
            except Exception as exc:  # noqa: BLE001
                fails.append("%r 抛 %s" % (raw, type(exc).__name__))
                continue
            if got is not want:
                fails.append("%r -> %r want %r" % (raw, got, want))
    finally:
        st.close()
    for bad_value in ("abc", None):
        bst = _BadParamStore(os.path.join(TMP, "bad_%s_%s.db" % (attr, str(bad_value))))
        bst.bad_value = bad_value
        try:
            got = getattr(bst, attr)()
            if got is not False:
                fails.append("非法 %r -> %r" % (bad_value, got))
        except Exception as exc:  # noqa: BLE001
            fails.append("非法 %r 抛 %s" % (bad_value, type(exc).__name__))
        finally:
            bst.close()
    return check(name, not fails, "; ".join(fails[:6]))


def c_rr_on():
    return _mixin_on_check("SG-09 _rr_on 等价 switch_on(get_param(ROUTE_REUSE_SWITCH_KEY))",
                           "_rr_on", pr.ROUTE_REUSE_SWITCH_KEY)


def c_rc_on():
    return _mixin_on_check("SG-10 _rc_on 等价 switch_on(get_param(COMPRESS_SWITCH_KEY))",
                           "_rc_on", pc.COMPRESS_SWITCH_KEY)


def c_nc_on():
    return _mixin_on_check("SG-11 _nc_on 等价 switch_on(get_param(SWITCH_KEY))，'abc'/None 不抛错",
                           "_nc_on", nc.SWITCH_KEY)


def c_signatures():
    names = {
        "task_runner._seam_on": (task_runner._seam_on, ["store"]),
        "PathReuseMixin._rr_on": (pr.PathReuseMixin.__dict__.get("_rr_on"), ["self"]),
        "PathCompressMixin._rc_on": (pc.PathCompressMixin.__dict__.get("_rc_on"), ["self"]),
        "NodeCreationMixin._nc_on": (nc.NodeCreationMixin.__dict__.get("_nc_on"), ["self"]),
    }
    fails = []
    for label, (fn, want) in names.items():
        if fn is None:
            fails.append("%s 不存在" % label)
            continue
        got = list(inspect.signature(fn).parameters)
        if got != want:
            fails.append("%s 签名 %r != %r" % (label, got, want))
    return check("SG-12 四个方法名与签名不变", not fails, "; ".join(fails))


_UNSET = object()


class _ShadowBadStore(pe.Store):
    def __init__(self, path):
        super().__init__(path)
        self.bad = _UNSET

    def get_param(self, k):
        if k == "attribution_shadow" and self.bad is not _UNSET:
            return self.bad
        return super().get_param(k)


def _attr_seed(st, n=3, step_nodes=1):
    ns = [st.add_node("节点%d" % i, "触发%d" % i, "正文%d" % i, "echo") for i in range(1, n + 1)]
    run = st.log_run("查一", ns, [round(0.9 - 0.05 * i, 2) for i in range(n)], n, 0.0, False)
    call = st.log_tool_call(run, ns[0], "echo", True, "ok", status="success")
    step = st.add_run_step(run, 1, node_ids=ns[:step_nodes], tool_call_ids=[call],
                           validation="success")
    return ns, run, call, step


def _recorded_event_id(st, run):
    row = st.conn.execute(
        "SELECT id FROM events WHERE kind='attribution_recorded' AND run_id=?"
        " ORDER BY id DESC LIMIT 1", (run,)).fetchone()
    return int(row[0]) if row else None


def _voided_of(st, lid):
    row = st.conn.execute(
        "SELECT voided FROM attribution_ledger WHERE id=?", (lid,)).fetchone()
    return int(row[0]) if row else None


def c_attr_record():
    fails = []
    for val, want in ((0.0, "shadow_off"), (0.3, "shadow_off"), (0.5, "written"), (1.0, "written")):
        st = _store("rec")
        try:
            st.set_param("attribution_shadow", val)
            ns, run, call, step = _attr_seed(st)
            try:
                r = st.record_attribution(run, ns[0], "success", "tool",
                                          evidence="tool_call:%d" % call, step_id=step)
            except Exception as exc:  # noqa: BLE001
                fails.append("%r 抛 %s" % (val, type(exc).__name__))
                continue
            if r.get("status") != want:
                fails.append("%r -> %r want %s" % (val, r.get("status"), want))
        finally:
            st.close()
    for bad in ("abc", None, float("nan")):
        st = _ShadowBadStore(os.path.join(TMP, "rec_bad_%d.db" % abs(hash(repr(bad)))))
        try:
            ns, run, call, step = _attr_seed(st)
            st.bad = bad
            r = st.record_attribution(run, ns[0], "success", "tool",
                                      evidence="tool_call:%d" % call, step_id=step)
            if r != {"status": "shadow_off"}:
                fails.append("非法 %r -> %r" % (bad, r))
        finally:
            st.close()
    return check("SG-13 record 开关判定：0.3 由开变关，0/非法/NaN 关，0.5/1 开",
                 not fails, "; ".join(fails[:6]))


def c_attr_record_unused():
    fails = []
    for val, want in ((0.0, "shadow_off"), (0.3, "shadow_off"), (0.5, "written"), (1.0, "written")):
        st = _store("unused")
        try:
            st.set_param("attribution_shadow", val)
            ns, run, call, step = _attr_seed(st, step_nodes=1)
            try:
                r = st.record_unused_attribution(run, ns[1])
            except Exception as exc:  # noqa: BLE001
                fails.append("%r 抛 %s" % (val, type(exc).__name__))
                continue
            if r.get("status") != want:
                fails.append("%r -> %r want %s" % (val, r.get("status"), want))
        finally:
            st.close()
    for bad in ("abc", None, float("nan")):
        st = _ShadowBadStore(os.path.join(TMP, "unused_bad_%d.db" % abs(hash(repr(bad)))))
        try:
            ns, run, call, step = _attr_seed(st, step_nodes=1)
            st.bad = bad
            r = st.record_unused_attribution(run, ns[1])
            if r != {"status": "shadow_off"}:
                fails.append("非法 %r -> %r" % (bad, r))
        finally:
            st.close()
    return check("SG-14 record_unused 开关判定：0.3 由开变关，0/非法/NaN 关，0.5/1 开",
                 not fails, "; ".join(fails[:6]))


def c_attr_undo():
    fails = []

    def prep(tag):
        d = tempfile.mkdtemp(prefix="sg_undo_" + tag + "_", dir=TMP)
        st = _ShadowBadStore(os.path.join(d, "sg.db"))
        st.set_attribution_shadow(True)
        ns, run, call, step = _attr_seed(st)
        r = st.record_attribution(run, ns[0], "success", "tool",
                                  evidence="tool_call:%d" % call, step_id=step)
        lid = r.get("id")
        eid = _recorded_event_id(st, run)
        return st, lid, eid

    for val, want_status, want_voided in ((0.0, "shadow_off", 0), (0.3, "shadow_off", 0),
                                          (0.5, "voided", 1), (1.0, "voided", 1)):
        st, lid, eid = prep(str(val))
        try:
            st.set_param("attribution_shadow", val)
            try:
                r = st.undo_attribution(lid, eid)
            except Exception as exc:  # noqa: BLE001
                fails.append("%r 抛 %s" % (val, type(exc).__name__))
                continue
            if r.get("status") != want_status or _voided_of(st, lid) != want_voided:
                fails.append("%r -> %r voided=%r want %s/%s"
                             % (val, r.get("status"), _voided_of(st, lid), want_status, want_voided))
        finally:
            st.close()
    for bad in ("abc", None, float("nan")):
        st, lid, eid = prep("bad")
        try:
            st.bad = bad
            r = st.undo_attribution(lid, eid)
            if r != {"status": "shadow_off"} or _voided_of(st, lid) != 0:
                fails.append("非法 %r -> %r voided=%r" % (bad, r, _voided_of(st, lid)))
        finally:
            st.close()
    return check("SG-15 undo 开关判定：0.3 由开变关，0/非法/NaN 关且不改行，0.5/1 才撤销",
                 not fails, "; ".join(fails[:6]))


def c_attr_shadow_off_shape():
    fails = []
    st = _store("shape")
    try:
        st.set_attribution_shadow(True)
        if st.get_param("attribution_shadow") != 1.0:
            fails.append("set_shadow(True) -> %r" % st.get_param("attribution_shadow"))
        st.set_attribution_shadow(False)
        if st.get_param("attribution_shadow") != 0.0:
            fails.append("set_shadow(False) -> %r" % st.get_param("attribution_shadow"))
        ns, run, call, step = _attr_seed(st)
        r1 = st.record_attribution(run, ns[0], "success", "tool",
                                   evidence="tool_call:%d" % call, step_id=step)
        r2 = st.record_unused_attribution(run, ns[1])
        r3 = st.undo_attribution(999999, 999999)
        for label, r in (("record", r1), ("record_unused", r2), ("undo", r3)):
            if r != {"status": "shadow_off"}:
                fails.append("%s -> %r" % (label, r))
    finally:
        st.close()
    return check("SG-16 shadow_off 返回结构不变、set_shadow 仍写 1.0/0.0", not fails,
                 "; ".join(fails[:6]))


def c_key_contract():
    if switch_gate is None:
        return check("SG-17 四键字面量与 SWITCH_KEYS 逐项一致且同对象",
                     False, "无法导入 switch_gate：%s" % IMPORT_ERR)
    fails = []
    keys = getattr(switch_gate, "SWITCH_KEYS", None)
    if type(keys) is not tuple:
        fails.append("SWITCH_KEYS 类型 %s" % type(keys).__name__)
    elif keys != WANT_KEYS:
        fails.append("SWITCH_KEYS=%r" % (keys,))
    for i, name in enumerate(("SWITCH_PATH_REUSE", "SWITCH_NODE_CREATION",
                              "SWITCH_PATH_COMPRESS", "SWITCH_ATTRIBUTION_SHADOW")):
        v = getattr(switch_gate, name, None)
        if type(v) is not str or v != WANT_KEYS[i]:
            fails.append("%s=%r" % (name, v))
        elif isinstance(keys, tuple) and i < len(keys) and v is not keys[i]:
            fails.append("%s 与 SWITCH_KEYS[%d] 不是同一对象" % (name, i))
    dicts = sorted(n for n, v in vars(switch_gate).items()
                   if not n.startswith("_") and type(v) is dict)
    if dicts:
        fails.append("导出 dict：%s" % ",".join(dicts))
    return check("SG-17 四键字面量与 SWITCH_KEYS 逐项一致且同对象", not fails, "; ".join(fails[:6]))


CHECKS = [
    ("SG-01 模块面", c_module_surface),
    ("SG-02 真值表", c_truth_table),
    ("SG-03 数值字符串", c_numeric_strings),
    ("SG-04 返回类型", c_return_is_bool),
    ("SG-05 不改入参", c_no_mutation),
    ("SG-06 不打印", c_silent),
    ("SG-07 任意对象", c_no_exception),
    ("SG-08 _seam_on", c_seam_on),
    ("SG-09 _rr_on", c_rr_on),
    ("SG-10 _rc_on", c_rc_on),
    ("SG-11 _nc_on", c_nc_on),
    ("SG-12 签名", c_signatures),
    ("SG-13 record", c_attr_record),
    ("SG-14 record_unused", c_attr_record_unused),
    ("SG-15 undo", c_attr_undo),
    ("SG-16 shadow_off 结构", c_attr_shadow_off_shape),
    ("SG-17 键名契约", c_key_contract),
]


def main():
    global TMP
    TMP = tempfile.mkdtemp(prefix="switch_gate_")
    passed = 0
    failed = 0
    try:
        for name, fn in CHECKS:
            try:
                ok = fn()
            except Exception as exc:  # noqa: BLE001
                ok = check(name, False, "检查函数异常 %s: %s" % (type(exc).__name__, str(exc)[:160]))
            if ok:
                passed += 1
            else:
                failed += 1
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print("通过 %d 失败 %d 总计 %d" % (passed, failed, passed + failed))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
