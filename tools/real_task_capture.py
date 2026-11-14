#!/usr/bin/env python3
"""真实任务记录：把用户真做过的一件任务，按固定字段落成本机 JSONL。

本轮边界（写进代码，不只写进文档）：
- 只写本机文件；不改任何数据库（主库 / clean_sample / legacy 库一律只读，且不产生侧车文件）；
- unknown 是「还没判」，不是失败，不进成功与失败的分母；
- used_node_ids 缺了就写 null，不猜；[] 表示「明确没用节点」，与 null 不是一回事；
- success 必须有用户确认（verified_by=user）或可检查产物（verified_by=artifact）；
- recorded_by=assistant 的记录不许自判 success，AI 不给自己打分；
- 每条记录必须带 source / run_id / db_path / node_catalog_sha256：系统推荐过的任务
  要能回到具体的 run，用户纯手工完成的任务必须显式写 manual_only 且 run_id=null；
- recommended_path 只能来自 run 表里那条 run 的 path，不许手填一个看起来合理的路径。

用法见 04_使用说明 或本文件末尾 main() 的 argparse 定义。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import secrets
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STORE = ROOT / "05_运行数据" / "real_feedback"
TASKS_FILE = "real_tasks.jsonl"
SYNTH_FILE = "synthetic_runs.json"

OUTCOMES = ("success", "partial", "failed", "unknown")
VERIFIED_BY = ("user", "artifact", "tool", "none")
RECORDED_BY = ("user", "assistant")
SOURCES = ("router", "manual_only")
REQUIRED_FIELDS = (
    "task_id", "created_at", "raw_query", "task_type",
    "recommended_path", "chosen_path", "used_node_ids",
    "outcome", "verified_by", "artifact_path",
    "correction_count", "duration_ms", "notes",
    "source", "run_id", "db_path", "node_catalog_sha256",
)
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,63}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

sys.path.insert(0, str(Path(__file__).resolve().parent))
import eval_binding  # noqa: E402  同目录公共模块：指纹与配置


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def open_ro(db_path):
    """只读打开：immutable 时不建 -wal/-shm，也不改库。"""
    p = Path(db_path).resolve()
    if not p.exists():
        raise FileNotFoundError(str(p))
    return sqlite3.connect(p.as_uri() + "?mode=ro&immutable=1", uri=True)


def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def new_task_id():
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"RT-{stamp}-{secrets.token_hex(4)}"


def _is_int_list(value):
    return isinstance(value, list) and all(
        isinstance(x, int) and not isinstance(x, bool) and x >= 1 for x in value)


def read_jsonl(path):
    """读 JSONL。坏行不吞掉：抛出来让调用方看见。"""
    p = Path(path)
    if not p.exists():
        return []
    records = []
    for no, line in enumerate(p.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ValueError(f"第 {no} 行不是合法 JSON：{exc.msg}") from exc
    return records


def _load_run(run_id, db_path):
    """按 run_id 取 run.path；id 是整数列，两种写法都试。"""
    con = eval_binding.open_ro(db_path)
    try:
        cur = con.cursor()
        tables = {r[0] for r in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "runs" not in tables:
            raise ValueError("库里没有 runs 表")
        keys = [run_id]
        try:
            keys.append(int(str(run_id).strip()))
        except (TypeError, ValueError):
            pass
        for key in keys:
            row = cur.execute("SELECT path FROM runs WHERE id = ?", (key,)).fetchone()
            if row is not None:
                return row[0]
        return None
    finally:
        con.close()


def validate_binding(rec, binding=None):
    """真实任务必须能回到具体 run 和具体节点目录；手工任务要显式写明。"""
    errors = []
    source = rec.get("source")
    run_id = rec.get("run_id")
    db_path = rec.get("db_path")
    catalog_sha = rec.get("node_catalog_sha256")

    if source not in SOURCES:
        errors.append(f"source 只能是 {'/'.join(SOURCES)}："
                      "系统推荐过的任务写 router，纯手工完成写 manual_only")

    db_ok = isinstance(db_path, str) and bool(db_path.strip())
    if not db_ok:
        errors.append("db_path 必须是执行任务时用的工作库路径，不能是 null")
    elif not Path(db_path).exists():
        errors.append(f"db_path 指向的库不存在：{db_path}")
        db_ok = False

    if not isinstance(catalog_sha, str) or not HEX64_RE.match(catalog_sha or ""):
        errors.append("node_catalog_sha256 必须是 64 位小写十六进制"
                      "（用 py tools\\eval_binding.py show 取的 node_catalog_sha256）")

    if source == "router":
        if not isinstance(run_id, str) or not run_id.strip():
            errors.append("source=router 时 run_id 必填：走过系统推荐就必须能回到那一条 run")
        elif not isinstance(rec.get("recommended_path"), list) or not rec.get("recommended_path"):
            errors.append("source=router 时 recommended_path 必填（照抄 run.path）")
    elif source == "manual_only":
        if run_id is not None:
            errors.append("source=manual_only 时 run_id 必须是 null：没走系统推荐就别挂 run")
        if rec.get("recommended_path") is not None:
            errors.append("source=manual_only 时 recommended_path 必须是 null："
                          "手填的路径无法追溯，写 null 才诚实")

    if isinstance(run_id, str) and run_id.strip() and db_ok:
        try:
            run_path = _load_run(run_id, db_path)
        except (ValueError, sqlite3.Error) as exc:
            errors.append(f"读不了 db_path 里的 runs 表：{exc}")
        else:
            if run_path is None:
                errors.append(f"run_id={run_id} 在工作库里不存在：不能挂一个查不到的 run")
            else:
                try:
                    real = json.loads(run_path) if isinstance(run_path, str) else run_path
                    real = [int(x) for x in real]
                except (TypeError, ValueError, json.JSONDecodeError):
                    real = None
                if real is None:
                    errors.append(f"run {run_id} 的 path 字段不是合法路径：{run_path!r}")
                elif real != [int(x) for x in (rec.get("recommended_path") or [])]:
                    errors.append(
                        f"recommended_path 与 run {run_id} 的真实 path 不一致："
                        f"记录 {rec.get('recommended_path')}，库里 {real}")

    if db_ok and isinstance(catalog_sha, str) and HEX64_RE.match(catalog_sha):
        try:
            cat = eval_binding.node_catalog(db_path)
        except (ValueError, sqlite3.Error):
            cat = None
        if cat is not None and cat["sha256"] != catalog_sha:
            errors.append(
                f"node_catalog_sha256 与 db_path 当前节点目录不一致：记录 "
                f"{catalog_sha[:16]}…，当前 {cat['sha256'][:16]}…（节点变过就要重判）")

    if binding and binding.get("db_path"):
        expected = str(Path(binding["db_path"]).resolve())
        if db_ok and str(Path(db_path).resolve()) != expected:
            errors.append(f"db_path 与评测配置的工作库不一致：记录 {db_path}，"
                          f"配置 {expected}")
    return errors


def validate_record(rec, existing_ids=(), require_artifact_exists=False, binding=None):
    """返回 (errors, warnings)。errors 非空就绝不落盘。"""
    errors, warnings = [], []
    if not isinstance(rec, dict):
        return ["记录必须是 JSON 对象"], warnings

    for field in REQUIRED_FIELDS:
        if field not in rec:
            errors.append(f"缺字段 {field}（缺失不等于 null：没记录就显式写 null）")

    tid = rec.get("task_id")
    if "task_id" in rec:
        if not isinstance(tid, str) or not TASK_ID_RE.match(tid or ""):
            errors.append("task_id 必须是 3-64 位字母数字（可含 . _ : -）的字符串")
        elif tid in existing_ids:
            errors.append(f"task_id 重复：{tid}")

    created = rec.get("created_at")
    if "created_at" in rec:
        if not isinstance(created, str) or not created.strip():
            errors.append("created_at 必须是非空字符串")
        else:
            try:
                parsed = datetime.fromisoformat(created.replace("Z", "+00:00"))
            except ValueError:
                errors.append("created_at 必须是 ISO 8601（例：2026-11-14T10:00:00+08:00）")
            else:
                if parsed.tzinfo is None:
                    errors.append("created_at 必须带时区，否则同一条记录换台机器就变了")

    q = rec.get("raw_query")
    if "raw_query" in rec:
        if not isinstance(q, str) or not q.strip():
            errors.append("raw_query 不能为空：没有原始问句就没有可复盘的证据")
        elif len(q) > 2000:
            errors.append("raw_query 超过 2000 字，先截断再记")

    tt = rec.get("task_type")
    if "task_type" in rec:
        if not isinstance(tt, str) or not tt.strip():
            errors.append("task_type 不能为空")
        elif len(tt) > 32:
            errors.append("task_type 超过 32 字，用更短的分类词")

    for field in ("recommended_path", "chosen_path"):
        if field in rec:
            value = rec[field]
            if value is not None and not _is_int_list(value):
                errors.append(f"{field} 必须是正整数数组或 null")

    if "used_node_ids" in rec:
        used = rec["used_node_ids"]
        if used is None:
            warnings.append("used_node_ids=null：记为「没记录」，不参与「用了哪些节点」的统计")
        elif not _is_int_list(used):
            errors.append("used_node_ids 必须是非空整数数组、空数组 [] 或 null")
        elif not used:
            warnings.append("used_node_ids=[]：明确表示这次没用任何节点（与 null 不同）")

    outcome = rec.get("outcome")
    if "outcome" in rec and outcome not in OUTCOMES:
        errors.append(f"outcome 只能是 {'/'.join(OUTCOMES)}")

    verified = rec.get("verified_by")
    if "verified_by" in rec and verified not in VERIFIED_BY:
        errors.append(f"verified_by 只能是 {'/'.join(VERIFIED_BY)}")

    recorded_by = rec.get("recorded_by", "user")
    if recorded_by not in RECORDED_BY:
        errors.append(f"recorded_by 只能是 {'/'.join(RECORDED_BY)}")

    artifact = rec.get("artifact_path")
    if "artifact_path" in rec:
        if artifact is not None and not isinstance(artifact, str):
            errors.append("artifact_path 必须是字符串或 null")
        elif isinstance(artifact, str) and not artifact.strip():
            errors.append("artifact_path 是空串：没产物就写 null")

    if "correction_count" in rec:
        cc = rec["correction_count"]
        if cc is not None and (not isinstance(cc, int) or isinstance(cc, bool) or cc < 0):
            errors.append("correction_count 必须是 >=0 的整数或 null")

    if "duration_ms" in rec:
        dm = rec["duration_ms"]
        if dm is not None and (not isinstance(dm, int) or isinstance(dm, bool) or dm < 0):
            errors.append("duration_ms 必须是 >=0 的整数或 null")

    if "notes" in rec and rec["notes"] is not None and not isinstance(rec["notes"], str):
        errors.append("notes 必须是字符串或 null")

    if outcome == "unknown" and verified not in (None, "none"):
        errors.append("outcome=unknown 只能配 verified_by=none：还没判就别说有凭据")

    if outcome == "success":
        if verified == "user":
            pass
        elif verified == "artifact":
            if not artifact or not str(artifact).strip():
                errors.append("outcome=success 且 verified_by=artifact 时必须给 artifact_path")
            elif require_artifact_exists and not Path(artifact).exists():
                errors.append(f"artifact_path 不存在：{artifact}")
        else:
            errors.append("outcome=success 必须有用户确认（user）或可检查产物（artifact）")
        if recorded_by == "assistant":
            errors.append("recorded_by=assistant 不许判 success：AI 不给自己打分，等用户确认")

    if outcome == "partial" and verified == "none":
        errors.append("outcome=partial 至少要有一种凭据（user/artifact/tool）；全无凭据只能记 unknown")

    if outcome == "failed" and verified == "artifact" and not artifact:
        errors.append("outcome=failed 且 verified_by=artifact 时要给 artifact_path（失败也得有据）")

    errors.extend(validate_binding(rec, binding))
    return errors, warnings


def load_existing(store_dir):
    return read_jsonl(Path(store_dir) / TASKS_FILE)


def append_record(store_dir, rec):
    store = Path(store_dir)
    store.mkdir(parents=True, exist_ok=True)
    path = store / TASKS_FILE
    line = json.dumps(rec, ensure_ascii=False, sort_keys=True)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(line + "\n")
        f.flush()
    return path
def load_synthetic(store_dir):
    path = Path(store_dir) / SYNTH_FILE
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8-sig"))


def build_manifest(db_path, label="synthetic_smoke"):
    """把 legacy 库里已存在的 run 登记成隔离清单。

    只读：用 immutable 连接，不建侧车、不改库。
    清单里记的是【事实】（query 分布、时间跨度），不是我的判定；
    标签由调用方给，理由是这批 run 本来就是批量冒烟测试，这点由本轮任务卡认定。
    """
    p = Path(db_path).resolve()
    con = open_ro(p)
    try:
        cur = con.cursor()
        tables = {r[0] for r in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "runs" not in tables:
            raise ValueError(f"{p} 里没有 runs 表")
        run_ids = [r[0] for r in cur.execute("SELECT id FROM runs ORDER BY id")]
        query_hist = [[r[0], r[1]] for r in cur.execute(
            "SELECT query, COUNT(*) FROM runs GROUP BY query ORDER BY 2 DESC")]
        span = cur.execute("SELECT MIN(created_at), MAX(created_at) FROM runs").fetchone()
        cols = [r[1] for r in cur.execute("PRAGMA table_info(runs)")]
        fed = None
        if "fed" in cols:
            fed = cur.execute("SELECT COUNT(*) FROM runs WHERE COALESCE(fed,0) != 0").fetchone()[0]
        events = 0
        if "events" in tables:
            events = cur.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    finally:
        con.close()

    span_seconds = None
    if span and span[0] is not None and span[1] is not None:
        span_seconds = round(float(span[1]) - float(span[0]), 4)

    return {
        "label": label,
        "created_at": now_iso(),
        "source_db": {"path": str(p), "sha256": sha256_file(p), "size": p.stat().st_size},
        "run_count": len(run_ids),
        "run_ids": run_ids,
        "evidence": {
            "distinct_query": len(query_hist),
            "query_hist": query_hist[:10],
            "created_at_span_seconds": span_seconds,
            "runs_with_feedback": fed,
            "events": events,
            "note": "这批 run 由批量冒烟测试产生；query 高度重复、时间跨度在秒级，"
                    "不能作为学习效果证据。",
        },
        "policy": "任何读 run 的工具都必须先用本清单过滤：run_id 落在 run_ids 里的一律"
                  "按 synthetic 处理，不得计入真实评测，不得与真实任务数据混算。",
    }


def cmd_init(args):
    store = Path(args.store)
    (store / "backup").mkdir(parents=True, exist_ok=True)
    tasks = store / TASKS_FILE
    if not tasks.exists():
        tasks.write_text("", encoding="utf-8")
    print(f"数据目录: {store}")
    print(f"真实任务文件: {tasks}（存在={tasks.exists()}，行数={len(read_jsonl(tasks))}）")
    print(f"隔离清单: {store / SYNTH_FILE}（存在={(store / SYNTH_FILE).exists()}）")
    return 0


def cmd_isolate(args):
    store = Path(args.store)
    store.mkdir(parents=True, exist_ok=True)
    manifest = build_manifest(args.db, args.label)
    if args.backup:
        backup_dir = store / "backup"
        backup_dir.mkdir(parents=True, exist_ok=True)
        src = Path(args.db).resolve()
        dst = backup_dir / f"{src.stem}_legacy_{datetime.now().strftime('%Y%m%d_%H%M%S')}{src.suffix}"
        data = src.read_bytes()
        dst.write_bytes(data)
        got = sha256_file(dst)
        if got != manifest["source_db"]["sha256"]:
            print(f"FAIL 备份哈希不一致：{got} != {manifest['source_db']['sha256']}")
            return 1
        (dst.parent / (dst.name + ".sha256")).write_text(
            f"{got}  {dst.name}\n", encoding="utf-8")
        manifest["backup"] = {"path": str(dst), "sha256": got, "size": dst.stat().st_size}
        print(f"[backup] {dst}")
        print(f"[backup] sha256 {got}")
    out = store / SYNTH_FILE
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[manifest] {out}")
    print(f"[manifest] {manifest['run_count']} 条 run 标记为 {manifest['label']}")
    print(f"[manifest] query 去重后 {manifest['evidence']['distinct_query']} 种，"
          f"时间跨度 {manifest['evidence']['created_at_span_seconds']} 秒")
    return 0


def resolve_work_db(args):
    """工作库只从 --db 或评测配置来；两者都没有就返回 (None, 原因)。"""
    db = getattr(args, "db", None)
    if db:
        return Path(db).resolve(), None
    try:
        cfg = eval_binding.load_config(getattr(args, "config", None) or eval_binding.DEFAULT_CONFIG)
    except eval_binding.ConfigError as exc:
        return None, str(exc)
    return Path(cfg["active_db_path"]).resolve(), None


def cmd_add(args):
    store = Path(args.store)
    raw = Path(args.file).read_text(encoding="utf-8-sig")
    try:
        rec = json.loads(raw)
    except json.JSONDecodeError as exc:
        print(f"FAIL 输入文件不是合法 JSON：{exc.msg}")
        return 1
    if isinstance(rec, list):
        print("FAIL 一次只收一条记录：输入必须是 JSON 对象")
        return 1

    missing_defaults = ("task_id", "created_at")
    for field in missing_defaults:
        if field not in rec:
            rec[field] = new_task_id() if field == "task_id" else now_iso()
            print(f"[default] {field} = {rec[field]}")

    db, db_err = resolve_work_db(args)
    binding = {"db_path": str(db)} if db else None
    if db_err:
        print(f"[warn] 没有可用的工作库上下文：{db_err}")

    existing = load_existing(store)
    errors, warnings = validate_record(
        rec, existing_ids={r.get("task_id") for r in existing},
        require_artifact_exists=args.require_artifact_exists, binding=binding)
    for w in warnings:
        print(f"[warn] {w}")
    if errors:
        print(f"FAIL 校验不通过 {len(errors)} 条，未写入")
        for e in errors:
            print(f"  - {e}")
        return 1

    if args.dry_run:
        print("[dry-run] 校验通过，未写入")
        print(json.dumps(rec, ensure_ascii=False, indent=2))
        return 0

    path = append_record(store, rec)
    print(f"OK 已写入 {path}")
    print(f"OK task_id={rec['task_id']} outcome={rec['outcome']} "
          f"verified_by={rec['verified_by']}")
    print(f"OK 当前共 {len(read_jsonl(path))} 条真实任务")
    return 0


def cmd_validate(args):
    store = Path(args.store)
    path = Path(args.file) if args.file else store / TASKS_FILE
    if not path.exists():
        print(f"FAIL 文件不存在：{path}")
        return 1
    try:
        records = read_jsonl(path)
    except ValueError as exc:
        print(f"FAIL {exc}")
        return 1
    db, db_err = resolve_work_db(args)
    binding = {"db_path": str(db)} if db else None
    if db_err:
        print(f"[warn] 没有可用的工作库上下文：{db_err}")
    seen, bad = set(), 0
    for i, rec in enumerate(records, 1):
        errors, _ = validate_record(rec, existing_ids=seen - {rec.get("task_id")},
                                    binding=binding)
        seen.add(rec.get("task_id"))
        if errors:
            bad += 1
            print(f"FAIL 第 {i} 条：{rec.get('task_id')}")
            for e in errors:
                print(f"  - {e}")
    print(f"{'OK' if bad == 0 else 'FAIL'} 共 {len(records)} 条，{bad} 条不合格")
    print(f"sha256 {sha256_file(path)}")
    return 0 if bad == 0 else 1


def compute_stats(store_dir):
    store = Path(store_dir)
    records = read_jsonl(store / TASKS_FILE)
    synth = load_synthetic(store)

    by_outcome = {k: 0 for k in OUTCOMES}
    used = {"missing_null": 0, "explicit_empty": 0, "with_ids": 0}
    verified = {k: 0 for k in VERIFIED_BY}
    recorded = {k: 0 for k in RECORDED_BY}
    for rec in records:
        oc = rec.get("outcome")
        if oc in by_outcome:
            by_outcome[oc] += 1
        ids = rec.get("used_node_ids", "__absent__")
        if ids is None:
            used["missing_null"] += 1
        elif ids == []:
            used["explicit_empty"] += 1
        elif isinstance(ids, list):
            used["with_ids"] += 1
        vb = rec.get("verified_by")
        if vb in verified:
            verified[vb] += 1
        rb = rec.get("recorded_by", "user")
        if rb in recorded:
            recorded[rb] += 1

    scored = by_outcome["success"] + by_outcome["partial"] + by_outcome["failed"]
    return {
        "store": str(store),
        "real_records": len(records),
        "tasks_sha256": sha256_file(store / TASKS_FILE) if (store / TASKS_FILE).exists() else None,
        "outcome_distribution": by_outcome,
        "scored_denominator": scored,
        "unknown_excluded_from_denominator": by_outcome["unknown"],
        "success_rate": (round(by_outcome["success"] / scored, 4) if scored else None),
        "used_node_ids": used,
        "verified_by": verified,
        "recorded_by": recorded,
        "synthetic": {
            "isolated": synth is not None,
            "label": (synth or {}).get("label"),
            "run_count": (synth or {}).get("run_count", 0),
            "source_db": (synth or {}).get("source_db"),
        },
        "note": "只统计用户记录的任务结果，不代表学习效果；unknown 不进成功/失败分母。",
    }


def cmd_stats(args):
    stats = compute_stats(args.store)
    if args.json == "-":
        # 机器可读模式：只输出 JSON，不混人话摘要
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0
    if args.json:
        text = json.dumps(stats, ensure_ascii=False, indent=2)
        Path(args.json).write_text(text + "\n", encoding="utf-8")
        print(f"[json] {args.json}")
    print(f"真实任务记录 {stats['real_records']} 条")
    print(f"结果分布 {stats['outcome_distribution']}")
    print(f"计入分母 {stats['scored_denominator']} 条（unknown {stats['unknown_excluded_from_denominator']} 条不计）")
    sr = stats["success_rate"]
    print(f"成功率 {'不能计算（分母为 0）' if sr is None else sr}")
    print(f"used_node_ids {stats['used_node_ids']}")
    syn = stats["synthetic"]
    print(f"隔离的合成 run：{'未建立清单' if not syn['isolated'] else str(syn['run_count']) + ' 条（' + str(syn['label']) + '）'}")
    return 0


def cmd_verify(args):
    store = Path(args.store)
    synth = load_synthetic(store)
    problems, checks = [], []
    if synth is None:
        problems.append("隔离清单不存在：旧合成 run 没有显式隔离")
    else:
        src = Path(synth["source_db"]["path"])
        if not src.exists():
            problems.append(f"被隔离的库不存在：{src}")
        else:
            got = sha256_file(src)
            checks.append({"name": "source_db_sha256", "ok": got == synth["source_db"]["sha256"],
                           "detail": f"{got[:16]}… vs {synth['source_db']['sha256'][:16]}…"})
            if got != synth["source_db"]["sha256"]:
                problems.append("被隔离的库已被改动，清单需重建")
        checks.append({"name": "run_count", "ok": synth["run_count"] == len(synth["run_ids"]),
                       "detail": f"{synth['run_count']} 条"})

    records = load_existing(store)
    synth_ids = set((synth or {}).get("run_ids") or [])
    polluted = [r.get("task_id") for r in records
                if isinstance(r.get("run_id"), int) and r["run_id"] in synth_ids]
    checks.append({"name": "real_not_mixed_with_synthetic", "ok": not polluted,
                   "detail": f"{len(records)} 条真实记录，冲突 {len(polluted)} 条"})
    if polluted:
        problems.append(f"真实记录里混进了合成 run：{polluted[:5]}")

    tasks_path = store / TASKS_FILE
    checks.append({"name": "real_tasks_file", "ok": tasks_path.exists(),
                   "detail": str(tasks_path)})

    for c in checks:
        print(f"{'OK' if c['ok'] else 'FAIL'} {c['name']}: {c['detail']}")
    if problems:
        print(f"FAIL 隔离校验不通过 {len(problems)} 条")
        for p in problems:
            print(f"  - {p}")
        return 1
    print("OK 隔离校验通过")
    return 0


def build_parser():
    ap = argparse.ArgumentParser(description="真实任务记录工具（只写本机 JSONL，不碰数据库）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add_store(p):
        p.add_argument("--store", default=str(DEFAULT_STORE),
                       help=f"真实数据目录，默认 {DEFAULT_STORE}")

    def add_workdb(p):
        p.add_argument("--db", default=None, help="真实工作库（只读）；不给就读评测配置")
        p.add_argument("--config", default=None,
                       help="评测配置，默认 05_运行数据\\recall_eval\\evaluation_config.json")

    p = sub.add_parser("init", help="建目录与空文件")
    add_store(p)
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("add", help="追加一条真实任务记录")
    add_store(p)
    add_workdb(p)
    p.add_argument("--file", required=True, help="一条记录的 JSON 文件")
    p.add_argument("--dry-run", action="store_true", help="只校验不写")
    p.add_argument("--require-artifact-exists", action="store_true",
                   help="要求 artifact_path 真实存在")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("validate", help="校验已落盘的记录")
    add_store(p)
    add_workdb(p)
    p.add_argument("--file", default=None, help="默认校验 store 里的 real_tasks.jsonl")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("stats", help="分栏统计")
    add_store(p)
    p.add_argument("--json", default=None, help="写 JSON 到文件，- 表示打印")
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("isolate", help="把 legacy 库里的 run 登记成合成清单")
    add_store(p)
    p.add_argument("--db", required=True, help="含旧 run 的库（只读）")
    p.add_argument("--label", default="synthetic_smoke")
    p.add_argument("--no-backup", dest="backup", action="store_false", default=True,
                   help="不备份（默认备份）")
    p.set_defaults(func=cmd_isolate)

    p = sub.add_parser("verify-isolation", help="核对隔离清单还成立")
    add_store(p)
    p.set_defaults(func=cmd_verify)
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
