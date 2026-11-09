"""主库快照：一致性备份 + 字节哈希 + 逻辑指纹 + integrity_check。

用法: python tools/db_snapshot.py <db> [输出json]
"""
import hashlib
import json
import sqlite3
import sys
from pathlib import Path


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def logical_fingerprint(con):
    h = hashlib.sha256()
    schema = con.execute(
        "select type,name,sql from sqlite_master where name not like 'sqlite_%' order by type,name"
    ).fetchall()
    h.update(json.dumps(schema, ensure_ascii=False, default=str).encode())
    tables = [r[0] for r in con.execute(
        "select name from sqlite_master where type='table' and name not like 'sqlite_%' order by name"
    )]
    counts = {}
    for t in tables:
        cols = [c[1] for c in con.execute(f'pragma table_info("{t}")')]
        data = con.execute(f'select * from "{t}"').fetchall()
        counts[t] = len(data)
        norm = sorted(json.dumps(r, ensure_ascii=False, default=str) for r in data)
        for line in norm:
            h.update((t + "\x1f" + line + "\x1e").encode())
    return h.hexdigest(), counts


def main():
    if len(sys.argv) < 2:
        print("usage: db_snapshot.py <db> [out.json]")
        return 2
    src = Path(sys.argv[1]).resolve()
    if not src.exists():
        print(f"missing: {src}")
        return 2
    out = Path(sys.argv[2]).resolve() if len(sys.argv) > 2 else None
    if out is None:
        stamp = src.stem + "_baseline"
        out = src.parent / (stamp + ".bak.db")

    record = {"source": str(src), "source_bytes": src.stat().st_size}
    record["source_sha256"] = sha256_file(src)
    for side in ("-wal", "-shm"):
        p = Path(str(src) + side)
        if p.exists():
            record["source" + side] = {"bytes": p.stat().st_size, "sha256": sha256_file(p)}

    con = sqlite3.connect(str(src))
    try:
        record["user_version"] = con.execute("pragma user_version").fetchone()[0]
        record["integrity_source"] = con.execute("pragma integrity_check").fetchone()[0]
        record["logical_fingerprint"] = logical_fingerprint(con)[0]
        record["table_counts"] = logical_fingerprint(con)[1]
        out.parent.mkdir(parents=True, exist_ok=True)
        dst = sqlite3.connect(str(out))
        try:
            con.backup(dst)
            dst.execute("pragma wal_checkpoint(TRUNCATE)")
        finally:
            dst.close()
    finally:
        con.close()

    record["backup"] = str(out)
    record["backup_bytes"] = out.stat().st_size
    record["backup_sha256"] = sha256_file(out)
    bcon = sqlite3.connect(str(out))
    try:
        record["integrity_backup"] = bcon.execute("pragma integrity_check").fetchone()[0]
        fp, counts = logical_fingerprint(bcon)
        record["backup_logical_fingerprint"] = fp
        record["backup_table_counts"] = counts
    finally:
        bcon.close()
    record["logical_match"] = record["logical_fingerprint"] == record["backup_logical_fingerprint"]

    print(json.dumps(record, ensure_ascii=False, indent=2))
    if out.suffix == ".db" and not out.name.endswith(".bak.db"):
        pass
    return 0 if record["integrity_source"] == "ok" and record["logical_match"] else 1


if __name__ == "__main__":
    sys.exit(main())
