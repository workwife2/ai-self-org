"""开库时的 schema 整理：空库建表、旧库升到 v12、老库补列。"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    trigger TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    tool TEXT NOT NULL DEFAULT '',
    pheromone REAL NOT NULL,
    visits INTEGER NOT NULL DEFAULT 0,
    reward_sum REAL NOT NULL DEFAULT 0.0,
    times_ok INTEGER NOT NULL DEFAULT 0,
    times_bad INTEGER NOT NULL DEFAULT 0,
    merged_into INTEGER,
    status TEXT NOT NULL DEFAULT 'active',
    created_at REAL NOT NULL,
    last_used_at REAL,
    retired_at REAL,
    retire_reason TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS edges (
    src INTEGER NOT NULL,
    dst INTEGER NOT NULL,
    weight REAL NOT NULL DEFAULT 0.0,
    hits INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (src, dst)
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    query TEXT NOT NULL,
    path TEXT NOT NULL,
    scores TEXT NOT NULL,
    candidates INTEGER NOT NULL DEFAULT 0,
    epsilon REAL NOT NULL DEFAULT 0.0,
    cold INTEGER NOT NULL DEFAULT 0,
    fed INTEGER NOT NULL DEFAULT 0,
    score REAL,
    used_ids TEXT NOT NULL DEFAULT '[]',
    feedback_scope TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '[]',
    pool TEXT NOT NULL DEFAULT '[]',
    best_similarity REAL NOT NULL DEFAULT 0.0,
    outcome TEXT NOT NULL DEFAULT 'unknown',
    verified_by TEXT NOT NULL DEFAULT 'none',
    duration_ms INTEGER,
    corrections INTEGER,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tool_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER,
    node_id INTEGER NOT NULL,
    tool TEXT NOT NULL,
    ok INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    detail TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS params (
    k TEXT PRIMARY KEY,
    v REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS node_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    trigger TEXT NOT NULL,
    body TEXT NOT NULL,
    tool TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS merge_conflicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id INTEGER NOT NULL,
    field TEXT NOT NULL,
    kept TEXT,
    dropped TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    trigger TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    tool TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL,
    sim REAL NOT NULL DEFAULT 0.0,
    merge_target INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',
    action TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    node_id INTEGER,
    created_at REAL NOT NULL,
    decided_at REAL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER,
    node_id INTEGER,
    kind TEXT NOT NULL,
    scope TEXT NOT NULL,
    call_id INTEGER,
    weight REAL NOT NULL DEFAULT 0.0,
    detail TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS run_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    step_index INTEGER NOT NULL,
    node_ids TEXT NOT NULL DEFAULT '[]',
    tool_call_ids TEXT NOT NULL DEFAULT '[]',
    input_summary TEXT NOT NULL DEFAULT '',
    output_summary TEXT NOT NULL DEFAULT '',
    validation TEXT NOT NULL DEFAULT 'unknown',
    error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    evidence TEXT,
    duration_ms INTEGER,
    fix_count INTEGER,
    risk_flag TEXT,
    UNIQUE (run_id, step_index)
);
CREATE TABLE IF NOT EXISTS task_cards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goal TEXT NOT NULL,
    redlines TEXT,
    traits TEXT,
    created_at REAL NOT NULL,
    fingerprint TEXT
);
CREATE TABLE IF NOT EXISTS task_card_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_card_id INTEGER NOT NULL,
    run_id INTEGER NOT NULL UNIQUE,
    created_at REAL NOT NULL,
    UNIQUE (task_card_id, run_id)
);
CREATE INDEX IF NOT EXISTS idx_task_card_runs_card ON task_card_runs(task_card_id);
CREATE TABLE IF NOT EXISTS attribution_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    step_id INTEGER,
    node_id INTEGER NOT NULL,
    policy TEXT NOT NULL CHECK (policy = 'used_only_v1'),
    state TEXT NOT NULL CHECK (state IN ('used','unused','failed','unknown')),
    local_outcome TEXT NOT NULL CHECK (local_outcome IN ('success','partial','failed','unknown')),
    verified_by TEXT NOT NULL CHECK (verified_by IN ('user','tool','fact','none')),
    evidence TEXT,
    candidate_credit REAL NOT NULL DEFAULT 0,
    credit_reason TEXT,
    cost_ms INTEGER,
    cost_tool_calls INTEGER,
    applied INTEGER NOT NULL DEFAULT 0 CHECK (applied = 0),
    revision INTEGER NOT NULL DEFAULT 1,
    voided INTEGER NOT NULL DEFAULT 0 CHECK (voided IN (0,1)),
    created_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_attr_ledger_active
    ON attribution_ledger(run_id, COALESCE(step_id, -1), node_id, policy)
    WHERE voided = 0;
CREATE INDEX IF NOT EXISTS idx_attr_ledger_run_step ON attribution_ledger(run_id, step_id);
CREATE INDEX IF NOT EXISTS idx_attr_ledger_node ON attribution_ledger(node_id);
CREATE INDEX IF NOT EXISTS idx_attr_ledger_run_node ON attribution_ledger(run_id, node_id);
CREATE INDEX IF NOT EXISTS idx_nodes_status ON nodes(status);
CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(src);
CREATE INDEX IF NOT EXISTS idx_versions_node ON node_versions(node_id);
CREATE INDEX IF NOT EXISTS idx_drafts_status ON drafts(status);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id);
CREATE INDEX IF NOT EXISTS idx_events_scope ON events(scope);
"""

