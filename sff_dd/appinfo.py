# -*- coding: utf-8 -*-
"""AppInfo 查询与 depot 规划（Phase 2 / 7.7）。

端点：``https://api.steamcmd.net/v1/info/{appid}``（唯一能 appid → gid 的源）。

规划规则（docs/半移植方案.md §3.4）：

  * ``oslist`` 含 ``windows`` 或为空 -> 保留；只有 ``linux`` / ``macos`` -> 丢弃（§3.4.3）
  * ``depotfromapp`` 或 ``sharedinstall == "1"`` -> 归入 ``SharedDepots``，**不下载**（§5.2.1）
  * ``public`` 缺失 -> 回退任意可用分支 + 告警（§3.4.2）
  * 跳过非数字键（``branches`` / ``baselanguages`` 等元数据）
  * ``buildid`` 只存备查，ACF 恒写 ``"0"``（§3.4.1）
"""

import json
import threading
import time

from . import cdn

__all__ = ["INFO_URL", "INFO_TTL", "fetch_info", "clear_info_cache",
           "plan_depots"]

INFO_URL = "https://api.steamcmd.net/v1/info/{}"
# 0.1.51：多语言 depot 的语言偏好（用户确认：简体中文 → 繁体中文 → 英文）
_LANG_PREFERENCE = ("schinese", "tchinese", "english")
# AppInfo 内存缓存 TTL（秒）：lua 预览 → 导入 → 安装 会反复查同一个 appid
# （还有 DLC），不缓存时每次都重新打 steamcmd（实机点几次就几十秒）。
INFO_TTL = 600.0
_INFO_CACHE = {}
_INFO_LOCK = threading.Lock()


def clear_info_cache():
    """清空 AppInfo 内存缓存（手动排查/测试用）。"""
    with _INFO_LOCK:
        _INFO_CACHE.clear()


def fetch_info(appid, timeout=40):
    """拉取 AppInfo，返回 ``data.<appid>`` 字典（进程内缓存 ``INFO_TTL`` 秒）。"""
    key = str(appid)
    now = time.time()
    cached = _INFO_CACHE.get(key)
    if cached is not None and now - cached[0] < INFO_TTL:
        return cached[1]
    raw = cdn.get(INFO_URL.format(appid), timeout=timeout,
                  headers=cdn.BROWSER_UA)
    data = json.loads(raw.decode("utf-8"))
    app = (data.get("data") or {}).get(key)
    if not isinstance(app, dict):
        raise KeyError("AppInfo 中没有 appid {}".format(appid))
    with _INFO_LOCK:
        _INFO_CACHE[key] = (now, app)
    return app


def plan_depots(appid, app):
    """从 AppInfo 的 ``app`` 字典规划 depot，返回规划结果字典。

    :return: ``{appid, name, installdir, buildid, depots, shared, warnings}``
    """
    appid = str(appid)
    warnings = []

    name = (app.get("common") or {}).get("name", "") or ""
    installdir = (app.get("config") or {}).get("installdir", "") or ""
    if not installdir:
        warnings.append("AppInfo 缺 config.installdir，ACF 生成会失败")

    branches = ((app.get("depots") or {}).get("branches") or {})
    buildid = str(((branches.get("public") or {}).get("buildid")) or "")

    # 先收集候选架构：Steam 在 64 位系统只安装 64 位 depot。
    # 例如 Slay the Spire 的 646571 是 osarch=64、646574 是 osarch=32，
    # 两者有大量同名文件，若都下载会互相覆盖。
    archs = set()
    for depot_id, meta in (app.get("depots") or {}).items():
        if not isinstance(meta, dict) or not str(depot_id).isdigit():
            continue
        oslist = (meta.get("config") or {}).get("oslist", "") or ""
        if oslist and "windows" not in oslist:
            continue
        if meta.get("depotfromapp") or meta.get("sharedinstall") == "1":
            continue
        arch = str((meta.get("config") or {}).get("osarch") or "")
        if arch:
            archs.add(arch)
    preferred_arch = "64" if "64" in archs else ("32" if "32" in archs else "")

    depots = {}
    shared = {}

    for depot_id, meta in (app.get("depots") or {}).items():
        if not isinstance(meta, dict):
            continue
        if not str(depot_id).isdigit():
            # branches / baselanguages 等元数据键也是 dict，必须跳过
            continue

        oslist = (meta.get("config") or {}).get("oslist", "") or ""

        parent = meta.get("depotfromapp")
        if parent or meta.get("sharedinstall") == "1":
            shared[str(depot_id)] = str(parent or "")
            continue

        # 平台过滤：DroidDeck 是 aarch64，只能跑 Windows .exe
        if oslist and "windows" not in oslist:
            continue

        # 架构过滤：有 64 位 Windows depot 时丢弃 32 位（避免同名文件冲突）
        osarch = str((meta.get("config") or {}).get("osarch") or "")
        if preferred_arch and osarch and osarch != preferred_arch:
            continue

        manifests = meta.get("manifests") or {}
        public = manifests.get("public") or {}
        gid = public.get("gid")
        branch_used = "public"
        if not gid:
            for branch_name, branch_info in manifests.items():
                if isinstance(branch_info, dict) and branch_info.get("gid"):
                    gid = branch_info["gid"]
                    branch_used = branch_name
                    break
        if not gid:
            warnings.append("depot {} 无任何可用分支，已跳过".format(depot_id))
            continue
        if branch_used != "public":
            warnings.append(
                "depot {} 无 public 分支，已回退到 {}（非正式版）".format(
                    depot_id, branch_used))

        depots[str(depot_id)] = {
            "gid": str(gid),
            "branch": branch_used,
            "os": oslist,
            "size": (manifests.get(branch_used) or {}).get("size"),
        }

    # 0.1.51：多语言 depot 过滤 —— 出现多种 ``config.language`` 时只保留偏好语言
    # （优先简体中文，其次英文）；没有 language 的通用 depot 始终保留；一个都
    # 没匹配到则不过滤（避免误杀全部 depot）。
    lang_of = {}
    for depot_id, meta in (app.get("depots") or {}).items():
        if not isinstance(meta, dict) or not str(depot_id).isdigit():
            continue
        lang = str((meta.get("config") or {}).get("language") or "").strip().lower()
        if lang:
            lang_of[str(depot_id)] = lang
    if len(set(lang_of.values())) > 1:
        chosen = set()
        for want in _LANG_PREFERENCE:
            chosen = {d for d, l in lang_of.items() if l == want}
            if chosen:
                break
        if chosen:
            keep = {d for d in depots if d not in lang_of or d in chosen}
            dropped = sorted(d for d in depots if d not in keep)
            if dropped:
                warnings.append(
                    "多语言 depot：保留 {}（丢弃 {}）".format(
                        sorted(chosen & set(depots)), dropped))
            depots = {d: v for d, v in depots.items() if d in keep}

    return {
        "appid": appid,
        "name": name,
        "installdir": installdir,
        "buildid": buildid,
        "depots": depots,
        "shared": shared,
        "warnings": warnings,
    }
