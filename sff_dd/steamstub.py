# -*- coding: utf-8 -*-
"""SteamStub DRM（``.bind`` 段）检测与脱壳（0.1.42）。

* 检测：只读 PE 头（MZ / PE / COFF / 可选头 / 节表）的节区名，找 ``.bind``
  段 —— SteamStub 壳的特征。每个 exe 只读几 KB（毫秒级，不必扫整个文件）。
* 脱壳：调用随插件分发的 Steamless 3.1.0.5（atom0s，原样分发，
  CC BY-NC-ND 4.0）：``mono Steamless.CLI.exe -f <exe> --exp --realign``。
  Steamless 是 .NET Framework 4.5.2 程序集，DD 容器里用 Mono 运行；
  mono 缺失时首次用 apt 安装 mono-runtime（约 100 MB，仅第一次）。
* 已脱壳的原 exe 备份为 ``<exe>.bak_stub``（已存在则保留第一次的备份）。

实机验证（2026-12-22，深空当铺 4348910）：Variant31.x64 识别
``SteamStub Variant 3.1 (x64)``，脱壳后 ``.bind`` 段消失。
"""

import os
import shutil
import struct
import subprocess
import sys

__all__ = [
    "SKIP_EXE_WORDS",
    "read_sections",
    "is_steamstub",
    "candidate_exes",
    "probe_game_dir",
    "steamless_dir",
    "find_mono",
    "ensure_mono",
    "unpack_game_dir",
]

# 扫描候选 exe 时跳过的名字片段（崩溃处理器 / 卸载器 / 运行时安装器……）
SKIP_EXE_WORDS = (
    "crashhandler", "crashreport", "crash", "unins", "setup", "install",
    "redist", "dxsetup", "directx", "vcredist", "vc_", "dotnet", "update",
    "patch", "launcher", "report", "steamclient_loader", "easyanticheat",
    "eac_", "reportclient", "epicwebhelper", "eosoverlay",
)
MIN_EXE_SIZE = 100 * 1024        # < 100 KB 的 exe 基本是 stub / 小工具，忽略
_MAX_HEADER_READ = 64 * 1024     # 读 PE 头上限（正常 1-4 KB）
_MAX_E_LFANEW = 32 * 1024        # e_lfanew 合理上限（加壳 exe 可能偏大）
_APTX_ENV = {"DEBIAN_FRONTEND": "noninteractive"}


def _emit(progress, message):
    if progress is None:
        return
    try:
        progress(message)
    except Exception:
        pass


def read_sections(path, max_bytes=_MAX_HEADER_READ):
    """读 PE 节区名列表；不是 PE / 读失败返回 []。只读文件头几 KB。"""
    try:
        with open(path, "rb") as fh:
            data = fh.read(max_bytes)
    except OSError:
        return []
    try:
        if len(data) < 0x40 or data[:2] != b"MZ":
            return []
        e_lfanew = struct.unpack_from("<I", data, 0x3C)[0]
        if e_lfanew <= 0 or e_lfanew > _MAX_E_LFANEW:
            return []
        if data[e_lfanew:e_lfanew + 4] != b"PE\x00\x00":
            return []
        coff = e_lfanew + 4
        nsec = struct.unpack_from("<H", data, coff + 2)[0]
        opt_size = struct.unpack_from("<H", data, coff + 16)[0]
        sec_off = coff + 20 + opt_size
        names = []
        for i in range(min(int(nsec), 96)):
            off = sec_off + i * 40
            if off + 8 > len(data):
                break
            raw = data[off:off + 8].rstrip(b"\x00")
            names.append(raw.decode("ascii", "ignore"))
        return names
    except (struct.error, IndexError):
        return []


def is_steamstub(path):
    """exe 是否带 SteamStub 壳（PE 节区里有 ``.bind`` 段）。"""
    return ".bind" in read_sections(path)


def _stat_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def candidate_exes(game_dir):
    """扫描游戏目录下的候选 exe（过滤崩溃处理器/安装器/小 stub）。

    按「文件大 → 小」排序（主 exe 通常最大，先处理）。
    """
    hits = []
    for dp, dn, fn in os.walk(str(game_dir)):
        for f in fn:
            low = f.lower()
            if not low.endswith(".exe"):
                continue
            if any(w in low for w in SKIP_EXE_WORDS):
                continue
            path = os.path.join(dp, f)
            size = _stat_size(path)
            if size < MIN_EXE_SIZE:
                continue
            hits.append((size, path))
    hits.sort(key=lambda it: (-it[0], it[1].lower()))
    return [p for _size, p in hits]


