#!/usr/bin/env python3
"""真实任务数据入口与召回评测基线的验收测试（本轮任务卡第五节 10 条要求）。

做法：全部通过 subprocess 真调三个命令行工具，不 import 它们内部函数——
用户怎么用就怎么测。所有写入都落在临时目录，源码树一个字节都不写。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
PY = sys.executable
CLEAN = ROOT / "05_运行数据" / "clean_sample.db"
LEGACY = ROOT / "自组织_skills_2.0" / "01_框架" / "demo.db"
SYNTH = ROOT / "05_运行数据" / "real_feedback" / "synthetic_runs.json"
CHECK_ALL = ROOT / "tools" / "check_all.py"

TMPROOT = Path(tempfile.mkdtemp(prefix="rtc_test_"))
PASS = 0
FAIL = 0


def ok(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"PASS {name}")
    else:
        FAIL += 1
        print(f"FAIL {name} {detail}")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def call(script, *args):
    proc = subprocess.run([PY, str(TOOLS / script)] + [str(a) for a in args],
                          capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=180)
    return proc


def node_ids(limit=5):
    con = sqlite3.connect(CLEAN.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        return [r[0] for r in con.execute(
            "SELECT id FROM nodes ORDER BY id LIMIT ?", (limit,))]
    finally:
        con.close()


def make_store(**overrides):
    d = Path(tempfile.mkdtemp(dir=TMPROOT))
    if SYNTH.exists():
        shutil.copy(SYNTH, d / "synthetic_runs.json")
    (d / "real_tasks.jsonl").write_text("", encoding="utf-8")
    return d


def record(**overrides):
    base = {
        "task_id": "RT-TEST-0001",
        "created_at": "2026-11-14T10:00:00+08:00",
        "raw_query": "客户合同签完后怎么归档",
        "task_type": "archive",
        "recommended_path": [1, 2],
        "chosen_path": [1],
        "used_node_ids": [1],
        "outcome": "success",
        "verified_by": "user",
        "artifact_path": None,
        "correction_count": 0,
        "duration_ms": 12000,
        "notes": "",
    }
    for k, v in list(overrides.items()):
        if v == "__DEL__":
            base.pop(k, None)
            overrides.pop(k)
    base.update(overrides)
    return base


def add(store, rec, *extra):
    f = Path(store) / "rec.json"
    f.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    return call("real_task_capture.py", "add", "--file", f, "--store", store, *extra)


def stats(store):
    proc = call("real_task_capture.py", "stats", "--store", store, "--json", "-")
    text = proc.stdout
    start = text.find("{")
    data = json.loads(text[start:]) if start >= 0 else {}
    return data, proc


BASE_CLEAN_SHA = sha256_file(CLEAN)
BASE_LEGACY_SHA = sha256_file(LEGACY) if LEGACY.exists() else None
print(f"[fixture] 临时目录 {TMPROOT}")
print(f"[fixture] clean_sample sha256 {BASE_CLEAN_SHA[:16]}…")
print(f"[fixture] legacy demo  sha256 {(BASE_LEGACY_SHA or '无')[:16]}…")

# 1. 合成 run 与真实任务分栏
store = make_store()
data, proc = stats(store)
ok("1a 空真实库下合成 82 条单独成栏",
   data.get("synthetic", {}).get("run_count") == 82 and data.get("real_records") == 0,
   f"got {data.get('synthetic')} / real={data.get('real_records')}")
add(store, record())
data2, _ = stats(store)
ok("1b 写入真实记录后两栏互不污染",
   data2.get("real_records") == 1 and data2.get("synthetic", {}).get("run_count") == 82,
   f"real={data2.get('real_records')} synth={data2.get('synthetic', {}).get('run_count')}")

# 2. 真实任务字段校验
p = add(make_store(), record(outcome="好"))
ok("2a 非法 outcome 被拒", p.returncode == 1 and "outcome 只能是" in p.stdout, p.stdout[-200:])
p = add(make_store(), record(verified_by="ai"))
ok("2b 非法 verified_by 被拒", p.returncode == 1 and "verified_by 只能是" in p.stdout,
   p.stdout[-200:])
p = add(make_store(), record(raw_query="   "))
ok("2c 空白 query 被拒", p.returncode == 1 and "raw_query 不能为空" in p.stdout, p.stdout[-200:])

# 3. unknown 不进入成功/失败分母
store = make_store()
add(store, record(task_id="RT-U-1", outcome="unknown", verified_by="none",
                  artifact_path=None, used_node_ids=None))
data, _ = stats(store)
ok("3a unknown 单独成栏", data["outcome_distribution"]["unknown"] == 1)
ok("3b unknown 不进分母且不产生 0 分",
   data["scored_denominator"] == 0 and data["success_rate"] is None,
   f"denom={data['scored_denominator']} rate={data['success_rate']}")

# 4. used_node_ids 缺失不猜
p = add(make_store(), record(used_node_ids="__DEL__"))
ok("4a 字段缺失被拒（缺失不等于 null）",
   p.returncode == 1 and "缺字段 used_node_ids" in p.stdout, p.stdout[-200:])
store = make_store()
p = add(store, record(used_node_ids=None))
data, _ = stats(store)
ok("4b 显式 null 通过且记为未记录",
   p.returncode == 0 and data["used_node_ids"]["missing_null"] == 1,
   f"rc={p.returncode} used={data.get('used_node_ids')}")

# 5. 空 used_node_ids 语义正确
store = make_store()
p = add(store, record(used_node_ids=[]))
data, _ = stats(store)
ok("5a 空数组通过并单独计数",
   p.returncode == 0 and data["used_node_ids"]["explicit_empty"] == 1,
   f"rc={p.returncode} used={data.get('used_node_ids')}")
ok("5b 空数组与 null 不混算",
   data["used_node_ids"]["missing_null"] == 0, f"used={data.get('used_node_ids')}")
ok("5c 空数组会留下提示（与 null 语义不同）", "明确表示这次没用任何节点" in p.stdout,
   p.stdout[-200:])
# 6. 无标注时召回脚本拒绝计算
empty_labels = Path(tempfile.mkdtemp(dir=TMPROOT)) / "empty.jsonl"
empty_labels.write_text("", encoding="utf-8")
p = call("recall_baseline.py", "--labels", empty_labels, "--db", CLEAN)
ok("6a 空标注退出码是「不能计算」而不是 0 分", p.returncode == 3, f"rc={p.returncode}")
ok("6b 输出原话「无标注，不能计算。」", "无标注，不能计算。" in p.stdout, p.stdout[-300:])
ok("6c 输出里没有任何指标字段", "recall@1" not in p.stdout and "MRR" not in p.stdout,
   p.stdout[-300:])

# 7. 标注文件可复现 + 机器来源标注被拒
ids = node_ids(5)
labels_dir = Path(tempfile.mkdtemp(dir=TMPROOT))
labels = labels_dir / "query_labels.jsonl"
rows = [
    {"query": "客户合同签完后怎么归档", "relevant_node_ids": ids[:1], "task_type": "archive",
     "notes": "测试夹具，不是正式标注", "annotator": "tester",
     "annotated_at": "2026-11-14T10:00:00+08:00"},
    {"query": "开完会后怎么整理行动项", "relevant_node_ids": ids[1:2], "task_type": "organize",
     "notes": "测试夹具", "annotator": "tester",
     "annotated_at": "2026-11-14T10:01:00+08:00"},
    {"query": "客户要求退款要走什么流程", "relevant_node_ids": ids[2:3], "task_type": "decide",
     "notes": "测试夹具", "annotator": "tester",
     "annotated_at": "2026-11-14T10:02:00+08:00"},
]
labels.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                  encoding="utf-8")
own_sha = sha256_file(labels)
p1 = call("validate_recall_labels.py", "--labels", labels, "--db", CLEAN, "--json", "-")
p2 = call("validate_recall_labels.py", "--labels", labels, "--db", CLEAN, "--json", "-")
ok("7a 标注文件 sha256 与独立计算一致", own_sha in p1.stdout, p1.stdout[-300:])
ok("7b 两次校验输出完全一致（可复现）", p1.stdout == p2.stdout)
ok("7c 合法标注通过校验", p1.returncode == 0, p1.stdout[-300:])

bad = labels_dir / "machine.jsonl"
bad.write_text(json.dumps(dict(rows[0], annotator="auto"), ensure_ascii=False) + "\n",
               encoding="utf-8")
p = call("validate_recall_labels.py", "--labels", bad, "--db", CLEAN)
ok("7d 机器来源标注（annotator=auto）被拒",
   p.returncode == 1 and "机器来源" in p.stdout, p.stdout[-300:])

ghost = labels_dir / "ghost.jsonl"
ghost.write_text(json.dumps(dict(rows[0], relevant_node_ids=[999999]), ensure_ascii=False) + "\n",
                 encoding="utf-8")
p = call("validate_recall_labels.py", "--labels", ghost, "--db", CLEAN)
ok("7e 引用不存在的节点被拒", p.returncode == 1 and "不存在的节点" in p.stdout, p.stdout[-300:])

dup = labels_dir / "dup.jsonl"
dup.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in [rows[0], rows[0]]) + "\n",
               encoding="utf-8")
p = call("validate_recall_labels.py", "--labels", dup, "--db", CLEAN)
ok("7f 重复 query 被拒", p.returncode == 1 and "重复" in p.stdout, p.stdout[-300:])

# 11. 有标注时基线真能算（同一批断言里给出真实数字，不是占位）
p = call("recall_baseline.py", "--labels", labels, "--db", CLEAN, "--json", "-")
ok("11a 有标注时基线能跑出指标", p.returncode == 0 and "recall@5" in p.stdout,
   f"rc={p.returncode} {p.stdout[-300:]}")
ok("11b 报告里带评测集 sha256 与代码 HEAD",
   own_sha in p.stdout and "代码 HEAD:" in p.stdout, p.stdout[-400:])

# 8. 评测只读，不改信息素、不建侧车
before_sha = sha256_file(CLEAN)
before_side = sorted(x.name for x in CLEAN.parent.glob(CLEAN.name + "-*"))
call("recall_baseline.py", "--labels", labels, "--db", CLEAN, "--json",
     Path(tempfile.mkdtemp(dir=TMPROOT)) / "out.json")
ok("8a 评测前后库 sha256 不变", sha256_file(CLEAN) == before_sha)
ok("8b 评测不产生 -wal/-shm 侧车",
   sorted(x.name for x in CLEAN.parent.glob(CLEAN.name + "-*")) == before_side,
   f"{before_side}")

# 12. 隔离清单可核验，被改动就红
store = make_store()
p = call("real_task_capture.py", "verify-isolation", "--store", store)
ok("12a 隔离清单校验通过", p.returncode == 0 and "隔离校验通过" in p.stdout, p.stdout[-300:])
tampered = make_store()
manifest = json.loads((tampered / "synthetic_runs.json").read_text(encoding="utf-8"))
manifest["source_db"]["sha256"] = "0" * 64
(tampered / "synthetic_runs.json").write_text(
    json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
p = call("real_task_capture.py", "verify-isolation", "--store", tampered)
ok("12b 清单被篡改后校验失败", p.returncode == 1 and "已被改动" in p.stdout, p.stdout[-300:])

# 9. 主库与旧样本库全程未被写坏
ok("9a clean_sample.db 全程未变", sha256_file(CLEAN) == BASE_CLEAN_SHA)
ok("9b legacy demo.db 全程未变",
   (sha256_file(LEGACY) if LEGACY.exists() else None) == BASE_LEGACY_SHA)
ok("9c 旧库目录没留下侧车",
   not [x for x in LEGACY.parent.glob(LEGACY.name + "-*")] if LEGACY.exists() else True)

# 10. 新测试已登记进门禁，且期望数与本文件实际项数一致
total_before_registration = PASS + FAIL
text = CHECK_ALL.read_text(encoding="utf-8")
in_suites = re.search(r'SUITES\s*=\s*\[(.*?)\]', text, re.S)
in_expected = re.search(r'EXPECTED\s*=\s*\{(.*?)\}', text, re.S)
listed = in_suites and "test_real_task_capture.py" in in_suites.group(1)
m = re.search(r'"test_real_task_capture\.py"\s*:\s*(\d+)', in_expected.group(1)) \
    if in_expected else None
declared = int(m.group(1)) if m else None
ok("10a 已登记进 SUITES", bool(listed))
ok("10b 期望数与本文件实际项数一致（应为 %d，登记值 %s）"
   % (total_before_registration + 2, declared),
   declared == total_before_registration + 2, f"declared={declared}")

print(f"通过 {PASS} 项")
if FAIL:
    print(f"失败 {FAIL} 项")
shutil.rmtree(TMPROOT, ignore_errors=True)
sys.exit(0 if FAIL == 0 else 1)
