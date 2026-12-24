# -*- coding: utf-8 -*-
"""Steam 统计 schema（``UserGameStatsSchema_<appid>.bin``）兜底。

背景（2026-12-24）：
  一些 AppInfo 只有 ``public_only`` 的游戏（如 2786680），启动时 Unity 会把
  ``SteamUserStats.RequestCurrentStats()`` 成功当成硬性前提；但 SLSsteam 对
  未拥有游戏在线拉取 schema 失败时，如果本地 ``appcache/stats`` 里也没有
  ``UserGameStatsSchema_<appid>.bin``，Steam 会返回 ``k_EResultFail``，游戏
  随即 ``SteamInitFailedMsg`` → 自行退出（表现为“进去一瞬间就闪退”）。

这里只生成「无成就/无统计」的最小合法 schema（二进制 KV，version=5,
stats 为空），与库中 ``nTotal: 0`` 的状态一致。只在文件不存在时创建，
绝不覆盖 Steam / 玩家已有的真实 schema。
"""

import os
import struct
from pathlib import Path

__all__ = [
    "SCHEMA_VERSION",
    "schema_path",
    "build_minimal_schema",
    "ensure_minimal_schema",
]

SCHEMA_VERSION = 5


def schema_path(steam_root, appid):
    """返回 ``<steam_root>/appcache/stats/UserGameStatsSchema_<appid>.bin``。"""
    appid = str(appid).strip()
    return (Path(steam_root) / "appcache" / "stats"
            / "UserGameStatsSchema_{}.bin".format(appid))


def build_minimal_schema(appid, gamename=""):
    """生成与 Steam ``vdf.binary_dumps`` 兼容的最小空 stats schema 字节串。

    结构等价于::

        {"<appid>": {"stats": {}, "version": 5, "gamename": "<gamename>"}}

    实测 Steam 能识别为合法 schema（stats_log: ``Loaded schema from disk``），
    并在无成就游戏请求统计时返回“已是最新”而非 ``k_EResultFail``。
    """
    appid = str(appid).strip()
    if not appid.isdigit():
        raise ValueError("appid 必须是数字串：{!r}".format(appid))
    name = str(gamename or "app_{}".format(appid)).strip() or "app_{}".format(appid)
    name = name.replace("\x00", " ")
    out = bytearray()
    out += b"\x00" + appid.encode("utf-8") + b"\x00"
    out += b"\x00stats\x00\x08"
    out += b"\x02version\x00" + struct.pack("<I", SCHEMA_VERSION)
    out += b"\x01gamename\x00" + name.encode("utf-8") + b"\x00"
    out += b"\x08\x08"
    return bytes(out)


def ensure_minimal_schema(steam_root, appid, gamename=""):
    """确保最小 stats schema 存在；已存在则不动它。

    :return: ``{"path": str, "created": bool}``
    """
    appid = str(appid).strip()
    path = schema_path(steam_root, appid)
    if path.is_file():
        return {"path": str(path), "created": False}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(build_minimal_schema(appid, gamename))
    os.replace(str(tmp), str(path))
    return {"path": str(path), "created": True}
