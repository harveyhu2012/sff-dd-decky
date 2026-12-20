# -*- coding: utf-8 -*-
"""已装列表（Phase 6.5）。

背景（2026-12-18 修订）：``config.yaml`` 的 ``AdditionalApps`` 已由
slssteam 的 ``auto-apps.lua`` 在启动时自动扫描 ACF 并注入内存，不再由
本工具读写、也不能再用来判断「是否已授权」。本模块改为：

  * 列表来源：扫描所有 Steam 库的 ``appmanifest_*.acf``；
  * 版本固定状态：读 ``config.yaml`` 的 ``ManifestIds``，与该 appid
    在 ACF ``InstalledDepots`` 里的 gid 比对，全部一致才算 ``pinned``。

本模块只读：附加展示信息来自 ACF 与 ``libraryfolders.vdf``。
真正的状态变更在 ``uninstaller`` / ``register``。
"""

from . import libraries, sls_config, vdf

__all__ = ["describe", "list_installed", "list_acf_depots", "list_all_installed"]


def _find_acf(steam_root, appid):
    """在**所有**库里查找 ``appmanifest_<appid>.acf``。

    多库场景下游戏可能装在 SD 卡库里，不能只看主库。
    """
    for lib in libraries.list_libraries(steam_root):
        acf = lib.path / "steamapps" / ("appmanifest_{}.acf".format(appid))
        if acf.is_file():
            return lib, acf
    return None, None


def describe(appid, steam_root):
    """返回单个 appid 的展示信息字典。

    ACF 不存在时返回骨架信息（``name`` 为空、``acf_path`` 为 None）。
    """
    appid = str(appid)
    lib, acf = _find_acf(steam_root, appid)

    info = {
        "appid": appid,
        "name": "",
        "installdir": "",
        "library_index": lib.index if lib is not None else None,
        "library_path": str(lib.path) if lib is not None else None,
        "acf_path": str(acf) if acf is not None else None,
        "size_on_disk": 0,
        "size_from_depots": 0,
        "depots": [],
        "game_dir": None,
        "files_present": False,
    }
    if acf is None:
        return info

    try:
        data = vdf.load(acf).get("AppState") or {}
    except Exception:
        return info

    info["name"] = str(data.get("name", ""))
    info["installdir"] = str(data.get("installdir", ""))

    # buildid 原样保留（Steam 自装的有真值；我们自装的恒为 "0"）
    info["buildid"] = str(data.get("buildid") or "")
    try:
        info["size_on_disk"] = int(data.get("SizeOnDisk") or 0)
    except (TypeError, ValueError):
        pass

    installed = data.get("InstalledDepots")
    if isinstance(installed, dict):
        info["depots"] = sorted(str(k) for k in installed.keys())
        depot_total = 0
        for entry in installed.values():
            if isinstance(entry, dict):
                try:
                    depot_total += int(entry.get("size") or 0)
                except (TypeError, ValueError):
                    pass
        info["size_from_depots"] = depot_total
        # Steam 会按自己的账本重写 ACF：M0 实测出现过 BytesToDownload=0、
        # StateFlags=36，SizeOnDisk 也可能被清零。此时用 InstalledDepots
        # 里各 depot 的 size 之和兜底，避免「已装列表」的字节列显示 0。
        if not info["size_on_disk"] and depot_total:
            info["size_on_disk"] = depot_total

    if info["installdir"] and lib is not None:
        game_dir = lib.path / "steamapps" / "common" / info["installdir"]
        info["game_dir"] = str(game_dir)
        info["files_present"] = game_dir.is_dir()

    return info


def list_installed(steam_root, sls_dir):
    """扫描所有库的 ACF，返回已装游戏的展示信息列表。

    保留 ``sls_dir`` 参数以兼容既有调用（旧版按 ``AdditionalApps`` 列出）。
    """
    return list_all_installed(steam_root, sls_dir)


def list_acf_depots(steam_root, appid):
    """读库里 ACF 的 ``InstalledDepots``，返回 ``{depot_id: gid}``。

    找不到 ACF 返回 ``{}``。这是「登记已有游戏 / 固定版本」时
    版本锁的事实源——磁盘文件是按这个 gid 组装的。
    """
    _lib, acf = _find_acf(steam_root, str(appid))
    if acf is None:
        return {}
    try:
        data = vdf.load(acf).get("AppState") or {}
    except Exception:
        return {}
    installed = data.get("InstalledDepots")
    result = {}
    if isinstance(installed, dict):
        for depot_id, entry in installed.items():
            gid = ""
            if isinstance(entry, dict):
                # Steam 与我们 acf_gen 写的 InstalledDepots 字段都是 "manifest"
                # （旧 fixtures/旧数据里可能是 "gid"，一并兼容）。
                gid = str(entry.get("manifest") or entry.get("gid") or "")
            elif entry is not None:
                gid = str(entry)
            if depot_id and str(gid).isdigit():
                result[str(depot_id)] = str(gid)
    return result


# Steam 平台系统工具（非游戏）：按名称前缀过滤，不进已装列表。
# 这些是 Steam Runtime / Proton / Steamworks 等运行时组件，
# 装在库里只是 Steam 自己维护的依赖，对用户没有管理价值。
_TOOL_NAME_PREFIXES = (
    "Steam Linux Runtime",
    "Steam Runtime",
    "Steamworks",
    "Proton ",
    "Proton-",
    "Steam Client",
    "Steam Bootstrapper",
    "FEX",
    "FexLoad",
    "Box86",
    "Box64",
    "Wine ",
    "DXVK",
    "VKD3D",
)


def _is_tool(name):
    """ACF 的 name 是否为 Steam 系统工具（运行时/Proton 等）。"""
    n = (name or "").strip()
    return n.startswith(_TOOL_NAME_PREFIXES)


def list_all_installed(steam_root, sls_dir):
    """全库扫描：返回所有有 ACF 的游戏。

    「已授权」由 slssteam 的 ``auto-apps.lua`` 自动完成（扫 ACF 注入内存），
    本列表不再提供授权/孤儿概念；改为给出 ``pinned`` 版本锁状态：
      * ``pinned``：该 appid 在 ACF ``InstalledDepots`` 里的每个 depot
        都已在 ``config.yaml`` 的 ``ManifestIds`` 中按相同 gid 锁定；
      * ``buildid``：ACF 原值（Steam 自装游戏可能有真值）。

    Steam 系统工具（Steam Linux Runtime / Proton 等）被过滤不显示。
    """
    locked = sls_config.list_manifest_ids(sls_dir) if sls_dir else {}
    seen = set()
    items = []
    for lib in libraries.list_libraries(steam_root):
        steamapps = lib.path / "steamapps"
        if not steamapps.is_dir():
            continue
        for acf in sorted(steamapps.glob("appmanifest_*.acf")):
            stem = acf.stem  # appmanifest_<appid>
            appid = stem[len("appmanifest_"):]
            if not appid.isdigit() or appid in seen:
                continue
            seen.add(appid)
            info = describe(appid, steam_root)
            if _is_tool(info.get("name")):
                continue
            depot_gids = list_acf_depots(steam_root, appid)
            info["pinned"] = bool(depot_gids) and all(
                locked.get(depot) == gid for depot, gid in depot_gids.items())
            items.append(info)
    return items
