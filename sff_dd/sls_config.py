# -*- coding: utf-8 -*-
"""SLS（SLSsteam）``config.yaml`` 的 ``ManifestIds`` / ``AppTokens`` 读写。

背景（2026-12-18 修订）：
  * ``AdditionalApps`` 已由 slssteam 的 ``auto-apps.lua`` 在 SLS 启动时
    自动扫描已安装游戏并注入内存，本工具不再读写该块；
  * ``ManifestIds`` 仍由本模块维护：它是「版本锁」，SLS 启动时读取
    （config.cpp:204）并在 buildDepotDependency 中覆盖 depot 的 manifestId
    （apps.cpp:83）。实测没有它时 Steam 仍会按最新 gid 判断需要更新，
    而更新又会因没有所有权报错，所以必须保留。
  * ``AppTokens``（appid -> access token）由 lua 里的 ``addtoken`` 来：
    AppInfo 只有 ``public_only`` 的受限游戏，SLS 发 PICS 请求时带上
    access_token 才能拿到完整启动配置；否则 Steam 报「游戏配置无效」。

硬性规则：
  1. ``ManifestIds`` / ``AppTokens`` 都是顶层键，与 ``AdditionalApps`` /
     ``AppIds`` 同级。
  2. 写入后必须回读校验。
  3. 只在目标键的块内做文本插入，不整体解析/重排 YAML，
     避免破坏 ``Plugins`` / 其他配置块。

幂等：add 时已存在且值相同则不改文件；remove 时不存在则不改文件。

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
    "list_app_tokens",
    "add_app_tokens",
    "remove_app_tokens",
]


class SLSConfigError(RuntimeError):
    """config.yaml 读写失败或校验不通过。"""


# 两者都是 map：``depot_id: gid`` / ``appid: token``，值均为十进制数字
_ITEM_RE = re.compile(r"^(\s*)(\d+)\s*:\s*(\d+)\s*(?:#.*)?$")
_MANIFEST_HEADER_RE = re.compile(r"^ManifestIds:\s*(?:#.*)?$")
_APPTOKEN_HEADER_RE = re.compile(r"^AppTokens:\s*(?:#.*)?$")


def config_path(sls_dir):
    """返回 ``<sls_dir>/config.yaml``。"""
    return Path(sls_dir) / "config.yaml"


def _find_map_block(lines, header_re):
    """定位目标 map 块，返回 ``(header, indent, last, items, end)``。"""
    for i, line in enumerate(lines):
        if not header_re.match(line):
            continue

        indent = None
        last = None
        items = {}
        j = i + 1
        while j < len(lines):
            s = lines[j]
            m = _ITEM_RE.match(s)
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


def _find_manifest_block(lines):
    return _find_map_block(lines, _MANIFEST_HEADER_RE)


def _find_apptoken_block(lines):
    return _find_map_block(lines, _APPTOKEN_HEADER_RE)


def _verify_map(text, wanted, header_re, label):
    lines = text.split("\n")
    found = _find_map_block(lines, header_re)
    if found is None:
        raise SLSConfigError("写入后找不到 {} 块".format(label))
    _header, _indent, _last, items, _end = found
    for key, value in wanted.items():
        if items.get(key) != value:
            raise SLSConfigError(
                "{} {} 期望 {} 实际 {}".format(
                    label, key, value, items.get(key)))


def _verify_manifest(text, wanted):
    _verify_map(text, wanted, _MANIFEST_HEADER_RE, "ManifestIds")


def _verify_apptoken(text, wanted):
    _verify_map(text, wanted, _APPTOKEN_HEADER_RE, "AppTokens")


def _write(path, text, make_backup):
    if make_backup:
        vdf.backup(path)
    vdf.write_text_atomic(path, text)


def _list_map(sls_dir, header_re):
    path = config_path(sls_dir)
    if not path.is_file():
        return {}
    lines = path.read_text(encoding="utf-8").split("\n")
    found = _find_map_block(lines, header_re)
    return dict(found[3]) if found else {}


def _add_map(sls_dir, mapping, header_re, label, verify, make_backup):
    path = config_path(sls_dir)
    if not path.is_file():
        raise SLSConfigError("找不到 {}".format(path))

    wanted = {}
    for key, value in (mapping or {}).items():
        key = str(key)
        value = str(value)
        if key.isdigit() and value.isdigit():
            wanted[key] = value
    if not wanted:
        return False, []

    text = path.read_text(encoding="utf-8")
    lines = text.split("\n")
    found = _find_map_block(lines, header_re)
    written = []

    if found is None:
        while lines and lines[-1].strip() == "":
            lines.pop()
        if lines:
            lines.append("")
        lines.append("{}:".format(label))
        for key, value in wanted.items():
            lines.append("  {}: {}".format(key, value))
            written.append(key)
        lines.append("")
        new_text = "\n".join(lines)
        verify(new_text, wanted)
        _write(path, new_text, make_backup)
        return True, written

    header, indent, last, items, end = found
    if indent is None:
        indent = "  "

    out = list(lines)
    for key, value in wanted.items():
        if key in items:
            if items[key] == value:
                continue
            for k in range(header + 1, end):
                m = _ITEM_RE.match(out[k])
                if m and m.group(2) == key:
                    out[k] = "{}{}: {}".format(m.group(1), key, value)
                    written.append(key)
                    break
        else:
            insert_at = (last + 1) if last is not None else (header + 1)
            out.insert(insert_at, "{}{}: {}".format(indent, key, value))
            last = insert_at
            end += 1
            written.append(key)

    if not written:
        return False, []

    new_text = "\n".join(out)
    verify(new_text, wanted)
    _write(path, new_text, make_backup)
    return True, written


def _remove_map(sls_dir, keys, header_re, make_backup):
    path = config_path(sls_dir)
    if not path.is_file():
        return False

    text = path.read_text(encoding="utf-8")
    lines = text.split("\n")
    found = _find_map_block(lines, header_re)
    if found is None:
        return False

    header, _indent, _last, items, end = found
    removing = {str(k) for k in keys} & set(items)
    if not removing:
        return False

    items_after = {k: v for k, v in items.items() if k not in removing}
    out = []
    for i, line in enumerate(lines):
        if i == header:
            # 还有条目就保留块头；条目删光则连同块头一起删（块尾注释保留）
            if items_after:
                out.append(line)
            continue
        if header < i < end:
            m = _ITEM_RE.match(line)
            if m and m.group(2) in removing:
                continue
        out.append(line)

    if not items_after:
        while out and out[-1].strip() == "":
            out.pop()
        out.append("")

    _write(path, "\n".join(out), make_backup)
    return True


def list_manifest_ids(sls_dir):
    """返回 ``{depot_id: gid}``。"""
    return _list_map(sls_dir, _MANIFEST_HEADER_RE)


def add_manifest_ids(sls_dir, mapping, make_backup=True):
    """写入 ``ManifestIds``（depot_id -> gid），锁定版本、阻止 Steam 更新。

    幂等：已存在且 gid 相同则跳过；gid 不同则更新该行。

    :return: ``(changed: bool, written: list[str])``
    """
    return _add_map(sls_dir, mapping, _MANIFEST_HEADER_RE,
                    "ManifestIds", _verify_manifest, make_backup)


def remove_manifest_ids(sls_dir, depot_ids, make_backup=True):
    """从 ``ManifestIds`` 移除指定 depot；块变空则删除该块。"""
    return _remove_map(sls_dir, depot_ids, _MANIFEST_HEADER_RE, make_backup)


def list_app_tokens(sls_dir):
    """返回 ``{appid: token}``。"""
    return _list_map(sls_dir, _APPTOKEN_HEADER_RE)


def add_app_tokens(sls_dir, mapping, make_backup=True):
    """写入 ``AppTokens``（appid -> access token）。

    :return: ``(changed: bool, written: list[str])``
    """
    return _add_map(sls_dir, mapping, _APPTOKEN_HEADER_RE,
                    "AppTokens", _verify_apptoken, make_backup)


def remove_app_tokens(sls_dir, appids, make_backup=True):
    """从 ``AppTokens`` 移除指定 appid；块变空则删除该块。"""
    return _remove_map(sls_dir, appids, _APPTOKEN_HEADER_RE, make_backup)
