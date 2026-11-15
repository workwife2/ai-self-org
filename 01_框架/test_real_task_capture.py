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


def make_workdb(nodes=None, runs=None):
    """造一个假的真实工作库：nodes + runs，schema 版本 10。"""
    nodes = nodes if nodes is not None else [
        (1, "合同归档规则", "合同 归档 扫描件 PDF 台账"),
        (2, "会议行动项整理", "会议 纪要 行动项 负责人"),
        (3, "客户退款审批", "客户 退款 审批 财务 发票"),
    ]
    runs = runs if runs is not None else [
        (1, "客户合同签完后怎么归档", "[1, 3]"),
        (2, "开完会后怎么整理行动项", "[2]"),
    ]
    d = Path(tempfile.mkdtemp(dir=TMPROOT))
    db = d / "workspace.db"
    con = sqlite3.connect(db)
    con.execute("PRAGMA user_version=10")
    con.execute("CREATE TABLE nodes (id INTEGER PRIMARY KEY, title TEXT, trigger TEXT, "
                "status TEXT, weight REAL, hits INTEGER)")
    con.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY, query TEXT, path TEXT, "
                "outcome TEXT, created_at REAL)")
    con.executemany("INSERT INTO nodes (id, title, trigger, status) VALUES (?, ?, ?, 'active')",
                    nodes)
    con.executemany("INSERT INTO runs (id, query, path) VALUES (?, ?, ?)", runs)
    con.commit()
    con.close()
    return db


