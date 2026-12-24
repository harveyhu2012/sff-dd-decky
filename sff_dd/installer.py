# -*- coding: utf-8 -*-
"""落盘编排（Phase 6）：文件 + ACF + ManifestIds 版本锁 + 库登记 + depotcache。

规范见 docs/半移植方案.md §5、§6 的 Phase 6。

注（2026-12-18 修订）：``AdditionalApps`` 已由 slssteam 的 ``auto-apps.lua``
在启动时自动扫描 ACF 注入内存，本流程不再写该块；``ManifestIds`` 版本锁
仍必须写入（否则 Steam 会按最新 gid 判断需要更新，更新又会报错）。

流程（对应 6.1-6.11）：
  1. 探测 ``STEAM_ROOT`` / ``SLSSTEAM_CONFIG_DIR``
  2. 枚举所有库，按 §5.5.2 选库
  3. 读 ``depots.json`` 的 ``installdir`` 与 ``size_on_disk``
  4. 预检目标目录（已存在且非空 -> 必须 ``force=True``）
  5. 复制文件到 ``<lib>/steamapps/common/<installdir>/``
  6. 生成 ACF（``InstalledDepots`` 带 gid、``SharedDepots``、``buildid="0"``）
  7. 写 ``config.yaml`` 的 ``ManifestIds``（版本锁）与 ``AppTokens``（lua token）
     并为 ``public_only`` 游戏补最小 stats schema
  8. 写 ``libraryfolders.vdf`` 的 ``apps``
  9. depotcache **只写已存在的目录**，不创建
 10. 统计字节并与 ``cb_disk_original`` 比对
 11. 返回落盘清单

**默认 ``dry_run=True``**：只做只读探测与规划，不写任何文件。
真正的写入必须显式 ``dry_run=False``。

本模块不做任何 Steam 生命周期控制（不 kill、不 exec），只在完成后提示重启。
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

from . import (acf_gen, chunk_dl as _chunk_dl, libraries,
               manifest as _manifest_mod, sls_config, stats_schema, vdf_keys)

__all__ = [
    "InstallerError",
    "InstallPlan",
    "InstallReport",
    "detect_steam_root",
    "detect_sls_dir",
    "dir_size",
    "plan_install",
    "install",
]


class InstallerError(RuntimeError):
    """落盘前置条件不满足或执行失败。"""


class InstallPlan:
    """一次安装的完整规划（只读阶段的产物）。"""

    def __init__(self, appid, name, installdir, library, depots, shared,
                 size_on_disk, source_dir, target_dir, manifests_dir,
                 steam_root, sls_dir, force=False, warnings=None,
                 buildid="0", keys=None, allowed_files=None,
                 tokens=None, needs_stats_schema=False):
        self.appid = appid
        self.name = name
        self.installdir = installdir
        self.library = library
        self.depots = depots              # [{depot_id, gid, size}]
        self.shared = shared              # {depot_id: parent_appid}
        self.size_on_disk = size_on_disk
        self.source_dir = Path(source_dir)
        self.target_dir = Path(target_dir)
        self.manifests_dir = Path(manifests_dir) if manifests_dir else None
        self.steam_root = Path(steam_root)
        self.sls_dir = Path(sls_dir)
        self.force = force
        self.warnings = list(warnings or [])
        self.buildid = str(buildid or "0")
        self.keys = dict(keys or {})
        # lua 的 addtoken：{appid: token}，安装时写入 SLS config.yaml 的 AppTokens
        self.tokens = {str(k): str(v) for k, v in (tokens or {}).items()
                       if str(k).isdigit() and str(v).isdigit()}
        # public_only 游戏：补最小 UserGameStatsSchema_<appid>.bin（仅不存在时）
        self.needs_stats_schema = bool(needs_stats_schema)
        # 本 plan manifest 文件清单（相对路径集合）；None = 无法获得，不过滤
        self.allowed_files = set(allowed_files) if allowed_files else None

    def describe(self):
        """返回人类可读的计划行（供 CLI/GUI 展示）。"""
        lines = [
            "AppID      : {}  ({})".format(self.appid, self.name),
            "installdir : {}".format(self.installdir),
            "buildid    : {}（0 表示未知）".format(self.buildid),
            "目标库     : [{}] {}".format(self.library.index, self.library.path),
            "源目录     : {}".format(self.source_dir),
            "目标目录   : {}".format(self.target_dir),
            "安装后字节 : {}".format(self.size_on_disk),
            "InstalledDepots:",
        ]
        for d in self.depots:
            lines.append("  {} gid={} size={}".format(
                d["depot_id"], d["gid"], d["size"]))
        if self.shared:
            lines.append("SharedDepots: {}".format(self.shared))
        if self.warnings:
            lines.append("警告:")
            for w in self.warnings:
                lines.append("  - " + w)
        return lines


class InstallReport:
    """安装执行结果。"""

    def __init__(self, plan, applied):
        self.plan = plan
        self.applied = applied
        self.steps = []
        self.warnings = list(plan.warnings)
        self.acf_path = None
        self.depotcache_dirs = []
        self.copied_files = 0
        self.final_bytes = 0
        self.app_tokens_written = []
        self.stats_schema_path = None

    def describe(self):
        lines = list(self.steps)
        if not self.applied:
            lines.append("[dry-run] 未写入任何文件；确认后请以 dry_run=False 重新执行")
        elif self.warnings:
            lines.append("警告:")
            for w in self.warnings:
                lines.append("  - " + w)
        lines.append("")
        lines.append("安装完成。请完全退出 Steam 后重新启动，方可生效。")
        return lines


# ---------------------------------------------------------------------------
# 路径探测
# ---------------------------------------------------------------------------
def detect_steam_root(explicit=None):
    """探测 Steam 根目录；找不到返回 ``None``。

    除 Linux 路径外，也探测 Windows 常见安装位置（便于本机回归验证）。
    """
    if explicit:
        return Path(explicit).expanduser()
    home = Path.home()
    candidates = [
        home / ".local" / "share" / "Steam",
        home / ".steam" / "steam",
        home / "Steam",
    ]
    for env in ("ProgramFiles(x86)", "ProgramFiles"):
        base = os.environ.get(env)
        if base:
            candidates.append(Path(base) / "Steam")
    for cand in candidates:
        if cand.is_dir():
            return cand
    return None


def detect_sls_dir(explicit=None):
    """探测 SLS 配置目录（优先环境变量）。"""
    if explicit:
        return Path(explicit).expanduser()
    env = os.environ.get("SLSSTEAM_CONFIG_DIR", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".config" / "SLSsteam"


def _steam_pid(steam_root):
    """检测 Steam 是否在运行；返回 pid 或 None。"""
    pid_file = Path(steam_root) / "steam.pid"
    if pid_file.is_file():
        try:
            pid = int(pid_file.read_text().strip())
            os.kill(pid, 0)
            return pid
        except Exception:
            pass
    try:
        out = subprocess.run(["pgrep", "-f", "steamrtarm64|steamwebhelper"],
                             capture_output=True, text=True, timeout=5)
        head = (out.stdout or "").strip().split("\n")[0]
        if head.isdigit():
            return int(head)
    except Exception:
        pass
    return None


def dir_size(path):
    """递归统计目录内所有文件的总字节数（跳过不可读项）。"""
    total = 0
    for root, _dirs, files in os.walk(str(path)):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


# ---------------------------------------------------------------------------
# 规划
# ---------------------------------------------------------------------------
def plan_install(depots_json, source_dir, steam_root=None, sls_dir=None,
                 lib_index=None, manifests_dir=None, force=False):
    """只读规划：解析 depots.json、选库、预检目标目录，返回 :class:`InstallPlan`。"""
    depots_json = Path(depots_json)
    if not depots_json.is_file():
        raise InstallerError("找不到 {}".format(depots_json))

    source_dir = Path(source_dir)
    if not source_dir.is_dir():
        raise InstallerError("找不到源目录 {}".format(source_dir))

    steam_root = detect_steam_root(steam_root)
    if steam_root is None or not steam_root.is_dir():
        raise InstallerError("找不到 Steam 目录，请用 steam_root 指定")
    sls_dir = detect_sls_dir(sls_dir)
    if not Path(sls_dir).is_dir():
        raise InstallerError("找不到 SLS 配置目录：{}".format(sls_dir))

    meta = json.loads(depots_json.read_text(encoding="utf-8"))
    appid = str(meta.get("appid") or "")
    if not appid.isdigit():
        raise InstallerError("depots.json 的 appid 非法：{!r}".format(appid))
    name = meta.get("name") or ""
    installdir = meta.get("installdir") or ""
    buildid = str(meta.get("buildid") or "")
    if not installdir:
        raise InstallerError(
            "depots.json 缺 installdir，请用新版 prepare.py 重新生成")
    if "/" in installdir or "\\" in installdir or ".." in installdir:
        raise InstallerError("installdir 必须是单层目录名：{!r}".format(installdir))

    depots_meta = meta.get("depots") or {}
    shared = dict(meta.get("shared") or {})
    tokens = meta.get("tokens") or {}
    if not isinstance(tokens, dict):
        tokens = {}
    needs_stats_schema = bool(meta.get("needs_stats_schema"))
    warnings = []

    if manifests_dir is None:
        manifests_dir = depots_json.parent
    mf_dir = Path(manifests_dir) if manifests_dir else None

    acf_depots = []
    depot_keys = {}
    declared_total = 0
    allowed_files = set()
    allowed_ok = True
    for depot_id, d in depots_meta.items():
        depot_id = str(depot_id)
        gid = str(d.get("gid", ""))
        if not gid.isdigit():
            warnings.append("depot {} 缺 gid，已跳过".format(depot_id))
            continue

        fname = d.get("manifest") or "{}_{}.manifest".format(depot_id, gid)
        mf_path = (mf_dir / fname) if mf_dir is not None else None
        if mf_dir is not None and mf_dir.is_dir():
            if not mf_path.is_file():
                warnings.append(
                    "depot {} 的 manifest {} 不存在，已跳过 InstalledDepots".format(
                        depot_id, fname))
                continue

        size = int(d.get("size_on_disk") or 0)
        declared_total += size
        acf_depots.append({"depot_id": depot_id, "gid": gid, "size": size})
        key_hex = d.get("key") or ""
        if key_hex:
            depot_keys[depot_id] = key_hex

        # 收集本 depot 的合法文件清单（用于过滤源目录里的残留/无关文件）
        if mf_path is not None and mf_path.is_file():
            try:
                meta2, mappings2 = _manifest_mod.load(mf_path)
                names2 = _chunk_dl.decrypt_names(
                    mf_path, str(key_hex), meta=meta2, mappings=mappings2)
                for _i, _m in enumerate(mappings2):
                    if _m.get("flags") & 0x40:
                        continue
                    _nm = (names2[_i] if _i < len(names2)
                           else (_m.get("filename") or ""))
                    _rel = _chunk_dl.safe_relpath(_nm)
                    if _rel:
                        allowed_files.add(_rel)
            except Exception:
                # manifest 无法解析（测试夹具的假 manifest / 损坏）→ 回退不过滤
                allowed_ok = False
        elif mf_dir is None:
            allowed_ok = False

    if not acf_depots:
        raise InstallerError("没有可写入 InstalledDepots 的 depot（检查 prepare 输出）")

    actual_total = dir_size(source_dir)
    size_on_disk = declared_total or actual_total
    if declared_total and actual_total:
        if actual_total > declared_total * 1.05:
            warnings.append(
                "源目录实际 {} 远大于 manifest 声明 {}（超过 5%，可能是上次失败安装的残留）；"
                "ACF 按 manifest 声明写入，不属于本清单的文件会被跳过".format(
                    actual_total, declared_total))
            size_on_disk = declared_total
        elif declared_total != actual_total:
            warnings.append(
                "manifest 声明总字节 {} 与源目录实际 {} 不一致，ACF 采用实际值".format(
                    declared_total, actual_total))
            size_on_disk = actual_total

    # 单 depot 且 size 缺失时，用实际总量兜底
    if len(acf_depots) == 1 and acf_depots[0]["size"] <= 0:
        acf_depots[0]["size"] = actual_total

    libs = libraries.list_libraries(steam_root)
    library, lib_warnings = libraries.pick_library(
        libs, wanted_index=lib_index, need_bytes=actual_total)
    warnings.extend(lib_warnings)

    target_dir = library.path / "steamapps" / "common" / installdir
    if target_dir.exists():
        try:
            non_empty = any(target_dir.iterdir())
        except OSError:
            non_empty = True
        if non_empty:
            if not force:
                raise InstallerError(
                    "目标目录已存在且非空：{}；确认覆盖请传 force=True".format(target_dir))
            warnings.append("目标目录非空，force=True 将覆盖同名文件")

    return InstallPlan(
        appid=appid, name=name, installdir=installdir, library=library,
        depots=acf_depots, shared=shared, size_on_disk=size_on_disk,
        source_dir=source_dir, target_dir=target_dir,
        manifests_dir=mf_dir, steam_root=steam_root, sls_dir=sls_dir,
        force=force, warnings=warnings, buildid=buildid, keys=depot_keys,
        allowed_files=(allowed_files
                       if (allowed_ok and allowed_files) else None),
        tokens=tokens, needs_stats_schema=needs_stats_schema)


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------
def _same_device(src, dst):
    """src 与 dst 是否在同一文件系统（硬链接的前提）。"""
    try:
        return os.stat(str(src)).st_dev == os.stat(str(dst)).st_dev
    except OSError:
        return False


def _link_file(src_file, dst_file):
    """尝试硬链接；成功返回 True，任何失败返回 False（调用方回退复制）。"""
    try:
        if dst_file.exists() or dst_file.is_symlink():
            dst_file.unlink()
        os.link(str(src_file), str(dst_file))
        return True
    except OSError:
        return False


def _copy_tree(src, dst, allowed=None):
    """复制目录树，返回 ``(written, skipped, linked, ignored)``。

    同文件系统时优先用 ``os.link`` 硬链接（省掉 GB 级复制；随后下载暂存
    会被删除，目标处仍保留独立目录项，不影响文件）。跨文件系统或目标文件
    系统不支持硬链接（SD 卡 exFAT/vfat、FUSE 挂载等 ``os.link`` 抛
    EXDEV/EPERM/ENOTSUP）时自动回退 ``shutil.copy2``，行为与旧实现一致。

    ``allowed`` 非空时只复制清单里的相对路径（来自本 plan 的 manifest
    文件列表），源目录里多出来的文件（上次失败安装的残留等）计入
    ``ignored`` 并跳过——否则会把别的游戏文件一起复制进目标目录。
    目标文件已存在且大小相同时跳过（重装/续装时避免重复复制整包）。
    """
    src = Path(src)
    dst = Path(dst)
    dst.mkdir(parents=True, exist_ok=True)
    allowed_set = set(allowed) if allowed else None
    same_device = _same_device(src, dst)
    written = 0
    skipped = 0
    linked = 0
    ignored = 0
    for root, _dirs, files in os.walk(str(src)):
        root_path = Path(root)
        rel = root_path.relative_to(src)
        target_root = dst / rel
        selected = files
        if allowed_set is not None:
            # 先按清单过滤，整目录都没有允许文件时连目录也不建
            selected = []
            for name in files:
                if (rel / name).as_posix() in allowed_set:
                    selected.append(name)
                else:
                    ignored += 1
            if not selected:
                continue
        target_root.mkdir(parents=True, exist_ok=True)
        for name in selected:
            src_file = root_path / name
            dst_file = target_root / name
            try:
                if (dst_file.is_file()
                        and dst_file.stat().st_size == src_file.stat().st_size):
                    skipped += 1
                    continue
            except OSError:
                pass
            if same_device and _link_file(src_file, dst_file):
                linked += 1
                written += 1
                continue
            shutil.copy2(str(src_file), str(dst_file))
            written += 1
    return written, skipped, linked, ignored


def _apply(plan, report, progress=None):
    def emit(msg):
        report.steps.append(msg)
        if progress is not None:
            progress(msg)

    # 1) 文件（只复制本 plan manifest 清单里的；源目录残留会被跳过）
    emit("[1/6] 复制文件 -> {}".format(plan.target_dir))
    copied, skipped, linked, ignored = _copy_tree(
        plan.source_dir, plan.target_dir, allowed=plan.allowed_files)
    report.copied_files = copied
    emit("    复制 {} 个文件（跳过 {} 个已存在）".format(copied, skipped))
    if linked:
        emit("    其中 {} 个为硬链接（同盘免复制）".format(linked))
    if ignored:
        msg = ("源目录有 {} 个不属于本安装清单的文件（可能是上次安装残留），"
               "已跳过".format(ignored))
        report.warnings.append(msg)
        emit("    [警告] " + msg)

    # 2) ACF
    steamapps = plan.library.path / "steamapps"
    emit("[2/6] 生成 ACF -> {}".format(steamapps))
    acf_path = acf_gen.write_acf(
        steamapps, plan.appid, plan.name, plan.installdir, plan.depots,
        shared=plan.shared, size_on_disk=plan.size_on_disk,
        buildid=plan.buildid or "0")
    ok, errors = acf_gen.validate_acf(
        acf_path, plan.appid, plan.depots, plan.shared)
    if not ok:
        raise InstallerError("ACF 回读校验失败：" + "; ".join(errors))
    report.acf_path = acf_path
    emit("    写入 {}".format(acf_path))

    # 3) ManifestIds 版本锁（锁定 depot gid，阻止 Steam 判断需要更新）
    #    授权由 slssteam 的 auto-apps.lua 重启时扫 ACF 自动注入，这里不写 AdditionalApps。
    emit("[3/6] SLS ManifestIds -> {}".format(sls_config.config_path(plan.sls_dir)))
    manifest_map = {d["depot_id"]: d["gid"] for d in plan.depots}
    changed_ids, written_ids = sls_config.add_manifest_ids(
        plan.sls_dir, manifest_map)
    if changed_ids:
        emit("    ManifestIds 已写入：{}".format(", ".join(written_ids)))
    else:
        emit("    ManifestIds 已是最新")
    if plan.tokens:
        changed_tok, written_tok = sls_config.add_app_tokens(
            plan.sls_dir, plan.tokens)
        report.app_tokens_written = list(written_tok)
        if changed_tok:
            emit("    AppTokens 已写入：{}".format(", ".join(written_tok)))
        else:
            emit("    AppTokens 已是最新")
    if plan.needs_stats_schema:
        schema_info = stats_schema.ensure_minimal_schema(
            plan.steam_root, plan.appid, plan.name)
        report.stats_schema_path = schema_info["path"]
        if schema_info["created"]:
            emit("    Stats schema 已补：{}".format(schema_info["path"]))
        else:
            emit("    Stats schema 已存在，跳过：{}".format(
                schema_info["path"]))

    # 4) 库登记
    emit("[4/6] libraryfolders.vdf 的 apps 登记")
    changed, key = libraries.ensure_app_in_library(
        plan.steam_root, plan.appid,
        lib_index=plan.library.index, lib_path=plan.library.path)
    if changed:
        emit("    已在库 [{}] 登记 {} = \"1\"".format(key, plan.appid))
    else:
        emit("    库 [{}] 已登记，跳过".format(key))

    # 5) depotcache：只写已存在的目录
    emit("[5/6] depotcache（只写已存在的目录）")
    if plan.manifests_dir is not None and plan.manifests_dir.is_dir():
        # 只复制本 plan 里 depot 的 manifest：别把「缺 key 被跳过的 depot」
        # 的 manifest 也塞进 depotcache（那样 Steam 会以为它装着）。
        wanted = {"{}_{}.manifest".format(d["depot_id"], d["gid"])
                  for d in plan.depots}
        manifests = [p for p in sorted(plan.manifests_dir.glob("*.manifest"))
                     if p.name in wanted]
        for d in (plan.steam_root / "depotcache",
                  plan.steam_root / "config" / "depotcache",
                  plan.steam_root / "steamapps" / "depotcache"):
            if not d.is_dir():
                continue
            for mf in manifests:
                shutil.copy2(str(mf), str(d / mf.name))
            report.depotcache_dirs.append(d)
            emit("    复制 {} 个 manifest -> {}".format(len(manifests), d))
    if not report.depotcache_dirs:
        emit("    [警告] 没有已存在的 depotcache 目录，跳过（Steam 启动后会自建）")

    # 6) depot key：Steam 更新/验证时需要（§5.7 的「可选」在更新场景变成必需）
    emit("[6/6] config.vdf 的 depot DecryptionKey")
    pid = _steam_pid(plan.steam_root)
    if plan.keys:
        changed, written, errors = vdf_keys.patch_depot_keys(
            plan.steam_root / "config" / "config.vdf", plan.keys)
        for err in errors:
            report.warnings.append(err)
            emit("    [警告] " + err)
        if changed:
            emit("    写入 {} 个 depot key".format(len(written)))
        elif not errors:
            emit("    depot key 已存在，跳过")
        if pid:
            msg = ("Steam 正在运行（pid={}），depot key 可能在退出时被覆盖；"
                   "建议完全退出 Steam 后重新运行一次安装").format(pid)
            report.warnings.append(msg)
            emit("    [警告] " + msg)
    else:
        emit("    没有可写的 depot key（depots.json 缺 key）")

    # 校验落盘字节
    report.final_bytes = dir_size(plan.target_dir)
    if report.final_bytes != plan.size_on_disk:
        report.warnings.append(
            "落盘后实际字节 {} 与 ACF SizeOnDisk {} 不一致".format(
                report.final_bytes, plan.size_on_disk))
        emit("    [警告] 实际字节 {} != ACF {}".format(
            report.final_bytes, plan.size_on_disk))
    else:
        emit("    字节校验通过：{}".format(report.final_bytes))


def install(depots_json, source_dir, steam_root=None, sls_dir=None,
            lib_index=None, manifests_dir=None, force=False, dry_run=True,
            progress=None):
    """落盘总入口。

    :param depots_json: ``prepare.py`` 输出的 ``depots.json``。
    :param source_dir: ``dl.py`` 输出的游戏文件目录。
    :param steam_root: Steam 根目录；缺省自动探测。
    :param sls_dir: SLS 配置目录；缺省取 ``SLSSTEAM_CONFIG_DIR`` 或 ``~/.config/SLSsteam``。
    :param lib_index: 目标库索引；缺省用主库。
    :param manifests_dir: manifest 所在目录；缺省为 ``depots.json`` 同目录。
    :param force: 目标目录非空时是否允许继续。
    :param dry_run: 默认 True，只规划不写盘。
    :param progress: 可选回调 ``progress(msg: str)``。
    :return: :class:`InstallReport`
    """
    plan = plan_install(
        depots_json, source_dir, steam_root=steam_root, sls_dir=sls_dir,
        lib_index=lib_index, manifests_dir=manifests_dir, force=force)
    report = InstallReport(plan=plan, applied=not dry_run)
    if dry_run:
        report.steps.append("[dry-run] 规划完成，未写入任何文件")
        return report
    _apply(plan, report, progress=progress)
    return report
