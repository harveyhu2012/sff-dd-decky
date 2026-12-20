# -*- coding: utf-8 -*-
"""ACF（``appmanifest_<appid>.acf``）生成与校验（Phase 4）。

规范来源：docs/半移植方案.md §5.2、§5.2.1、§3.4.1。

硬性规则（不是可选项）：
  1. ``InstalledDepots`` 只列**实际落盘**的 depot，且 ``manifest``（gid）
     必须与 ``depotcache/<depot>_<gid>.manifest`` 的文件名一致，否则 Steam 判损坏。
  2. ``SharedDepots`` 段的 value 是**父 appid 字符串**（纯标量），
     与 ``InstalledDepots`` 的 ``{ manifest, size }`` 子块格式完全不同，不能写错。
  3. 无共享 depot 时**不写**空的 ``SharedDepots`` 段。
  4. ``buildid`` 与 ``TargetBuildID`` **恒写 ``"0"``**，不采用 AppInfo 返回值。
  5. ``SizeOnDisk`` / ``BytesToDownload`` / ``BytesDownloaded`` = 实际字节数。
  6. ``StateFlags`` = ``4``（Fully Installed）。

输出与 M0 手工验证的基准格式保持一致（见 docs/手工验证记录.md 第七节）。
"""

from pathlib import Path

from . import vdf

__all__ = [
    "AcfError",
    "acf_path",
    "build_acf",
    "write_acf",
    "validate_acf",
]


class AcfError(ValueError):
    """ACF 构造参数非法。"""


def acf_path(steamapps, appid):
    """返回 ``<steamapps>/appmanifest_<appid>.acf`` 路径。"""
    return Path(steamapps) / "appmanifest_{}.acf".format(appid)


def _check_installdir(installdir):
    if not installdir:
        raise AcfError("installdir 不能为空")
    bad = ("/", "\\", "..")
    if any(b in installdir for b in bad):
        raise AcfError("installdir 必须是单层目录名，得到 {!r}".format(installdir))


def _norm_depots(depots):
    """把输入归一化为 ``[{depot_id, gid, size}]``，并做基本校验。"""
    result = []
    for item in depots:
        if not isinstance(item, dict):
            raise AcfError("depot 项必须是 dict，得到 {!r}".format(item))
        depot_id = str(item.get("depot_id", "")).strip()
        gid = str(item.get("gid", "")).strip()
        if not depot_id.isdigit():
            raise AcfError("depot_id 必须是数字串，得到 {!r}".format(depot_id))
        if not gid.isdigit():
            raise AcfError("depot {} 的 gid 必须是数字串，得到 {!r}".format(depot_id, gid))
        try:
            size = int(item.get("size") or 0)
        except (TypeError, ValueError):
            raise AcfError("depot {} 的 size 非法：{!r}".format(depot_id, item.get("size")))
        result.append({"depot_id": depot_id, "gid": gid, "size": size})
    if not result:
        raise AcfError("InstalledDepots 不能为空（空的 ACF 会导致 Steam 装 0 个 depot）")
    return result


def build_acf(appid, name, installdir, depots, shared=None,
              size_on_disk=None, buildid="0"):
    """生成 ACF 文本。

    :param appid: 游戏 appid（数字串或 int）。
    :param name: 游戏名，写入 ``AppState.name``。
    :param installdir: 安装目录名（单层，对应 ``steamapps/common/<installdir>/``）。
    :param depots: 实际落盘的 depot 列表，每项 ``{"depot_id","gid","size"}``。
    :param shared: 共享 depot 映射 ``{depot_id: parent_appid}``；无则传 None/{}。
    :param size_on_disk: 整游戏字节数；缺省取各 depot size 之和。
    :param buildid: 恒为 ``"0"``（保留参数仅用于测试）。
    :return: ACF 文本。
    """
    appid = str(appid).strip()
    if not appid.isdigit():
        raise AcfError("appid 必须是数字串，得到 {!r}".format(appid))
    _check_installdir(installdir)

    norm = _norm_depots(depots)
    shared = dict(shared or {})

    for depot_id, parent in shared.items():
        if not str(depot_id).isdigit():
            raise AcfError("SharedDepots 的 depot 键必须是数字串，得到 {!r}".format(depot_id))
        # 父 appid 允许为空串（depotfromapp 缺失时），其余必须是数字
        if parent not in ("", None) and not str(parent).isdigit():
            raise AcfError("depot {} 的父 appid 必须是数字串，得到 {!r}".format(depot_id, parent))

    if size_on_disk is None:
        size_on_disk = sum(d["size"] for d in norm)
    size_on_disk = int(size_on_disk)

    lines = ['"AppState"', "{"]
    lines.append('\t"appid"\t\t"{}"'.format(appid))
    lines.append('\t"Universe"\t\t"1"')
    lines.append('\t"name"\t\t{}'.format(vdf.quote(name)))
    lines.append('\t"StateFlags"\t\t"4"')
    lines.append('\t"installdir"\t\t{}'.format(vdf.quote(installdir)))
    lines.append('\t"SizeOnDisk"\t\t"{}"'.format(size_on_disk))
    lines.append('\t"buildid"\t\t"{}"'.format(buildid))
    lines.append('\t"TargetBuildID"\t\t"{}"'.format(buildid))
    lines.append('\t"BytesToDownload"\t\t"{}"'.format(size_on_disk))
    lines.append('\t"BytesDownloaded"\t\t"{}"'.format(size_on_disk))

    lines.append('\t"InstalledDepots"')
    lines.append("\t{")
    for d in norm:
        lines.append('\t\t"{}"'.format(d["depot_id"]))
        lines.append("\t\t{")
        lines.append('\t\t\t"manifest"\t\t"{}"'.format(d["gid"]))
        lines.append('\t\t\t"size"\t\t"{}"'.format(d["size"]))
        lines.append("\t\t}")
    lines.append("\t}")

    # 只有确实存在共享 depot 时才输出该段
    if shared:
        lines.append('\t"SharedDepots"')
        lines.append("\t{")
        for depot_id, parent in shared.items():
            lines.append('\t\t"{}"\t\t"{}"'.format(depot_id, parent if parent is not None else ""))
        lines.append("\t}")

    lines.append('\t"UserConfig"')
    lines.append("\t{")
    lines.append('\t\t"language"\t\t"english"')
    lines.append("\t}")
    lines.append('\t"MountedConfig"')
    lines.append("\t{")
    lines.append('\t\t"language"\t\t"english"')
    lines.append("\t}")

    lines.append("}")
    return "\n".join(lines) + "\n"


