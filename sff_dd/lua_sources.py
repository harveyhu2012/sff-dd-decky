# -*- coding: utf-8 -*-
"""按 appid 从社区 lua 源取 lua（0.1.36）。

背景：部分 app 的 AppInfo 只有 ``public_only``（``depots: null``），拿不到
「depot id / gid / depot key」。社区 lua（SteamTools 语法）里写着这些：

    addappid(2786680)
    addtoken(2786680,"16612582771884404058")
    addappid(2786681,0,"ba93faed...1f79")
    setManifestid(2786681,"6432693176925973402")

源（都不需要 API key）：
  * maniluahub：``GET https://maniluahub.com/api/files/{appid}/lua``
  * trionine  ：``GET https://manifesthub.trionine.com/data/lua-map.json``
    -> ``a[appid]`` -> ``f[slot]`` -> GitHub raw
    ``https://raw.githubusercontent.com/bsinwhg/ManifestHubLua/main/luas/<folder>/<appid>.lua``

校验：解析走 :func:`lua_parse.parse_lua`（静态、不执行）；要求主 appid 与请求一致，
且至少有 1 个 gid（``setManifestid``）—— 只有 key 没有 gid 的 lua（例如 trionine 的
部分条目）对 0.1.35 的兜底没有用，会被跳过、继续试下一个源。
"""

import json

from . import cdn, lua_parse

__all__ = [
    "MANILUAHUB_LUA_URL",
    "TRIONINE_INDEX_URL",
    "TRIONINE_LUA_BASE",
    "SOURCES",
    "validate_lua",
    "fetch_lua",
]

MANILUAHUB_LUA_URL = "https://maniluahub.com/api/files/{appid}/lua"
TRIONINE_INDEX_URL = "https://manifesthub.trionine.com/data/lua-map.json"
TRIONINE_LUA_BASE = ("https://raw.githubusercontent.com/bsinwhg/"
                     "ManifestHubLua/main/luas/")

MAX_LUA_BYTES = 2 * 1024 * 1024
_HTTP_TIMEOUT = 30
_INDEX_TIMEOUT = 60


def _emit(progress, message):
    if progress is None:
        return
    try:
        progress(message)
    except Exception:
        pass


def _get_text(url, timeout=_HTTP_TIMEOUT, limit=MAX_LUA_BYTES):
    raw = cdn.get(url, timeout=timeout, headers=cdn.BROWSER_UA)
    if limit and len(raw) > limit:
        raise ValueError("响应过大（{} 字节）".format(len(raw)))
    return raw.decode("utf-8", "replace")


def validate_lua(appid, text, require_gid=True):
    """解析并校验 lua，返回 :func:`lua_parse.parse_lua` 的结果；不合法抛 ValueError。

    :param require_gid: 默认 True（0.1.36：AppInfo 缺 depots 时需要 lua 的 gid）。
        0.1.39 起 AppInfo 有 depots、只缺 depot key 的场景传 False
        —— 此时只要 lua 里带 depot key 就够（不要求 setManifestid）。
    """
    appid = str(appid)
    if not text or "addappid" not in text.lower():
        raise ValueError("不是 lua 文本")
    # 不传 "<appid>.lua" 文件名：guess_appid 会优先信文件名，那样归属校验就失效了
    parsed = lua_parse.parse_lua(text, filename="")
    got = str(parsed.get("appid") or "")
    if got != appid:
        raise ValueError("lua 主 appid={!r} 与请求 {} 不一致".format(got, appid))
    if require_gid:
        if not (parsed.get("gids") or {}):
            raise ValueError("lua 没有 setManifestid（缺 gid）")
    elif not (parsed.get("gids") or {}) and not (parsed.get("keys") or {}):
        raise ValueError("lua 既没有 setManifestid 也没有 depot key")
    return parsed


def _fetch_maniluahub(appid, require_gid=True):
    text = _get_text(MANILUAHUB_LUA_URL.format(appid=appid))
    return validate_lua(appid, text, require_gid=require_gid), text


def _fetch_trionine(appid, require_gid=True):
    raw = cdn.get(TRIONINE_INDEX_URL, timeout=_INDEX_TIMEOUT,
                  headers=cdn.BROWSER_UA)
    index = json.loads(raw.decode("utf-8", "replace"))
    folders = index.get("f") or []
    slots = index.get("a") or {}
    slot = slots.get(str(appid))
    if not isinstance(slot, int) or isinstance(slot, bool) \
            or not (0 <= slot < len(folders)):
        raise ValueError("lua-map 无此 appid")
    folder = str(folders[slot])
    if not folder or "/" in folder or ".." in folder:
        raise ValueError("lua-map 目录非法：{!r}".format(folder))
    url = TRIONINE_LUA_BASE + folder + "/" + str(appid) + ".lua"
    text = _get_text(url)
    return validate_lua(appid, text, require_gid=require_gid), text


SOURCES = (
    ("maniluahub", _fetch_maniluahub),
    ("trionine", _fetch_trionine),
)


def fetch_lua(appid, progress=None, require_gid=True):
    """按顺序试所有 lua 源，返回第一个校验通过的结果。

    :param require_gid: 透传给 :func:`validate_lua`；``False`` 时接受只带
        depot key、没有 setManifestid 的 lua（0.1.39 缺 key 场景）。
    返回 ``{"source", "appid", "text", "keys", "gids", "tokens"}``；
    全部失败返回 ``None``（不抛异常）。
    """
    appid = str(appid)
    errors = []
    for name, fetcher in SOURCES:
        try:
            parsed, text = fetcher(appid, require_gid=require_gid)
            _emit(progress, "[lua] 自动来源 {}：{} 个 depot/gid".format(
                name, len(parsed.get("gids") or {})))
            return {
                "source": name,
                "appid": appid,
                "text": text,
                "keys": parsed.get("keys") or {},
                "gids": parsed.get("gids") or {},
                "tokens": parsed.get("tokens") or {},
            }
        except Exception as exc:  # noqa: BLE001 - 任何源失败都换下一个
            errors.append("{}: {}".format(name, exc))
            _emit(progress, "[lua] 来源 {} 失败：{}".format(name, exc))
    _emit(progress, "[lua] 所有 lua 源都失败：" + " | ".join(errors))
    return None
