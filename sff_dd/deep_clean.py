# -*- coding: utf-8 -*-
"""彻底清理（Phase 9）：把 M0 手工清污脚本固化成通用功能。

背景见 ``docs/手工验证记录.md`` §8：

  * Steam 自带卸载**只删 ACF / manifest 列出的文件**，32 位 depot 残留与
    本地补丁文件原地留下，于是「卸载 → 重装」永远回到同一个坏状态；
  * ``<Steam>/depotcache``、``<Steam>/config/depotcache``、
    ``<Steam>/steamapps/depotcache`` 三处**互相独立、不是符号链接**，
    只清其一等于没清，旧 gid 的同名 manifest 会让 Steam 认为「已是最新」，
    表现为「更新一直不消失 / 每次从 1/4 重来」。

清理项（对照 §8.3）：

  1. ``<lib>/steamapps/common/<installdir>/``               游戏文件（整目录）
  2. ``<lib>/steamapps/appmanifest_<appid>.acf*``           ACF 与 ``.bak``/``.bak2``
  3. ``<Steam>/{depotcache,config/depotcache,steamapps/depotcache}/<depot>_*.manifest``
  4. ``<Steam>/appcache/librarycache/<appid>``              Steam 元数据缓存（会自建）
  5. ``<lib>/steamapps/compatdata/<appid>``                 Proton 前缀
  6. ``<lib>/steamapps/shadercache/<appid>``                着色器缓存
  7. ``<lib>/steamapps/downloading/<appid>``                Steam 下载暂存
  8. ``<sls>/config.yaml``：``ManifestIds`` 的 ``<depot>``（版本锁）
  9. ``<Steam>/config/libraryfolders.vdf``：``apps."<appid>"``
 10. ``<work>/<appid>/``                                    下载 / 暂存目录

安全边界：

  * 只接受 GUI 里明确选中的行（或按 ACF 扫出的 appid），
    不提供「扫整个库随便删」的入口；
  * ``dry_run=True`` 时只出清单，GUI 必须先展示再确认；
  * 删除失败逐条记录，不静默吞掉；
  * **不改** ``config.vdf`` 的 depot key —— 保留无害，误删会影响共用 depot。
"""

import json
import os
import shutil
import stat
from pathlib import Path

from . import library, libraries, sls_config
from .installer import _steam_pid, detect_sls_dir, detect_steam_root

__all__ = [
    "DeepCleanError",
    "DeepCleanReport",
    "default_work_dir",
    "collect_depots",
    "list_targets",
    "clean_one",
    "clean_many",
]

# 三处 depotcache 相对 Steam 根的路径（实测互不链接，必须全清）
DEPOTCACHE_RELATIVE = (
    ("depotcache",),
    ("config", "depotcache"),
    ("steamapps", "depotcache"),
)


class DeepCleanError(RuntimeError):
    """彻底清理前置条件不满足或执行失败。"""


def default_work_dir():
    """工作目录（与 GUI / pipeline 一致）。"""
    return Path.home() / ".sff-dd-work"


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------
class DeepCleanReport:
    """单个 appid 的清理结果；``applied=False`` 时是预演计划。"""

    def __init__(self, appid, applied=False):
        self.appid = str(appid)
        self.applied = applied
        self.name = ""
        self.depots = []
        self.removed = []
        self.absent = []
        self.failed = []
        self.sls_changes = []
        self.vdf_changes = []
        self.notes = []
        self.warnings = []

    @property
    def ok(self):
        return not self.failed

    @property
    def changed(self):
        return bool(self.removed or self.sls_changes or self.vdf_changes)

    def describe(self):
        verb = "已删除" if self.applied else "将删除"
        head = "===== 彻底清理 {}".format(self.appid)
        if self.name:
            head += "（{}）".format(self.name)
        lines = [head + " ====="]

        if self.depots:
            lines.append("涉及 depot：{}".format(", ".join(self.depots)))
        for path in self.removed:
            lines.append("  {} {}".format(verb, path))
        for path in self.absent:
            lines.append("  [不存在] {}".format(path))
        for path, err in self.failed:
            lines.append("  [失败] {}：{}".format(path, err))
        for note in self.notes:
            lines.append("  [保留] " + note)
        lines.extend("  " + text for text in self.sls_changes)
        lines.extend("  " + text for text in self.vdf_changes)
        for warning in self.warnings:
            lines.append("  [警告] " + warning)

        if not self.changed and not self.failed:
            lines.append("  （没有找到任何残留）")
        if not self.applied:
            lines.append("（预演：以上仅为计划，未改动任何文件）")
        return lines


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _rmtree(path):
    """删除目录树；Windows 上只读文件先改权限再重试。"""
    def _onerror(func, target, exc_info):  # noqa: ANN001
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            raise

    shutil.rmtree(str(path), onerror=_onerror)


