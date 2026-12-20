# -*- coding: utf-8 -*-
"""SLS（SLSsteam）``config.yaml`` 的 ``ManifestIds`` 读写。

背景（2026-12-18 修订）：
  * ``AdditionalApps`` 已由 slssteam 的 ``auto-apps.lua`` 在 SLS 启动时
    自动扫描已安装游戏并注入内存，本工具不再读写该块；
  * ``ManifestIds`` 仍由本模块维护：它是「版本锁」，SLS 启动时读取
    （config.cpp:204）并在 buildDepotDependency 中覆盖 depot 的 manifestId
    （apps.cpp:83）。实测没有它时 Steam 仍会按最新 gid 判断需要更新，
    而更新又会因没有所有权报错，所以必须保留。

硬性规则：
  1. ``ManifestIds`` 是顶层键，与 ``AdditionalApps`` / ``AppIds`` 同级。
  2. 写入后必须回读校验。
  3. 只在 ``ManifestIds:`` 块内做文本插入，不整体解析/重排 YAML，
     避免破坏 ``Plugins`` / 其他配置块。

幂等：add 时已存在且 gid 相同则不改文件；remove 时不存在则不改文件。

本模块**不负责** depot key（那属于 ``config.vdf``）、ACF 与库登记。
"""

import re
from pathlib import Path

from . import vdf

__all__ = [
    "SLSConfigError",
    "config_path",
    "list_manifest_ids",
    "add_manifest_ids",
    "remove_manifest_ids",
]


class SLSConfigError(RuntimeError):
    """config.yaml 读写失败或校验不通过。"""


# ManifestIds 是 map：depot_id: gid（用于锁定版本、阻止 Steam 判断需要更新）
_MANIFEST_HEADER_RE = re.compile(r"^ManifestIds:\s*(?:#.*)?$")
_MANIFEST_ITEM_RE = re.compile(r"^(\s*)(\d+)\s*:\s*(\d+)\s*(?:#.*)?$")


def config_path(sls_dir):
    """返回 ``<sls_dir>/config.yaml``。"""
    return Path(sls_dir) / "config.yaml"


def _find_manifest_block(lines):
    """定位 ``ManifestIds`` 块，返回 ``(header, indent, last, items, end)``。"""
    for i, line in enumerate(lines):
        if not _MANIFEST_HEADER_RE.match(line):
            continue

        indent = None
        last = None
        items = {}
        j = i + 1
        while j < len(lines):
            s = lines[j]
            m = _MANIFEST_ITEM_RE.match(s)
            if m:
                if indent is None:
                    indent = m.group(1)
                last = j
                items[m.group(2)] = m.group(3)
                j += 1
                continue
            if s.strip() == "" or s.lstrip().startswith("#"):
                j += 1
                continue
            break
        return i, indent, last, items, j
    return None


def _verify_manifest(text, wanted):
    lines = text.split("\n")
    found = _find_manifest_block(lines)
    if found is None:
        raise SLSConfigError("写入后找不到 ManifestIds 块")
    _header, _indent, _last, items, _end = found
    for depot_id, gid in wanted.items():
        if items.get(depot_id) != gid:
            raise SLSConfigError(
                "ManifestIds {} 期望 {} 实际 {}".format(
                    depot_id, gid, items.get(depot_id)))


def _write(path, text, make_backup):
    if make_backup:
        vdf.backup(path)
    vdf.write_text_atomic(path, text)


def list_manifest_ids(sls_dir):
    """返回 ``{depot_id: gid}``。"""
    path = config_path(sls_dir)
    if not path.is_file():
        return {}
    lines = path.read_text(encoding="utf-8").split("\n")
    found = _find_manifest_block(lines)
    return dict(found[3]) if found else {}


def add_manifest_ids(sls_dir, mapping, make_backup=True):
    """写入 ``ManifestIds``（depot_id -> gid），锁定版本、阻止 Steam 更新。

    幂等：已存在且 gid 相同则跳过；gid 不同则更新该行。

    :return: ``(changed: bool, written: list[str])``
    """
    path = config_path(sls_dir)
    if not path.is_file():
        raise SLSConfigError("找不到 {}".format(path))

    wanted = {}
    for depot_id, gid in mapping.items():
        depot_id = str(depot_id)
        gid = str(gid)
        if depot_id.isdigit() and gid.isdigit():
            wanted[depot_id] = gid
    if not wanted:
        return False, []

    text = path.read_text(encoding="utf-8")
    lines = text.split("\n")
    found = _find_manifest_block(lines)
    written = []

    if found is None:
        while lines and lines[-1].strip() == "":
            lines.pop()
        if lines:
            lines.append("")
        lines.append("ManifestIds:")
        for depot_id, gid in wanted.items():
            lines.append("  {}: {}".format(depot_id, gid))
            written.append(depot_id)
        lines.append("")
        new_text = "\n".join(lines)
        _verify_manifest(new_text, wanted)
        _write(path, new_text, make_backup)
        return True, written

    header, indent, last, items, end = found
    if indent is None:
        indent = "  "

    out = list(lines)
    for depot_id, gid in wanted.items():
        if depot_id in items:
            if items[depot_id] == gid:
                continue
            for k in range(header + 1, end):
                m = _MANIFEST_ITEM_RE.match(out[k])
                if m and m.group(2) == depot_id:
                    out[k] = "{}{}: {}".format(m.group(1), depot_id, gid)
                    written.append(depot_id)
                    break
        else:
            insert_at = (last + 1) if last is not None else (header + 1)
            out.insert(insert_at, "{}{}: {}".format(indent, depot_id, gid))
            last = insert_at
            end += 1
            written.append(depot_id)

    if not written:
        return False, []

    new_text = "\n".join(out)
    _verify_manifest(new_text, wanted)
    _write(path, new_text, make_backup)
    return True, written


def remove_manifest_ids(sls_dir, depot_ids, make_backup=True):
    """从 ``ManifestIds`` 移除指定 depot；块变空则删除该块。"""
    path = config_path(sls_dir)
    if not path.is_file():
        return False

    text = path.read_text(encoding="utf-8")
    lines = text.split("\n")
    found = _find_manifest_block(lines)
    if found is None:
        return False

    header, _indent, _last, items, end = found
    removing = {str(d) for d in depot_ids} & set(items)
    if not removing:
        return False

    out = []
    for i, line in enumerate(lines):
        if header < i < end:
            m = _MANIFEST_ITEM_RE.match(line)
            if m and m.group(2) in removing:
                continue
        out.append(line)

    after = _find_manifest_block(out)
    if after is not None and not after[3]:
        h2, _i2, _l2, _items2, e2 = after
        del out[h2:e2]
        while out and out[-1].strip() == "":
            out.pop()
        out.append("")

    _write(path, "\n".join(out), make_backup)
    return True
