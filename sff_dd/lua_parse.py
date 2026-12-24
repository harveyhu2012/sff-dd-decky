# -*- coding: utf-8 -*-
"""SteamTools / OST / LumaCore 风格 lua 脚本的静态解析（只读数据，不执行）。

论坛/工具分发的 ``<appid>.lua`` 常见语法：

    addappid(appid)                            -- 裸 id（游戏本体 / 无 depot 的 DLC）
    addappid(depot_id, 1, "<64位hex key>")     -- depot key（新游缺 key 时靠它）
    setManifestid(depot_id, "<gid>" [, size])  -- 固定 manifest 版本（注释掉 = 不固定）
    addtoken(appid, "<十进制token>")            -- access token（写入 SLS AppTokens）

SLSsteam 的 Lua 环境里没有这些全局函数（见 docs/决策记录.md「不生成
SteamTools 语法的 Lua」），所以这些文件不能交给 SLS 执行，只能当数据源：
由插件把 key 存进用户 key 库、把 gid 当作版本覆盖，再交给 sff_dd 下载。

解析规则（与上游 SFF-main / FlSteamLua 的静态分析口径一致）：
  * 注释（``--`` 行注释、``--[[ ]]`` / ``--[=[ ]=]`` 块注释）整段丢弃；
  * 字符串字面量（单/双引号、``[[ ]]`` 长字符串）不当作代码扫描；
  * 函数调用大小写不敏感（addAppId / AddAppId / setManifestid ...）；
  * 参数是变量/表达式的调用直接跳过，不猜。
"""

import re

__all__ = ["parse_lua", "guess_appid", "KEY_HEX_LEN"]

KEY_HEX_LEN = 64

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_DIGITS_RE = re.compile(r"^\d+$")
# 调用正则：排除 object.addappid(...) / object:addappid(...) 这类成员调用
_CALL_RE = re.compile(
    r"(?<![.:\w])(addappid|setmanifestid|addtoken)\s*\(([^()]*)\)",
    re.IGNORECASE,
)
_STR_PLACEHOLDER_RE = re.compile(r"__STR(\d+)__")
_LONG_BRACKET_RE = re.compile(r"\[(=*)\[")


def _strip_lua(text):
    """去掉注释并把字符串字面量换成占位符。

    返回 ``(code, strings)``：``code`` 中字符串位置是 ``__STR<n>__``，
    ``strings`` 保存原始字符串内容（占位符还原用）。
    """
    code = []
    strings = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        # 行注释 / 块注释
        if ch == "-" and text.startswith("--", i):
            m = _LONG_BRACKET_RE.match(text, i + 2)
            if m:
                end = "]" + "=" * len(m.group(1)) + "]"
                j = text.find(end, m.end())
                i = n if j < 0 else j + len(end)
                continue
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        # 长字符串 [[ ... ]] / [=[ ... ]=]
        if ch == "[":
            m = _LONG_BRACKET_RE.match(text, i)
            if m:
                end = "]" + "=" * len(m.group(1)) + "]"
                j = text.find(end, m.end())
                code.append(" ")
                i = n if j < 0 else j + len(end)
                continue
        # 单/双引号字符串
        if ch in ("'", '"'):
            quote = ch
            j = i + 1
            buf = []
            while j < n:
                c = text[j]
                if c == "\\" and j + 1 < n:
                    buf.append(text[j + 1])
                    j += 2
                    continue
                if c == quote:
                    break
                buf.append(c)
                j += 1
            code.append(" __STR{}__ ".format(len(strings)))
            strings.append("".join(buf))
            i = j + 1
            continue
        code.append(ch)
        i += 1
    return "".join(code), strings


def _arg_value(raw, strings):
    """把一个参数转成字符串：占位符还原成字面量，其余原样去掉首尾空白。"""
    raw = (raw or "").strip()
    m = _STR_PLACEHOLDER_RE.search(raw)
    if m:
        idx = int(m.group(1))
        if 0 <= idx < len(strings):
            return strings[idx]
        return ""
    return raw


def guess_appid(parsed):
    """猜主游戏 appid：文件名 ``<数字>.lua`` 优先，其次首个 addappid 的 id。

    注意：不少生成器（如 lua.tools）把主 AppID 也写成带 key 的行
    ``addappid(4150720, 1, "key")``，所以不能只看「裸 addappid」，
    要按出现顺序取首个 addappid（带不带 key 都算）。
    """
    name = str(parsed.get("filename") or "")
    stem = name.replace("\\", "/").rsplit("/", 1)[-1]
    if stem.lower().endswith(".lua"):
        stem = stem[:-4]
    stem = stem.strip()
    if _DIGITS_RE.match(stem):
        return stem
    order = parsed.get("addappid_order") or []
    if order:
        return order[0]
    for app_id in parsed.get("appids") or []:
        return app_id
    keys = parsed.get("keys") or {}
    if len(keys) == 1:
        return next(iter(keys))
    if keys:
        return sorted(keys)[0]
    return ""


def parse_lua(text, filename=""):
    """解析 lua 文本，返回结构化数据字典。

    返回字段：
      * ``appid``    —— 猜测的主 appid（见 :func:`guess_appid`）
      * ``appids``   —— 裸 addappid 的 id 列表（去重、保持出现顺序）
      * ``keys``     —— ``{depot_id: key}``（带 64 位 hex key 的 addappid）
      * ``gids``     —— ``{depot_id: gid}``（非注释的 setManifestid）
      * ``sizes``    —— ``{depot_id: size}``（setManifestid 第三参数，可选）
      * ``tokens``   —— ``{appid: token}``（addtoken）
      * ``warnings`` —— 解析告警（key/gid 格式不对等，不影响其它行）
    """
    code, strings = _strip_lua(text or "")
    keys = {}
    gids = {}
    sizes = {}
    tokens = {}
    appids = []
    order = []
    warnings = []

    for match in _CALL_RE.finditer(code):
        fn = match.group(1).lower()
        args = [_arg_value(a, strings) for a in match.group(2).split(",")]
        if fn == "addappid":
            if not args or not _DIGITS_RE.match(args[0]):
                continue
            depot_id = args[0]
            if depot_id not in order:
                order.append(depot_id)
            raw_key = args[2] if len(args) >= 3 else ""
            if raw_key and _HEX64_RE.match(raw_key):
                keys[depot_id] = raw_key.lower()
                continue
            if raw_key:
                warnings.append(
                    "addappid({}) 的 key 不是 64 位十六进制，已忽略".format(depot_id))
            if depot_id not in appids:
                appids.append(depot_id)
        elif fn == "setmanifestid":
            if len(args) < 2 or not _DIGITS_RE.match(args[0]):
                continue
            depot_id = args[0]
            gid = args[1].strip()
            if not _DIGITS_RE.match(gid):
                warnings.append(
                    "setManifestid({}) 的 gid 不是纯数字，已忽略".format(depot_id))
                continue
            gids[depot_id] = gid
            if len(args) >= 3 and _DIGITS_RE.match(args[2].strip()):
                sizes[depot_id] = args[2].strip()
        elif fn == "addtoken":
            if len(args) >= 2 and _DIGITS_RE.match(args[0]) and args[1].strip():
                tokens[args[0]] = args[1].strip()

    result = {
        "appids": appids,
        "addappid_order": order,
        "keys": keys,
        "gids": gids,
        "sizes": sizes,
        "tokens": tokens,
        "filename": filename or "",
        "warnings": warnings,
    }
    result["appid"] = guess_appid(result)
    return result