SCHEMA_VERSION = 13

V11_TABLES = ("task_cards", "task_card_runs")
V11_STEP_COLS = (("evidence", "TEXT"), ("duration_ms", "INTEGER"),
                 ("fix_count", "INTEGER"), ("risk_flag", "TEXT"))
V11_TASK_CARDS_DDL = (
    "CREATE TABLE IF NOT EXISTS task_cards ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, goal TEXT NOT NULL,"
    " redlines TEXT, traits TEXT, created_at REAL NOT NULL)")
V11_TASK_CARD_RUNS_DDL = (
    "CREATE TABLE IF NOT EXISTS task_card_runs ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, task_card_id INTEGER NOT NULL,"
    " run_id INTEGER NOT NULL UNIQUE, created_at REAL NOT NULL,"
    " UNIQUE (task_card_id, run_id))")
V11_TASK_CARD_RUNS_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_task_card_runs_card"
    " ON task_card_runs(task_card_id)")
V12_TABLE = "attribution_ledger"
V12_INDEXES = ("idx_attr_ledger_active", "idx_attr_ledger_run_step",
               "idx_attr_ledger_node", "idx_attr_ledger_run_node")
V12_LEDGER_DDL = (
    "CREATE TABLE IF NOT EXISTS attribution_ledger ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL,"
    " step_id INTEGER, node_id INTEGER NOT NULL,"
    " policy TEXT NOT NULL CHECK (policy = 'used_only_v1'),"
    " state TEXT NOT NULL CHECK (state IN ('used','unused','failed','unknown')),"
    " local_outcome TEXT NOT NULL CHECK (local_outcome IN"
    " ('success','partial','failed','unknown')),"
    " verified_by TEXT NOT NULL CHECK (verified_by IN ('user','tool','fact','none')),"
    " evidence TEXT, candidate_credit REAL NOT NULL DEFAULT 0,"
    " credit_reason TEXT, cost_ms INTEGER, cost_tool_calls INTEGER,"
    " applied INTEGER NOT NULL DEFAULT 0 CHECK (applied = 0),"
    " revision INTEGER NOT NULL DEFAULT 1,"
    " voided INTEGER NOT NULL DEFAULT 0 CHECK (voided IN (0,1)),"
    " created_at REAL NOT NULL)")
