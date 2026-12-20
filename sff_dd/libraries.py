# -*- coding: utf-8 -*-
"""``libraryfolders.vdf`` 解析与 ``apps`` 登记（Phase 4.5）。

规范见 docs/半移植方案.md §5.4、§5.5。

为什么必需：Steam 扫库时以 ``libraryfolders.vdf`` 的 ``apps`` 字典为准，
只写 ACF 不写这里，Steam **可能不认**这个库里装了该游戏。

安全要求（§5.4.3）：这是所有游戏共享的关键文件，写坏等于整个库列表失效，
因此每次写入都执行：

    读 -> 幂等判断 -> ``.bak`` 备份 -> 修改 -> 原子写 -> 回读校验 -> 失败从 ``.bak`` 恢复

本模块只负责 ``libraryfolders.vdf``；ACF 与游戏文件由 ``installer`` 处理。
"""

import os
import shutil
from collections import namedtuple
from pathlib import Path

from . import vdf

__all__ = [
    "LibrariesError",
    "Library",
    "SPECIAL_KEYS",
    "libraryfolders_path",
    "libraryfolders_candidates",
    "list_libraries",
    "pick_library",
    "ensure_app_in_library",
    "remove_app_from_library",
    "find_app_libraries",
    "find_app_libraries_in_files",
]


class LibrariesError(RuntimeError):
    """库探测或写入失败。"""


Library = namedtuple("Library", "index path apps exists")

# libraryfolders.vdf 里的非库元数据键（大小写不敏感比较）
SPECIAL_KEYS = frozenset({
    "contentstatsid",
    "timenextstatsreport",
})


def _is_special_key(key):
    return str(key).strip().lower() in SPECIAL_KEYS


def libraryfolders_candidates(steam_root):
    """返回可能承载库登记的 ``libraryfolders.vdf`` 路径（现行优先）。

    现代 Steam（含 Steam Deck 与手机版）把该文件放在
    ``steamapps/libraryfolders.vdf``；旧版放在 ``config/libraryfolders.vdf``。
    两处可能同时存在，且 Steam 只读写其中一份，所以读写时两处都要处理。
    """
    root = Path(steam_root)
    return [root / "steamapps" / "libraryfolders.vdf",
            root / "config" / "libraryfolders.vdf"]


def libraryfolders_path(steam_root):
    """返回当前生效的 ``libraryfolders.vdf`` 路径（现存优先）。"""
    for path in libraryfolders_candidates(steam_root):
        if path.is_file():
            return path
    return Path(steam_root) / "config" / "libraryfolders.vdf"


def _norm_path(p):
    """路径归一化用于比较（不 resolve，避免 SD 卡未挂载时的行为差异）。"""
    return os.path.normcase(os.path.normpath(str(Path(p).expanduser())))


# ---------------------------------------------------------------------------
# 探测
# ---------------------------------------------------------------------------
def list_libraries(steam_root):
    """探测所有 Steam 库。

    返回 :class:`Library` 列表。``exists`` 表示路径当前是否存在
    （SD 卡拔出时为 False，但仍会被列出）。

    兼容两种格式：
      * 新格式：``"0" { "path" "...", "apps" {...} }``
      * 旧格式：``"1" "/path/to/library"``
    """
    steam_root = Path(steam_root)
    lf = libraryfolders_path(steam_root)
    if not lf.is_file():
        # 老版本 Steam：退化为单库（主库）
        return [Library("0", steam_root, {}, steam_root.is_dir())]

    data = vdf.load(lf)
    folders = data.get("libraryfolders") or {}
    result = []

    for key, value in folders.items():
        if _is_special_key(key):
            continue

        if isinstance(value, str):
            # 旧格式：key 是索引，value 是路径
            p = Path(value)
            result.append(Library(str(key), p, {}, p.is_dir()))
            continue

        if not isinstance(value, dict):
            continue

        raw_path = value.get("path", "")
        if not raw_path:
            continue
        p = Path(str(raw_path))
        apps = value.get("apps")
        apps = dict(apps) if isinstance(apps, dict) else {}
        result.append(Library(str(key), p, apps, p.is_dir()))

    if not result:
        return [Library("0", steam_root, {}, steam_root.is_dir())]
    return result


