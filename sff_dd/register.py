# -*- coding: utf-8 -*-
"""登记已有游戏 / 版本固定（纯登记器：不下载、不复制文件）。

背景（2026-12-18 修订）：授权已由 slssteam 的 ``auto-apps.lua`` 在启动时
自动扫描 ACF 注入内存，不再需要（也不应）写 ``config.yaml`` 的
``AdditionalApps``；本模块只保留「库登记 + ManifestIds 版本锁（+ 清残留）」。
原来「补写授权与版本锁」的登记流程简化为只写库登记与版本锁。

核心原则（版本一致性，docs 讨论 2026-12-16）：
  * 磁盘文件是按 ACF ``InstalledDepots.gid`` 组装的——**ACF 的 gid 就是
    版本事实源**，登记/固定版本一律以它为准，绝不用 steamcmd.net 的最新
    gid（否则 Steam 校验撕裂 → 「更新不消失」症状）；
  * 「固定版本」除写锁外，必须清理 depotcache 三处目录中
    ``gid ≠ ACF gid`` 的残留 manifest（<depot>_<gid>.manifest）——
    解除固定期间 Steam 可能已把新版 manifest 拉进缓存，不清掉的话
    任何一次 SLS 失效都会让更新死循环复发（deep_clean.md 记录过）；
  * SLS 未安装（config.yaml 不存在）时降级为 warning：纯下载器定位下
    文件/ACF/库登记照常完成，授权层由用户自行解决。

本模块不做 Steam 生命周期控制，改完提示重启 Steam。
"""

from pathlib import Path

from . import libraries, sls_config
from .installer import detect_sls_dir, detect_steam_root

__all__ = [
    "RegisterError",
    "RegisterReport",
    "register_game",
    "pin_manifests",
    "unpin_manifests",
    "clean_stale_manifests",
]


class RegisterError(RuntimeError):
    """登记/固定操作失败。"""


class RegisterReport:
    """操作结果（人类可读 + 字段化）。"""

    def __init__(self, appid, action, applied=False):
        self.appid = str(appid)
        self.action = action            # register / unregister / pin / unpin
        self.applied = applied
        self.steps = []                 # 人读步骤行
        self.warnings = []              # 降级警告（SLS 缺失等）
        self.locked_depots = {}         # {depot: gid} 本次写入的版本锁
        self.removed_stale = []         # 清掉的残留 manifest 路径

    def describe(self):
        lines = ["AppID : {}（{}）".format(self.appid, self.action)]
        lines.extend(self.steps)
        for w in self.warnings:
            lines.append("[警告] " + w)
        return lines


def _acf_for(steam_root, appid):
    """找 appid 的 ACF；找不到返回 (None, None)。"""
    for lib in libraries.list_libraries(steam_root):
        acf = lib.path / "steamapps" / ("appmanifest_{}.acf".format(appid))
        if acf.is_file():
            return lib, acf
    return None, None


def _read_acf_state(steam_root, appid):
    """读 ACF 的 AppState；找不到返回 None。"""
    from . import vdf
    _lib, acf = _acf_for(steam_root, appid)
    if acf is None:
        return None
    try:
        return vdf.load(acf).get("AppState") or {}
    except Exception:
        return None


def clean_stale_manifests(steam_root, appid, depots_gids, progress=None):
    """删除 depotcache 三处目录中 ``gid ≠ ACF gid`` 的该 appid 残留 manifest。

    manifest 文件名格式 ``<depot>_<gid>.manifest``；只删「depot 在
    InstalledDepots 里但 gid 不一致」的文件——depot 已不在 ACF 里的
    manifest 交给彻底清理，这里不越界。

    :return: 删除的路径列表（字符串）。
    """
    removed = []
    steam_root = Path(steam_root)
    for d in (steam_root / "depotcache",
              steam_root / "config" / "depotcache",
              steam_root / "steamapps" / "depotcache"):
        if not d.is_dir():
            continue
        for f in d.glob("*.manifest"):
            name = f.stem  # <depot>_<gid>
            if "_" not in name:
                continue
            depot_id, _sep, gid = name.partition("_")
            want = depots_gids.get(depot_id)
            if want is None or gid == want:
                continue  # depot 不在管理范围，或版本一致
            try:
                f.unlink()
                removed.append(str(f))
                if progress:
                    progress("    清理残留 manifest：{}".format(f.name))
            except OSError:
                pass
    return removed


