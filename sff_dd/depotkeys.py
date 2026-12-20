# -*- coding: utf-8 -*-
"""depot key 池查询（Phase 7.3：SQLite）。

63.8 MB / 369,408 条的 JSON 用 ``json.loads`` 后占 300-500 MB 内存
（docs/半移植方案.md §3.3.1），DroidDeck 容器可能不够。
预转换为 SQLite 后查询是 O(log n) 且内存常数级。

    CREATE TABLE keys (
        depot_id TEXT PRIMARY KEY,
        key TEXT, name TEXT, kind TEXT, parent_appid TEXT
    )
    SELECT key FROM keys WHERE depot_id = ?

``sqlite3`` 是 Python 标准库，零额外依赖。

> 注意：``build_db`` 本身仍需一次 ``json.loads`` 全量解析（无 ``ijson`` 可用）。
> 建议在 PC 上生成 ``depotkeys.db`` 后复制到设备；``cache/*.db`` 已被 gitignore。
"""

import json
import os
import sqlite3
from pathlib import Path

__all__ = [
    "cache_dir",
    "default_json",
    "default_db",
    "build_db",
    "ensure_db",
    "open_db",
    "get_key",
    "get_keys",
]


def cache_dir():
    return Path(__file__).resolve().parent / "cache"


def default_json():
    return cache_dir() / "fallback_depotkeys.json"


def default_db():
    return cache_dir() / "depotkeys.db"


def build_db(json_path=None, db_path=None, batch=10000):
    """把 key 池 JSON 转换为 SQLite，返回 db 路径。

    原子性：先写 ``.tmp``，完成后 ``os.replace``。
    """
    json_path = Path(json_path or default_json())
    db_path = Path(db_path or default_db())
    if not json_path.is_file():
        raise FileNotFoundError("找不到 key 池 JSON：{}".format(json_path))

    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = db_path.with_name(db_path.name + ".tmp")
    if tmp_path.exists():
        tmp_path.unlink()

    data = json.loads(json_path.read_text(encoding="utf-8"))
    conn = sqlite3.connect(str(tmp_path))
    try:
        conn.execute(
            "CREATE TABLE keys ("
            " depot_id TEXT PRIMARY KEY,"
            " key TEXT, name TEXT, kind TEXT, parent_appid TEXT)")
        rows = []
        for depot_id, item in data.items():
            item = item or {}
            rows.append((
                str(depot_id),
                item.get("key", "") or "",
                item.get("name", "") or "",
                item.get("kind", "") or "",
                item.get("parent_appid", "") or "",
            ))
            if len(rows) >= batch:
                conn.executemany(
                    "INSERT OR REPLACE INTO keys VALUES (?,?,?,?,?)", rows)
                rows = []
        if rows:
            conn.executemany(
                "INSERT OR REPLACE INTO keys VALUES (?,?,?,?,?)", rows)
        conn.commit()
    finally:
        conn.close()

    os.replace(str(tmp_path), str(db_path))
    return db_path


def ensure_db(db_path=None, json_path=None):
    """确保 db 存在；不存在时尝试从 JSON 生成。"""
    db_path = Path(db_path or default_db())
    if db_path.is_file():
        return db_path
    json_path = Path(json_path or default_json())
    if not json_path.is_file():
        raise FileNotFoundError(
            "depot key 池不可用：{} 不存在，且无法从 {} 生成".format(db_path, json_path))
    return build_db(json_path=json_path, db_path=db_path)


def open_db(db_path=None, json_path=None):
    """打开 db 连接（调用方负责 close）。"""
    path = ensure_db(db_path=db_path, json_path=json_path)
    return sqlite3.connect(str(path))


def get_key(depot_id, db_path=None, json_path=None):
    """查询单个 depot 的 key；不存在返回 ``""``。"""
    conn = open_db(db_path=db_path, json_path=json_path)
    try:
        row = conn.execute(
            "SELECT key FROM keys WHERE depot_id = ?", (str(depot_id),)).fetchone()
        return row[0] if row else ""
    finally:
        conn.close()


def get_keys(depot_ids, db_path=None, json_path=None):
    """批量查询，返回 ``{depot_id: key}``（缺失的 depot 不出现在结果里）。"""
    ids = [str(d) for d in depot_ids]
    if not ids:
        return {}
    conn = open_db(db_path=db_path, json_path=json_path)
    try:
        placeholders = ",".join("?" * len(ids))
        rows = conn.execute(
            "SELECT depot_id, key FROM keys WHERE depot_id IN ({})".format(
                placeholders), ids)
        return {row[0]: row[1] for row in rows}
    finally:
        conn.close()