def pick_library(libraries, wanted_index=None, need_bytes=0):
    """按 §5.5.2 的规则选库，返回 ``(Library, warnings)``。

    规则：
      * 单库 -> 用它
      * 多库 + 指定 -> 用指定的（不存在/不可用则回退并告警）
      * 多库 + 未指定 -> 默认主库（index ``0``）
      * 空间不足 -> **只告警，不自动切换**

    :param need_bytes: 预计需要写入的字节数；``0`` 表示不检查。
    """
    warnings = []
    existing = [lib for lib in libraries if lib.exists]
    if not libraries:
        raise LibrariesError("没有任何 Steam 库")
    if not existing:
        raise LibrariesError("所有库路径都不存在（SD 卡可能已拔出）")

    chosen = None
    if wanted_index is not None:
        chosen = next((lib for lib in existing if lib.index == str(wanted_index)), None)
        if chosen is None:
            warnings.append(
                "指定的库索引 {} 不存在或不可用，已回退到默认库".format(wanted_index))

    if chosen is None:
        chosen = next((lib for lib in existing if lib.index == "0"), existing[0])

    if need_bytes and need_bytes > 0:
        try:
            free = shutil.disk_usage(str(chosen.path)).free
        except OSError:
            free = None
        if free is not None and free < need_bytes:
            warnings.append(
                "库 {} 剩余 {:.1f} MB，可能不足以容纳 {:.1f} MB；"
                "请手动指定其他库".format(
                    chosen.path, free / 1048576.0, need_bytes / 1048576.0))

    return chosen, warnings


def find_app_libraries(libraries, appid):
    """返回 ``apps`` 里登记了该 appid 的库索引列表。

    注意：Steam 运行后会把这些值从 ``"1"`` 改写为占用字节数字符串
    （例如 ``"11899644249"``），因此只要键存在就算已登记，不看值。
    """
    appid = str(appid)
    return [lib.index for lib in libraries
            if isinstance(lib.apps, dict) and appid in lib.apps]


def find_app_libraries_in_files(steam_root, appid):
    """返回所有 ``libraryfolders.vdf`` 里登记了该 appid 的 ``(库索引, 文件)``。

    用于清理场景：``steamapps/`` 与 ``config/`` 两份文件里都可能有幽灵条目。
    """
    appid = str(appid)
    hits = []
    for path in libraryfolders_candidates(steam_root):
        if not path.is_file():
            continue
        try:
            data = vdf.load(path)
        except Exception:  # noqa: BLE001 - 单个文件损坏不影响其余文件检查
            continue
        folders = data.get("libraryfolders") or {}
        for key, value in folders.items():
            if _is_special_key(key) or not isinstance(value, dict):
                continue
            apps = value.get("apps")
            if isinstance(apps, dict) and appid in apps:
                hits.append((str(key), path))
    return hits


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------
def _resolve_key(folders, lib_index, lib_path):
    """定位 ``libraryfolders`` 下对应库条目的键。

    优先按路径精确匹配（防止 index 错位），否则用给定 index，最后默认 ``0``。
    """
    if lib_path is not None:
        target = _norm_path(lib_path)
        for key, value in folders.items():
            if _is_special_key(key):
                continue
            raw = value if isinstance(value, str) else (
                value.get("path") if isinstance(value, dict) else None)
            if raw and _norm_path(raw) == target:
                return str(key)

    if lib_index is not None:
        return str(lib_index)
    return "0"


def _verify_app(key, appid, present):
    appid = str(appid)

    def callback(data):
        folders = data.get("libraryfolders") or {}
        entry = folders.get(key)
        if not isinstance(entry, dict):
            return False
        apps = entry.get("apps") or {}
        if not isinstance(apps, dict):
            return False
        if present:
            # 值可能是 Steam 改写的大小字符串，键存在即视为已登记
            return appid in apps
        return appid not in apps

    return callback