def probe_game_dir(game_dir):
    """扫描游戏目录，返回节区检测结果。

    返回 ``{"ok", "game_dir", "has_steamstub", "packed": [...],
    "unpacked": [...], "exes": [...]}``，其中 ``exes`` 的每一项是
    ``{"rel", "path", "size", "sections", "packed", "has_backup", "unpacked"}``。

    0.1.43：``unpacked`` = 当前 exe 已无 ``.bind`` 段、但旁边还留着
    ``<exe>.bak_stub`` 备份（之前脱过壳）—— A 键菜单据此显示「已脱壳」。
    若 exe 又被 Steam「验证完整性」写回带壳版本（有 ``.bind``），仍算 packed
    （``unpacked`` 为 False，菜单显示「脱 SteamStub 壳」）。

    0.1.44：**同名 exe 已有一份脱过壳时，同名的带壳副本不算「待脱壳」**。
    实机例子：Hades II 有 ``Ship/Hades2.exe``（已脱，带 .bak_stub）与
    ``Release/Hades2.exe``（旧副本，仍带 .bind）——之前因此误显示「脱壳」。
    """
    game_dir = str(game_dir)
    exes = []
    for path in candidate_exes(game_dir):
        secs = read_sections(path)
        rel = os.path.relpath(path, game_dir).replace("\\", "/")
        packed = ".bind" in secs
        has_backup = os.path.isfile(path + ".bak_stub")
        exes.append({
            "rel": rel,
            "path": path,
            "size": _stat_size(path),
            "sections": secs,
            "packed": packed,
            "has_backup": has_backup,
            "unpacked": bool(has_backup and not packed),
        })
    unpacked = [e for e in exes if e["unpacked"]]
    unpacked_names = {os.path.basename(e["rel"]).lower() for e in unpacked}
    packed = [e for e in exes if e["packed"]
              and os.path.basename(e["rel"]).lower() not in unpacked_names]
    return {
        "ok": True,
        "game_dir": game_dir,
        "has_steamstub": bool(packed),
        "packed": packed,
        "unpacked": unpacked,
        "exes": exes,
    }


def steamless_dir(plugin_root=None):
    """Steamless 随包目录：``<插件根>/third_party/steamless``。"""
    if plugin_root is None:
        # sff_dd/ 的上一级就是插件根（sff-dd-decky/）
        plugin_root = os.path.dirname(
            os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(str(plugin_root), "third_party", "steamless")


def _ensure_flat_dlls(sl_dir):
    """把 ``Plugins/*.dll`` 复制到 CLI 同级（Mono 不从 Plugins 子目录解析程序集）。

    Steamless 的插件加载本身只认 ``Plugins/`` 子目录（没有它报
    "No plugins were loaded"）；但 ``Steamless.API.dll`` 等被 CLI 直接引用，
    Mono 只在 exe 同级找 —— 实机踩过 ``TypeLoadException``。两边都要有。
    """
    plugins = os.path.join(sl_dir, "Plugins")
    if not os.path.isdir(plugins):
        return
    for name in os.listdir(plugins):
        if not name.lower().endswith(".dll"):
            continue
        dst = os.path.join(sl_dir, name)
        if not os.path.isfile(dst):
            try:
                shutil.copy2(os.path.join(plugins, name), dst)
            except OSError:
                pass


def find_mono():
    """返回 mono 可执行文件路径；没有返回空串。"""
    found = shutil.which("mono")
    if found:
        return found
    for cand in ("/usr/bin/mono", "/usr/local/bin/mono"):
        if os.path.isfile(cand):
            return cand
    return ""


def ensure_mono(progress=None):
    """确保有 mono；没有则尝试 ``apt-get install -y mono-runtime``。

    返回 mono 路径；安装失败返回空串。仅第一次需要（约 100 MB 下载/安装）。
    """
    mono = find_mono()
    if mono:
        return mono
    _emit(progress, "[脱壳] 未找到 mono，尝试 apt 安装 mono-runtime（约 100 MB，首次较久）")
    apt = shutil.which("apt-get") or shutil.which("apt") or "apt-get"
    env = dict(os.environ)
    env.update(_APTX_ENV)
    commands = ([apt, "update"], [apt, "install", "-y", "mono-runtime"])
    for cmd in commands:
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=600, env=env)
            if p.returncode != 0:
                _emit(progress, "[脱壳] {} 失败：{}".format(
                    " ".join(cmd), (p.stderr or p.stdout or "")[-400:]))
        except Exception as exc:  # noqa: BLE001
            _emit(progress, "[脱壳] {} 异常：{}".format(" ".join(cmd), exc))
    return find_mono()


