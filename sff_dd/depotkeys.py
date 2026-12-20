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

命令行（纯标准库，``urllib`` 下载）::

    python -m sff_dd.depotkeys info      # 查看当前 key 池状态（JSON / SQLite）
    python -m sff_dd.depotkeys build     # fallback_depotkeys.json -> depotkeys.db
    python -m sff_dd.depotkeys download  # 从公开源下载 key 池 JSON，并重建 depotkeys.db
"""

import json
import os
import re
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path

__all__ = [
    "PROVIDER_URLS",
    "cache_dir",
    "default_json",
    "default_db",
    "build_db",
    "ensure_db",
    "open_db",
    "get_key",
    "get_keys",
    "download_provider",
    "refresh_pool",
    "pool_info",
    "main",
]

# key 池公开源（与原版 SFF 的 sff/lua/provider.py 一致：主源 + 镜像）
PROVIDER_URLS = [
    "https://raw.githubusercontent.com/KoriaPolis/Steam-Depot/main/fallback_depotkeys.json",
    "https://pub-d3ba7941fdf24c2c84da530b93221e1c.r2.dev/fallback_depotkeys.json",
]

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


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


def _is_valid_key(value):
    return isinstance(value, str) and bool(_HEX64_RE.match(value))


def _validate_provider_data(data):
    """轻型校验 key 池 JSON：顶层为 dict、条目数合理、抽样 key 为 64 位 hex。

    返回条目数；不合法抛 ValueError。
    """
    if not isinstance(data, dict):
        raise ValueError("key 池 JSON 顶层不是对象")
    if len(data) < 1000:
        raise ValueError("key 池只剩 {} 条，疑似下载到错误内容".format(len(data)))
    sample = []
    for i, (depot_id, item) in enumerate(data.items()):
        if i >= 200:
            break
        sample.append((depot_id, item))
    good = 0
    for depot_id, item in sample:
        if not str(depot_id).isdigit():
            continue
        if isinstance(item, dict):
            key = item.get("key", "")
        elif isinstance(item, str):
            key = item
        else:
            key = ""
        if _is_valid_key(key):
            good += 1
    if good < max(1, len(sample) // 2):
        raise ValueError("key 池样本合法 key 太少（{}/{}）".format(good, len(sample)))
    return len(data)


_DL_CHUNK = 64 * 1024


def download_provider(urls=None, timeout=20, progress=None):
    """依次尝试公开源下载 key 池 JSON，校验后原子写入 cache/fallback_depotkeys.json。

    ``progress(got, total)`` 可选：下载阶段每读一块调用一次（total 未知时为 0）。
    返回 ``{"ok": True, "url": ..., "count": ..., "bytes": ..., "path": ...}``；
    全部失败抛 RuntimeError。
    注意：校验需要一次 json.loads（峰值内存数百 MB），建议在 PC 上执行。
    """
    urls = list(urls or PROVIDER_URLS)
    errors = []
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "sff-dd-depotkeys"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                total = 0
                try:
                    total = int(resp.headers.get("Content-Length") or 0)
                except (AttributeError, TypeError, ValueError):
                    total = 0
                chunks = []
                got = 0
                while True:
                    block = resp.read(_DL_CHUNK)
                    if not block:
                        break
                    chunks.append(block)
                    got += len(block)
                    if progress is not None:
                        try:
                            progress(got, total)
                        except Exception:  # noqa: BLE001
                            pass
                raw = b"".join(chunks)
            data = json.loads(raw.decode("utf-8"))
            count = _validate_provider_data(data)
            dest = default_json()
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".tmp")
            tmp.write_bytes(raw)
            os.replace(str(tmp), str(dest))
            return {"ok": True, "url": url, "count": count,
                    "bytes": len(raw), "path": str(dest)}
        except Exception as exc:  # noqa: BLE001
            errors.append("{}: {}".format(url, exc))
    raise RuntimeError("key 池下载失败：" + "; ".join(errors))


def refresh_pool(progress=None):
    """下载 key 池 JSON 并重建 SQLite，返回统计（插件设置页后台线程用）。

    ``progress(phase, got, total, extra)`` 可选：
      - phase="download"：got/total 为字节数（total 可能为 0）；
      - phase="build"   ：JSON 解析 + SQLite 写入中；
      - phase="done"    ：完成，extra 为结果 dict。
    """
    def _report(phase, got=0, total=0, extra=None):
        if progress is None:
            return
        try:
            progress(phase, got, total, extra)
        except Exception:  # noqa: BLE001
            pass

    _report("download", 0, 0)
    res = download_provider(progress=lambda got, total: _report("download", got, total))
    _report("build", res.get("bytes", 0), res.get("bytes", 0))
    db = build_db()
    cnt = _count_db(db)
    out = {"ok": True, "url": res["url"], "json_count": res["count"],
           "db_count": cnt, "bytes": res.get("bytes", 0), "db_path": str(db)}
    _report("done", out["bytes"], out["bytes"], out)
    return out


def pool_info():
    """返回 key 池现状（只读，不触发下载/转换）。"""
    jpath = default_json()
    dpath = default_db()
    info = {
        "json_path": str(jpath),
        "json_exists": jpath.is_file(),
        "json_size": jpath.stat().st_size if jpath.is_file() else 0,
        "json_mtime": int(jpath.stat().st_mtime) if jpath.is_file() else 0,
        "db_path": str(dpath),
        "db_exists": dpath.is_file(),
        "db_size": dpath.stat().st_size if dpath.is_file() else 0,
        "db_mtime": int(dpath.stat().st_mtime) if dpath.is_file() else 0,
        "db_count": 0,
    }
    if dpath.is_file():
        try:
            conn = sqlite3.connect(str(dpath))
            try:
                row = conn.execute("SELECT COUNT(*) FROM keys").fetchone()
                info["db_count"] = int(row[0]) if row else 0
            finally:
                conn.close()
        except Exception:  # noqa: BLE001
            info["db_count"] = 0
    return info


def _fmt_time(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else "-"


def _count_db(db_path):
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute("SELECT COUNT(*) FROM keys").fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0].lower() if argv else "info"
    if cmd in ("-h", "--help", "help"):
        print("用法：python -m sff_dd.depotkeys [info|build|download]")
        print("  info      查看 key 池现状（JSON / SQLite 路径、条数、时间）")
        print("  build     fallback_depotkeys.json -> depotkeys.db（需先有 JSON）")
        print("  download  从公开源下载 key 池 JSON，并重建 depotkeys.db")
        return 0
    if cmd == "download":
        try:
            res = download_provider()
        except Exception as exc:  # noqa: BLE001
            print("ERROR: {}".format(exc), file=sys.stderr)
            return 1
        print("已下载 key 池：{}".format(res["url"]))
        print("  JSON  ：{}（{} 条）".format(res["path"], res["count"]))
        try:
            db = build_db()
        except Exception as exc:  # noqa: BLE001
            print("ERROR: 建库失败：{}".format(exc), file=sys.stderr)
            return 1
        print("  SQLite：{}（{} 条）".format(db, _count_db(db)))
        return 0
    if cmd == "build":
        if not default_json().is_file():
            print("ERROR: 找不到 {}；请先 python -m sff_dd.depotkeys download，"
                  "或手工放一份 fallback_depotkeys.json".format(default_json()),
                  file=sys.stderr)
            return 2
        try:
            db = build_db()
        except Exception as exc:  # noqa: BLE001
            print("ERROR: 建库失败：{}".format(exc), file=sys.stderr)
            return 1
        print("已生成 key 池 SQLite：{}（{} 条）".format(db, _count_db(db)))
        return 0
    if cmd == "info":
        info = pool_info()
        print("key 池状态：")
        print("  JSON  ：{}".format(info["json_path"]))
        if info["json_exists"]:
            print("          {} 字节，更新于 {}".format(
                info["json_size"], _fmt_time(info["json_mtime"])))
        else:
            print("          （不存在；请运行 download 或手工放置）")
        print("  SQLite：{}".format(info["db_path"]))
        if info["db_exists"]:
            print("          {} 字节，{} 条，更新于 {}".format(
                info["db_size"], info["db_count"], _fmt_time(info["db_mtime"])))
        else:
            print("          （不存在；运行 build 生成）")
        return 0
    print("未知子命令：{}（可用：info / build / download）".format(cmd), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