V12_INDEX_DDLS = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_attr_ledger_active"
    " ON attribution_ledger(run_id, COALESCE(step_id, -1), node_id, policy)"
    " WHERE voided = 0",
    "CREATE INDEX IF NOT EXISTS idx_attr_ledger_run_step"
    " ON attribution_ledger(run_id, step_id)",
    "CREATE INDEX IF NOT EXISTS idx_attr_ledger_node ON attribution_ledger(node_id)",
    "CREATE INDEX IF NOT EXISTS idx_attr_ledger_run_node"
    " ON attribution_ledger(run_id, node_id)",
)
BACKUP_TABLES = ("nodes", "edges", "runs", "run_steps", "events", "tool_calls")

# 旧库升级：(表, 列, 列定义)
MIGRATIONS = [
    ("nodes", "retired_at", "REAL"),
    ("nodes", "retire_reason", "TEXT NOT NULL DEFAULT ''"),
    ("nodes", "version", "INTEGER NOT NULL DEFAULT 1"),
    ("runs", "used_ids", "TEXT NOT NULL DEFAULT '[]'"),
    ("runs", "feedback_scope", "TEXT NOT NULL DEFAULT ''"),
    ("runs", "evidence", "TEXT NOT NULL DEFAULT '[]'"),
    ("runs", "pool", "TEXT NOT NULL DEFAULT '[]'"),
    ("runs", "best_similarity", "REAL NOT NULL DEFAULT 0.0"),
    ("runs", "outcome", "TEXT NOT NULL DEFAULT 'unknown'"),
    ("runs", "verified_by", "TEXT NOT NULL DEFAULT 'none'"),
    ("runs", "duration_ms", "INTEGER"),
    ("runs", "corrections", "INTEGER"),
    ("events", "call_id", "INTEGER"),
    ("tool_calls", "status", "TEXT NOT NULL DEFAULT 'pending'"),
    ("task_cards", "fingerprint", "TEXT"),
]


class SchemaError(RuntimeError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def ensure_schema(conn: sqlite3.Connection, path: Path) -> None:
    fresh = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
    ).fetchone()[0] == 0
    if fresh:
        conn.executescript(SCHEMA)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS feedback_snapshots ("
            "run_id INTEGER PRIMARY KEY, payload TEXT NOT NULL,"
            " created_at REAL NOT NULL)")
    else:
        _upgrade(conn, path)
        conn.executescript(SCHEMA)
    _migrate(conn)


def _has_table(conn, name: str) -> bool:
    return conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone()[0] > 0


def _upgrade(conn, path) -> None:
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version > SCHEMA_VERSION:
        raise SchemaError(f"库 schema v{version} 高于本程序支持的 v{SCHEMA_VERSION}")
    missing_tables = [t for t in V11_TABLES if not _has_table(conn, t)]
    has_steps = _has_table(conn, "run_steps")
    have_cols = set()
    if has_steps:
        have_cols = {r["name"] for r in
                     conn.execute("PRAGMA table_info(run_steps)").fetchall()}
    missing_cols = [c for c, _ in V11_STEP_COLS if c not in have_cols]
    v11_complete = not missing_tables and has_steps and not missing_cols
    has_ledger = _has_table(conn, V12_TABLE)
    idx_names = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    missing_idx = [n for n in V12_INDEXES if n not in idx_names]
    v12_complete = has_ledger and not missing_idx
    has_fp_col = False
    if _has_table(conn, "task_cards"):
        tc_cols = {r["name"] for r in
                   conn.execute("PRAGMA table_info(task_cards)").fetchall()}
        has_fp_col = "fingerprint" in tc_cols
    if version == SCHEMA_VERSION:
        if not (v11_complete and v12_complete and has_fp_col):
            raise SchemaError(f"库标为 v{SCHEMA_VERSION} 但表/列不全（半升级），拒绝打开")
        return
    if version == 12:
        if not (v11_complete and v12_complete):
            raise SchemaError("库标为 v12 但表/列不全（半升级），拒绝打开")
        if has_fp_col:
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            conn.commit()
            return
        _backup_before_upgrade(conn, path, version)
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("ALTER TABLE task_cards ADD COLUMN fingerprint TEXT")
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return
    if version == 11 and not v11_complete:
        raise SchemaError("库标为 v11 但表/列不全（半升级），拒绝打开")
    v12_present = has_ledger or len(missing_idx) < len(V12_INDEXES)
    if v12_present:
        if v12_complete and v11_complete:
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            conn.commit()
            return
        raise SchemaError("v12 的表/索引只存在一部分（半升级），拒绝打开")
    if v11_complete:
        _backup_before_upgrade(conn, path, version)
        _upgrade_table(conn, has_steps, missing_cols, missing_tables, has_ledger)
        return
    present = (len(V11_TABLES) - len(missing_tables)) + \
        (len(V11_STEP_COLS) - len(missing_cols))
    if present:
        raise SchemaError("v11 的表/列只存在一部分（半升级），拒绝打开")
    _backup_before_upgrade(conn, path, version)
    _upgrade_table(conn, has_steps, missing_cols, missing_tables, has_ledger)


