# -*- coding: utf-8 -*-
"""产品硬化 · 缺口4：事件 detail 结构化截断 行为红测（红基线 c0197f8）。

覆盖 pheromone_engine.add_event / path_reuse._rr_event / node_creation._nc_write_consumed
三个入口：超 400 字符合法 JSON detail 必须仍是合法 JSON，关键字段、truncated 标记
与原文 SHA256 不丢；非 JSON 文本维持 limit 截断。
"""
from __future__ import annotations

import hashlib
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

import pheromone_engine as pe  # noqa: E402

SHADOW = "shadow"
TMP = ""
LINES = []


def check(name, cond, detail=""):
    line = ("PASS " if cond else "FAIL ") + name + ("  | " + str(detail) if detail else "")
    print(line)
    LINES.append(line)
    return bool(cond)


def fresh(sub):
    return pe.Store(os.path.join(TMP, sub + ".db"))


def long_detail():
    return json.dumps({
        "v": 1, "spec_version": "route_compress_v1", "run_id": 7, "step_id": 3,
        "node_ids": [12, 45], "node_id": 45, "task_card_id": 9,
        "policy": {"version": "attribution_v1", "votes_needed": 2},
        "reason": "votes_met",
        "evidence": "ev:" + "证据" * 300,
        "note": "备" * 500,
    }, ensure_ascii=False)


def c_r1_long_json_stays_valid():
    st = fresh("d1")
    try:
        orig = long_detail()
        eid = st.add_event(7, None, "hardening_detail_probe", SHADOW, 0.0, orig)
        raw = st.conn.execute(
            "SELECT detail FROM events WHERE id=?", (eid,)).fetchone()["detail"]
        try:
            obj = json.loads(raw)
        except ValueError as exc:
            return check("H4-R1 add_event 超长JSON仍合法", False,
                         "json.loads 失败: %s raw_tail=%r" % (exc, raw[-40:]))
        ok = isinstance(obj, dict) and len(raw) <= 400
        return check("H4-R1 add_event 超长JSON仍合法", ok, "len=%d" % len(raw))
    finally:
        st.close()


def c_r2_key_fields_kept():
    st = fresh("d2")
    try:
        orig = long_detail()
        eid = st.add_event(7, None, "hardening_detail_probe2", SHADOW, 0.0, orig)
        raw = st.conn.execute(
            "SELECT detail FROM events WHERE id=?", (eid,)).fetchone()["detail"]
        try:
            obj = json.loads(raw)
        except ValueError as exc:
            return check("H4-R2 关键字段保留", False, "json 解析失败 %s" % exc)
        need = ("spec_version", "run_id", "step_id", "node_ids", "node_id",
                "task_card_id", "reason", "policy")
        miss = [k for k in need if k not in obj]
        same = (obj.get("spec_version") == "route_compress_v1" and obj.get("run_id") == 7
                and obj.get("step_id") == 3 and obj.get("node_ids") == [12, 45]
                and obj.get("reason") == "votes_met")
        return check("H4-R2 关键字段保留", not miss and same, "miss=%s" % miss)
    finally:
        st.close()


def c_r3_truncated_marker_and_sha():
    st = fresh("d3")
    try:
        orig = long_detail()
        eid = st.add_event(7, None, "hardening_detail_probe3", SHADOW, 0.0, orig)
        raw = st.conn.execute(
            "SELECT detail FROM events WHERE id=?", (eid,)).fetchone()["detail"]
        try:
            obj = json.loads(raw)
        except ValueError as exc:
            return check("H4-R3 truncated与原文SHA256", False, "json 解析失败 %s" % exc)
        want = hashlib.sha256(orig.encode("utf-8")).hexdigest()
        ok = (obj.get("truncated") is True and obj.get("orig_sha256") == want
              and obj.get("orig_len") == len(orig))
        return check("H4-R3 truncated与原文SHA256", ok,
                     "truncated=%r sha=%r len=%r" % (obj.get("truncated"),
                                                     obj.get("orig_sha256"),
                                                     obj.get("orig_len")))
    finally:
        st.close()


def c_r4_short_detail_untouched():
    st = fresh("d4")
    try:
        short = json.dumps({"v": 1, "reason": "ok", "run_id": 1}, ensure_ascii=False)
        eid = st.add_event(None, None, "hardening_short_probe", SHADOW, 0.0, short)
        raw = st.conn.execute(
            "SELECT detail FROM events WHERE id=?", (eid,)).fetchone()["detail"]
        obj = json.loads(raw)
        ok = raw == short and "truncated" not in obj
        return check("H4-R4 未超限原样保留", ok, "raw=%r" % raw[:80])
    finally:
        st.close()


