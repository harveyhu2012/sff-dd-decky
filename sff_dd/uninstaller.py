# -*- coding: utf-8 -*-
"""卸载（Phase 6.5）：移除 ACF 与库登记，**不动游戏文件**。

背景（2026-12-18 修订）：授权已由 slssteam 的 ``auto-apps.lua`` 在启动时
自动扫 ``appmanifest_*.acf`` 注入内存，因此卸载必须删掉 ACF；否则重启
Steam 后 auto-apps 会再次扫到它并把游戏重新自动解锁。

边界（docs/半移植方案.md §2.1、§6.5、§8 硬边界第 7 条）：

  * ✅ 删除所有库里的 ``appmanifest_<appid>.acf``
  * ✅ 删除 ``libraryfolders.vdf`` 里 ``apps.<appid>``（否则留「幽灵条目」）
  * ✅ 删除 ``config.yaml`` 的 ``ManifestIds`` 中该游戏的 depot 锁
  * ✅ ``<lib>/steamapps/common/<installdir>/`` 若存在且**为空** -> ``rmdir``
  * ⛔ 不删游戏文件（用户可能有存档 / mod）
  * ⛔ 不清 depotcache、不改 ``config.vdf``、不删 depot key
  * ⛔ 不 kill / 不 exec Steam

非空残留目录会记录路径并告警——空残留会阻断下次安装，非空残留需用户自行处理。
"""

from pathlib import Path

from . import library, libraries, sls_config
from .installer import detect_sls_dir, detect_steam_root

__all__ = ["UninstallerError", "UninstallReport", "uninstall"]


class UninstallerError(RuntimeError):
    """卸载前置条件不满足或执行失败。"""


class UninstallReport:
    def __init__(self, appid, applied=False):
        self.appid = str(appid)
        self.applied = applied
        self.info = None
        self.removed_acfs = []
        self.removed_locks = []
        self.removed_from_libs = []
        self.removed_dir = None
        self.residual_paths = []
        self.warnings = []

    def describe(self):
        verb = "已" if self.applied else "将"
        lines = ["AppID: {}".format(self.appid)]
        if self.info:
            lines.append("游戏: {}".format(self.info.get("name") or "(未知)"))
            lines.append("目录: {}".format(self.info.get("game_dir") or "(未找到)"))

        if self.removed_acfs:
            lines.append("{}删除 ACF：{}".format(verb, ", ".join(self.removed_acfs)))
        else:
            lines.append("未找到 appmanifest_{}.acf，未删除".format(self.appid))

        if self.removed_locks:
            lines.append("{}从 config.yaml 的 ManifestIds 移除 {} 个 depot 锁：{}".format(
                verb, len(self.removed_locks), ", ".join(self.removed_locks)))

        if self.removed_from_libs:
            lines.append("{}从 libraryfolders.vdf 移除登记：库 {}".format(
                verb, ", ".join(self.removed_from_libs)))

        if self.removed_dir:
            lines.append("{}删除空目录 {}".format(verb, self.removed_dir))
        for path in self.residual_paths:
            lines.append("残留目录（未删除）：{}".format(path))
        for warning in self.warnings:
            lines.append("警告：" + warning)

        lines.append("游戏文件、depotcache、depot key 均未改动；"
                     "重启 Steam 后该游戏会从库中消失。")
        return lines


def uninstall(appid, steam_root=None, sls_dir=None, dry_run=True,
              make_backup=True):
    """卸载：删除 ACF、库登记与版本锁，保留游戏文件。

    :param dry_run: 默认 True，只规划不写盘。
    :return: :class:`UninstallReport`
    """
    appid = str(appid)

    steam_root = detect_steam_root(steam_root)
    if steam_root is None or not Path(steam_root).is_dir():
        raise UninstallerError("找不到 Steam 目录，请用 steam_root 指定")
    sls_dir = detect_sls_dir(sls_dir)

    report = UninstallReport(appid, applied=not dry_run)
    report.info = library.describe(appid, steam_root)

    # 1) 删除 ACF：auto-apps.lua 靠扫 ACF 自动解锁，ACF 在库中游戏就会重新出现
    for lib in libraries.list_libraries(steam_root):
        if not lib.exists:
            continue
        acf = Path(lib.path) / "steamapps" / ("appmanifest_{}.acf".format(appid))
        if not acf.is_file():
            continue
        if dry_run:
            report.removed_acfs.append(str(acf))
        else:
            try:
                acf.unlink()
                report.removed_acfs.append(str(acf))
            except OSError as exc:
                report.warnings.append(
                    "删除 ACF 失败 {}：{}".format(acf, exc))

    # 2) ManifestIds（否则 SLS 仍会把 depot 锁在旧 gid）
    depot_ids = (report.info or {}).get("depots") or []
    if depot_ids and sls_dir and Path(sls_dir).is_dir():
        locked = sls_config.list_manifest_ids(sls_dir)
        hits = [depot for depot in depot_ids if depot in locked]
        if hits:
            if dry_run:
                report.removed_locks = list(hits)
            else:
                try:
                    if sls_config.remove_manifest_ids(
                            sls_dir, hits, make_backup=make_backup):
                        report.removed_locks = list(hits)
                except Exception as exc:
                    report.warnings.append("ManifestIds 移除失败：{}".format(exc))
    elif depot_ids:
        report.warnings.append(
            "找不到 SLS 配置目录，跳过 ManifestIds 清理：{}".format(sls_dir))

    # 3) 库登记：只处理确实登记了该 appid 的库，避免改动无关库
    libs = libraries.list_libraries(steam_root)
    containing = libraries.find_app_libraries(libs, appid)
    if dry_run:
        report.removed_from_libs = list(containing)
    else:
        for index in containing:
            target = next((lib for lib in libs if lib.index == index), None)
            changed = libraries.remove_app_from_library(
                steam_root, appid, lib_index=index,
                lib_path=target.path if target is not None else None,
                make_backup=make_backup)
            if changed:
                report.removed_from_libs.append(index)

    # 4) 空目录 rmdir（非空只记录）
    game_dir = (report.info or {}).get("game_dir")
    if game_dir:
        path = Path(game_dir)
        if path.is_dir():
            try:
                is_empty = not any(path.iterdir())
            except OSError:
                is_empty = False
            if is_empty:
                if dry_run:
                    report.removed_dir = str(path)
                else:
                    try:
                        path.rmdir()
                        report.removed_dir = str(path)
                    except OSError as exc:
                        report.warnings.append(
                            "无法删除空目录 {}：{}".format(path, exc))
            else:
                report.residual_paths.append(str(path))
                report.warnings.append(
                    "目录非空，未删除（可能含存档 / mod）：{}".format(path))

    return report