def catalog_sha(db):
    """独立实现一遍节点目录指纹：不复用被测代码，才知道它有没有跑偏。"""
    con = sqlite3.connect(Path(db).as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        rows = [[int(i), str(t), str(g)] for i, t, g in con.execute(
            "SELECT id, COALESCE(title, ''), COALESCE(trigger, '') FROM nodes "
            "WHERE COALESCE(status, 'active') = 'active' ORDER BY id")]
    finally:
        con.close()
    payload = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


WORK_DB = make_workdb()
WORK_SHA = catalog_sha(WORK_DB)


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
        "recommended_path": None,
        "chosen_path": [1],
        "used_node_ids": [1],
        "outcome": "success",
        "verified_by": "user",
        "artifact_path": None,
        "correction_count": 0,
        "duration_ms": 12000,
        "notes": "",
        "source": "manual_only",
        "run_id": None,
        "db_path": str(WORK_DB),
        "node_catalog_sha256": WORK_SHA,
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
    return call("real_task_capture.py", "add", "--file", f, "--store", store,
                "--db", WORK_DB, *extra)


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

noann = labels_dir / "noannotator.jsonl"
noann.write_text(
    json.dumps({k: v for k, v in rows[0].items() if k != "annotator"}, ensure_ascii=False) + "\n",
    encoding="utf-8")
p = call("validate_recall_labels.py", "--labels", noann, "--db", CLEAN)
ok("7g 缺 annotator 字段被拒（不能靠猜默认值）",
   p.returncode == 1 and "缺 annotator" in p.stdout, p.stdout[-300:])

blank = labels_dir / "blankannotator.jsonl"
blank.write_text(json.dumps(dict(rows[0], annotator="   "), ensure_ascii=False) + "\n",
                 encoding="utf-8")
p = call("validate_recall_labels.py", "--labels", blank, "--db", CLEAN)
ok("7h annotator 只有空白字符被拒（空串不等于人写的）",
   p.returncode == 1 and "缺 annotator" in p.stdout, p.stdout[-300:])

readme = ROOT / "05_运行数据" / "recall_eval" / "README.md"
m = re.search(r"```jsonl\n(.*?)```", readme.read_text(encoding="utf-8"), re.S)
sample = labels_dir / "readme_sample.jsonl"
sample.write_text(m.group(1) if m else "", encoding="utf-8")
p = call("validate_recall_labels.py", "--labels", sample, "--db", CLEAN)
ok("7i 协议文档里的样例原样校验通过", m is not None and p.returncode == 0,
   f"rc={p.returncode} {p.stdout[-300:]}")
sample_rows = [json.loads(l) for l in sample.read_text(encoding="utf-8").splitlines() if l.strip()]
ok("7j 文档样例每条都写了 annotator（不许靠默认值）",
   len(sample_rows) >= 3 and all(str(r.get("annotator", "")).strip() for r in sample_rows),
   f"n={len(sample_rows)}")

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

# 13. 绑定：记录要能回到具体 run，标注要绑定同一份节点目录
p = add(make_store(), record(source="router", run_id=None, recommended_path=[1, 3]))
ok("13a source=router 却没给 run_id 被拒",
   p.returncode == 1 and "source=router 时 run_id 必填" in p.stdout, p.stdout[-300:])
p = add(make_store(), record(source="router", run_id="999", recommended_path=[1, 3]))
ok("13b run_id 在工作库里查不到被拒",
   p.returncode == 1 and "run_id=999 在工作库里不存在" in p.stdout, p.stdout[-300:])
p = add(make_store(), record(source="router", run_id="1", recommended_path=[1]))
ok("13c recommended_path 与 run 的真实 path 不一致被拒",
   p.returncode == 1 and "与 run 1 的真实 path 不一致" in p.stdout, p.stdout[-300:])
p = add(make_store(), record(source="router", run_id="1", recommended_path=[1, 3]))
ok("13d 对上真实 run 的 path 时通过", p.returncode == 0, p.stdout[-300:])
p = add(make_store(), record(source="manual_only", run_id="1"))
ok("13e manual_only 却挂了 run_id 被拒",
   p.returncode == 1 and "run_id 必须是 null" in p.stdout, p.stdout[-300:])
p = add(make_store(), record(node_catalog_sha256="0" * 64))
ok("13f 节点目录指纹对不上被拒",
   p.returncode == 1 and "node_catalog_sha256 与 db_path 当前节点目录不一致" in p.stdout,
   p.stdout[-300:])
p = add(make_store(), record(db_path=str(Path(WORK_DB).parent / "nope.db")))
ok("13g db_path 指向不存在的库被拒",
   p.returncode == 1 and "db_path 指向的库不存在" in p.stdout, p.stdout[-300:])

# 13h-13j 节点目录变了，旧标注不能再拿来算分（指纹是判断依据）
drift_db = make_workdb(nodes=[(1, "合同归档规则", "合同 归档")],
                       runs=[(1, "客户合同签完后怎么归档", "[1]")])
cfg_dir = Path(tempfile.mkdtemp(dir=TMPROOT))
drift_labels = cfg_dir / "labels.jsonl"
drift_labels.write_text(json.dumps(
    {"query": "客户合同签完后怎么归档", "relevant_node_ids": [1], "task_type": "archive",
     "annotator": "tester", "annotated_at": "2026-11-14T10:00:00+08:00"},
    ensure_ascii=False) + "\n", encoding="utf-8")
drift_cfg = cfg_dir / "eval_config.json"
p = call("eval_binding.py", "init", "--db", drift_db, "--labels", drift_labels, "--out", drift_cfg)
q = call("eval_binding.py", "check", "--config", drift_cfg)
ok("13h 评测配置按工作库生成并能自查通过",
   p.returncode == 0 and drift_cfg.exists() and q.returncode == 0,
   (p.stdout[-200:] + q.stdout[-200:]))
con = sqlite3.connect(drift_db)
con.execute("INSERT INTO nodes (id, title, trigger, status) VALUES "
            "(2, '会议行动项整理', '会议 纪要 行动项', 'active')")
con.commit()
con.close()
p = call("validate_recall_labels.py", "--labels", drift_labels, "--db", drift_db,
         "--config", drift_cfg)
ok("13i 节点目录变了，旧标注被拒绝计算（exit 4）", p.returncode == 4, p.stdout[-300:])
p = call("recall_baseline.py", "--labels", drift_labels, "--db", drift_db,
         "--config", drift_cfg, "--json", "-")
ok("13j 基线遇到指纹不一致也拒绝计算（exit 4）", p.returncode == 4, p.stdout[-300:])

# 13k-13l 没有评测配置时不许静默回退到 clean_sample.db
ghost_cfg = Path(tempfile.mkdtemp(dir=TMPROOT)) / "no_such_config.json"
p = call("validate_recall_labels.py", "--config", ghost_cfg)
ok("13k 校验器没有评测配置时拒绝（exit 2，不回退 clean_sample.db）",
   p.returncode == 2 and "不读 clean_sample.db" in p.stdout, p.stdout[-300:])
p = call("recall_baseline.py", "--config", ghost_cfg, "--json", "-")
ok("13l 基线没有评测配置时拒绝（exit 2，不回退 clean_sample.db）",
   p.returncode == 2 and "不读 clean_sample.db" in p.stdout, p.stdout[-300:])

# 14. G1：README 的 init 命令、配置内非空标注、活动 WAL 三者必须真能跑
readme_text = (ROOT / "05_运行数据" / "recall_eval" / "README.md").read_text(encoding="utf-8-sig")
init_lines = [ln.strip() for ln in readme_text.splitlines()
              if "eval_binding.py init" in ln and "tools" in ln]
ok("14a README 的 init 命令带必填 --db",
   bool(init_lines) and all("--db" in ln for ln in init_lines), f"lines={init_lines}")

p = call("eval_binding.py", "init")
ok("14b 缺 --db 时 init 必须失败（exit 2，argparse 报必填）",
   p.returncode == 2 and "--db" in (p.stdout + p.stderr), (p.stdout + p.stderr)[-300:])

g1_dir = Path(tempfile.mkdtemp(dir=TMPROOT))
g1_db = make_workdb()
g1_labels = g1_dir / "labels.jsonl"
g1_labels.write_text(json.dumps(
    {"query": "客户合同签完后怎么归档", "relevant_node_ids": [1, 3], "task_type": "archive",
     "annotator": "tester", "annotated_at": "2026-11-14T10:00:00+08:00"},
    ensure_ascii=False) + "\n", encoding="utf-8")
g1_cfg = g1_dir / "evaluation_config.json"
p = call("eval_binding.py", "init", "--db", g1_db, "--labels", g1_labels, "--out", g1_cfg)
ok("14c 按 README 修好的 init 命令在临时工作库上成功",
   p.returncode == 0 and g1_cfg.exists(), (p.stdout + p.stderr)[-300:])

p = call("recall_baseline.py", "--config", g1_cfg)
ok("14d 配置给了非空标注、省略 --labels/--db 时基线 exit 0 并出指标",
   p.returncode == 0 and "recall@1 = " in p.stdout and "MRR = " in p.stdout
   and "Traceback" not in p.stderr,
   (p.stdout[-400:] + p.stderr[-300:]))
ok("14e 报告仍写评测集哈希、节点目录指纹、代码 HEAD、配置路径",
   all(k in p.stdout for k in ("评测集 sha256", "节点目录指纹", "代码 HEAD", "评测配置")),
   p.stdout[-400:])

# 活动 WAL：写入方不关闭，最新 nodes/runs 只存在于 -wal 里
wal_dir = Path(tempfile.mkdtemp(dir=TMPROOT))
wal_db = wal_dir / "wal.db"
wal_rows = [[1, "合同归档规则", "合同 归档"], [2, "会议行动项整理", "会议 纪要"],
            [3, "客户退款审批", "客户 退款"]]
wcon = sqlite3.connect(wal_db)
wcon.execute("PRAGMA journal_mode=WAL")
wcon.execute("PRAGMA user_version=10")
wcon.execute("CREATE TABLE nodes (id INTEGER PRIMARY KEY, title TEXT, trigger TEXT, status TEXT)")
wcon.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY, query TEXT, path TEXT)")
wcon.executemany("INSERT INTO nodes (id, title, trigger, status) VALUES (?, ?, ?, 'active')",
                 wal_rows[:2])