def _remove(path, report, dry_run, note_absent=False):
    """删除文件或目录；返回是否命中（不存在且未注明时静默跳过）。"""
    target = Path(path)
    exists = target.exists() or target.is_symlink()
    if not exists:
        if note_absent:
            report.absent.append(str(target))
        return False

    if dry_run:
        report.removed.append(str(target))
        return True

    try:
        if target.is_dir() and not target.is_symlink():
            _rmtree(target)
        else:
            target.unlink()
        report.removed.append(str(target))
        return True
    except OSError as exc:
        report.failed.append((str(target), str(exc)))
        return False


def _load_work_meta(work_dir, appid):
    """读取 ``<work>/<appid>/stage/depots.json``；读不到返回 ``{}``。"""
    path = Path(work_dir) / str(appid) / "stage" / "depots.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def collect_depots(appid, steam_root, work_dir=None):
    """汇总该 appid 涉及的 depot id。

    顺序：ACF 的 ``InstalledDepots`` -> ``work/stage/depots.json`` 的键。
    两边都没有时返回空列表（调用方需告警：无法定位 depotcache 的 manifest）。
    """
    appid = str(appid)
    work_dir = Path(work_dir) if work_dir is not None else default_work_dir()
    depots = []

    def _add(items):
        for item in items or ():
            text = str(item)
            if text.isdigit() and text not in depots:
                depots.append(text)

    info = library.describe(appid, steam_root)
    _add(info.get("depots"))
    _add((_load_work_meta(work_dir, appid).get("depots") or {}).keys())
    return depots


