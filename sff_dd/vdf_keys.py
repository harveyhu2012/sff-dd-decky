# -*- coding: utf-8 -*-
"""``config.vdf`` 的 depot ``DecryptionKey`` 写入（Phase 6 补）。

自下载模式平时不需要 depot key，但 Steam 在以下场景会需要：

  * 用户点击「更新 / 验证文件完整性」
  * Steam 认为需要更新，尝试解密已有 chunk（现象：**内容尚未解密**）

因此安装时补写 key，兼容 Steam 的更新/验证路径。

写入方式：文本插入（不整体解析重排），保留原缩进与注释；
写前 ``.bak`` 备份，写后检查花括号平衡。

**Steam 运行期间写入的 key 会在 Steam 退出时被覆盖**，
调用方应在 Steam 退出后写入，或在报告中明确告警。
"""

import re
from pathlib import Path

from . import vdf

__all__ = ["patch_depot_keys"]


def _indent_at(text, pos):
    line_start = text.rfind("\n", 0, pos) + 1
    m = re.match(r"[ \t]*", text[line_start:pos])
    return m.group(0) if m else ""


def _find_block(text, key, start=0, end=None):
    end = len(text) if end is None else end
    m = re.search(r'"{}"'.format(re.escape(key)), text[start:end])
    if not m:
        return None
    brace = text.find("{", start + m.end(), end)
    if brace < 0:
        return None
    depth, i = 0, brace
    while i < end:
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return (start + m.start(), brace, i)
        i += 1
    return None


def _descend(text, keys):
    span = (0, len(text))
    for key in keys:
        found = _find_block(text, key, span[0], span[1])
        if not found:
            return None
        span = (found[1], found[2])
    return span


def patch_depot_keys(config_vdf, depots, make_backup=True):
    """把 depot key 写入 ``InstallConfigStore/.../depots``。

    :param config_vdf: ``<steam>/config/config.vdf``。
    :param depots: ``{depot_id: key_hex}`` 或 ``[(depot_id, key_hex), ...]``。
    :param make_backup: 写前是否备份 ``.bak``。
    :return: ``(changed: bool, written_ids: list, errors: list[str])``
    """
    config_vdf = Path(config_vdf)
    if not config_vdf.is_file():
        return False, [], ["找不到 {}".format(config_vdf)]

    if isinstance(depots, dict):
        items = [(str(k), str(v)) for k, v in depots.items()]
    else:
        items = [(str(k), str(v)) for k, v in depots]

    text = config_vdf.read_text(encoding="utf-8", errors="replace")
    span = _descend(text, ["InstallConfigStore", "Software", "Valve",
                           "Steam", "depots"])
    if not span:
        return False, [], ["config.vdf 找不到 InstallConfigStore/.../depots"]

    open_at, close_at = span
    block = text[open_at:close_at]
    block_indent = _indent_at(text, close_at)
    item_indent = block_indent + "\t"

    lines = []
    written = []
    for depot_id, key_hex in items:
        if not key_hex:
            continue
        if re.search(r'"{}"\s*\{{'.format(re.escape(depot_id)), block, re.MULTILINE):
            continue
        lines += [
            '{i}"{d}"'.format(i=item_indent, d=depot_id),
            item_indent + "{",
            '{i}\t"DecryptionKey"\t\t"{k}"'.format(i=item_indent, k=key_hex),
            item_indent + "}",
        ]
        written.append(depot_id)

    if not lines:
        return False, [], []

    head = text[:close_at].rstrip(" \t")
    new_text = head + "\n" + "\n".join(lines) + "\n" + block_indent + text[close_at:]
    if new_text.count("{") != new_text.count("}"):
        return False, [], ["括号不平衡，未写 config.vdf"]

    if make_backup:
        vdf.backup(config_vdf)
    vdf.write_text_atomic(config_vdf, new_text)
    return True, written, []
