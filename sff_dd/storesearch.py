# -*- coding: utf-8 -*-
"""Steam 商店搜索（按游戏名找 appid）。

数据源：``https://store.steampowered.com/api/storesearch/`` —— **免 key**。
FlSteamLua 用的是同一个接口
（``ORIGIN/FlSteamLua-master/lib/features/store/store_service.dart:394``），
它自己的测试用中文词「重生酒馆」验证过，所以**中文名可搜**。

**联网可用性（2026-12-13 本机实测，结论很重要）**：这个接口是
「**能用，但被限速**」，不是「不可达」。

  * 低频单发：正常返回，约 0.5 秒；
  * 短时间连发 8 次：6 次成功、2 次卡到 10 秒超时；
  * 0.8 秒间隔连发 30 次：**0/30 全部超时**（IP 进入冷却）；
  * 停止请求约 40 秒后单发：**又成功**。

也就是说：**请求越频繁越糟**。所以本模块的取舍与常见做法相反：

  * 单次超时 6 秒（正常 0.5 秒就回来，超时基本等于撞上冷却）；
  * 只重试 1 次，且**间隔 3 秒**（短间隔重试只会把 IP 打得更久）；
  * 结果缓存在进程内：成功缓存 10 分钟、失败缓存 60 秒，
    避免用户反复点「搜索」把冷却时间越打越长。

因为限速随时可能触发，**本地常用表（``app/presets.py``）才是主路径**，
在线搜索只是「网络配合时的补充」。

返回的只有元数据（appid / 名称 / 封面 / 价格 / 平台）；
真正安装仍走 :mod:`sff_dd.appinfo` 的 AppInfo 查询拿 depot 与 gid。
"""

import json
import time
import urllib.parse
import urllib.request

__all__ = ["StoreGame", "SearchError", "SEARCH_URL", "search",
           "DEFAULT_TIMEOUT", "reset_cache"]

SEARCH_URL = ("https://store.steampowered.com/api/storesearch/"
              "?term={term}&l={lang}&cc={cc}")

USER_AGENT = ("Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) sff-dd")

# 单次请求超时：正常路径约 0.5 秒返回，超过 6 秒基本就是被限速了。
DEFAULT_TIMEOUT = 6

# 重试间隔（秒）：必须够长。限速是按时间段生效的，短间隔重试等于继续喂它。
RETRY_DELAY = 3.0

# 默认只重试 1 次（= 最多发 2 个请求），把「越试越封」的风险压到最低。
DEFAULT_RETRIES = 2

# 进程内缓存：(term, lang, cc) -> (写入时间, 结果列表或 None, 有效期, 错误文本)
_CACHE = {}
CACHE_TTL = 600        # 成功结果缓存 10 分钟
CACHE_ERROR_TTL = 60   # 失败缓存 60 秒，避免用户连点


def reset_cache():
    """清空缓存（测试用；也让「再试一次」能立刻重新请求）。"""
    _CACHE.clear()


class SearchError(RuntimeError):
    """搜索请求失败或返回无法解析。"""


class StoreGame:
    """一条搜索结果（只读）。"""

    def __init__(self, appid, name, image="", price="", platforms=""):
        self.appid = str(appid)
        self.name = str(name)
        self.image = image or ""
        self.price = price or ""
        self.platforms = platforms or ""

    def describe(self):
        parts = [self.appid, self.name]
        if self.platforms:
            parts.append(self.platforms)
        if self.price:
            parts.append(self.price)
        return " | ".join(parts)

    def __repr__(self):
        return "StoreGame({!r}, {!r})".format(self.appid, self.name)


def _platforms(item):
    platforms = item.get("platforms") or {}
    names = []
    if platforms.get("windows"):
        names.append("Win")
    if platforms.get("linux"):
        names.append("Linux")
    if platforms.get("mac"):
        names.append("macOS")
    return "/".join(names)


def _price(item):
    price = item.get("price") or {}
    if not isinstance(price, dict) or not price:
        return ""
    final = price.get("final")
    if final in (0, "0"):
        return "免费"
    return str(price.get("final_formatted") or "").strip()


def _fetch(url, timeout):
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                      "Connection": "close"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def search(term, lang="schinese", cc="CN", timeout=DEFAULT_TIMEOUT,
           retries=DEFAULT_RETRIES, use_cache=True):
    """按关键词搜索商店，返回 :class:`StoreGame` 列表（可能为空）。

    该接口会被限速（见模块 docstring），所以这里的原则是**少发请求**：

      * 成功结果缓存 10 分钟、失败缓存 60 秒（用户连点也不会继续打）；
      * 限速时如果手里有上一次的旧结果，就返回旧结果而不是报错；
      * 只重试 1 次，且间隔 3 秒。

    网络/解析错误统一抛 :class:`SearchError`，方便 GUI 直接展示。
    """
    term = str(term or "").strip()
    if not term:
        return []

    key = (term.lower(), lang, cc)
    now = time.time()
    if use_cache:
        cached = _CACHE.get(key)
        if cached is not None and now - cached[0] < cached[2]:
            if cached[3]:
                raise SearchError(cached[3])
            return list(cached[1] or [])

    url = SEARCH_URL.format(
        term=urllib.parse.quote(term), lang=lang, cc=cc)

    attempts = max(1, int(retries or 1))
    raw = None
    last_error = None
    for index in range(attempts):
        if index:
            time.sleep(RETRY_DELAY)
        try:
            raw = _fetch(url, timeout)
            break
        except Exception as exc:  # noqa: BLE001 - 统一转成 SearchError
            last_error = exc

    if raw is None:
        # 被限速/不可达：能拿旧结果就拿旧的，别让用户看到一片空白
        stale = _CACHE.get(key)
        if use_cache and stale is not None and stale[1]:
            return list(stale[1])
        message = ("联网搜索不可用（Steam 商店接口被限速或不通：{}）。"
                   "稍后再点一次「搜索」，或直接输入 AppID。".format(
                       last_error))
        if use_cache:
            _CACHE[key] = (now, None, CACHE_ERROR_TTL, message)
        raise SearchError(message)

    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        raise SearchError("搜索返回的不是 JSON")

    games = []
    for item in data.get("items") or []:
        if not isinstance(item, dict):
            continue
        appid = item.get("id")
        name = str(item.get("name") or "").strip()
        if not appid or not name:
            continue
        games.append(StoreGame(
            appid=appid,
            name=name,
            image=item.get("tiny_image") or "",
            price=_price(item),
            platforms=_platforms(item)))
    if use_cache:
        _CACHE[key] = (now, list(games), CACHE_TTL, None)
    return games