def c_r5_text_field_shrunk():
    st = fresh("d5")
    try:
        orig = long_detail()
        eid = st.add_event(7, None, "hardening_detail_probe5", SHADOW, 0.0, orig)
        raw = st.conn.execute(
            "SELECT detail FROM events WHERE id=?", (eid,)).fetchone()["detail"]
        try:
            obj = json.loads(raw)
        except ValueError as exc:
            return check("H4-R5 长文本字段被裁且整体<=400", False, "json 解析失败 %s" % exc)
        ev = obj.get("evidence")
        ok = (isinstance(ev, str) and len(ev) < 300 and len(raw) <= 400)
        return check("H4-R5 长文本字段被裁且整体<=400",
                     ok, "len=%d ev_len=%s" % (len(raw), len(ev) if isinstance(ev, str) else None))
    finally:
        st.close()


def c_r6_path_reuse_event_long():
    st = fresh("d6")
    try:
        st._rr_event("route_reuse_refused", {"reason": "x" * 600, "run_id": 3})
        row = st.conn.execute(
            "SELECT detail FROM events WHERE kind='route_reuse_refused'"
            " ORDER BY id DESC LIMIT 1").fetchone()
        raw = row["detail"] if row is not None else ""
        try:
            obj = json.loads(raw)
        except ValueError as exc:
            return check("H4-R6 path_reuse 超长事件仍合法JSON", False,
                         "json 解析失败 %s raw_tail=%r" % (exc, raw[-30:]))
        ok = (obj.get("spec_version") == "route_reuse_v1" and obj.get("truncated") is True
              and len(raw) <= 400)
        return check("H4-R6 path_reuse 超长事件仍合法JSON", ok, "len=%d" % len(raw))
    finally:
        st.close()


def c_r7_node_creation_consumed_long():
    st = fresh("d7")
    try:
        eid = 424242
        st._nc_write_consumed(eid, "purpose" + "长" * 400, {"draft_id": 1})
        row = st.conn.execute(
            "SELECT detail FROM events WHERE kind='user_confirm_consumed'"
            " ORDER BY id DESC LIMIT 1").fetchone()
        raw = row["detail"] if row is not None else ""
        try:
            obj = json.loads(raw)
        except ValueError as exc:
            return check("H4-R7 node_creation 消费事件超长仍可识别", False,
                         "json 解析失败 %s raw_tail=%r" % (exc, raw[-30:]))
        ids = st._nc_consumed_ids()
        ok = (obj.get("confirm_event_id") == eid and eid in ids and len(raw) <= 400)
        return check("H4-R7 node_creation 消费事件超长仍可识别", ok,
                     "consumed=%s" % (eid in ids))
    finally:
        st.close()


def c_r8_plain_text_still_limited():
    st = fresh("d8")
    try:
        eid = st.add_event(None, None, "hardening_text_probe", SHADOW, 0.0, "文" * 600)
        raw = st.conn.execute(
            "SELECT detail FROM events WHERE id=?", (eid,)).fetchone()["detail"]
        ok = isinstance(raw, str) and len(raw) <= 400 and raw == "文" * 400
        return check("H4-R8 非JSON文本仍按limit截断", ok, "len=%d" % len(raw))
    finally:
        st.close()


def c_r9_explicit_small_limit():
    st = fresh("d9")
    try:
        orig = long_detail()
        eid = st.add_event(7, None, "hardening_small_limit", SHADOW, 0.0, orig, limit=200)
        raw = st.conn.execute(
            "SELECT detail FROM events WHERE id=?", (eid,)).fetchone()["detail"]
        try:
            obj = json.loads(raw)
        except ValueError as exc:
            return check("H4-R9 显式小limit仍保合法JSON", False, "json 解析失败 %s" % exc)
        ok = isinstance(obj, dict) and len(raw) <= 200 and obj.get("truncated") is True
        return check("H4-R9 显式小limit仍保合法JSON", ok, "len=%d" % len(raw))
    finally:
        st.close()


CHECKS = [
    ("H4-R1 add_event 超长JSON仍合法", c_r1_long_json_stays_valid),
    ("H4-R2 关键字段保留", c_r2_key_fields_kept),
    ("H4-R3 truncated与原文SHA256", c_r3_truncated_marker_and_sha),
    ("H4-R4 未超限原样保留", c_r4_short_detail_untouched),
    ("H4-R5 长文本字段被裁且整体<=400", c_r5_text_field_shrunk),
    ("H4-R6 path_reuse 超长事件仍合法JSON", c_r6_path_reuse_event_long),
    ("H4-R7 node_creation 消费事件超长仍可识别", c_r7_node_creation_consumed_long),
    ("H4-R8 非JSON文本仍按limit截断", c_r8_plain_text_still_limited),
    ("H4-R9 显式小limit仍保合法JSON", c_r9_explicit_small_limit),
]


def main():
    global TMP
    TMP = tempfile.mkdtemp(prefix="hardening_detail_")
    passed = 0
    failed = 0
    try:
        for name, fn in CHECKS:
            try:
                ok = fn()
            except Exception as exc:  # noqa: BLE001
                ok = check(name, False, "检查函数异常 %s: %s"
                           % (type(exc).__name__, str(exc)[:160]))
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