def _run_steamless(mono, sl_dir, exe_path, timeout=180):
    """对单个 exe 跑 Steamless；返回 (returncode, stdout, stderr)。"""
    cli = os.path.join(sl_dir, "Steamless.CLI.exe")
    cmd = [mono, cli, "-f", str(exe_path), "--exp", "--realign"]
    p = subprocess.run(cmd, capture_output=True, text=True,
                       timeout=timeout, cwd=sl_dir)
    return p.returncode, (p.stdout or ""), (p.stderr or "")


def unpack_game_dir(game_dir, progress=None, steamless_root=None):
    """对游戏目录里带 SteamStub 壳的 exe 逐个脱壳（Steamless + Mono）。

    返回报告 dict：``{"ok", "message", "unpacked": [rel...],
    "failed": [{"rel", "error"}], "skipped_exes": N}``。
    """
    report = {"ok": True, "message": "", "unpacked": [], "failed": []}
    probe = probe_game_dir(game_dir)
    packed = probe.get("packed") or []
    report["skipped_exes"] = len(probe.get("exes") or []) - len(packed)
    if not packed:
        report["message"] = "未发现 SteamStub 壳（.bind 段）"
        return report
    sl_dir = str(steamless_root or steamless_dir())
    cli = os.path.join(sl_dir, "Steamless.CLI.exe")
    if not os.path.isfile(cli):
        report["ok"] = False
        report["message"] = "找不到 Steamless：{}".format(cli)
        return report
    _ensure_flat_dlls(sl_dir)
    mono = ensure_mono(progress)
    if not mono:
        report["ok"] = False
        report["message"] = ("没有可用的 mono（apt 安装 mono-runtime 失败）；"
                             "可手动执行：apt-get install -y mono-runtime")
        return report

    for item in packed:
        exe = item["path"]
        rel = item["rel"]
        _emit(progress, "[脱壳] 处理：{}（{} 字节）".format(rel, item.get("size")))
        try:
            rc, out, err = _run_steamless(mono, sl_dir, exe)
        except subprocess.TimeoutExpired:
            report["failed"].append({"rel": rel, "error": "Steamless 超时"})
            continue
        except Exception as exc:  # noqa: BLE001
            report["failed"].append({"rel": rel, "error": str(exc)})
            continue
        if rc != 0:
            report["failed"].append({
                "rel": rel,
                "error": "Steamless 返回 {}：{}".format(
                    rc, (err or out or "")[-300:].strip())})
            continue
        unpacked = exe + ".unpacked.exe"
        if not os.path.isfile(unpacked):
            detail = (out or err or "").strip()[-300:]
            report["failed"].append({
                "rel": rel,
                "error": "Steamless 未产出 .unpacked.exe：{}".format(detail)})
            continue
        if is_steamstub(unpacked):
            report["failed"].append({"rel": rel,
                                     "error": "脱壳后仍含 .bind 段，放弃覆盖"})
            try:
                os.remove(unpacked)
            except OSError:
                pass
            continue
        bak = exe + ".bak_stub"
        try:
            if not os.path.isfile(bak):
                shutil.copy2(exe, bak)
            shutil.copy2(unpacked, exe)
            try:
                os.remove(unpacked)
            except OSError:
                pass
        except OSError as exc:
            report["failed"].append({"rel": rel, "error": "覆盖失败：{}".format(exc)})
            continue
        report["unpacked"].append(rel)
        _emit(progress, "[脱壳] 已脱壳：{}".format(rel))

    report["ok"] = not report["failed"]
    if report["failed"]:
        report["message"] = "脱壳 {} 个，失败 {} 个".format(
            len(report["unpacked"]), len(report["failed"]))
    else:
        report["message"] = "已脱壳 {} 个 exe（原文件备份为 *.bak_stub）".format(
            len(report["unpacked"]))
    return report