wcon.execute("INSERT INTO runs (id, query, path) VALUES (1, '客户合同签完后怎么归档', '[1, 2]')")
wcon.commit()
wcon.executemany("INSERT INTO nodes (id, title, trigger, status) VALUES (?, ?, ?, 'active')",
                 wal_rows[2:])
wcon.execute("INSERT INTO runs (id, query, path) VALUES (2, '开完会后怎么整理行动项', '[2]')")
wcon.commit()
wal_files_before = sorted(x.name for x in wal_dir.iterdir())
wal_hash_before = {n: sha256_file(wal_dir / n) for n in wal_files_before}
wal_sha = hashlib.sha256(json.dumps(wal_rows, ensure_ascii=False,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()
wal_cfg = Path(tempfile.mkdtemp(dir=TMPROOT)) / "evaluation_config.json"
p = call("eval_binding.py", "init", "--db", wal_db, "--out", wal_cfg)
wal_data = json.loads(wal_cfg.read_text(encoding="utf-8")) if wal_cfg.exists() else {}
ok("14f 活动 WAL 下 node_catalog 看到最新 active 节点（3 个，指纹正确）",
   p.returncode == 0 and wal_data.get("active_node_count") == 3
   and wal_data.get("node_catalog_sha256") == wal_sha,
   f"rc={p.returncode} count={wal_data.get('active_node_count')} "
   f"sha={wal_data.get('node_catalog_sha256')} {p.stdout[-200:]}")

store = make_store()
wal_rec = record(task_id="RT-WAL-1", source="router", run_id="2", recommended_path=[2],
                 chosen_path=[2], used_node_ids=[2], db_path=str(wal_db),
                 node_catalog_sha256=wal_sha)
wal_file = Path(store) / "rec.json"
wal_file.write_text(json.dumps(wal_rec, ensure_ascii=False), encoding="utf-8")
p = call("real_task_capture.py", "add", "--file", wal_file, "--store", store,
         "--db", wal_db)
saved = {}
if p.returncode == 0:
    lines = (Path(store) / "real_tasks.jsonl").read_text(encoding="utf-8").strip().splitlines()
    saved = json.loads(lines[-1]) if lines else {}
ok("14g 活动 WAL 下真实任务能读到最新 run 并核对 run.path",
   p.returncode == 0 and saved.get("recommended_path") == [2],
   f"rc={p.returncode} path={saved.get('recommended_path')} {p.stdout[-300:]}")

wal_files_after = sorted(x.name for x in wal_dir.iterdir())
wal_hash_after = {n: sha256_file(wal_dir / n) for n in wal_files_after}
shm_name = wal_db.name + "-shm"
ok("14h 活动 WAL 读取后源 DB 与 -wal 哈希不变、没多出侧车",
   wal_files_after == wal_files_before
   and all(wal_hash_after[n] == wal_hash_before[n]
           for n in wal_files_before if not n.endswith("-shm")),
   f"before={wal_files_before} after={wal_files_after} "
   f"db变={wal_hash_after.get(wal_db.name) != wal_hash_before.get(wal_db.name)} "
   f"wal变={wal_hash_after.get(wal_db.name + '-wal') != wal_hash_before.get(wal_db.name + '-wal')}")

# -shm 是 WAL 索引不是用户数据：只读连接也要在里面登记读标记，实测 5/5 次哈希都会变。
# 所以 14h 的不变口径只看 DB 与 -wal；-shm 换一种查法——不许丢、不许读不出来。
wal_cfg2 = Path(tempfile.mkdtemp(dir=TMPROOT)) / "evaluation_config2.json"
p = call("eval_binding.py", "init", "--db", wal_db, "--out", wal_cfg2)
wal_data2 = json.loads(wal_cfg2.read_text(encoding="utf-8")) if wal_cfg2.exists() else {}
ok("14i -shm 索引仍在、连续第二次读取仍拿到 3 个 active 节点",
   p.returncode == 0 and wal_data2.get("active_node_count") == 3
   and (wal_dir / shm_name).exists() and (wal_dir / shm_name).stat().st_size > 0,
   f"rc={p.returncode} count={wal_data2.get('active_node_count')} "
   f"shm={(wal_dir / shm_name).exists()} {p.stdout[-200:]}")
wcon.close()

# 15. G2：活动 WAL 并发压力测试——写入方持续写并 checkpoint，读取方连续取快照
stress = call("wal_stress.py", "200")
try:
    sd = json.loads(stress.stdout)
except Exception:
    sd = {}
ok("15a 200 次并发读取全部成功、退出码 0",
   stress.returncode == 0 and sd.get("ok") == 200 and sd.get("errors") == 0,
   f"rc={stress.returncode} ok={sd.get('ok')} errors={sd.get('errors')} {stress.stderr[-200:]}")
bad_types = {"OperationalError", "DatabaseError", "PermissionError", "InternalError",
             "ProgrammingError"}
blob = json.dumps(sd.get("first_errors") or [], ensure_ascii=False)
ok("15b 没有 no such table / malformed / PermissionError 这类快照撕裂",
   not (set(sd.get("error_types") or []) & bad_types)
   and not any(k in blob for k in ("no such table", "malformed", "WinError 33",
                                   "database is locked")),
   f"types={sd.get('error_types')} first={blob[:200]}")
counts_hl = sd.get("node_counts_first_last") or [0, 0]
ok("15c 快照里节点数不倒退",
   sd.get("count_regressions") == 0 and counts_hl[1] >= counts_hl[0] > 0,
   f"counts={counts_hl} regressions={sd.get('count_regressions')}")
ok("15d 写入方确实在并发写（不是空跑），写入零错误",
   (sd.get("written_rows") or 0) >= 200 and sd.get("write_errors") == 0
   and (sd.get("integrity_checked") or 0) >= 5,
   f"written={sd.get('written_rows')} write_errors={sd.get('write_errors')} "
   f"integrity={sd.get('integrity_checked')}")
ok("15e 源 DB 与 -wal 哈希不变（写入方停后 20 次读取前后对比）",
   sd.get("src_db_unchanged") is True and sd.get("src_wal_unchanged") is True
   and sd.get("src_files_unchanged") is True and sd.get("quiet_ok") == 20,
   f"db={sd.get('src_db_unchanged')} wal={sd.get('src_wal_unchanged')} "
   f"files={sd.get('src_files_unchanged')} quiet={sd.get('quiet_ok')}")
ok("15f 临时快照全部清理，系统临时目录没留 evalbind_snap_*",
   sd.get("sys_temp_leaked_snapshots") == 0,
   f"leaked={sd.get('sys_temp_leaked_snapshots')}")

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