def _backup_before_upgrade(conn, path, version: int) -> Path:
    while True:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        dst = path.with_name(f"{path.name}.bak-v{version}-{stamp}")
        if not dst.exists():
            break
    conn.execute("VACUUM INTO ?", (str(dst),))
    chk = sqlite3.connect(str(dst))
    try:
        ok = chk.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        chk.execute(f"PRAGMA user_version={version}")
        chk.commit()
        src_counts = {}
        dst_counts = {}
        for t in BACKUP_TABLES:
            if _has_table(conn, t):
                src_counts[t] = conn.execute(
                    f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                dst_counts[t] = chk.execute(
                    f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    finally:
        chk.close()
    if not ok or src_counts != dst_counts:
        try:
            dst.unlink()
        except OSError:
            pass
        raise SchemaError(f"升级前备份校验失败（{dst.name}）")
    return dst


def _upgrade_table(conn, has_steps: bool, missing_cols: list,
                   missing_tables: list, has_ledger: bool) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        if "task_cards" in missing_tables:
            conn.execute(V11_TASK_CARDS_DDL)
        if "task_card_runs" in missing_tables:
            conn.execute(V11_TASK_CARD_RUNS_DDL)
            conn.execute(V11_TASK_CARD_RUNS_INDEX)
        if has_steps:
            for col, decl in V11_STEP_COLS:
                if col in missing_cols:
                    conn.execute(
                        f"ALTER TABLE run_steps ADD COLUMN {col} {decl}")
        if not has_ledger:
            conn.execute(V12_LEDGER_DDL)
            for ddl in V12_INDEX_DDLS:
                conn.execute(ddl)
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _migrate(conn) -> None:
    """老库补列，幂等；不动已有数据。"""
    for table, col, decl in MIGRATIONS:
        cols = {r["name"] for r in
                conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    # 依赖补列结果的索引必须在这里建：建表脚本执行时旧库还没有 call_id
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_events_call ON events(call_id)")
    # P1-01：detail 前缀迁移为显式 status，幂等（前缀剥掉后不再命中）
    rows = conn.execute(
        "SELECT id, ok, detail FROM tool_calls WHERE detail IS NOT NULL").fetchall()
    for r in rows:
        d = str(r["detail"])
        if d.startswith("PENDING::"):
            conn.execute(
                "UPDATE tool_calls SET status='pending', detail=? WHERE id=?",
                (d[len("PENDING::"):], r["id"]))
        elif d.startswith("SETTLED::"):
            st = "success" if r["ok"] else "failed"
            conn.execute(
                "UPDATE tool_calls SET status=?, detail=? WHERE id=?",
                (st, d[len("SETTLED::"):], r["id"]))
    conn.commit()