def register_game(appid, steam_root=None, sls_dir=None, pin=True,
                  progress=None):
    """登记库里已有的游戏：库登记 + 版本锁。

    注：授权已由 slssteam 的 ``auto-apps.lua`` 自动处理，不再写
    ``config.yaml`` 的 ``AdditionalApps``。

    只写登记，不动游戏文件。ACF 必须已存在（没有文件的游戏无法登记，
    应走完整安装）。

    :param pin: 是否同时固定版本（写 ManifestIds，锁 ACF gid 并清残留）。
    :return: :class:`RegisterReport`
    """
    appid = str(appid)
    steam_root = detect_steam_root(steam_root)
    if steam_root is None:
        raise RegisterError("找不到 Steam 根目录")
    sls_dir = detect_sls_dir(sls_dir)

    report = RegisterReport(appid, "register")
    state = _read_acf_state(steam_root, appid)
    if not state:
        raise RegisterError(
            "库里找不到 appmanifest_{}.acf——游戏文件不存在，请用完整安装".format(appid))

    name = str(state.get("name") or "")
    installdir = str(state.get("installdir") or "")
    report.steps.append("游戏：{}（{}）".format(name or "(未命名)", installdir))

    # 1) 库登记（libraryfolders.vdf，幂等）；授权由 auto-apps.lua 自动处理
    try:
        # ACF 在哪个库就登记到哪个库
        lib = None
        for cand in libraries.list_libraries(steam_root):
            if (cand.path / "steamapps" / ("appmanifest_{}.acf".format(appid))).is_file():
                lib = cand
                break
        if lib is not None:
            libraries.ensure_app_in_library(steam_root, appid,
                                            lib_index=lib.index,
                                            lib_path=lib.path)
            report.steps.append("libraryfolders.vdf：已登记（库 [{}]）".format(lib.index))
        else:
            report.warnings.append("未找到 ACF 所在库，跳过库登记")
    except Exception as exc:
        report.warnings.append("库登记写入失败：{}".format(exc))

    # 2) 版本锁（以 ACF gid 为准）
    if pin:
        from .library import list_acf_depots
        depots_gids = list_acf_depots(steam_root, appid)
        if depots_gids:
            try:
                changed, written = sls_config.add_manifest_ids(sls_dir, depots_gids)
                report.locked_depots = dict(depots_gids)
                report.steps.append("ManifestIds：{}（{}）".format(
                    "已写入 " + ", ".join(written) if changed else "已是最新",
                    "锁 ACF 版本"))
            except Exception as exc:
                report.warnings.append(
                    "版本锁写入失败（{}）——Steam 可能提示更新，"
                    "DroidDeck 下更新无法完成，请解决 SLS 后重新固定".format(exc))
            # 3) 清残留 manifest（解除固定期间 Steam 拉的新版缓存）
            try:
                report.removed_stale = clean_stale_manifests(
                    steam_root, appid, depots_gids, progress=report.steps.append)
                if report.removed_stale:
                    report.steps.append(
                        "已清理 {} 个非当前版本的残留 manifest".format(
                            len(report.removed_stale)))
            except Exception as exc:
                report.warnings.append("残留 manifest 清理失败：{}".format(exc))

    report.steps.append("完成。请重启 Steam 生效。")
    report.applied = True
    return report


def pin_manifests(appid, steam_root=None, sls_dir=None, progress=None):
    """固定版本：写 ManifestIds（ACF gid）+ 清残留 manifest。幂等。"""
    appid = str(appid)
    steam_root = detect_steam_root(steam_root)
    if steam_root is None:
        raise RegisterError("找不到 Steam 根目录")
    sls_dir = detect_sls_dir(sls_dir)

    report = RegisterReport(appid, "pin")
    from .library import list_acf_depots
    depots_gids = list_acf_depots(steam_root, appid)
    if not depots_gids:
        raise RegisterError("ACF 里没有 InstalledDepots（未安装或 ACF 损坏）")

    try:
        changed, written = sls_config.add_manifest_ids(sls_dir, depots_gids)
        report.locked_depots = dict(depots_gids)
        report.steps.append("ManifestIds：{}".format(
            "已写入 " + ", ".join(written) if changed else "已是当前版本，跳过"))
    except Exception as exc:
        raise RegisterError(
            "版本锁写入失败（{}）——请确认 SLS 已安装".format(exc))

    try:
        report.removed_stale = clean_stale_manifests(
            steam_root, appid, depots_gids, progress=report.steps.append)
        if report.removed_stale:
            report.steps.append("已清理 {} 个残留 manifest".format(
                len(report.removed_stale)))
    except Exception as exc:
        report.warnings.append("残留清理失败：{}".format(exc))

    report.steps.append("固定完成。请重启 Steam 生效。")
    report.applied = True
    return report


def unpin_manifests(appid, steam_root=None, sls_dir=None):
    """解除版本固定：移除该 appid 全部 depot 的 ManifestIds 锁。幂等。"""
    appid = str(appid)
    sls_dir = detect_sls_dir(sls_dir)
    report = RegisterReport(appid, "unpin")

    try:
        from .library import list_acf_depots
        steam_root = detect_steam_root(steam_root)
        depots = list_acf_depots(steam_root, appid) if steam_root else {}
        if not depots:
            report.steps.append("ACF 里没有 depot，无可解除的锁")
            report.applied = True
            return report
        removed = sls_config.remove_manifest_ids(sls_dir, list(depots))
        report.steps.append("已解除 {} 个 depot 的版本锁".format(len(depots)))
        if not removed:
            report.steps.append("（原本就没有锁）")
    except Exception as exc:
        raise RegisterError("解除失败：{}".format(exc))

    report.steps.append(
        "注意：Steam 可能重新提示更新（DroidDeck 下更新无法完成）。"
        "若更新失败，重新「固定版本」即可恢复。")
    report.steps.append("请重启 Steam 生效。")
    report.applied = True
    return report
