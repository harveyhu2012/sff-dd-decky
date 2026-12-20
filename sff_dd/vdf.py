# -*- coding: utf-8 -*-
"""VDF（Valve KeyValues）读写 + 原子写 + .bak 备份 + 回读校验。

用途（见 docs/半移植方案.md §5.4、§5.5）：
  * ``libraryfolders.vdf`` 的解析与写回——这是所有游戏共享的关键文件，
    必须带 ``.bak`` + 原子写 + 回读校验 + 失败恢复，写坏等于整个 Steam 库列表失效。
  * 其余 VDF（如 ``config.vdf``）可用 :func:`read_text` / :func:`write_text_atomic`
    做文本级原子写，避免整文件解析/重排导致丢注释或格式漂移。

设计约束：
  * **零第三方依赖**，只用标准库。
  * 解析结果是嵌套 ``dict``；同名重复键按后者覆盖（与 Valve 语义一致）。
  * 序列化统一使用 tab 缩进，与 Steam/Valve 自带文件的风格一致。
  * 原子写：先写同目录临时文件再 ``os.replace`` 覆盖；写前备份 ``.bak``。

注意：本模块**不负责**对 ``config.vdf`` 做结构化重建。
config.vdf 体积大（数十 KB）、缩进风格不统一、还含 ``[$WIN32]`` 等平台标记，
整体解析再序列化有格式漂移风险，因此那里继续用文本插入（见 ``vdf_keys``）。
"""

import os
import shutil
import tempfile
from pathlib import Path

__all__ = [
    "VdfError",
    "parse",
    "dumps",
    "quote",
    "load",
    "read_text",
    "backup",
    "write_text_atomic",
    "save",
]


class VdfError(ValueError):
    """VDF 解析失败。"""


# ---------------------------------------------------------------------------
# 词法分析
# ---------------------------------------------------------------------------
def _tokenize(text):
    """把 VDF 文本切成 (kind, value) 序列。

    kind 取值：``"str"``（字符串/裸 token）、``"{"``、``"}"``。
    """
    i, n = 0, len(text)
    while i < n:
        c = text[i]

        if c in " \t\r\n":
            i += 1

        # 行注释 //...（config.vdf 用 //）
        elif c == "/" and i + 1 < n and text[i + 1] == "/":
            j = text.find("\n", i)
            i = n if j < 0 else j + 1

        # 引号字符串
        elif c == '"':
            i += 1
            buf = []
            closed = False
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    buf.append({"n": "\n", "t": "\t", "r": "\r",
                                "\\": "\\", '"': '"'}.get(nxt, nxt))
                    i += 2
                elif c == '"':
                    i += 1
                    closed = True
                    break
                else:
                    buf.append(c)
                    i += 1
            if not closed:
                raise VdfError("未闭合的引号（位置 {}）".format(i))
            yield ("str", "".join(buf))

        # 花括号
        elif c in "{}":
            yield (c, c)
            i += 1

        # 平台条件标记 [$WIN32]，整体跳过
        elif c == "[":
            j = text.find("]", i)
            i = n if j < 0 else j + 1

        # 裸 token（少数文件允许不加引号）
        else:
            j = i
            while j < n and text[j] not in ' \t\r\n"{}':
                j += 1
            yield ("str", text[i:j])
            i = j


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------
def parse(text):
    """解析 VDF 文本，返回嵌套 dict。"""
    tokens = list(_tokenize(text))
    pos = 0
    total = len(tokens)

    def parse_body():
        """解析一个花括号块的内容，直到遇到 '}'。"""
        nonlocal pos
        body = {}
        while pos < total:
            kind, val = tokens[pos]
            if kind == "}":
                pos += 1
                return body
            if kind != "str":
                raise VdfError("期望键名，得到 {!r}（token {}）".format(val, pos))

            key = val
            pos += 1
            if pos >= total:
                raise VdfError("键 {!r} 缺少值".format(key))

            k2, v2 = tokens[pos]
            if k2 == "{":
                pos += 1
                body[key] = parse_body()
            elif k2 == "str":
                pos += 1
                body[key] = v2
            else:
                raise VdfError("键 {!r} 的值非法：{!r}".format(key, v2))
        return body

    root = {}
    while pos < total:
        kind, val = tokens[pos]
        if kind == "}":
            raise VdfError("顶层出现多余的 '}'")
        if kind != "str":
            raise VdfError("顶层期望键名，得到 {!r}".format(val))

        key = val
        pos += 1
        if pos >= total:
            raise VdfError("顶层键 {!r} 缺少值".format(key))

        k2, v2 = tokens[pos]
        if k2 == "{":
            pos += 1
            root[key] = parse_body()
        elif k2 == "str":
            pos += 1
            root[key] = v2
        else:
            raise VdfError("顶层键 {!r} 的值非法：{!r}".format(key, v2))
    return root


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------
def quote(value):
    """给 VDF 标量加引号并转义反斜杠与双引号。"""
    s = str(value)
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def dumps(data, level=0):
    """把嵌套 dict 序列化为 VDF 文本（tab 缩进）。"""
    out = []
    indent = "\t" * level
    for key, value in data.items():
        if isinstance(value, dict):
            out.append("{}{}\n{}{{\n".format(indent, quote(key), indent))
            out.append(dumps(value, level + 1))
            out.append("{}}}\n".format(indent))
        else:
            out.append("{}{}\t\t{}\n".format(indent, quote(key), quote(value)))
    return "".join(out)


# ---------------------------------------------------------------------------
# 读写
# ---------------------------------------------------------------------------
def read_text(path):
    """读取文本（容忍 UTF-8 BOM）。"""
    return Path(path).read_text(encoding="utf-8-sig")


def load(path):
    """读取并解析 VDF 文件。"""
    return parse(read_text(path))


def backup(path):
    """备份为 ``<name>.bak``；已存在同名备份时用 ``.bak2``。

    返回备份路径；原文件不存在时返回 ``None``。
    """
    path = Path(path)
    if not path.exists():
        return None
    bak = path.with_name(path.name + ".bak")
    if bak.exists():
        bak = path.with_name(path.name + ".bak2")
    shutil.copy2(str(path), str(bak))
    return bak


def write_text_atomic(path, text):
    """原子写文本：同目录临时文件 + ``os.replace``。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save(path, data, verify=None, make_backup=True):
    """备份 + 原子写入 + 可选回读校验。

    :param path: 目标文件。
    :param data: 嵌套 dict。
    :param verify: 可选回调 ``verify(parsed_dict) -> bool``；
                   回读解析后调用，返回 False 判定校验失败。
    :param make_backup: 是否写前备份（默认 True）。
    :return: 备份路径或 ``None``。
    :raises VdfError: 回读校验失败（此时已从备份恢复）。
    """
    path = Path(path)
    bak = backup(path) if make_backup else None
    write_text_atomic(path, dumps(data))

    if verify is not None:
        try:
            ok = bool(verify(load(path)))
        except Exception as exc:  # 解析失败也算校验失败
            ok = False
            verify_error = exc
        else:
            verify_error = None
        if not ok:
            # 回读失败 -> 从备份恢复，避免把库列表写坏
            if bak is not None and bak.exists():
                shutil.copy2(str(bak), str(path))
            detail = "（{}）".format(verify_error) if verify_error else ""
            raise VdfError("回读校验失败，已从备份恢复：{}{}".format(path, detail))
    return bak