def _ensure_in_file(path, appid, lib_index, lib_path, make_backup):
    """在单个 ``libraryfolders.vdf`` 里确保 ``apps.<appid>`` 已登记。"""
    data = vdf.load(path)
    folders = data.setdefault("libraryfolders", {})
    key = _resolve_key(folders, lib_index, lib_path)

    entry = folders.get(key)
    if isinstance(entry, str):
        # 旧格式升级为新结构
        entry = {"path": entry, "apps": {}}
        folders[key] = entry
    elif not isinstance(entry, dict):
        entry = {"path": str(lib_path or ""), "apps": {}}
        folders[key] = entry

    apps = entry.get("apps")
    if not isinstance(apps, dict):
        apps = {}
        entry["apps"] = apps

    if appid in apps:
        # 已登记（值可能是 Steam 写的大小字符串），保持原样不动文件
        return False, key

    apps[appid] = "1"
    vdf.save(path, data, verify=_verify_app(key, appid, True),
             make_backup=make_backup)
    return True, key


def ensure_app_in_library(steam_root, appid, lib_index="0", lib_path=None,
                          make_backup=True):
    """确保 ``libraryfolders.vdf`` 指定库的 ``apps`` 里登记了该 appid。

    现存的每份 ``libraryfolders.vdf``（``steamapps/`` 与 ``config/``）都会
    检查并补齐，避免 Steam 只读其中一份时看不到登记；都不存在时在
    ``config/`` 下构造最小结构。幂等：已登记则不改文件。

    :return: ``(changed: bool, index: str)``
    """
    appid = str(appid)
    paths = [p for p in libraryfolders_candidates(steam_root) if p.is_file()]

    if not paths:
        # 退化场景：没有 libraryfolders.vdf，构造最小结构
        path = Path(steam_root) / "config" / "libraryfolders.vdf"
        data = {"libraryfolders": {
            str(lib_index): {"path": str(lib_path or steam_root),
                             "apps": {appid: "1"}},
        }}
        vdf.save(path, data,
                 verify=_verify_app(str(lib_index), appid, True),
                 make_backup=make_backup)
        return True, str(lib_index)

    changed_any = False
    key = str(lib_index)
    for path in paths:
        changed, key = _ensure_in_file(
            path, appid, lib_index, lib_path, make_backup)
        changed_any = changed_any or changed
    return changed_any, key


def _remove_from_file(path, appid, lib_index, lib_path, make_backup):
    """从单个 ``libraryfolders.vdf`` 移除该 appid；返回是否改动。"""
    data = vdf.load(path)
    folders = data.get("libraryfolders") or {}

    if lib_index is not None or lib_path is not None:
        keys = [_resolve_key(folders, lib_index, lib_path)]
    else:
        keys = [str(k) for k, v in folders.items()
                if not _is_special_key(k)
                and isinstance(v, dict)
                and str(appid) in (v.get("apps") or {})]

    changed = False
    touched = []
    for key in keys:
        entry = folders.get(key)
        if not isinstance(entry, dict):
            continue
        apps = entry.get("apps")
        if not isinstance(apps, dict) or str(appid) not in apps:
            continue
        del apps[str(appid)]
        changed = True
        touched.append(key)

    if not changed:
        return False

    verify_keys = touched

    def callback(parsed):
        parsed_folders = parsed.get("libraryfolders") or {}
        for k in verify_keys:
            entry = parsed_folders.get(k)
            if isinstance(entry, dict):
                if str(appid) in (entry.get("apps") or {}):
                    return False
        return True

    vdf.save(path, data, verify=callback, make_backup=make_backup)
    return True


def remove_app_from_library(steam_root, appid, lib_index=None, lib_path=None,
                            make_backup=True):
    """从所有 ``libraryfolders.vdf`` 的 ``apps`` 中移除该 appid。

    * 指定 ``lib_index``/``lib_path`` 时只处理该库。
    * 两者都未给时，扫描所有库并移除（卸载场景的兜底）。

    幂等：不存在则不改文件。

    :return: ``changed: bool``
    """
    appid = str(appid)
    changed_any = False
    for path in libraryfolders_candidates(steam_root):
        if not path.is_file():
            continue
        if _remove_from_file(path, appid, lib_index, lib_path, make_backup):
            changed_any = True
    return changed_any
