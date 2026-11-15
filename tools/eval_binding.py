#!/usr/bin/env python3
"""评测绑定：标注、基线、真实任务必须落在同一个库和同一份节点目录上。

节点目录指纹 = 所有 active 节点的 (id, title, trigger) 按 id 排序后序列化再取 SHA-256。
不看时间、不看 WAL、不看信息素/访问次数：只有节点内容本身变了才算变了。
整库文件哈希只作为辅助证据记在配置里，不作为判断依据（WAL 与无关字段会造成假变化）。

退出码：0 正常，2 配置缺失或字段不全，4 节点目录指纹与配置不一致。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "05_运行数据" / "recall_eval" / "evaluation_config.json"
DEFAULT_LABELS = ROOT / "05_运行数据" / "recall_eval" / "query_labels.jsonl"

CONFIG_FIELDS = ("config_version", "active_db_path", "schema_version",
                 "node_catalog_sha256", "active_node_count", "labels_path", "created_at")
EXIT_CONFIG = 2
EXIT_CATALOG_MISMATCH = 4


class ConfigError(RuntimeError):
    """配置缺失、字段不全或指向的文件不存在。"""


def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def file_sha256(path):
    p = Path(path)
    if not p.exists():
        return None
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def resolve_path(value):
    """相对路径按工程根解析；绝对路径原样返回。"""
    p = Path(value)
    return p if p.is_absolute() else (ROOT / p)


SNAPSHOT_BUSY_TIMEOUT_MS = 5000


class _SnapshotConnection(sqlite3.Connection):
    """读快照的连接：close 时把临时目录一起收掉。"""

    _tmpdir = None

    def close(self):
        try:
            super().close()
        finally:
            tmp = getattr(self, "_tmpdir", None)
            if tmp:
                self._tmpdir = None
                shutil.rmtree(tmp, ignore_errors=True)


def open_ro(db_path):
    """只读打开：不改库，也不在库目录里留下侧车。

    没有活动 WAL 时用 immutable，connect 即不建 -wal/-shm。
    有活动 WAL（写入方还开着，或崩溃残留）时 immutable 会整段跳过 WAL，
    看不到尚未 checkpoint 的最新 nodes/runs；按 db→-wal→-shm 顺序复制又会在
    写入方 checkpoint 时撞上文件锁（WinError 33），还可能抄到撕裂的页。
    所以改为：只读源连接 + SQLite backup API 生成一致性快照再读，
    由 SQLite 自己的锁和 WAL 协议保证快照自洽，连接关闭顺手删临时目录。
    """
    p = Path(db_path).resolve()
    if not p.exists():
        raise FileNotFoundError(str(p))
    wal = Path(str(p) + "-wal")
    if not wal.exists() or wal.stat().st_size == 0:
        return sqlite3.connect(p.as_uri() + "?mode=ro&immutable=1", uri=True)
    tmpdir = Path(tempfile.mkdtemp(prefix="evalbind_snap_"))
    try:
        src = sqlite3.connect(p.as_uri() + "?mode=ro", uri=True)
        try:
            src.execute(f"PRAGMA busy_timeout={SNAPSHOT_BUSY_TIMEOUT_MS}")
            dst = sqlite3.connect(str(tmpdir / p.name),
                                  timeout=SNAPSHOT_BUSY_TIMEOUT_MS / 1000.0)
            try:
                dst.execute(f"PRAGMA busy_timeout={SNAPSHOT_BUSY_TIMEOUT_MS}")
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        con = sqlite3.connect(str(tmpdir / p.name), factory=_SnapshotConnection)
        con._tmpdir = str(tmpdir)
        return con
    except BaseException:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise


def schema_version(db_path):
    con = open_ro(db_path) if not isinstance(db_path, sqlite3.Connection) else db_path
    try:
        return int(con.execute("PRAGMA user_version").fetchone()[0])
    finally:
        if not isinstance(db_path, sqlite3.Connection):
            con.close()


def active_nodes(con):
    """active 节点的 (id, title, trigger)；没 nodes 表就直说。"""
    cur = con.cursor()
    tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "nodes" not in tables:
        raise ValueError("库里没有 nodes 表")
    rows = cur.execute(
        "SELECT id, COALESCE(title, ''), COALESCE(trigger, '') "
        "FROM nodes WHERE COALESCE(status, 'active') = 'active' ORDER BY id").fetchall()
    return [(int(i), str(t), str(g)) for i, t, g in rows]


def catalog_sha256(rows):
    payload = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def node_catalog(db_path):
    """返回 {rows, count, sha256, schema_version}；只读打开，不改库、不建侧车。"""
    con = open_ro(db_path)
    try:
        rows = active_nodes(con)
        version = int(con.execute("PRAGMA user_version").fetchone()[0])
    finally:
        con.close()
    return {"rows": rows, "count": len(rows),
            "sha256": catalog_sha256(rows), "schema_version": version}


def load_config(path=DEFAULT_CONFIG):
    """读配置。缺文件、坏 JSON、缺字段一律抛 ConfigError，绝不回落到任何默认库。"""
    p = resolve_path(path)
    if not p.exists():
        raise ConfigError(
            f"评测配置不存在：{p}。先运行 "
            f"py tools\\eval_binding.py init --db <你的真实工作库>")
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"评测配置不是合法 JSON：{exc.msg}") from exc
    if not isinstance(data, dict):
        raise ConfigError("评测配置必须是 JSON 对象")
    missing = [k for k in CONFIG_FIELDS if k not in data]
    if missing:
        raise ConfigError(f"评测配置缺字段：{', '.join(missing)}")
    data["active_db_path"] = str(resolve_path(data["active_db_path"]))
    data["labels_path"] = str(resolve_path(data["labels_path"]))
    data["_config_path"] = str(p)
    return data


def build_config(db_path, labels_path=DEFAULT_LABELS):
    """按当前库状态生成一份配置。库不存在、没有 active 节点都直接拒绝。"""
    db = Path(db_path).resolve()
    if not db.exists():
        raise ConfigError(f"工作库不存在：{db}")
    cat = node_catalog(db)
    if cat["count"] == 0:
        raise ConfigError(f"{db.name} 里没有 active 节点，不能当评测库")
    return {
        "config_version": 1,
        "active_db_path": str(db),
        "schema_version": cat["schema_version"],
        "node_catalog_sha256": cat["sha256"],
        "active_node_count": cat["count"],
        "labels_path": str(Path(labels_path).resolve()),
        "created_at": now_iso(),
        "db_sha256_aux": file_sha256(db),
        "note": "node_catalog_sha256 是判断依据；db_sha256_aux 只是辅助证据，"
                "库被 WAL 或运行数据改动不影响评测口径。",
    }


def compare_catalog(config, catalog, db_path):
    """把当前节点目录和配置里的指纹对一遍，返回问题清单。"""
    problems = []
    if catalog["sha256"] != config["node_catalog_sha256"]:
        problems.append(
            f"节点目录指纹不一致：配置 {config['node_catalog_sha256'][:16]}…，"
            f"当前 {catalog['sha256'][:16]}…（{Path(db_path).name}，"
            f"{catalog['count']} 个 active 节点）。节点有增删改，旧标注不能继续用于计算。")
    if int(config["schema_version"]) != int(catalog["schema_version"]):
        problems.append(
            f"库 schema 版本不一致：配置 {config['schema_version']}，"
            f"当前 {catalog['schema_version']}。")
    return problems


def cmd_init(args):
    out = resolve_path(args.out)
    if out.exists() and not args.force:
        print(f"FAIL 配置已存在：{out}（要覆盖请加 --force）")
        return 1
    try:
        cfg = build_config(args.db, args.labels)
    except (ConfigError, FileNotFoundError, ValueError, sqlite3.Error) as exc:
        print(f"FAIL {exc}")
        return 1
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"OK 已写入评测配置：{out}")
    print(f"   active_db_path      {cfg['active_db_path']}")
    print(f"   schema_version      {cfg['schema_version']}")
    print(f"   active_node_count   {cfg['active_node_count']}")
    print(f"   node_catalog_sha256 {cfg['node_catalog_sha256']}")
    print(f"   labels_path         {cfg['labels_path']}")
    return 0


def cmd_show(args):
    path = args.config or DEFAULT_CONFIG
    try:
        cfg = load_config(path)
    except ConfigError as exc:
        print(f"FAIL {exc}")
        return EXIT_CONFIG
    print(f"配置: {cfg['_config_path']}")
    for key in CONFIG_FIELDS:
        print(f"  {key:20s}{cfg[key]}")
    if cfg.get("db_sha256_aux"):
        print(f"  {'db_sha256_aux':20s}{cfg['db_sha256_aux']}（辅助证据，不作判断依据）")
    try:
        cat = node_catalog(cfg["active_db_path"])
    except (FileNotFoundError, ValueError, sqlite3.Error) as exc:
        print(f"FAIL 读不到工作库：{exc}")
        return EXIT_CONFIG
    problems = compare_catalog(cfg, cat, cfg["active_db_path"])
    print(f"当前: schema={cat['schema_version']} active_nodes={cat['count']} "
          f"catalog_sha256={cat['sha256']}")
    for p in problems:
        print(f"FAIL {p}")
    if not problems:
        print("OK 配置与当前工作库的节点目录一致")
    return 0 if not problems else EXIT_CATALOG_MISMATCH


def cmd_check(args):
    return cmd_show(args)


def build_parser():
    ap = argparse.ArgumentParser(
        description="评测绑定：生成/核对 evaluation_config.json 与节点目录指纹")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="按当前工作库生成评测配置")
    p.add_argument("--db", required=True, help="真实产品工作库（只读）")
    p.add_argument("--labels", default=str(DEFAULT_LABELS), help="标注文件路径")
    p.add_argument("--out", default=str(DEFAULT_CONFIG), help="配置输出路径")
    p.add_argument("--force", action="store_true", help="覆盖已有配置")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("show", help="打印配置并与当前库核对")
    p.add_argument("--config", default=None)
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("check", help="只核对，不一致返回 4")
    p.add_argument("--config", default=None)
    p.set_defaults(func=cmd_check)
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
