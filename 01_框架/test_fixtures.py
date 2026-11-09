#!/usr/bin/env python3
"""确定性测试夹具：用引擎自身 API 造干净库与合成评测文件。

约束（P0-02）：
- 不读任何个人主库、picks、行为数据；
- 不依赖外部工具；
- 内容固定、顺序固定，同机器重跑结果一致；
- 只写进调用方给的临时目录。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import pheromone_engine as m  # noqa: E402

TOPICS = ["文件整理", "日志排查", "接口联调", "单元测试", "数据迁移",
          "文档校对", "依赖升级", "构建缓存", "路径规范", "编码转换"]


def build_sample_db(db_path, n_nodes: int = 40) -> list[int]:
    """建一个干净库，写入 n_nodes 个确定内容的节点，返回 id 列表。"""
    db_path = Path(db_path)
    if db_path.exists():
        db_path.unlink()
    st = m.Store(str(db_path))
    try:
        ids = []
        for i in range(n_nodes):
            topic = TOPICS[i % len(TOPICS)]
            ids.append(st.add_node(
                title=f"夹具节点 {i + 1}：{topic}",
                trigger=f"合成触发词 {i + 1} {topic}",
                body=f"合成正文 {i + 1}，用于测试路由与反馈，不含任何个人内容。",
            ))
        return ids
    finally:
        st.close()


def build_uncertain(path, ids: list[int], n_items: int = 30, k: int = 5) -> Path:
    """生成与 uncertain_<N>.json 同结构的合成评测文件。

    engine 取 k 条，tfidf 取 2k 条并与 engine 有部分重叠，
    这样 pick=A 与 pick=B 都有非空 credit，能测出加权分化。
    """
    if len(ids) < 2 * k:
        raise ValueError(f"节点数不足：{len(ids)} < {2 * k}")
    total = len(ids)
    items = []
    for i in range(n_items):
        base = (i * 3) % total
        eng = [ids[(base + j) % total] for j in range(k)]
        tfi = [ids[(base + 3 + j) % total] for j in range(2 * k)]
        topic = TOPICS[i % len(TOPICS)]
        items.append({
            "query": f"夹具查询 {i + 1}：{topic} 的路由分歧样本",
            "relevant": [eng[0]],
            "engine": eng,
            "tfidf": tfi,
            "kendall_tau": 0.2,
            "disagreement": 0.8,
        })
    payload = {
        "generated_at": "fixture",
        "k": k,
        "n": n_items,
        "note": "合成夹具，不含任何个人数据",
        "items": items,
    }
    path = Path(path)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def integrity_ok(db_path) -> bool:
    import sqlite3
    conn = sqlite3.connect(str(db_path))
    try:
        return str(conn.execute("PRAGMA integrity_check").fetchone()[0]) == "ok"
    finally:
        conn.close()