def list_targets(steam_root):
    """扫描所有库的 ACF，返回可彻底清理的 appid 列表（仅供测试 / CLI 批量场景）。

    GUI 刻意不提供「清理全部」入口——误删全部游戏文件代价过高。
    """
    return [item["appid"] for item in library.list_all_installed(steam_root, None)]


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def clean_one(appid, steam_root=None, sls_dir=None, work_dir=None,
              dry_run=True, make_backup=True, remove_compatdata=False):
    """彻底清理一个 appid 的全部痕迹。

    :param dry_run: 默认 True，只出清单。
    :param remove_compatdata: 是否删除 ``compatdata/<appid>``（Proton 前缀）。
        **默认 False**——游戏存档通常在
        ``pfx/drive_c/users/steamuser/AppData/...`` 里，删了不可恢复；
        确实要连前缀一起清时才显式传 True。
    :return: :class:`DeepCleanReport`
    """
    appid = str(appid)
    if not appid.isdigit():
        raise DeepCleanError("appid 必须是数字：{!r}".format(appid))

    root = detect_steam_root(steam_root)
    if root is None or not Path(root).is_dir():
        raise DeepCleanError("找不到 Steam 目录，请用 steam_root 指定")
    root = Path(root)

    sls_dir = detect_sls_dir(sls_dir)
    work_dir = Path(work_dir) if work_dir is not None else default_work_dir()

    report = DeepCleanReport(appid, applied=not dry_run)

    # Steam 在运行时写回 ACF / libraryfolders / config.yaml，会覆盖我们的改动，
    # 也可能触发无效的校验流程，所以先提醒（不阻止，由调用方决定）。
    pid = _steam_pid(root)
    if pid:
        report.warnings.append(
            "Steam 正在运行（pid={}）：建议先完全退出 Steam 再清理，"
            "否则改动可能被回写、或触发无效校验".format(pid))

    info = library.describe(appid, root)
    report.name = info.get("name") or ""

    work_meta = _load_work_meta(work_dir, appid)
    installdir = info.get("installdir") or work_meta.get("installdir") or ""

    depots = collect_depots(appid, root, work_dir)
    report.depots = depots
    if not depots:
        report.warnings.append(
            "无法确定 depot 列表（无 ACF 且无 work/stage/depots.json），"
            "depotcache 里的 manifest 未清理")

    # 1/2/5/6/7：逐库处理（多库场景，含 SD 卡）
    for lib in libraries.list_libraries(root):
        if not lib.exists:
            continue
        steamapps = Path(lib.path) / "steamapps"
        if installdir:
            _remove(steamapps / "common" / installdir, report, dry_run,
                    note_absent=True)
        for acf in sorted(steamapps.glob(
                "appmanifest_{}.acf*".format(appid))):
            _remove(acf, report, dry_run)
        _remove(steamapps / "downloading" / appid, report, dry_run)
        compatdata = steamapps / "compatdata" / appid
        if remove_compatdata:
            _remove(compatdata, report, dry_run)
        elif compatdata.is_dir():
            report.notes.append(
                "Proton 前缀（内含游戏存档）：{}".format(compatdata))
        _remove(steamapps / "shadercache" / appid, report, dry_run)

    # 3：三处 depotcache（互相独立，必须全清）
    for parts in DEPOTCACHE_RELATIVE:
        base = root.joinpath(*parts)
        if not base.is_dir():
            continue
        for depot in depots:
            for manifest in sorted(base.glob("{}_*.manifest".format(depot))):
                _remove(manifest, report, dry_run)

    # 4：Steam 元数据缓存（Steam 会自建，删掉可逼它重新读库）
    _remove(root / "appcache" / "librarycache" / appid, report, dry_run)

    # 8：SLS config.yaml 的 ManifestIds 版本锁（AdditionalApps 由 auto-apps.lua 接管，不写）
    if sls_dir and Path(sls_dir).is_dir() and depots:
        locked = sls_config.list_manifest_ids(sls_dir)
        hits = [depot for depot in depots if depot in locked]
        if hits:
            if dry_run:
                report.sls_changes.append(
                    "将移除 ManifestIds：{}".format(", ".join(hits)))
            elif sls_config.remove_manifest_ids(
                    sls_dir, hits, make_backup=make_backup):
                report.sls_changes.append(
                    "已移除 ManifestIds：{}".format(", ".join(hits)))

    # 8b：AppTokens（lua addtoken 写入的 access token）
    if sls_dir and Path(sls_dir).is_dir():
        tokens = sls_config.list_app_tokens(sls_dir)
        if appid in tokens:
            if dry_run:
                report.sls_changes.append("将移除 AppTokens：{}".format(appid))
            elif sls_config.remove_app_tokens(
                    sls_dir, [appid], make_backup=make_backup):
                report.sls_changes.append("已移除 AppTokens：{}".format(appid))

    # 9：libraryfolders.vdf（否则留「幽灵条目」；steamapps/ 与 config/ 两处都查）
    all_libs = libraries.list_libraries(root)
    hits = libraries.find_app_libraries_in_files(root, appid)
    containing = sorted({index for index, _path in hits})
    if containing:
        if dry_run:
            report.vdf_changes.append(
                "将从 libraryfolders.vdf 移除登记：库 {}".format(
                    ", ".join(containing)))
        else:
            for index in containing:
                target = next(
                    (lib for lib in all_libs if lib.index == index), None)
                if libraries.remove_app_from_library(
                        root, appid, lib_index=index,
                        lib_path=target.path if target is not None else None,
                        make_backup=make_backup):
                    report.vdf_changes.append(
                        "已从 libraryfolders.vdf 移除登记：库 {}".format(index))

    # 10：下载 / 暂存目录
    _remove(work_dir / appid, report, dry_run)

    return report


def clean_many(appids, steam_root=None, sls_dir=None, work_dir=None,
               dry_run=True, make_backup=True, remove_compatdata=False):
    """批量彻底清理；单个 appid 前置失败不会中断其余。

    :return: :class:`DeepCleanReport` 列表（顺序与 ``appids`` 一致）
    """
    reports = []
    for appid in appids:
        try:
            reports.append(clean_one(
                appid, steam_root=steam_root, sls_dir=sls_dir,
                work_dir=work_dir, dry_run=dry_run, make_backup=make_backup,
                remove_compatdata=remove_compatdata))
        except DeepCleanError as exc:
            broken = DeepCleanReport(appid, applied=not dry_run)
            broken.failed.append(("(前置检查)", str(exc)))
            reports.append(broken)
    return reports