def write_acf(steamapps, appid, name, installdir, depots, shared=None,
              size_on_disk=None, buildid="0", make_backup=True):
    """生成并原子写入 ACF，返回写入路径。

    写前备份同目录 ``.bak``（若已存在）。
    """
    text = build_acf(appid, name, installdir, depots, shared=shared,
                     size_on_disk=size_on_disk, buildid=buildid)
    path = acf_path(steamapps, appid)
    if make_backup:
        vdf.backup(path)
    vdf.write_text_atomic(path, text)
    return path


def validate_acf(path, appid, depots=(), shared=None):
    """回读校验 ACF 是否与期望一致。

    :return: ``(ok: bool, errors: list[str])``
    """
    errors = []
    try:
        data = vdf.load(path)
    except Exception as exc:
        return False, ["无法解析 ACF: {}".format(exc)]

    state = data.get("AppState")
    if not isinstance(state, dict):
        return False, ["缺少 AppState 根节点"]

    if str(state.get("appid", "")) != str(appid):
        errors.append("appid 不符：{!r} != {!r}".format(state.get("appid"), appid))
    if str(state.get("StateFlags", "")) != "4":
        errors.append("StateFlags 应为 4，实际 {!r}".format(state.get("StateFlags")))

    # buildid 允许为真实值（0 表示未知），但必须是数字串且与 TargetBuildID 一致
    buildid = str(state.get("buildid", ""))
    target_buildid = str(state.get("TargetBuildID", ""))
    if not buildid.isdigit():
        errors.append("buildid 应为数字串，实际 {!r}".format(buildid))
    if buildid != target_buildid:
        errors.append("buildid 与 TargetBuildID 不一致：{} != {}".format(
            buildid, target_buildid))

    installed = state.get("InstalledDepots")
    if not isinstance(installed, dict):
        errors.append("缺少 InstalledDepots 段")
        installed = {}

    expected = {str(d["depot_id"]): d for d in _safe_norm(depots)}
    for depot_id, d in expected.items():
        if depot_id not in installed:
            errors.append("InstalledDepots 缺少 depot {}".format(depot_id))
            continue
        got = installed[depot_id]
        if not isinstance(got, dict):
            errors.append("depot {} 的 InstalledDepots 项不是子块".format(depot_id))
            continue
        if str(got.get("manifest", "")) != str(d["gid"]):
            errors.append("depot {} 的 manifest {} != 期望 {}".format(
                depot_id, got.get("manifest"), d["gid"]))

    for depot_id in installed:
        if depot_id not in expected:
            errors.append("InstalledDepots 含有未预期的 depot {}".format(depot_id))

    got_shared = state.get("SharedDepots")
    want_shared = dict(shared or {})
    if want_shared:
        if not isinstance(got_shared, dict):
            errors.append("缺少 SharedDepots 段")
        else:
            for depot_id, parent in want_shared.items():
                if str(got_shared.get(str(depot_id), "")) != str(parent or ""):
                    errors.append("SharedDepots {} 期望 {!r} 实际 {!r}".format(
                        depot_id, parent or "", got_shared.get(str(depot_id))))
    elif isinstance(got_shared, dict) and got_shared:
        errors.append("不应出现非空的 SharedDepots 段")

    return (not errors), errors


def _safe_norm(depots):
    """validate 用的宽松归一化：跳过非法项而不是抛错。"""
    result = []
    for item in depots:
        try:
            result.append({
                "depot_id": str(item.get("depot_id", "")).strip(),
                "gid": str(item.get("gid", "")).strip(),
                "size": int(item.get("size") or 0),
            })
        except Exception:
            continue
    return result
