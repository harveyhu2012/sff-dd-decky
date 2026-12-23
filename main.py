# -*- coding: utf-8 -*-
"""SFF Deck — DroidDeck 游戏获取 Decky 插件后端。

由 decky-manifest-downloader 壳改造而来（plans/sff-dd-decky-换壳计划.md）：
  * 删除了 Hubcap / Ryuu / ManifestHub2 key 与 CDP 浏览器取 key 全部逻辑（本项目免 key）；
  * 保留 steamcmd AppInfo 查询（含 DLC depot 处理）；
  * 下载执行换成 sff_dd.pipeline（纯标准库下载引擎，就在本仓库 sff_dd/）；
  * 长任务用 job_manager.py 管理，asyncio.to_thread 桥接。

与上游的差异点都用「SFF:」注释标注。
"""

import asyncio
import json
import os
import re
import shutil
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor

import decky

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import job_manager
# SFF: manifest_tools 不在顶层 import——它含 PEP 604 语法（str | None，
# Python 3.10+），容器 Python 3.9 下 import 即 TypeError，会把整个后端
# 带死（实机 BUG1/4 复发的根因）。当前精简版 main.py 不使用它；
# 后续 Lua 功能需要时再按需降级语法后引入。

# SFF: 引入下载引擎。插件 zip 打包时 sff_dd/ 目录随 main.py 一起分发。
# 注意：引擎采用「惰性加载」——绝不在 main.py import 时做一次性判定。
# 实机教训：Decky 沙箱挂载时序不定，main.py 被加载的那一刻插件目录
# 可能尚未就绪，os.path.isdir 返回 False → 引擎永远 None（20:53 日志
# 显示同一进程 12 秒后路径探测完全正常，但 import 已被跳过）。
# 惰性加载 = 首次 RPC 调用时才 import，成功后终身缓存。
_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
_ENGINE_DIR = os.path.join(_PLUGIN_DIR, "sff_dd")
_ENGINE_EXPECTED = ("register", "lua_parse", "lua_sources", "manifest_sources",
                    "verify", "cloud_sync",
                    "steamstub", "ticket_auth", "ticket_store")  # 新版引擎必须含的模块（升级完整性检查）
_ENGINE_ERROR = ""                # 惰性加载的错误信息（空 = 未尝试或成功）
_engine_loaded = False

appinfo = cdn = chunk_dl = deep_clean = depotkeys = installer = register = None
lua_parse = lua_sources = manifest_sources = None
sff_library = sff_manifest = manifest_ids = pipeline = None
storesearch = uninstaller = None
sff_verify = None
cloud_sync = None                   # 方案 A：存档手动云同步（sff_dd/cloud_sync.py）
steamstub = None                    # 0.1.42：SteamStub 壳检测 / 脱壳（sff_dd/steamstub.py）
ticket_auth = None                  # D 加密授权文件解析/导出（sff_dd/ticket_auth.py）
ticket_store = None                 # SLS 票据缓存 / 自动快照恢复（sff_dd/ticket_store.py）


def _ensure_engine():
    """惰性加载引擎。成功返回 True；失败返回 False（_ENGINE_ERROR 有详情）。

    加载成功后缓存 _engine_loaded=True，后续调用零开销；
    失败不重试 import 本身（Python 模块缓存），但错误信息保留供展示。
    """
    global _engine_loaded, _ENGINE_ERROR
    global appinfo, cdn, chunk_dl, deep_clean, depotkeys, installer, register
    global lua_parse, lua_sources, manifest_sources
    global sff_library, sff_manifest, manifest_ids, pipeline
    global storesearch, uninstaller
    global sff_verify
    global cloud_sync
    global steamstub
    global ticket_auth, ticket_store
    if _engine_loaded:
        return True
    with _ENGINE_LOCK:
        if _engine_loaded:
            return True
        if not os.path.isdir(_ENGINE_DIR):
            _ENGINE_ERROR = ("引擎目录不存在：{}（插件打包不完整，"
                             "或 Decky 挂载尚未完成）".format(_ENGINE_DIR))
            return False
        # 升级完整性预检：Decky 从 ZIP 安装是「合并」不是「替换」——
        # 旧引擎目录会残留（缺新增模块），先检查必需文件
        for _mod in _ENGINE_EXPECTED:
            if not os.path.isfile(os.path.join(_ENGINE_DIR, _mod + ".py")):
                _ENGINE_ERROR = ("引擎目录不完整（缺 {}.py）——"
                                 "请在设备上删除 sff-dd-decky/sff_dd 目录后"
                                 "重新安装").format(_mod)
                return False
        if _ENGINE_DIR not in sys.path:
            sys.path.insert(0, _PLUGIN_DIR)
        try:
            from sff_dd import (appinfo, cdn, chunk_dl, cloud_sync, deep_clean,
                                depotkeys, installer, library as sff_library,
                                lua_parse, lua_sources, manifest as sff_manifest,
                                manifest_ids, manifest_sources, pipeline,
                                register, steamstub, storesearch,
                                ticket_auth, ticket_store,
                                uninstaller,
                                verify as sff_verify)
            _ENGINE_ERROR = ""
            _engine_loaded = True
            decky.logger.info("sff_dd 引擎惰性加载成功")
            try:
                decky.logger.info("AES 后端：%s", chunk_dl.aes_backend())
            except Exception:
                pass
            _apply_saved_cdn_host()
            # 0.1.48：addpath 磁盘缓存文件（扫描存档只读它，不联网）
            try:
                cloud_sync.set_override_cache_file(os.path.join(
                    decky.DECKY_PLUGIN_RUNTIME_DIR, "ufs_rootoverrides.json"))
            except Exception:
                pass
            return True
        except Exception as _exc:
            import traceback as _tb
            _ENGINE_ERROR = _exc.__class__.__name__ + ": " + str(_exc) + "\n" + _tb.format_exc()
            appinfo = cdn = chunk_dl = deep_clean = depotkeys = installer = register = None
            lua_parse = lua_sources = manifest_sources = None
            sff_library = sff_manifest = manifest_ids = pipeline = None
            storesearch = uninstaller = sff_verify = cloud_sync = None
            steamstub = None
            ticket_auth = ticket_store = None
            decky.logger.error("sff_dd 引擎加载失败：%s", _ENGINE_ERROR)
            try:
                with open(os.path.join(_PLUGIN_DIR, "engine_import_error.log"),
                          "w", encoding="utf-8") as _f:
                    _f.write(_ENGINE_ERROR)
            except OSError:
                pass
            return False


import threading
_ENGINE_LOCK = threading.Lock()

# SFF: 保留上游的 steamcmd 常量与 DLC 上限
STEAMCMD_BASE_URL = "https://api.steamcmd.net/v1/info"
MAX_DLC_APPINFO_REQUESTS = 48

# SFF: 下载工作目录（DroidDeck 上建议放 SD 卡；默认插件 runtime 目录）
WORK_DIR_ENV = "SFF_DD_WORK_DIR"


# SFF: 路径来源单一化（对齐 slssteam-decky 黄金基线）。
# 关键教训：Decky 沙箱会改写/清空 HOME 环境变量，os.environ.get("HOME")
# 不可靠；os.path.expanduser("~") 读 passwd 的 home 目录，与 Decky
# Loader 实际以哪个用户启动强绑定，是确定性来源。
# 黄金基线（slssteam-decky/main.py:14-16）：
#   HOME = os.path.expanduser("~")
#   STEAM_ROOT = os.path.join(HOME, ".local/share/Steam")
HOME = os.path.expanduser("~")
STEAM_ROOT = os.path.join(HOME, ".local/share/Steam")
SLS_DIR = os.path.join(HOME, ".config/SLSsteam")

# 显式覆盖口（用户/调试用；默认空，不参与日常逻辑）
STEAM_ROOT_ENV = os.environ.get("SFF_DD_STEAM_ROOT", "").strip()
SLS_DIR_ENV = os.environ.get("SLSSTEAM_CONFIG_DIR", "").strip()


def detect_steam_root():
    if STEAM_ROOT_ENV:
        return STEAM_ROOT_ENV
    return STEAM_ROOT if os.path.isdir(STEAM_ROOT) else None


def detect_sls_dir():
    if SLS_DIR_ENV:
        return SLS_DIR_ENV
    return SLS_DIR

def _work_dir():
    custom = os.environ.get(WORK_DIR_ENV, "").strip()
    if custom:
        return custom
    return os.path.join(decky.DECKY_PLUGIN_RUNTIME_DIR, "work")


def install_work_dir(appid):
    """每个 appid 独立的工作目录 ``<work>/<appid>``（stage/out 不跨游戏共享）。

    上次失败安装残留的文件只会留在自己的 appid 目录里，不会被下一次安装
    的 out 盲复制进别的游戏（Slay the Spire 11.59G 事故的根因）。
    """
    return os.path.join(_work_dir(), str(appid))


def _settings_path():
    """插件设置文件（runtime 目录；插件升级保留）。"""
    return os.path.join(decky.DECKY_PLUGIN_RUNTIME_DIR, "settings.json")


def load_settings(path=None):
    """读取插件设置（JSON 对象）；缺失/损坏返回 {}。"""
    path = path or _settings_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_settings(data, path=None):
    """原子写入插件设置（tmp + os.replace）；返回是否成功。"""
    path = path or _settings_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


# 默认固定节点：实测 fastly 带宽明显高于 alibaba/akamai/tyo3
# （5.6 MB/s vs 0.6 MB/s）。用户可在设置页切「自动」改为测速选择。
DEFAULT_CDN_HOST = "fastly.cdn.steampipe.steamcontent.com"


def resolve_cdn_host(settings):
    """从设置决定固定 CDN 节点。

    * 有 ``cdnHost`` 键（含空串）→ 按其值（空串 = 用户显式选了「自动」）；
    * 没有该键（首次安装/升级）→ 默认固定 Fastly。
    """
    if isinstance(settings, dict) and "cdnHost" in settings:
        return str(settings.get("cdnHost") or "").strip()
    return DEFAULT_CDN_HOST


def _apply_saved_cdn_host():
    """把 settings.json 里的固定 CDN 节点应用到 cdn（引擎加载后调用）。"""
    if cdn is None:
        return
    try:
        setter = getattr(cdn, "set_pinned_host", None)
        if not callable(setter):
            return
        host = resolve_cdn_host(load_settings())
        if host:
            setter(host)
            decky.logger.info("CDN 固定节点：%s", host)
        else:
            decky.logger.info("CDN 节点：自动（测速选择）")
    except Exception:
        decky.logger.exception("应用 CDN 节点设置失败")


# 下载并发：手机实测（内部存储 + fastly + keep-alive）8 并发偏低、12 最稳；
# SD 卡/跨盘随机写弱，自动降为 4。用户可在设置页手动 4/8/12/16。
WORKERS_CHOICES = (4, 8, 12, 16)
WORKERS_MAX = 16
AUTO_WORKERS_INTERNAL = 12
AUTO_WORKERS_EXTERNAL = 4


def auto_workers():
    """自动并发：内部存储（work 与 Steam 同设备）→ 12；跨盘（SD 卡）→ 4。"""
    try:
        work = _work_dir()
        os.makedirs(work, exist_ok=True)
        steam = detect_steam_root() or STEAM_ROOT
        same = os.stat(work).st_dev == os.stat(steam).st_dev
    except OSError:
        same = True
    return AUTO_WORKERS_INTERNAL if same else AUTO_WORKERS_EXTERNAL


def workers_setting(settings):
    """settings.workers 里的手动值：0=自动（缺失/非法也算 0）。"""
    raw = settings.get("workers", 0) if isinstance(settings, dict) else 0
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 0
    return value if 1 <= value <= WORKERS_MAX else 0


def resolve_workers(settings, auto_value=None):
    """settings.workers：0/缺失/非法 → auto_value；1..WORKERS_MAX → 该值。"""
    manual = workers_setting(settings)
    if manual:
        return manual
    if auto_value is None:
        auto_value = auto_workers()
    return auto_value


# ---------------------------------------------------------------------------
# 用户 lua key 库（插件 runtime 持久化；不污染内置 depotkeys.db）
# ---------------------------------------------------------------------------
def _userkeys_path():
    """用户 lua 导入的 key / 固定版本（runtime 目录；插件升级保留）。"""
    return os.path.join(decky.DECKY_PLUGIN_RUNTIME_DIR, "userkeys.json")


def _empty_userkeys():
    return {"keys": {}, "pins": {}, "dlcs": {}, "sources": {}}


def load_userkeys(path=None):
    """读取 userkeys.json；缺失/损坏返回空结构。

    结构：``{"keys": {depot_id: key}, "pins": {appid: {depot_id: gid}},
    "dlcs": {parent_appid: [dlc_appid, ...]}, "sources": {appid: {"dir" /
    "zip": ...}}}``。``sources`` 只记 lua 原件所在位置（同目录 / zip），
    不存任何 manifest 字节；元件没了就忽略。
    """
    path = path or _userkeys_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return _empty_userkeys()
    if not isinstance(data, dict):
        return _empty_userkeys()
    keys = data.get("keys") if isinstance(data.get("keys"), dict) else {}
    pins = data.get("pins") if isinstance(data.get("pins"), dict) else {}
    dlcs = data.get("dlcs") if isinstance(data.get("dlcs"), dict) else {}
    sources = data.get("sources") if isinstance(data.get("sources"), dict) else {}
    return {"keys": {str(k): str(v) for k, v in keys.items() if v},
            "pins": {str(a): {str(d): str(g) for d, g in (m or {}).items() if g}
                     for a, m in pins.items() if isinstance(m, dict)},
            "dlcs": {str(a): [str(d) for d in (lst or []) if str(d).isdigit()]
                     for a, lst in dlcs.items() if isinstance(lst, list)},
            "sources": {str(a): {str(k): str(v)
                                 for k, v in (src or {}).items() if v}
                        for a, src in sources.items()
                        if isinstance(src, dict)}}


def save_userkeys(data, path=None):
    """原子写入 userkeys.json（tmp + os.replace）；返回是否成功。"""
    path = path or _userkeys_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def merge_user_keys(keys, appid="", gids=None, path=None,
                    pins_map=None, dlcs=None, sources=None):
    """把 lua 解析结果合并进用户 key 库。

    返回 ``(新增 key 数, 更新 key 数, 保存成功)``；``gids`` 非空时同时
    写 ``pins[appid]``（该 appid 的固定版本覆盖）；``pins_map`` 可一次写
    多个 appid 的 pins（DLC）；``dlcs`` 非 None 时写 ``dlcs[appid]``；
    ``sources`` 是 ``{appid: {"dir"/"zip": ...}}``（lua 原件位置，供本次
    安装找配套 manifest 用；不存 manifest 字节）。
    """
    data = load_userkeys(path)
    old = data["keys"]
    added = 0
    updated = 0
    for depot_id, key in (keys or {}).items():
        depot_id = str(depot_id)
        key = str(key or "").lower()
        if not key:
            continue
        prev = old.get(depot_id)
        if prev == key:
            continue
        if prev:
            updated += 1
        else:
            added += 1
        old[depot_id] = key
    if appid and gids:
        data["pins"][str(appid)] = {str(d): str(g)
                                    for d, g in gids.items() if g}
    for app_id, gmap in (pins_map or {}).items():
        if gmap:
            data["pins"][str(app_id)] = {str(d): str(g)
                                         for d, g in gmap.items() if g}
    if appid and dlcs is not None:
        data["dlcs"][str(appid)] = [str(d) for d in dlcs if str(d).isdigit()]
    for app_id, src in (sources or {}).items():
        if isinstance(src, dict) and src:
            data["sources"][str(app_id)] = {
                str(k): str(v) for k, v in src.items() if v}
    saved = save_userkeys(data, path)
    return added, updated, saved


def lua_overrides_for(appid):
    """该 appid 安装时传给引擎的 lua 覆盖：``{"keys": {...}, "gids": {...}}``。"""
    data = load_userkeys()
    keys = data.get("keys") or {}
    gids = (data.get("pins") or {}).get(str(appid)) or {}
    if not keys and not gids:
        return None
    return {"keys": keys, "gids": gids}


def classify_lua(parsed, target):
    """按归属拆分 lua 覆盖：父 app 的 gid / DLC appid 的 gid / 父→DLC 列表。

    DLC 的 depot（``hasdepotsindlc``）不在父 app 的 AppInfo 里，只能按 DLC
    自己的 AppID 单独安装（独立 ACF/目录）；写进父 ACF 会被 Steam 移除并
    触发 Update Required。

    返回 ``{"parent_gids": {...}, "dlc_gids": {dlc_appid: {...}},
    "dlc_info": [{appid, name, installdir, depots, gids}], "warnings": [...]}``；
    父 AppInfo 不可用时退化为「gid 全部按父 app 保存」。
    """
    out = {"parent_gids": {}, "dlc_gids": {}, "dlc_info": [],
           "parent_depots": [], "parent_depot_gids": {},
           "dlc_depot_gids": {}, "warnings": []}
    gids = {str(k): str(v) for k, v in (parsed.get("gids") or {}).items() if v}
    keys = parsed.get("keys") or {}
    parent_depots = None
    listofdlc = []
    try:
        app = appinfo.fetch_info(target)
        plan = appinfo.plan_depots(target, app)
        parent_depots = set(plan["depots"].keys())
        out["parent_depots"] = sorted(parent_depots)
        out["parent_depot_gids"] = {
            str(d): str((info or {}).get("gid") or "")
            for d, info in (plan.get("depots") or {}).items()}
        raw = str(((app.get("extended") or {}).get("listofdlc")) or "")
        listofdlc = [x.strip() for x in raw.split(",") if x.strip().isdigit()]
    except Exception as exc:
        out["warnings"].append(
            "父 AppInfo 不可用（{}），lua 的 gid 全部按父 app 保存".format(exc))
    if parent_depots is None:
        # 父 AppInfo 拿不到就无法判断归属：直接按父 app 保存，别去查 DLC
        out["parent_gids"] = dict(gids)
        return out

    def _dlc_meta(dlc_id):
        """拉一个 DLC 的 AppInfo → ``(dlc_id, meta, err)``。"""
        try:
            dapp = appinfo.fetch_info(dlc_id)
            dplan = appinfo.plan_depots(dlc_id, dapp)
            return dlc_id, {
                "depots": set(dplan["depots"].keys()),
                "name": dplan.get("name") or "",
                "installdir": dplan.get("installdir") or "",
                "gids": {str(d): str((info or {}).get("gid") or "")
                         for d, info in (dplan.get("depots") or {}).items()},
            }, None
        except Exception as exc:  # noqa: BLE001 - 单个 DLC 失败不影响其它
            return dlc_id, None, str(exc)

    dlc_depots = {}

    def _load_dlcs(ids):
        """并发拉一组 DLC 的 AppInfo（串行时每个 DLC 一次请求，多了要几十秒）。"""
        if not ids:
            return
        if len(ids) > 1:
            try:
                with ThreadPoolExecutor(
                        max_workers=min(8, len(ids))) as _ex:
                    fetched = list(_ex.map(_dlc_meta, ids))
            except Exception:
                fetched = [_dlc_meta(cid) for cid in ids]
        else:
            fetched = [_dlc_meta(cid) for cid in ids]
        for dlc_id, meta, _err in fetched:
            if _err is not None:
                out["warnings"].append(
                    "DLC {} 的 AppInfo 不可用：{}".format(dlc_id, _err))
                continue
            dlc_depots[dlc_id] = meta

    # 先查 lua 里「裸 addappid」的 appid（通常就是带 key 的 DLC）；
    # listofdlc 只作兜底：lua 的 depot 还有没归属完的时候才去查
    # （DLC 多的游戏 listofdlc 几十上百个，全查要几十秒）
    primary = []
    for app_id in list(parsed.get("appids") or []):
        app_id = str(app_id)
        if app_id != str(target) and app_id not in primary:
            primary.append(app_id)
    fallback_dlc = []
    for app_id in listofdlc:
        app_id = str(app_id)
        if app_id != str(target) and app_id not in primary \
                and app_id not in fallback_dlc:
            fallback_dlc.append(app_id)
    _load_dlcs(primary)
    if fallback_dlc:
        claimed_d = set()
        for _meta in dlc_depots.values():
            claimed_d |= _meta["depots"]
        unassigned = {d for d in list(keys) + list(gids)
                      if d not in parent_depots and d not in claimed_d}
        if unassigned:
            _load_dlcs(fallback_dlc)
    claimed = set()
    for dlc_id, meta in dlc_depots.items():
        dmap = {d: g for d, g in gids.items() if d in meta["depots"]}
        has_key = any(d in keys for d in meta["depots"])
        if not dmap and not has_key:
            continue
        out["dlc_gids"][dlc_id] = dmap
        out["dlc_info"].append({
            "appid": dlc_id,
            "name": meta["name"],
            "installdir": meta["installdir"],
            "depots": sorted(meta["depots"]),
            "gids": len(dmap),
        })
        claimed |= meta["depots"]
    out["parent_gids"] = {d: g for d, g in gids.items() if d in parent_depots}
    # 未归属的 gid 留在父 pin（无害：prepare_stage 只对父 AppInfo 已有 depot 生效）
    for d, g in gids.items():
        if d not in parent_depots and d not in claimed:
            out["parent_gids"][d] = g
    out["dlc_depot_gids"] = {
        dlc_id: (dlc_depots.get(dlc_id) or {}).get("gids") or {}
        for dlc_id in out["dlc_gids"]}
    return out


# ---------------------------------------------------------------------------
# lua 配套 manifest（同目录散放 / zip 内）——只在本次安装临时使用，不落库
# ---------------------------------------------------------------------------
MANIFEST_NAME_RE = re.compile(r"^(\d+)_(\d+)\.manifest$", re.I)
ZIP_MAX_ENTRIES = 5000
ZIP_MAX_LUA_BYTES = 2 * 1024 * 1024
ZIP_MAX_MANIFEST_BYTES = 8 * 1024 * 1024


def _manifest_name_parts(name):
    """``<depot>_<gid>.manifest`` → ``(depot, gid)``；不是该格式返回 None。"""
    base = os.path.basename(str(name or "").replace("\\", "/"))
    m = MANIFEST_NAME_RE.match(base)
    if not m:
        return None
    return m.group(1), m.group(2)


def _zip_entry_basename(info):
    """取 zip 条目的 basename；无 UTF-8 标志的按 GBK 兜底（Windows 打的包）。"""
    name = info.filename
    if not (info.flag_bits & 0x800):
        try:
            name = name.encode("cp437").decode("gbk")
        except Exception:
            pass
    return os.path.basename(name.replace("\\", "/"))


def _zip_scan(zip_path):
    """索引 zip 内的 .lua 与 ``<depot>_<gid>.manifest`` 条目。

    只读中央目录（infolist），不解压任何内容。返回 ``{"ok": bool,
    "luas": [{entry, file}], "manifests": [{entry, file, depotId, gid,
    size}], "error": str}``。
    """
    try:
        with zipfile.ZipFile(str(zip_path)) as zf:
            infos = zf.infolist()
            if len(infos) > ZIP_MAX_ENTRIES:
                return {"ok": False, "luas": [], "manifests": [],
                        "error": "条目过多（{}）".format(len(infos))}
            luas, manifests = [], []
            for info in infos:
                if info.is_dir():
                    continue
                base = _zip_entry_basename(info)
                low = base.lower()
                if low.endswith(".lua"):
                    luas.append({"entry": info.filename, "file": base})
                elif low.endswith(".manifest"):
                    parts = _manifest_name_parts(base)
                    if parts:
                        manifests.append({
                            "entry": info.filename, "file": base,
                            "depotId": parts[0], "gid": parts[1],
                            "size": int(info.file_size or 0)})
            return {"ok": True, "luas": luas, "manifests": manifests,
                    "error": ""}
    except Exception as exc:
        return {"ok": False, "luas": [], "manifests": [], "error": str(exc)}


def _pick_zip_lua(zip_scan_result):
    """在 zip 的 lua 条目里选一个：优先 ``<appid>.lua``（纯数字名），否则第一个。"""
    luas = list((zip_scan_result or {}).get("luas") or [])
    for item in luas:
        stem = os.path.splitext(item.get("file") or "")[0]
        if stem.isdigit():
            return item
    return luas[0] if luas else None


def _is_zip_path(path):
    """判断路径是不是 zip（按扩展名或 zip 魔数；文件不存在返回 False）。"""
    if not path:
        return False
    if str(path).lower().endswith(".zip"):
        return True
    try:
        return zipfile.is_zipfile(str(path))
    except OSError:
        return False


def read_lua_source(text="", path=""):
    """读 lua 内容：优先 ``text``；``path`` 可为 .lua 或含 lua 的 zip。

    zip 内选 lua 规则见 :func:`_pick_zip_lua`；返回的第二个元素是**lua 自身
    的文件名**（``parse_lua`` 靠它做 ``<appid>.lua`` → appid 的推断）。
    """
    if (text or "").strip():
        return str(text), ""
    path = str(path or "").strip()
    if not path:
        raise ValueError("请粘贴 lua 内容或填写设备上的 lua 文件路径")
    if _is_zip_path(path):
        scan = _zip_scan(path)
        if not scan["ok"]:
            raise ValueError("zip 打不开：{}".format(scan["error"]))
        if not scan["luas"]:
            raise ValueError("zip 里没有 .lua 文件")
        picked = _pick_zip_lua(scan) or scan["luas"][0]
        try:
            with zipfile.ZipFile(path) as zf:
                raw = zf.read(picked["entry"])
        except RuntimeError as exc:
            raise ValueError("zip 里的 lua 读取失败（可能带密码）：{}".format(exc))
        except Exception as exc:
            raise ValueError("zip 里的 lua 读取失败：{}".format(exc))
        return raw.decode("utf-8", "ignore"), picked["file"]
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        return f.read(), os.path.basename(path)


# 自动扫描 lua 的候选目录（Android 常见下载目录；不存在/无权限会跳过）
LUA_SCAN_DIRS = (
    "/sdcard/Download",
    "/sdcard/Downloads",
    "/storage/emulated/0/Download",
    "/storage/emulated/0/Downloads",
)
LUA_SCAN_MAX = 50
LUA_SCAN_DEPTH = 2  # 目录层级（含 Download 下一层子目录）


def _candidate_lua_dirs(dirs=None):
    """候选扫描目录：显式传入 → 默认列表 + HOME/Download + EXTERNAL_STORAGE/Download。"""
    if dirs:
        return [str(d) for d in dirs]
    out = list(LUA_SCAN_DIRS)
    for extra in (os.path.join(HOME, "Download"),
                  os.path.join(os.environ.get("EXTERNAL_STORAGE", "").strip()
                               or "/nonexistent", "Download")):
        if extra and extra not in out:
            out.append(extra)
    return out


def find_lua_files(dirs=None, limit=LUA_SCAN_MAX):
    """扫描候选目录里的 .lua 与「含 lua 的 zip」（按修改时间倒序，最多 ``limit`` 条）。

    返回 ``{"dirs": [...存在并被扫描的目录...], "files": [{path, name, size,
    mtime, appid, kind, luaName?, manifestCount?}]}``：``kind`` 为 ``lua`` 或
    ``zip``；zip 只读中央目录（不解压），不含 .lua 的 zip 不列出。``appid``
    优先取 zip 内 lua 文件名，其次 zip 文件名里的纯数字。
    """
    found = []
    seen = set()
    used_dirs = []
    for base in _candidate_lua_dirs(dirs):
        base = str(base or "").strip()
        if not base or not os.path.isdir(base):
            continue
        used_dirs.append(base)
        for root, dirnames, filenames in os.walk(base):
            rel = os.path.relpath(root, base)
            depth = 0 if rel in (".", "") else rel.count(os.sep) + 1
            if depth >= LUA_SCAN_DEPTH:
                dirnames[:] = []
            else:
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for name in filenames:
                low = name.lower()
                if not (low.endswith(".lua") or low.endswith(".zip")):
                    continue
                path = os.path.join(root, name)
                if path in seen:
                    continue
                seen.add(path)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                if low.endswith(".lua"):
                    stem = name[:-4]
                    found.append({
                        "path": path, "name": name, "size": st.st_size,
                        "mtime": int(st.st_mtime),
                        "appid": stem if stem.isdigit() else "",
                        "kind": "lua",
                    })
                    continue
                # .zip：只读中央目录，看里面有没有 lua（lua+manifest 同包）
                scan = _zip_scan(path)
                if not scan["ok"] or not scan["luas"]:
                    continue
                picked = _pick_zip_lua(scan) or scan["luas"][0]
                lua_file = picked.get("file") or ""
                lua_stem = os.path.splitext(lua_file)[0]
                stem = name[:-4]
                appid = (lua_stem if lua_stem.isdigit()
                         else (stem if stem.isdigit() else ""))
                found.append({
                    "path": path, "name": name, "size": st.st_size,
                    "mtime": int(st.st_mtime), "appid": appid,
                    "kind": "zip", "luaName": lua_file,
                    "manifestCount": len(scan["manifests"]),
                })
    found.sort(key=lambda item: item["mtime"], reverse=True)
    return {"dirs": used_dirs, "files": found[:max(1, int(limit))]}


def _validate_local_entry(entry, depot_id, gid):
    """读一个本地 manifest 条目并校验；返回 ``(ok, reason)``。"""
    if manifest_sources is None:
        return False, "manifest 校验模块未加载"
    size = int(entry.get("size") or 0)
    if size > ZIP_MAX_MANIFEST_BYTES:
        return False, "文件过大（{} 字节）".format(size)
    try:
        if entry.get("zip"):
            with zipfile.ZipFile(str(entry["zip"])) as zf:
                data = zf.read(entry["entry"])
        else:
            with open(str(entry["path"]), "rb") as fh:
                data = fh.read(ZIP_MAX_MANIFEST_BYTES + 1)
    except Exception as exc:
        return False, str(exc)
    if len(data) > ZIP_MAX_MANIFEST_BYTES:
        return False, "文件过大"
    try:
        manifest_sources.validate_manifest_bytes(data, str(depot_id), str(gid))
    except Exception as exc:
        return False, str(exc)
    return True, ""


def _collect_local_manifest_entries(lua_path, out):
    """列出 lua 配套的 manifest 候选条目（同目录散放 + 同目录 zip / 同包 zip）。"""
    entries = []
    if _is_zip_path(lua_path):
        scan = _zip_scan(lua_path)
        if not scan["ok"]:
            out["warnings"].append("zip {} 读取失败：{}".format(
                os.path.basename(str(lua_path)), scan["error"]))
            return entries
        out["sources"].append("zip:" + str(lua_path))
        for m in scan["manifests"]:
            entries.append({"depotId": m["depotId"], "gid": m["gid"],
                            "file": m["file"], "zip": str(lua_path),
                            "entry": m["entry"], "size": m["size"]})
        return entries
    lua_dir = os.path.dirname(os.path.abspath(str(lua_path)))
    if not os.path.isdir(lua_dir):
        out["warnings"].append("lua 所在目录不存在：{}".format(lua_dir))
        return entries
    out["sources"].append("dir:" + lua_dir)
    zips = []
    try:
        with os.scandir(lua_dir) as it:
            for item in it:
                if not item.is_file():
                    continue
                low = item.name.lower()
                if low.endswith(".manifest"):
                    parts = _manifest_name_parts(item.name)
                    if not parts:
                        continue
                    try:
                        size = item.stat().st_size
                    except OSError:
                        size = 0
                    entries.append({"depotId": parts[0], "gid": parts[1],
                                    "file": item.name, "path": item.path,
                                    "size": size})
                elif low.endswith(".zip"):
                    zips.append(item.path)
    except OSError as exc:
        out["warnings"].append("目录读取失败：{}".format(exc))
    for zp in sorted(zips):
        scan = _zip_scan(zp)
        if not scan["ok"]:
            out["warnings"].append("zip {} 读取失败：{}".format(
                os.path.basename(zp), scan["error"]))
            continue
        if not scan["manifests"]:
            continue
        out["sources"].append("zip:" + zp)
        for m in scan["manifests"]:
            entries.append({"depotId": m["depotId"], "gid": m["gid"],
                            "file": m["file"], "zip": zp,
                            "entry": m["entry"], "size": m["size"]})
    return entries


def _scan_local_manifests(parsed, lua_path, target, grouped):
    """预览用：统计 lua 配套本地 manifest 的命中 / 无效 / 将固定 / 冲突。

    只读校验，不复制、不落盘。规则：文件名 ``<depot>_<gid>.manifest``，且
    gid 与「lua 的 setManifestid」或「AppInfo public gid」一致才算命中；
    lua 没 pin 且同 depot 唯一 gid → ``wouldPin``；多个 gid → ``conflicts``。
    """
    out = {"sources": [], "found": 0, "matched": [], "invalid": [],
           "wouldPin": [], "conflicts": [], "warnings": []}
    path = str(lua_path or "").strip()
    if not path:
        return out
    entries = _collect_local_manifest_entries(path, out)
    keys = parsed.get("keys") or {}
    pins = {str(d): str(g) for d, g in (parsed.get("gids") or {}).items() if g}
    grouped = grouped or {}
    depot_app = {}
    appinfo_gid = {}
    for d, g in (grouped.get("parent_depot_gids") or {}).items():
        depot_app[str(d)] = str(target)
        appinfo_gid[str(d)] = str(g)
    for dlc_id, gmap in (grouped.get("dlc_depot_gids") or {}).items():
        for d, g in (gmap or {}).items():
            depot_app[str(d)] = str(dlc_id)
            appinfo_gid[str(d)] = str(g)
    for d in list(keys) + list(pins):
        depot_app.setdefault(str(d), str(target))

    buckets = {}
    for e in entries:
        d = e["depotId"]
        if d not in depot_app:
            continue  # 与本 app 无关的 manifest（别的游戏的），忽略
        out["found"] += 1
        pin_gid = pins.get(d)
        want = pin_gid or appinfo_gid.get(d) or ""
        key = "matched" if (want and e["gid"] == want) else "other"
        buckets.setdefault(d, {}).setdefault(key, []).append(e)

    for d, bucket in sorted(buckets.items()):
        pin_gid = pins.get(d)
        matched = bucket.get("matched") or []
        others = bucket.get("other") or []
        if matched:
            used = None
            for e in matched:
                ok, why = _validate_local_entry(e, d, e["gid"])
                if ok:
                    used = e
                    break
                out["invalid"].append({"file": e["file"], "reason": why})
            if used is not None:
                out["matched"].append({
                    "depotId": d, "gid": used["gid"], "file": used["file"],
                    "from": "zip" if used.get("zip") else "dir",
                    "appid": depot_app.get(d, "")})
            continue
        if not others:
            continue
        gids = sorted({e["gid"] for e in others})
        if pin_gid:
            out["warnings"].append(
                "depot {} 固定在 gid {}，但本地只有 gid {} 的 manifest（不自动改）"
                .format(d, pin_gid, ", ".join(gids)))
            continue
        if len(gids) > 1:
            out["conflicts"].append({
                "depotId": d, "gids": gids,
                "files": sorted({e["file"] for e in others})})
            continue
        e = others[0]
        ok, why = _validate_local_entry(e, d, e["gid"])
        if not ok:
            out["invalid"].append({"file": e["file"], "reason": why})
            continue
        out["wouldPin"].append({
            "depotId": d, "gid": e["gid"], "file": e["file"],
            "appid": depot_app.get(d, "")})
    return out


def _prepare_local_manifests(appid, work_dir=None):
    """准备本次安装的本地 manifest 目录（lua 原件同目录散放 / zip 内）。

    返回 ``(extra_dirs, notes)``：散放的 lua 同目录直接作为额外查找目录；
    zip 内与 ``pins[appid]`` 匹配的条目临时解到 ``<work>/<appid>/local-manifests``
    （安装结束随 work 一起删）。找不到原件 → 返回空列表（安装回落网络源）。
    """
    data = load_userkeys()
    src = (data.get("sources") or {}).get(str(appid)) or {}
    pins = {str(d): str(g)
            for d, g in ((data.get("pins") or {}).get(str(appid)) or {}).items()}
    extra, notes = [], []
    if not src and not pins:
        return extra, notes

    dirs, zips = [], []
    if src.get("dir"):
        dirs.append(str(src["dir"]))
    if src.get("zip"):
        zips.append(str(src["zip"]))
    for d in list(dirs):
        try:
            if not os.path.isdir(d):
                continue
            with os.scandir(d) as it:
                for item in it:
                    if item.is_file() and item.name.lower().endswith(".zip"):
                        zips.append(item.path)
        except OSError:
            pass
    for d in dirs:
        if os.path.isdir(d):
            if d not in extra:
                extra.append(d)
        else:
            notes.append("lua 所在目录不存在：{}".format(d))

    seen_zips = []
    for z in zips:
        if z not in seen_zips:
            seen_zips.append(z)
    if seen_zips and pins:
        base_work = work_dir or install_work_dir(appid)
        out_dir = os.path.join(str(base_work), "local-manifests")
        wanted = {"{}_{}.manifest".format(d, g).lower()
                  for d, g in pins.items()}
        written = 0
        for zp in seen_zips:
            scan = _zip_scan(zp)
            if not scan["ok"]:
                continue
            hits = [m for m in scan["manifests"]
                    if (m["file"] or "").lower() in wanted]
            if not hits:
                continue
            try:
                os.makedirs(out_dir, exist_ok=True)
                with zipfile.ZipFile(zp) as zf:
                    for m in hits:
                        dest = os.path.join(out_dir, m["file"])
                        if os.path.exists(dest):
                            continue
                        if int(m.get("size") or 0) > ZIP_MAX_MANIFEST_BYTES:
                            continue
                        with open(dest, "wb") as fh:
                            fh.write(zf.read(m["entry"]))
                        written += 1
            except Exception as exc:
                notes.append("zip {} 解出失败：{}".format(
                    os.path.basename(zp), exc))
        if written:
            extra.append(out_dir)
            notes.append("从 zip 临时解出 {} 个 manifest（安装完自动清理）".format(written))
    return extra, notes


# ---------------------------------------------------------------------------
# steamcmd AppInfo 查询（保留自上游，公开 depot 收集部分）
# ---------------------------------------------------------------------------
def _collect_public_depots(depots: dict, gids: dict, sizes: dict, info: dict,
                           dlc_app_id: str = "") -> None:
    """把 AppInfo 的公开分支 depot 汇总进 gids/sizes/info（上游逻辑）。"""
    if not isinstance(depots, dict):
        return
    for depot_id, meta in depots.items():
        if not isinstance(depot_id, str) or not depot_id.isdigit():
            continue  # branches / baselanguages 等元数据键
        if not isinstance(meta, dict):
            continue
        config = meta.get("config") if isinstance(meta.get("config"), dict) else {}
        oslist = str(config.get("oslist") or "")
        if oslist and "windows" not in oslist:
            continue
        manifests = meta.get("manifests")
        public = manifests.get("public") if isinstance(manifests, dict) else {}
        if not isinstance(public, dict):
            continue
        gid = str(public.get("gid") or "")
        if not gid:
            continue
        gids[depot_id] = gid
        size = str(public.get("size") or "")
        if size:
            sizes[depot_id] = size
        entry = {}
        if dlc_app_id:
            entry["dlcAppId"] = dlc_app_id
        elif config.get("oslist") or config.get("language"):
            entry["target"] = " ".join(
                str(x) for x in (config.get("oslist"), config.get("language")) if x)
        if entry:
            info[depot_id] = entry


def _fetch_appinfo(app_id: str):
    """steamcmd AppInfo 拉取（上游逻辑，返回 None 表示请求失败）。"""
    url = STEAMCMD_BASE_URL + "/" + app_id
    try:
        import urllib.request
        req = urllib.request.Request(url, headers={"User-Agent": "sff-dd-decky/0.1"})
        with urllib.request.urlopen(req, timeout=40) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        app = (data.get("data") or {}).get(app_id)
        return app if isinstance(app, dict) else None
    except Exception:
        decky.logger.warning("steamcmd appinfo fetch failed for %s", app_id, exc_info=True)
        return None


def _dlc_ids_with_own_depots(app, wanted_ids, known_depots):
    """hasdepotsindlc=1 时，DLC 的 depot 只在 DLC 自己的 AppInfo 里（上游补丁）。"""
    depots = app.get("depots") if isinstance(app.get("depots"), dict) else {}
    if str(depots.get("hasdepotsindlc", "")) != "1":
        return []
    extended = app.get("extended") if isinstance(app.get("extended"), dict) else {}
    listed = [d.strip() for d in str(extended.get("listofdlc", "")).split(",")
              if d.strip().isdigit()]
    return [d for d in listed
            if d in wanted_ids and d not in known_depots][:MAX_DLC_APPINFO_REQUESTS]


def get_steam_manifest_ids(app_id: str) -> dict:
    """公开分支 manifest gid 汇总（用于更新检测与 Depot 展示）。

    SFF: 相比上游去掉 wanted_ids 过滤与 lua 联动，DroidDeck 场景
    直接返回全部 windows depot 的公开 gid。
    """
    normalized = str(app_id).strip()
    if not normalized.isdigit():
        return {"ok": False, "code": "invalid_app_id", "message": "AppID 必须是数字"}
    app = _fetch_appinfo(normalized)
    if app is None:
        return {"ok": False, "code": "steamcmd_failed",
                "message": "steamcmd.net 请求失败"}
    depots = app.get("depots") if isinstance(app.get("depots"), dict) else {}
    gids, sizes, info = {}, {}, {}
    _collect_public_depots(depots, gids, sizes, info)
    branch_updated = {}
    public = depots.get("branches", {}).get("public", {}) if isinstance(
        depots.get("branches"), dict) else {}
    value = str(public.get("timeupdated") or "")
    if value.isdigit():
        branch_updated[normalized] = int(value)

    dlc_ids = _dlc_ids_with_own_depots(app, set(), set(gids))
    failed_dlc = []
    if dlc_ids:
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(_fetch_appinfo, dlc_ids))
        for dlc_id, dlc_app in zip(dlc_ids, results):
            if dlc_app is None:
                failed_dlc.append(dlc_id)
                continue
            dlc_depots = dlc_app.get("depots")
            if isinstance(dlc_depots, dict):
                _collect_public_depots(dlc_depots, gids, sizes, info,
                                       dlc_app_id=dlc_id)
                dlc_branches = dlc_depots.get("branches", {})
                if isinstance(dlc_branches, dict):
                    dlc_public = dlc_branches.get("public", {})
                    if isinstance(dlc_public, dict):
                        v = str(dlc_public.get("timeupdated") or "")
                        if v.isdigit():
                            branch_updated[dlc_id] = int(v)
    return {"ok": True, "appId": normalized, "gids": gids, "sizes": sizes,
            "depots": info, "dlcChecked": [d for d in dlc_ids if d not in failed_dlc],
            "dlcFailed": failed_dlc, "branchUpdated": branch_updated}


# ---------------------------------------------------------------------------
# 下载进度 → Job 桥接（SFF 核心）
# ---------------------------------------------------------------------------
def _json_safe(obj):
    """把返回值里所有 Path / 其他非 JSON 类型转成基本类型。

    Decky RPC 层用 json.dumps 序列化返回值，PosixPath 会直接 TypeError
    （实机日志：Object of type PosixPath is not JSON serializable）。
    sff_dd 返回的 dict 里散落着 Path 对象，所有 RPC 出口统一过一遍。
    """
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, os.PathLike):
        return str(obj)
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)  # 兜底：任何其他对象转字符串展示


def _job_progress_sink(job):
    """把 sff_dd 的 progress 事件接到 Job 上（总量预分配 + depot 加权）。

    口径说明（修复实机 -1/-1 与容量虚高）：
      * `start` 事件的 bytes 是**单个 depot** 的 cb_disk_original；
      * `chunk_ok` 的 bytes 是**单 depot 内**的已下载累计（done_bytes），
        两个 depot 各自从 0 重新计数；
      * 因此任务级进度 = 已完成 depot 的 bytes 终值之和 + 当前 depot 的
        chunk_ok 累计；任务级总量 = 所有 depot 的 start.bytes 之和。
      * done 事件（该 depot 收尾）后 bytes 累计进 base。
    """
    state = {"base": 0, "total": 0, "cur_depot_bytes": 0}

    def sink(event):
        if job.cancelled:
            raise KeyboardInterrupt("cancelled")
        if isinstance(event, str):
            job.set_phase(event)
            return
        kind = event.get("type")
        if kind == "start":
            # 新 depot 开始：上一个 depot 的累计已并入 base（见 done 分支），
            # 这里直接换当前 depot 计数。total 只增不减（去重后 plan 基准）。
            state["cur_depot_bytes"] = 0
            depot_bytes = int(event.get("bytes") or 0)
            state["total"] += depot_bytes
            job.set_progress(state["base"], max(state["total"], state["base"]))
            job.log("[下载] depot {}: {} 个文件 / {:.1f} MB".format(
                event.get("depot"), event.get("files"), depot_bytes / 1048576.0))
            decky.logger.info("[安装 %s] 下载 depot %s: %d 文件 / %.1f MB",
                              job.appid, event.get("depot"),
                              event.get("files") or 0, depot_bytes / 1048576.0)
        elif kind == "chunk_ok":
            done, total = event.get("done"), event.get("total")
            state["cur_depot_bytes"] = int(event.get("bytes") or 0)
            job.set_progress(state["base"] + state["cur_depot_bytes"],
                             state["total"])
            if done == total or (isinstance(done, int) and done % 50 == 0):
                job.log("  [{}/{}] {} 累计 {:.1f} MB".format(
                    done, total, event.get("rel"),
                    state["cur_depot_bytes"] / 1048576.0))
        elif kind == "chunk_fail":
            job.log("  [失败] {} {}".format(event.get("rel"), event.get("reason")))
            decky.logger.warning("[安装 %s] chunk 失败 %s: %s",
                                 job.appid, event.get("rel"),
                                 event.get("reason"))
        elif kind == "verify_start":
            # 校验开始：先给进度条一个总量（bytesTotal），队列页立刻能画出 0%
            job.set_progress(int(event.get("bytes") or 0),
                             int(event.get("bytes_total") or 0))
            job.set_phase("校验 {} 个文件 / {} 个 chunk …".format(
                event.get("files"), event.get("chunks")), log=False)
        elif kind == "verify_progress":
            # 校验进度：verify.py 的事件带 bytes_total → 推进度条
            # （QueuePage 绿条读 bytesDone/bytesTotal）；chunk_dl 的「下载前
            # 校验已有文件」事件没有字节，只更新 phase 文本。两者都不刷日志。
            # 同时是暂停/取消的检查点——sink 开头有
            # `if job.cancelled: raise KeyboardInterrupt`。
            if "bytes_total" in event:
                job.set_progress(int(event.get("bytes") or 0),
                                 int(event.get("bytes_total") or 0))
            job.set_phase("校验中 {}/{} 个 chunk …".format(
                event.get("done"), event.get("total")), log=False)
        elif kind == "done":
            # depot 收尾：把该 depot 实际字节数并入 base，供下一个 depot 接力
            done_bytes = int(event.get("bytes") or 0)
            state["base"] += done_bytes
            state["cur_depot_bytes"] = 0
            job.set_progress(state["base"], max(state["total"], state["base"]))
            job.log("[完成] depot {}: ok={} fail={} {:.1f} MB".format(
                event.get("depot"), event.get("ok"), event.get("fail"),
                done_bytes / 1048576.0))
            decky.logger.info("[安装 %s] depot %s 完成: ok=%s fail=%s %.1f MB",
                              job.appid, event.get("depot"),
                              event.get("ok"), event.get("fail"),
                              done_bytes / 1048576.0)
        else:
            job.log(pipeline.format_event(event) if pipeline else str(event))
    return sink


def _cleanup_install_work(appid):
    """删掉 ``<work>/<appid>`` —— 取消安装时清掉已下载缓存（对齐 Steam 的 Cancel）。

    注意：**暂停**（pause）不走这里（暂停要保留文件以便续传）。
    """
    path = install_work_dir(appid)
    try:
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _dir_has_files(path):
    """目录树里是否存在任何文件（短路：发现第一个文件立刻返回 True）。

    不做全树统计 —— 已下载的目录（上千个 chunk 文件）只要撞到第一个文件
    就停，避免取消/失败收尾时遍历整棵目录树。
    """
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if entry.is_file(follow_symlinks=False):
                        return True
                    if (entry.is_dir(follow_symlinks=False)
                            and _dir_has_files(entry.path)):
                        return True
                except OSError:
                    continue
    except OSError:
        return False
    return False


def _prune_empty_work_dir(path):
    """0.1.38：任务失败收尾 —— ``<work>/<appid>`` 里没有任何文件就删掉空壳。

    有部分下载数据的目录**保留**（下次 verify 可续传）；只删纯空目录
    （如误输入 appid 在准备阶段就失败，只剩 ``os.makedirs`` 造的空壳）。
    返回是否删除了目录。
    """
    if not path or not os.path.isdir(path):
        return False
    if _dir_has_files(path):
        return False
    try:
        shutil.rmtree(path, ignore_errors=True)
        return True
    except OSError:
        return False


def _cancel_cleanup_for_restored(job):
    """0.1.37：重启恢复出来的任务被「取消」时调用（只清安装任务的下载缓存）。"""
    if getattr(job, "kind", "") == "install":
        return _cleanup_install_work(job.appid)
    return None


def _installed_game_info(appid):
    """已装游戏的信息（含 game_dir）；没有 ACF（未安装）返回 None。"""
    if sff_library is None:
        return None
    steam_root = detect_steam_root()
    if not steam_root:
        return None
    try:
        info = sff_library.describe(str(appid), steam_root)
    except Exception:
        return None
    if not info or not info.get("acf_path"):
        return None
    return info


def _run_unpack_job(job, appid):
    """脱壳任务体：检测 SteamStub 壳（.bind）→ mono + Steamless 脱壳。"""
    if steamstub is None:
        raise RuntimeError("引擎缺 steamstub 模块（请重装插件）")
    info = _installed_game_info(appid)
    game_dir = (info or {}).get("game_dir") or ""
    if not game_dir:
        raise RuntimeError("找不到已安装的游戏目录（appid {}）".format(appid))
    if not os.path.isdir(game_dir):
        raise RuntimeError("游戏目录不存在：{}".format(game_dir))
    job.set_phase("== 检查 SteamStub 壳 ==")
    probe = steamstub.probe_game_dir(game_dir)
    exes = probe.get("exes") or []
    packed = probe.get("packed") or []
    decky.logger.info("[脱壳 %s] 候选 exe %d 个，带 .bind 壳 %d 个",
                      appid, len(exes), len(packed))
    job.log("[检测] 候选 exe {} 个，带 SteamStub 壳（.bind）{} 个".format(
        len(exes), len(packed)))
    if not packed:
        job.finish_ok("未发现 SteamStub 壳（无需脱壳）")
        return
    for item in packed:
        job.log("[检测] 带壳：{}（{} 字节）".format(
            item.get("rel"), item.get("size")))
    job.set_phase("== 脱壳（mono + Steamless）==")

    def _progress(msg):
        if job.cancelled:
            raise KeyboardInterrupt("cancelled")
        job.log(str(msg))

    report = steamstub.unpack_game_dir(game_dir, progress=_progress)
    unpacked = report.get("unpacked") or []
    failed = report.get("failed") or []
    for rel in unpacked:
        decky.logger.info("[脱壳 %s] 已脱壳：%s", appid, rel)
    lines = []
    if report.get("message"):
        lines.append(report["message"])
    lines.extend(unpacked)
    for item in failed:
        job.log("[失败] {}：{}".format(item.get("rel"), item.get("error")))
    lines.append("原 exe 已备份为 *.bak_stub；请重新启动游戏")
    if not report.get("ok"):
        raise RuntimeError("\n".join(lines))
    job.set_phase("已脱壳 {} 个 exe".format(len(unpacked)), log=False)
    job.finish_ok("\n".join(lines))


def _run_verify_job(job, appid):
    """校验任务体：Steam 式「验证文件完整性」—— 发现坏块直接修复。"""
    if sff_verify is None:
        raise RuntimeError("校验模块 sff_verify 未加载（请重装插件）")
    steam_root = detect_steam_root()
    if not steam_root:
        raise RuntimeError("找不到 Steam 根目录")
    job.set_phase("== 校验 {}（发现坏块直接修复）==".format(appid))
    report = sff_verify.verify_game(
        appid, steam_root, repair=True,
        workers=resolve_workers(load_settings()),
        progress=_job_progress_sink(job))
    lines = [
        "校验完成：检查 {} 个 chunk；异常 {}；已修复 {}；失败 {}（{:.1f}s）".format(
            report.get("checked", 0), report.get("bad", 0),
            report.get("repaired", 0), report.get("failed", 0),
            report.get("seconds", 0.0)),
    ]
    for d in report.get("depots") or []:
        if d.get("error"):
            lines.append("  depot {}: 跳过（{}）".format(
                d.get("depot"), d.get("error")))
        for s in (d.get("samples") or [])[:5]:
            lines.append("  [{}] {}".format(d.get("depot"), s))
    # 队列卡片显示的是 error || phase —— 把结果摘要写进 phase，
    # 否则校验结束后卡片上还挂着「校验中 …」，看着像没反应。
    job.set_phase(lines[0], log=False)
    job.finish_ok("\n".join(lines))


# ---------------- 方案 A：存档手动云同步（sff_dd.cloud_sync） ----------------

def _cloud_conf():
    """settings.json 里的 ``cloud`` 子对象（WebDAV 配置；缺失返回 {}）。"""
    settings = load_settings()
    conf = settings.get("cloud") if isinstance(settings, dict) else None
    return dict(conf) if isinstance(conf, dict) else {}


def _cloud_backup_dir():
    """拉取存档前的本地备份根目录：<work>/cloud_backups/<账号>/<appid>/<时间>。"""
    return os.path.join(_work_dir(), "cloud_backups")


def _cloud_client():
    """按设置构造 WebDAV 客户端；未配置 url 时抛 cloud_sync.WebDavError。"""
    conf = _cloud_conf()
    url = str(conf.get("url") or "").strip()
    if not url:
        raise cloud_sync.WebDavError("还没有配置 WebDAV 地址（请到「存档同步」页填写）")
    return cloud_sync.make_client(conf)


# ---- 自动同步状态文件（runtime/cloud_sync_state.json）：running / last / last_pull_scan ----

_CLOUD_LOCK = threading.Lock()
_CLOUD_TICK_SECONDS = 15          # 0.1.48：watchdog 轮询周期（10→15 秒；退出检测最晚迟 15 秒）
_CLOUD_PULL_SCAN_SECONDS = 900    # 自动拉取扫描周期（15 分钟；坚果云有月度请求限额）
# 0.1.49：总览结果缓存 60 秒 —— 反复打开「存档同步」页/切 tab 回来不重复打 WebDAV
# （坚果云并发/高频会 503 限流，页面顶部就出红框）。有 remote_error 时不缓存；
# 上传/拉取（_cloud_note_last）与恢复备份后清空。
_CLOUD_OVERVIEW_CACHE = {}
_CLOUD_OVERVIEW_TTL = 60.0
_CLOUD_WATCHDOG_STOP = threading.Event()
_CLOUD_WATCHDOG_THREAD = None


def _cloud_state_path():
    return os.path.join(decky.DECKY_PLUGIN_RUNTIME_DIR, "cloud_sync_state.json")


def _load_cloud_state():
    try:
        with open(_cloud_state_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_cloud_state(state):
    try:
        os.makedirs(os.path.dirname(_cloud_state_path()), exist_ok=True)
        tmp = _cloud_state_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, _cloud_state_path())
    except Exception:
        pass


def _cloud_auto_enabled(conf=None):
    """自动同步开关（settings.cloud.auto_sync，缺省 True）。"""
    conf = conf if isinstance(conf, dict) else _cloud_conf()
    return bool(conf.get("auto_sync", True))


def _cloud_force_appids(conf=None):
    """用户对「Steam 真拥有」游戏手动强制启用的 appid 集合。"""
    conf = conf if isinstance(conf, dict) else _cloud_conf()
    return set(str(x) for x in (conf.get("force_appids") or []) if str(x).isdigit())


# 0.1.48：console_log 的 (size, mtime) 没变 → 复用上次结果；
# 每 ~75 秒才全量读一次（含 /proc 扫描）。
_CLOUD_RUNNING_STATE = {}


def _cloud_running_games(steam_root):
    """正在运行的游戏 appid：/proc（reaper/SteamAppId）+ console_log 事件兜底。

    0.1.23 实测：Decky 后端的 /proc 里看不到 Steam 的 reaper 进程（只有
    gamescopereaper），所以「游戏退出」事件要靠 Steam 自己的
    ``logs/console_log.txt`` 里的 ``Game process removed`` 兜底。

    0.1.48：每跳只 ``stat`` 一次 console_log.txt；size/mtime 没变就直接复用
    上次结果（不读 128KB、不扫 /proc）——不玩游戏时几乎零开销。
    """
    if cloud_sync is None or not steam_root:
        return set()
    root = str(steam_root)
    log_path = os.path.join(root, "logs", "console_log.txt")
    try:
        st = os.stat(log_path)
        sig = (int(st.st_size), int(st.st_mtime))
    except OSError:
        sig = (-1, -1)
    now = time.time()
    cache = _CLOUD_RUNNING_STATE
    if cache.get("root") == root and cache.get("sig") == sig:
        if now - float(cache.get("full_ts") or 0) < 75.0:
            return set(cache.get("result") or ())
    try:
        result = cloud_sync.running_game_appids(console_log=log_path)
    except Exception:
        return set()
    _CLOUD_RUNNING_STATE.update({
        "root": root, "sig": sig,
        "result": set(result), "full_ts": now,
    })
    return result


# 0.1.48：addpath 预热的节流表（同一 appid 5 分钟内只试一次）
_CLOUD_WARM_TS = {}


def _cloud_warm_overrides(appids):
    """对几个 appid 强制刷新 AppInfo addpath（失败/已查过的由 cloud_sync 内部处理）。

    0.1.48：只在「磁盘缓存里还没有记录」的 Auto-Cloud 已安装游戏上触发，
    成功（含空结果）落盘后，扫描路径就完全不用联网了。
    """
    if cloud_sync is None:
        return
    now = time.time()
    for appid in appids or []:
        appid = str(appid)
        if now - float(_CLOUD_WARM_TS.get(appid) or 0) < 300.0:
            continue
        _CLOUD_WARM_TS[appid] = now
        try:
            cloud_sync.refresh_ufs_root_addpaths(appid)
        except Exception:
            pass


def _cloud_note_last(account, appid, op):
    """记录某存档上次上传/拉取时间（last["账号/appid"][op]）。"""
    with _CLOUD_LOCK:
        state = _load_cloud_state()
        last = state.get("last")
        if not isinstance(last, dict):
            last = {}
        key = "{}/{}".format(account, appid)
        info = last.get(key)
        if not isinstance(info, dict):
            info = {}
        info[op] = time.time()
        last[key] = info
        state["last"] = last
        _save_cloud_state(state)
    # 0.1.49：存档状态变了 → 总览缓存作废
    _CLOUD_OVERVIEW_CACHE.clear()


def _vdf_child(node, name):
    """在 VDF dict 里按名字（大小写不敏感）找子节点。"""
    if not isinstance(node, dict):
        return None
    if name in node:
        return node[name]
    low = str(name).lower()
    for key, value in node.items():
        if str(key).lower() == low:
            return value
    return None


# 0.1.29：localconfig.vdf 解析缓存 {(路径, mtime_ns, 大小): {appid: True}}
_LOCALCONFIG_CACHE = {}
_LOCALCONFIG_LOCK = threading.Lock()
# 0.1.29：ACF InstalledDepots 缓存 {steam_root: (时间戳, {appid: {depot: gid}})}
_ACF_DEPOTS_CACHE = {}
_ACF_DEPOTS_LOCK = threading.Lock()
_ACF_DEPOTS_TTL = 60.0


def _steam_cloud_enabled_map(steam_root):
    """一次性解析所有账号的 ``localconfig.vdf`` → ``{appid: True}``。

    只收「云开关为 1」的游戏。0.1.29 之前是每查一个 appid 就把几 MB 的
    localconfig.vdf 重新解析一遍（N 个 appid × M 个账号），存档同步页
    因此要卡好几秒；现在每个文件只解析一次并按 (路径, mtime) 缓存。
    """
    out = {}
    if not steam_root:
        return out
    try:
        from sff_dd import vdf as _vdf
    except Exception:
        return out
    userdir = os.path.join(str(steam_root), "userdata")
    try:
        names = sorted(os.listdir(userdir))
    except OSError:
        return out
    for acc in names:
        if not acc.isdigit():
            continue
        path = os.path.join(userdir, acc, "config", "localconfig.vdf")
        try:
            st = os.stat(path)
        except OSError:
            continue
        key = (path, int(getattr(st, "st_mtime_ns", 0)), int(st.st_size))
        with _LOCALCONFIG_LOCK:
            cached = _LOCALCONFIG_CACHE.get(key)
        if cached is None:
            cached = {}
            try:
                data = _vdf.load(path)
            except Exception:
                data = None
            # 真实 localconfig.vdf 顶层是 "UserLocalConfigStore"（vdf.load 不剥壳）；
            # 0.1.29 顺带修掉旧实现直接从顶层找 "Software" → 永远 False 的问题。
            bases = []
            wrapped = _vdf_child(data, "UserLocalConfigStore")
            if isinstance(wrapped, dict):
                bases.append(wrapped)
            if isinstance(data, dict):
                bases.append(data)
            node = None
            for base in bases:
                cur = base
                for name in ("Software", "Valve", "Steam", "apps"):
                    cur = _vdf_child(cur, name)
                    if cur is None:
                        break
                if isinstance(cur, dict):
                    node = cur
                    break
            if isinstance(node, dict):
                for appid, app_node in node.items():
                    if not str(appid).isdigit() or not isinstance(app_node, dict):
                        continue
                    for k, v in app_node.items():
                        if "cloud" in str(k).lower() and str(v).strip() == "1":
                            cached[str(appid)] = True
                            break
            with _LOCALCONFIG_LOCK:
                if len(_LOCALCONFIG_CACHE) >= 16:
                    _LOCALCONFIG_CACHE.clear()
                _LOCALCONFIG_CACHE[key] = cached
        out.update(cached)
    return out


def _steam_cloud_enabled(steam_root, appid):
    """单个 appid 的云开关（0.1.29 起走一次性解析 + 缓存）。

    读不到 / 没这个游戏 / 没 cloud 相关键 → 返回 False。
    """
    try:
        return bool(_steam_cloud_enabled_map(steam_root).get(str(appid)))
    except Exception:
        return False


def _acf_depots_for(steam_root, appids):
    """批量读 ACF 的 InstalledDepots → ``{appid: {depot: gid}}``（60 秒整表缓存）。

    ``list_acf_depots`` 每次都要重读 libraryfolders.vdf 再逐库找 ACF；
    几十个 appid 就等于把库目录扫几十遍，这里缓存住避免重复 IO。
    """
    out = {}
    if not steam_root:
        return out
    key = str(steam_root)
    now = time.time()
    with _ACF_DEPOTS_LOCK:
        cached = _ACF_DEPOTS_CACHE.get(key)
        if cached and now - float(cached[0]) < _ACF_DEPOTS_TTL:
            table = cached[1]
        else:
            table = {}
            _ACF_DEPOTS_CACHE[key] = (now, table)
    for appid in appids or []:
        appid = str(appid)
        if appid not in table:
            depots = {}
            try:
                if sff_library is not None:
                    depots = sff_library.list_acf_depots(steam_root, appid) or {}
            except Exception:
                depots = {}
            table[appid] = depots
        out[appid] = table[appid]
    return out


def _cloud_current_account(steam_root):
    """当前登录的 Steam 账号（``userdata`` 下的账号目录名）；判断不出返回空串。

    0.1.31：存档同步页只列 / 只同步当前账号。
    顺序：``config/loginusers.vdf`` 里 ``MostRecent=1`` 的 SteamID64
    （减去 76561197960265728 得到账号 ID）→ ``userdata`` 里
    ``config/localconfig.vdf`` 最近修改的账号。
    """
    root = str(steam_root or "")
    if not root or not os.path.isdir(os.path.join(root, "userdata")):
        return ""
    try:
        from sff_dd import vdf as _vdf
    except Exception:
        _vdf = None
    if _vdf is not None:
        path = os.path.join(root, "config", "loginusers.vdf")
        try:
            data = _vdf.load(path) if os.path.isfile(path) else None
        except Exception:
            data = None
        users = _vdf_child(data, "users")
        if isinstance(users, dict):
            for sid, node in users.items():
                if not isinstance(node, dict):
                    continue
                if str(node.get("MostRecent") or "").strip() != "1":
                    continue
                try:
                    sid_int = int(str(sid))
                except (TypeError, ValueError):
                    continue
                if sid_int <= 76561197960265728:
                    continue
                acc = str(sid_int - 76561197960265728)
                if os.path.isdir(os.path.join(root, "userdata", acc)):
                    return acc
    # 兜底：userdata 里 localconfig.vdf 最近改动的账号
    best, best_mtime = "", 0.0
    try:
        names = sorted(os.listdir(os.path.join(root, "userdata")))
    except OSError:
        return ""
    for name in names:
        if not name.isdigit():
            continue
        cfg = os.path.join(root, "userdata", name, "config", "localconfig.vdf")
        try:
            mtime = os.path.getmtime(cfg)
        except OSError:
            continue
        if mtime > best_mtime:
            best, best_mtime = name, mtime
    return best


def _cloud_owned_map(steam_root, sls_dir, appids):
    """``{appid: bool}``；True = 视作 Steam 真拥有（官方云接管 → 方案 A 自动禁用）。

    主判据：该游戏 ACF 的 depot 命中 SLSsteam ``ManifestIds`` 版本锁
            （sff_dd 装的「假装拥有」都会写）；不命中 → 视为真拥有。
    辅助：``localconfig.vdf`` 里云开关为 1 → 直接判真拥有。

    0.1.29：localconfig.vdf **只解析一次**（原来每个 appid 重读一遍），
    ACF depots 走 60 秒整表缓存。
    """
    pinned = set()
    try:
        from sff_dd import sls_config as _sls
        pinned = set(str(k) for k in (_sls.list_manifest_ids(sls_dir) or {}).keys())
    except Exception:
        pinned = set()
    cloud_map = _steam_cloud_enabled_map(steam_root) if steam_root else {}
    depots_map = _acf_depots_for(steam_root, appids) if steam_root else {}
    out = {}
    for appid in appids or []:
        appid = str(appid)
        depots = depots_map.get(appid) or {}
        cloud_on = bool(cloud_map.get(appid))
        if pinned:
            out[appid] = bool(cloud_sync.steam_owned_state(
                pinned, depots, cloud_enabled=cloud_on))
        else:
            # 读不到 ManifestIds（SLS 配置缺失/路径不对）→ 退回只看云开关，
            # 否则「没锁」会把整张表误判成 Steam 真拥有而全部禁用
            out[appid] = bool(cloud_on)
    return out


def _cloud_progress_sink(job):
    """把 cloud_sync 的进度事件接到 Job 上（字节进度 + 阶段文本）。"""
    def sink(event):
        if not isinstance(event, dict):
            return
        if event.get("type") != "cloud_sync_progress":
            return
        if job.cancelled:
            raise KeyboardInterrupt("cancelled")
        job.set_progress(int(event.get("bytes") or 0),
                         int(event.get("bytes_total") or 0))
        action = "上传" if event.get("phase") == "upload" else "拉取"
        cur = event.get("current") or ""
        job.set_phase("{}存档 {}/{} 个文件{}".format(
            action, event.get("done", 0), event.get("total", 0),
            ("：" + cur) if cur else ""), log=False)
    return sink


def _run_cloud_sync_job(job, account, appid, op, prune=False, auto=False):
    """云存档任务体：upload / download（只搬文件，全程不动 Steam 进程）。"""
    if cloud_sync is None:
        raise RuntimeError("云同步模块 cloud_sync 未加载（请重装插件）")
    # 0.1.48：下载落盘需要 addpath 定位；先刷新一次（后台任务，联网可接受）
    try:
        cloud_sync.refresh_ufs_root_addpaths(str(appid))
    except Exception:
        pass
    steam_root = detect_steam_root()
    if not steam_root:
        raise RuntimeError("找不到 Steam 根目录")
    # 0.1.20：DroidDeck 上只能从 Steam 的 QAM 进本页面，「退出 Steam 再同步」做不到。
    # 改成提示而不是拦截：上传只读磁盘；拉取前已整份备份，被覆盖还能从「本地备份」恢复。
    if cloud_sync.steam_running():
        job.log("[提示] Steam 正在运行：上传读取当前磁盘文件没问题；拉取写入的文件"
                "若被该游戏或 Steam 后续写入覆盖，可在「本地备份」里恢复。")
    cr = cloud_sync.cloudredirect_status()
    if cr.get("enabled"):
        raise RuntimeError(
            "检测到 CloudRedirect（方案 B）已启用：{}；"
            "方案 A 与方案 B 不能同时使用".format("；".join(cr.get("reasons") or [])))
    # 0.1.21：该游戏正在运行 → 禁止拉取（会被它退出时的写入覆盖）；上传放行。
    if op != "upload":
        running = _cloud_running_games(steam_root)
        if str(appid) in running:
            raise RuntimeError(
                "该游戏正在运行：禁止拉取（否则退出时会被游戏自己写回覆盖）。"
                "请先退出游戏再拉取。")
    client = _cloud_client()
    label = ("自动·" if auto else "") + ("上传" if op == "upload" else "拉取")
    job.set_phase("== {}存档：账号 {} / 游戏 {} ==".format(label, account, appid))
    sink = _cloud_progress_sink(job)
    if op == "upload":
        res = cloud_sync.upload_save(
            client, steam_root, account, appid, cancel=job.cancel_event,
            progress=sink, prune_remote=bool(prune))
        line = "{}存档完成：新传 {} 个、跳过 {} 个、清理 {} 个（{:.1f} KB）".format(
            label, res.get("uploaded", 0), res.get("skipped", 0),
            res.get("removed", 0), (res.get("bytes") or 0) / 1024.0)
    else:
        res = cloud_sync.download_save(
            client, steam_root, account, appid, backup_root=_cloud_backup_dir(),
            cancel=job.cancel_event, progress=sink, prune_local=bool(prune))
        line = "{}存档完成：下载 {} 个、跳过 {} 个、清理 {} 个（{:.1f} KB）".format(
            label, res.get("downloaded", 0), res.get("skipped", 0),
            res.get("removed", 0), (res.get("bytes") or 0) / 1024.0)
        if res.get("backup"):
            line += "；旧存档已备份到 " + str(res.get("backup"))
    try:
        _cloud_note_last(account, appid, op)
    except Exception:
        pass
    # 队列卡片显示的是 error || phase，摘要要写进 phase
    job.set_phase(line, log=False)
    job.finish_ok(line)


# ---- 自动同步 watchdog：游戏退出 → 自动上传；每 5 分钟 → 自动拉取 ----

def _cloud_submit(account, appid, op, auto=True):
    """把云同步任务入队（自动触发用）；返回是否成功入队。"""
    try:
        job, error = job_manager.job_manager.submit(
            "cloud_" + op, appid, "",
            target=lambda j: _run_cloud_sync_job(j, account, appid, op, False, auto))
    except Exception as exc:
        decky.logger.info("[云同步] 入队失败 %s/%s: %s", account, appid, exc)
        return False
    if error and error != "duplicate":
        decky.logger.info("[云同步] 入队被拒 %s/%s: %s", account, appid, error)
        return False
    return True


def _cloud_auto_upload_after_exit(steam_root, client, account, appid):
    """游戏刚退出：只在「本地比远端新」时才自动上传（远端更新则不动，避免覆盖另一台）。

    0.1.46：存档同步只对本机已安装的游戏生效（卸载后不再自动上传）。
    """
    try:
        installed = cloud_sync.installed_appids(steam_root) or set()
    except Exception:
        installed = set()
    if installed and str(appid) not in installed:
        return False
    try:
        saves = cloud_sync.scan_local_saves(
            steam_root, accounts=[account], appids=[appid]) or {}
    except Exception:
        saves = {}
    local = (saves.get(str(account), {}) or {}).get(str(appid))
    if not local:
        # 0.1.48：可能是 Auto-Cloud 的 addpath 缓存还没就绪 → 现场 refresh 再扫一次
        try:
            cloud_sync.refresh_ufs_root_addpaths(str(appid))
        except Exception:
            pass
        try:
            saves = cloud_sync.scan_local_saves(
                steam_root, accounts=[account], appids=[appid]) or {}
        except Exception:
            saves = {}
        local = (saves.get(str(account), {}) or {}).get(str(appid))
    if not local:
        return False
    _uploaded_at, manifest = cloud_sync.read_remote_manifest(client, account, appid)
    mfiles = (manifest or {}).get("files") or {}
    remote_files = [
        {"rel": rel, "size": int(meta.get("size") or 0),
         "mtime": float(meta.get("mtime") or 0.0)}
        for rel, meta in mfiles.items()
    ]
    cmp_result = cloud_sync.compare_save(
        local.get("files") or [], remote_files, manifest)
    if cmp_result["state"] not in ("local_newer", "local_only", "empty"):
        decky.logger.info("[云同步] %s 退出后状态=%s，不上传",
                          appid, cmp_result["state"])
        return False
    return _cloud_submit(account, appid, "upload", auto=True)


def _cloud_auto_pull_scan(steam_root, sls_dir, client, state, running):
    """定时扫描（轻量）：**只处理本机已安装的游戏**（0.1.46 起）。

    0.1.30：候选 =（本地有存档 ∪ 本机已安装）∩ 远端有存档；
    0.1.46（用户确认）：**存档同步只对本机已安装的游戏生效** —— 候选改为
      「本机已安装 ∩ 远端有存档」；没装/已卸载的游戏即使 userdata 里还留着
      存档也不再自动拉取（也不再出现在存档同步页列表里）。
    本机已安装的游戏**每轮都比较**：本地没有存档目录（换机后首次）的由后面的
    remote_only 判定拉回来；已同步过的（uploaded_at ≤ last.download）直接跳过；
    远端 appid 列表（1 次 PROPFIND / 账号）只用来过滤，省掉对远端没存档的 appid 的 GET。

    常规轮询**不哈希本地存档**（省 IO / 省电）：只有「远端确实更新了」的
    appid 才会 `scan_local_saves` 算 sha256。
    """
    accounts = cloud_sync.account_ids(steam_root) or []
    if not accounts:
        return
    try:
        installed = cloud_sync.installed_appids(steam_root) or set()
    except Exception:
        installed = set()
    if not installed:
        return
    candidates = {}
    for account in accounts:
        try:
            remote_items = set(cloud_sync.list_remote_appids(client, account) or [])
        except Exception as exc:
            decky.logger.info("[云同步] 列远端 appid 失败 %s: %s", account, exc)
            continue
        if not remote_items:
            continue                    # 远端这个账号没有存档 → 没得拉
        picked = set(appid for appid in installed if appid in remote_items)
        if picked:
            candidates[account] = picked
    if not candidates:
        return
    appids = sorted({a for items in candidates.values() for a in items})
    owned_map = _cloud_owned_map(steam_root, sls_dir, appids)
    forced = _cloud_force_appids()
    # 0.1.48：addpath 缓存缺失的 Auto-Cloud 游戏先补一次，否则扫描 0 个文件
    # 会被误判成 remote_only（拉取落到错误的目录）。
    try:
        missing = set(cloud_sync.missing_override_appids(steam_root) or [])
    except Exception:
        missing = set()
    for appid in appids:
        if appid in missing and appid not in running:
            try:
                cloud_sync.refresh_ufs_root_addpaths(appid)
            except Exception:
                pass
    last = state.get("last") if isinstance(state.get("last"), dict) else {}
    for account, items in candidates.items():
        for appid in sorted(items):
            if appid in running:
                continue
            if owned_map.get(appid, True) and appid not in forced:
                continue            # Steam 真拥有 → 不碰
            try:
                uploaded_at, manifest = cloud_sync.read_remote_manifest(
                    client, account, appid)
            except Exception as exc:
                decky.logger.info("[云同步] 读远端清单失败 %s/%s: %s",
                                  account, appid, exc)
                continue
            if not manifest or uploaded_at <= 0:
                continue
            info = last.get("{}/{}".format(account, appid)) or {}
            if float(info.get("download") or 0) >= uploaded_at:
                continue
            # 远端确实有更新 → 这才扫描本地（算 sha256）并比较
            saves = cloud_sync.scan_local_saves(
                steam_root, accounts=[account], appids=[appid]) or {}
            local = (saves.get(str(account), {}) or {}).get(str(appid)) or {}
            mfiles = manifest.get("files") or {}
            remote_files = [
                {"rel": rel, "size": int(meta.get("size") or 0),
                 "mtime": float(meta.get("mtime") or 0.0)}
                for rel, meta in mfiles.items()
            ]
            cmp_result = cloud_sync.compare_save(
                local.get("files") or [], remote_files, manifest)
            if cmp_result["state"] not in ("remote_newer", "remote_only"):
                continue
            if _cloud_submit(account, appid, "download", auto=True):
                decky.logger.info("[云同步] 自动拉取已入队：%s/%s", account, appid)


def _cloud_pull_after_install(appid):
    """0.1.40：安装完成后立刻尝试拉一次该游戏的云存档。

    背景：自动拉取扫描最久 900 秒一轮（且以前有游戏在跑时整轮跳过）；新装的
    游戏如果在这之前被打开玩，退出时新存档会被判 local_newer 自动上传 →
    覆盖远端旧档。装完立刻拉一次，把这个窗口缩到 0。返回是否入队了拉取任务。

    0.1.48：开头先把 AppInfo(addpath) 刷新进缓存（安装刚拉过 AppInfo，通常
    命中内存缓存 → 很快），保证随后 scan_local_saves 能扫到 Auto-Cloud 存档。
    """
    if cloud_sync is None:
        return False
    try:
        cloud_sync.refresh_ufs_root_addpaths(str(appid))
    except Exception:
        pass
    conf = _cloud_conf()
    if not _cloud_auto_enabled(conf):
        return False
    if not (str(conf.get("url") or "").strip()
            and str(conf.get("username") or "").strip()):
        return False
    try:
        if cloud_sync.cloudredirect_status().get("enabled"):
            return False
    except Exception:
        pass
    steam_root = detect_steam_root()
    if not steam_root:
        return False
    account = _cloud_current_account(steam_root)
    if not account:
        return False
    appid = str(appid)
    try:
        owned_map = _cloud_owned_map(steam_root, detect_sls_dir(), [appid])
    except Exception:
        owned_map = {}
    if owned_map.get(appid, True) and appid not in _cloud_force_appids(conf):
        return False                    # Steam 真拥有 → 官方云接管，不碰
    try:
        client = _cloud_client()
    except Exception:
        return False
    try:
        uploaded_at, manifest = cloud_sync.read_remote_manifest(
            client, account, appid)
    except Exception as exc:
        decky.logger.info("[云同步] 安装后读远端清单失败 %s: %s", appid, exc)
        return False
    if not manifest or uploaded_at <= 0:
        return False                    # 远端没有存档 → 没得拉
    try:
        saves = cloud_sync.scan_local_saves(
            steam_root, accounts=[account], appids=[appid]) or {}
    except Exception:
        saves = {}
    local = (saves.get(str(account), {}) or {}).get(appid) or {}
    mfiles = manifest.get("files") or {}
    remote_files = [
        {"rel": rel, "size": int(meta.get("size") or 0),
         "mtime": float(meta.get("mtime") or 0.0)}
        for rel, meta in mfiles.items()
    ]
    try:
        cmp_result = cloud_sync.compare_save(
            local.get("files") or [], remote_files, manifest)
    except Exception:
        return False
    if cmp_result.get("state") not in ("remote_newer", "remote_only"):
        return False
    if _cloud_submit(account, appid, "download", auto=True):
        decky.logger.info("[云同步] 安装后自动拉取已入队：%s/%s", account, appid)
        return True
    return False


def _cloud_watchdog_tick():
    """watchdog 一跳：检测游戏退出（自动上传）+ 周期性自动拉取扫描。"""
    if not _ensure_engine() or cloud_sync is None:
        return
    conf = _cloud_conf()
    if not _cloud_auto_enabled(conf):
        return
    if not (str(conf.get("url") or "").strip()
            and str(conf.get("username") or "").strip()):
        return
    try:
        if cloud_sync.cloudredirect_status().get("enabled"):
            return
    except Exception:
        pass
    steam_root = detect_steam_root()
    if not steam_root:
        return
    running = _cloud_running_games(steam_root)
    with _CLOUD_LOCK:
        state = _load_cloud_state()
    prev = set(state.get("running") or [])
    updated = False
    if set(running) != prev:
        state["running"] = sorted(running)
        updated = True
    exited = sorted(prev - set(running))
    now = time.time()
    pending = state.get("pending_upload")
    if not isinstance(pending, dict):
        pending = {}
    # 0.1.48：pending 重试 —— 退出那一拍如果本地存档还没扫到（addpath 没就绪 /
    # AppInfo 超时），以前直接静默跳过、再也不上传；现在记进 state 的
    # pending_upload，之后每 15 秒一跳继续试（最多 5 次 / 10 分钟）。
    for _appid in list(pending):
        item = pending.get(_appid)
        if (not isinstance(item, dict)
                or now - float(item.get("ts") or 0) > 600.0
                or int(item.get("tries") or 0) >= 5):
            pending.pop(_appid, None)
    for appid in exited:
        if not isinstance(pending.get(appid), dict):
            pending[appid] = {"ts": now, "tries": 0}
    todo = sorted(set(exited) | set(pending))
    touched = bool(exited)
    if todo:
        try:
            client = _cloud_client()
        except Exception:
            client = None
        if client is not None:
            owned_map = _cloud_owned_map(steam_root, detect_sls_dir(), todo)
            forced = _cloud_force_appids()
            accounts = cloud_sync.account_ids(steam_root) or []
            for appid in todo:
                item = pending.get(appid) or {"ts": now, "tries": 0}
                if owned_map.get(appid, True) and appid not in forced:
                    pending.pop(appid, None)        # Steam 真拥有 → 不碰
                    touched = True
                    continue
                uploaded = False
                for account in accounts:
                    try:
                        if _cloud_auto_upload_after_exit(
                                steam_root, client, account, appid):
                            uploaded = True
                            decky.logger.info(
                                "[云同步] 退出后自动上传已入队：%s/%s",
                                account, appid)
                            break
                    except Exception as exc:
                        decky.logger.info("[云同步] 自动上传检查失败 %s: %s",
                                          appid, exc)
                if uploaded:
                    pending.pop(appid, None)
                    touched = True
                    continue
                try:
                    has_files = bool(
                        cloud_sync.scan_local_saves(steam_root, appids=[appid]))
                except Exception:
                    has_files = False
                if has_files:
                    pending.pop(appid, None)    # 本地有存档 → 状态不需要上传
                    touched = True
                    continue
                tries = int(item.get("tries") or 0) + 1
                if tries < 5:
                    pending[appid] = {"ts": float(item.get("ts") or now),
                                      "tries": tries}
                    touched = True
                else:
                    pending.pop(appid, None)
                    touched = True
    if pending:
        if state.get("pending_upload") != pending:
            touched = True
        state["pending_upload"] = pending
    else:
        if state.get("pending_upload"):
            touched = True
        state.pop("pending_upload", None)
    if touched:
        updated = True
    now = time.time()
    if now - float(state.get("last_pull_scan") or 0) >= _CLOUD_PULL_SCAN_SECONDS:
        # 0.1.40：以前「有游戏在跑就整轮跳过」→ 玩游戏期间其它游戏永远轮不到
        # 自动拉取；改为照常扫描，只跳过正在跑的那个 appid（见 _cloud_auto_pull_scan）
        state["last_pull_scan"] = now
        updated = True
        try:
            client = _cloud_client()
        except Exception:
            client = None
        if client is not None:
            try:
                _cloud_auto_pull_scan(steam_root, detect_sls_dir(), client,
                                      state, running)
            except Exception as exc:
                decky.logger.info("[云同步] 自动拉取扫描失败：%s", exc)
    if updated:
        with _CLOUD_LOCK:
            _save_cloud_state(state)


def _cloud_watchdog_loop():
    while not _CLOUD_WATCHDOG_STOP.wait(_CLOUD_TICK_SECONDS):
        try:
            _cloud_watchdog_tick()
        except Exception as exc:
            decky.logger.info("[云同步] watchdog tick 异常：%s", exc)


def _start_cloud_watchdog():
    global _CLOUD_WATCHDOG_THREAD
    if _CLOUD_WATCHDOG_THREAD is not None and _CLOUD_WATCHDOG_THREAD.is_alive():
        return
    _CLOUD_WATCHDOG_STOP.clear()
    _CLOUD_WATCHDOG_THREAD = threading.Thread(
        target=_cloud_watchdog_loop, name="sff-cloud-watchdog", daemon=True)
    _CLOUD_WATCHDOG_THREAD.start()


def _appinfo_lua_gap(appid):
    """AppInfo 缺 lua 兜底的原因：``"depots"`` / ``"keys"`` / ``""``（不需要）。

    * ``"depots"``：Valve 只给 public_only（``depots`` 空，0.1.35/0.1.36 场景）；
    * ``"keys"``  ：depots 齐，但 depot key 在 key 池里查不到（0.1.39 新游戏，如 4818880）；
    * ``""``      ：depots 与 key 都齐，不需要 lua。
    """
    try:
        app = appinfo.fetch_info(appid)
        plan = appinfo.plan_depots(appid, app)
        depots = plan.get("depots") or {}
        if not depots:
            return "depots"
        try:
            known = depotkeys.get_keys(list(depots.keys()))
        except AttributeError:
            known = {}
            for depot_id in depots:
                try:
                    known[str(depot_id)] = depotkeys.get_key(str(depot_id))
                except Exception:
                    pass
        if any(not (known.get(str(depot_id)) or "") for depot_id in depots):
            return "keys"
        return ""
    except Exception as exc:
        try:
            decky.logger.info("[安装 %s] 判断 AppInfo 缺 depots/key 失败：%s",
                              appid, exc)
        except Exception:
            pass
        return ""


def _appinfo_needs_lua(appid):
    """AppInfo 是否需要 lua 兜底（缺 depots，或缺 depot key）。"""
    return bool(_appinfo_lua_gap(appid))


def _run_install_job(job, appid):
    """安装任务体：完整 pipeline（查询→下载→落盘）。"""
    if pipeline is None:
        raise RuntimeError("下载引擎 sff_dd 未随插件分发")
    # 每游戏独立的 <work>/<appid>：失败残留不会污染下一个游戏
    work_dir = install_work_dir(appid)
    os.makedirs(work_dir, exist_ok=True)
    sink = _job_progress_sink(job)
    job.set_phase("== 开始安装 {} ==".format(appid))
    # 并发线程：settings.workers（0=自动）。每次安装读最新设置，改完立即生效。
    settings = load_settings()
    workers = resolve_workers(settings)
    w_mode = "手动" if workers_setting(settings) else "自动"
    try:
        decky.logger.info("[安装 %s] 并发线程：%s（%s）", appid, workers, w_mode)
        job.log("[并发] {} 线程（{}）".format(workers, w_mode))
    except Exception:
        pass
    # 论坛 lua 导入的覆盖：用户 key 库 + 该 appid 的固定 gid
    overrides = None
    try:
        overrides = lua_overrides_for(appid)
        if overrides:
            job.log("[lua] 用户 key {} 个 / 固定 gid {} 个".format(
                len(overrides.get("keys") or {}),
                len(overrides.get("gids") or {})))
            decky.logger.info("[安装 %s] lua 覆盖：keys=%d gids=%d", appid,
                              len(overrides.get("keys") or {}),
                              len(overrides.get("gids") or {}))
    except Exception:
        overrides = None
    # 0.1.36：AppInfo 只有 public_only（depots 空）且没有 lua gid 时，
    # 自动按 appid 去社区 lua 源找 lua（maniluahub / trionine）并合并进 userkeys；
    # 0.1.39：AppInfo 有 depots 但 key 池查不到 key（新游戏，如 4818880）时
    # 同样自动补 lua（此时 lua 只需带 depot key，不要求 setManifestid）。
    try:
        gap = _appinfo_lua_gap(appid)
    except Exception:
        gap = ""
    need_lua = ((gap == "depots" and not ((overrides or {}).get("gids") or {}))
                or gap == "keys")
    if need_lua:
        try:
            got = lua_sources.fetch_lua(appid, require_gid=(gap == "depots"))
            if got:
                _added, _updated, _saved = merge_user_keys(
                    got["keys"], appid, got["gids"])
                if got.get("gids"):
                    job.log("[lua] 自动获取 lua（来源 {}）：depot {} / gid {}".format(
                        got["source"], ", ".join(sorted(got["gids"])),
                        ", ".join(got["gids"].values())))
                else:
                    job.log("[lua] 自动获取 lua（来源 {}）：depot {}（补 key）".format(
                        got["source"], ", ".join(sorted(got.get("keys") or {}))))
                decky.logger.info(
                    "[安装 %s] 自动 lua：source=%s keys=%d gids=%s saved=%s",
                    appid, got["source"], len(got.get("keys") or {}),
                    got["gids"], _saved)
                overrides = lua_overrides_for(appid)
            else:
                job.log("[lua] 需要 lua 兜底（AppInfo 缺 depots 或缺 depot key），"
                        "但所有 lua 源都没有可用 lua")
        except Exception as exc:
            decky.logger.warning("[安装 %s] 自动 lua 失败：%s", appid, exc)
            job.log("[lua] 自动获取失败：{}".format(exc))
    # lua 配套 manifest（原件同目录散放 / zip 内）：只在本次安装用，
    # zip 内条目临时解到 <work>/<appid>/local-manifests（装完随 work 清理）
    extra_manifest_dirs = []
    try:
        extra_manifest_dirs, _notes = _prepare_local_manifests(appid, work_dir)
        for _note in _notes:
            job.log("[lua] " + _note)
        if extra_manifest_dirs:
            job.log("[lua] 本地 manifest 查找目录：{}".format(
                ", ".join(extra_manifest_dirs)))
            decky.logger.info("[安装 %s] 本地 manifest 目录：%s", appid,
                              ", ".join(extra_manifest_dirs))
    except Exception as exc:
        decky.logger.warning("[安装 %s] 本地 manifest 准备失败：%s", appid, exc)
        extra_manifest_dirs = []
    try:
        result = pipeline.run(
            appid, work_dir,
            steam_root=None, sls_dir=None,          # sff_dd 自动探测
            workers=workers,
            download_only=False, apply=True, force=True,
            verify_existing=True, progress=sink, keep_cache=False,
            lua_overrides=overrides,
            extra_manifest_dirs=extra_manifest_dirs)
    except Exception as exc:
        # 失败原因要落到 PluginLoader.log：以前只有 Job 内存里有
        # （job.log / finish_error），日志文件里啥都看不到，排查只能靠猜。
        try:
            decky.logger.error("[安装 %s] 失败：%s", appid, exc)
            tail = (job.snapshot() or {}).get("logs") or []
            if tail:
                decky.logger.error("[安装 %s] 最近日志：\n%s", appid,
                                   "\n".join(tail[-20:]))
        except Exception:
            pass
        # 0.1.38：失败时清掉纯空壳的 work 目录（有下载数据的保留，便于续传）
        try:
            if _prune_empty_work_dir(work_dir):
                job.log("[清理] 已删除空的 work 目录：{}".format(work_dir))
        except Exception:
            pass
        raise
    # 缺 key 被跳过的 depot 也提示到日志（安装成功时）
    try:
        skipped = [d for d, r in (result.get("download") or {}).items()
                   if isinstance(r, dict) and r.get("skipped")]
        if skipped:
            decky.logger.warning("[安装 %s] 缺 depot key 已跳过：%s（该部分内容缺失）",
                                 appid, ", ".join(skipped))
            job.log("[警告] 缺 depot key 已跳过：{}（安装后游戏会缺这部分内容）".format(
                ", ".join(skipped)))
    except Exception:
        pass
    # 论坛 lua 里属于 DLC 的 depot：按 DLC AppID 单独安装（独立 ACF/目录），
    # 不能并入父游戏 ACF（Steam 会移除并置 Update Required）。
    dlc_lines = []
    try:
        dlcs = (load_userkeys().get("dlcs") or {}).get(str(appid)) or []
    except Exception:
        dlcs = []
    for dlc_id in dlcs:
        try:
            job.set_phase("== 安装 DLC {}（独立 ACF/目录）==".format(dlc_id))
            job.log("[DLC] 开始安装 {}".format(dlc_id))
            decky.logger.info("[安装 %s] 开始安装 DLC %s", appid, dlc_id)
            dlc_overrides = lua_overrides_for(dlc_id)
            dlc_work_dir = install_work_dir(dlc_id)
            dlc_extra = list(extra_manifest_dirs)
            try:
                _more, _more_notes = _prepare_local_manifests(
                    dlc_id, dlc_work_dir)
                for _note in _more_notes:
                    job.log("[lua] " + _note)
                for _dir in _more:
                    if _dir not in dlc_extra:
                        dlc_extra.append(_dir)
            except Exception as exc:
                decky.logger.warning("[安装 %s] DLC %s 本地 manifest 准备失败：%s",
                                     appid, dlc_id, exc)
            pipeline.run(
                str(dlc_id), dlc_work_dir,
                steam_root=None, sls_dir=None,
                workers=workers, download_only=False, apply=True, force=True,
                verify_existing=True, progress=_job_progress_sink(job),
                keep_cache=False, lua_overrides=dlc_overrides,
                extra_manifest_dirs=dlc_extra)
            dlc_lines.append("DLC {} 已独立安装".format(dlc_id))
            job.log("[DLC] {} 安装完成".format(dlc_id))
        except Exception as exc:
            dlc_lines.append("DLC {} 失败：{}".format(dlc_id, exc))
            job.log("[警告] DLC {} 安装失败：{}".format(dlc_id, exc))
            decky.logger.warning("[安装 %s] DLC %s 安装失败：%s",
                                 appid, dlc_id, exc)
            # 0.1.38：DLC 失败同样清掉空壳 work 目录
            try:
                _prune_empty_work_dir(install_work_dir(dlc_id))
            except Exception:
                pass
    # 0.1.40：装完立刻尝试拉一次云存档（自动同步开着 + 远端有存档 + 本地不落后）
    # 避免「15 分钟自动扫描前开玩 → 退出时新存档覆盖远端旧档」
    try:
        if _cloud_pull_after_install(appid):
            job.log("[云同步] 已入队：安装后自动拉取存档")
    except Exception as exc:
        decky.logger.info("[云同步] 安装后自动拉取失败 %s: %s", appid, exc)
    # 0.1.42：装完自动检测 SteamStub 壳（.bind 段）——和云存档拉取同一时机；
    # 有壳写入 job.extra["steamstub"]，前端看到后弹窗确认是否一键脱壳
    try:
        if steamstub is not None:
            _info = _installed_game_info(appid)
            _gdir = (_info or {}).get("game_dir") or ""
            if _gdir and os.path.isdir(_gdir):
                _probe = steamstub.probe_game_dir(_gdir)
                _packed = _probe.get("packed") or []
                if _packed:
                    _rels = [e.get("rel") for e in _packed]
                    job.extra["steamstub"] = {
                        "packedCount": len(_rels), "exes": _rels}
                    job.log("[脱壳] 检测到 SteamStub 壳（.bind）：{}".format(
                        ", ".join(_rels)))
                    decky.logger.info("[安装 %s] 检测到 SteamStub 壳：%s",
                                      appid, _rels)
    except Exception as exc:
        decky.logger.info("[安装 %s] SteamStub 检测失败：%s", appid, exc)
    # install 是 InstallReport 对象，describe() 返回落盘清单行
    report = result.get("install")
    lines = (report.describe()
             if report is not None and hasattr(report, "describe") else [])
    lines = list(lines) + dlc_lines
    # 保持真实下载字节收尾——之前 set_progress(1, 1) 会把显示伪装成 1B/1B
    job.finish_ok("\n".join(lines) if lines else "安装完成")


def _run_uninstall_job(job, appid, deep):
    if deep:
        if deep_clean is None:
            raise RuntimeError("下载引擎 sff_dd 未随插件分发")
        job.set_phase("== 彻底清理 {}（dry_run 预检）==".format(appid))
        report = deep_clean.clean_one(
            appid, dry_run=True, work_dir=_work_dir())
        job.log(report.describe() if hasattr(report, "describe") else str(report))
        job.set_phase("== 执行彻底清理 {} ==".format(appid))
        report = deep_clean.clean_one(
            appid, dry_run=False, work_dir=_work_dir())
        job.finish_ok(report.describe() if hasattr(report, "describe") else str(report))
    else:
        if uninstaller is None:
            raise RuntimeError("下载引擎 sff_dd 未随插件分发")
        job.set_phase("== 卸载 {} ==".format(appid))
        report = uninstaller.uninstall(appid, dry_run=False)
        job.finish_ok(report.describe())


def _run_search(query, lang="schinese"):
    """storesearch 在线搜索（限速敏感，缓存策略沿用 sff_dd 实现）。"""
    if storesearch is None:
        raise RuntimeError("下载引擎 sff_dd 未随插件分发")
    results = storesearch.search(query, lang=lang)
    return [{"appId": g.appid, "name": g.name, "image": g.image,
             "price": g.price} for g in results]


def _list_installed():
    if sff_library is None:
        return {"ok": False, "message": "下载引擎未随插件分发"}
    try:
        steam_root = detect_steam_root()
        sls_dir = detect_sls_dir()
        items = sff_library.list_installed(steam_root, sls_dir)
        return {"ok": True, "items": items}
    except Exception as exc:
        decky.logger.exception("list_installed failed")
        return {"ok": False, "message": str(exc)}


# ---------------- D加密授权（SLS 票据缓存 / 自动快照 / 手动导入导出） ----------------
_TICKET_TICK_SECONDS = 60
_TICKET_WATCHDOG_STOP = threading.Event()
_TICKET_WATCHDOG_THREAD = None
_TICKET_INSTALLED_NAMES = {}
_TICKET_INSTALLED_AT = 0.0
_TICKET_INSTALLED_TTL = 60.0
_TICKET_EXPORT_DIRNAME = "sff-denuvo"
_TICKET_NOTICE = ("已写入 SLS 票据缓存：退出并重新启动游戏即可生效"
                  "（若仍未生效，再重启 Steam）。")


def _ticket_base_dir():
    return os.path.join(decky.DECKY_PLUGIN_RUNTIME_DIR, "tickets")


def _ticket_scan_dirs():
    try:
        return list(_candidate_lua_dirs())
    except Exception:
        return []


def _ticket_current_identity(steam_root=None):
    """当前登录的 Steam 账号（来自 loginusers.vdf MostRecent / userdata 兜底）。"""
    root = steam_root or detect_steam_root()
    account = ""
    if root:
        try:
            account = str(_cloud_current_account(root) or "").strip()
        except Exception:
            account = ""
    if account.isdigit():
        return {"accountId": account,
                "steamId64": str(int(account) + 76561197960265728)}
    return {"accountId": "", "steamId64": ""}


def _ticket_game_name(appid, steam_root=None):
    try:
        root = steam_root or detect_steam_root()
        if root and sff_library is not None:
            info = sff_library.describe(str(appid), root)
            name = str((info or {}).get("name") or "").strip()
            if name:
                return name
    except Exception:
        pass
    return ""


def _ticket_scan_installed(steam_root, sls_dir):
    """返回 {appid: name}（已装游戏，按库扫描顺序）。"""
    if not steam_root or sff_library is None:
        return {}
    try:
        items = sff_library.list_installed(steam_root, sls_dir) or []
    except Exception:
        decky.logger.exception("ticket scan installed failed")
        return {}
    result = {}
    for item in items:
        appid = str((item or {}).get("appid") or "").strip()
        if appid.isdigit() and appid not in result:
            result[appid] = str((item or {}).get("name") or "").strip()
    return result


def _ticket_installed_names_cached():
    """watchdog 用的已装游戏名缓存（60 秒 TTL，避免每轮都扫描全库）。"""
    global _TICKET_INSTALLED_NAMES, _TICKET_INSTALLED_AT
    now = time.time()
    if _TICKET_INSTALLED_NAMES and (now - _TICKET_INSTALLED_AT) < _TICKET_INSTALLED_TTL:
        return dict(_TICKET_INSTALLED_NAMES)
    if now - _TICKET_INSTALLED_AT < _TICKET_INSTALLED_TTL and _TICKET_INSTALLED_AT:
        return dict(_TICKET_INSTALLED_NAMES)
    names = _ticket_scan_installed(detect_steam_root(), detect_sls_dir())
    _TICKET_INSTALLED_NAMES = dict(names)
    _TICKET_INSTALLED_AT = now
    return dict(names)


def _ticket_export_default_path(appid, fmt):
    appid = str(appid)
    filename = ("tickets.txt" if fmt == "txt" else "{}.cw".format(appid))
    for base in ("/sdcard/Download", "/storage/emulated/0/Download",
                 os.path.join(HOME, "Download")):
        if not os.path.isdir(base):
            continue
        target = os.path.join(base, _TICKET_EXPORT_DIRNAME, appid)
        try:
            os.makedirs(target, exist_ok=True)
            if os.access(target, os.W_OK):
                return os.path.join(target, filename)
        except OSError:
            continue
    target = os.path.join(_ticket_base_dir(), "exports", appid)
    os.makedirs(target, exist_ok=True)
    return os.path.join(target, filename)


def _ticket_preview(text="", path="", steam_root=None, sls_dir=None):
    """解析授权输入并汇总当前缓存/身份选项/警告（RPC 与测试共用）。"""
    root = steam_root if steam_root is not None else detect_steam_root()
    sls = sls_dir if sls_dir is not None else detect_sls_dir()
    ticket = ticket_auth.parse_ticket_input(text, path)
    summary = ticket_auth.ticket_summary(ticket)
    current = ticket_store.read_cache_state(sls, str(ticket.app_id))
    identity = _ticket_current_identity(root)
    existing_yaml = str(current.get("yamlSteamId") or "")
    owner_id = str(ticket.steam_id)
    identity_options = {
        "ticket": {
            "steamId": owner_id, "available": True,
            "label": "票据所有者",
        },
        "preserve": {
            "steamId": existing_yaml or owner_id,
            "available": bool(existing_yaml),
            "label": ("保留现有缓存身份" if existing_yaml
                      else "保留现有缓存身份（当前无缓存身份）"),
        },
        "current": {
            "steamId": str(identity.get("steamId64") or ""),
            "available": bool(identity.get("steamId64")),
            "label": "当前登录账号",
        },
    }
    warnings = []
    if summary.get("expired"):
        warnings.append(
            "CW 授权文件已过期（声明的有效期已过）。仍可应用，"
            "是否生效需实际启动游戏验证。")
    status = str(current.get("status") or "none")
    if status == "full":
        current_owner = str(current.get("ownerSteamId") or "")
        if current_owner and current_owner != owner_id:
            warnings.append(
                "现有缓存票据属于另一个账号（{}），应用后会被替换为导入的票据。"
                .format(current_owner))
        elif current.get("identityMismatch"):
            warnings.append(
                "现有缓存的游戏可见身份（{}）与票据所有者（{}）不同；"
                "应用前可选择身份策略。".format(
                    current.get("yamlSteamId") or "-", current_owner or "-"))
    elif status == "partial":
        warnings.append("现有缓存不完整；应用后会补齐为两份票据。")
    elif status == "invalid":
        warnings.append("现有缓存无效：{}；应用后会覆盖。".format(
            current.get("error") or "未知原因"))
    if (current.get("identityMismatch") and identity.get("steamId64")
            and str(identity.get("steamId64")) != owner_id):
        warnings.append(
            "当前登录账号 SteamID64 为 {}，票据所有者 SteamID 为 {}；"
            "默认按票据所有者写入。".format(
                identity.get("steamId64"), owner_id))
    return {
        "ok": True,
        "ticket": summary,
        "current": current,
        "identityOptions": identity_options,
        "defaultIdentity": "ticket",
        "warnings": warnings,
        "currentAccount": str(identity.get("accountId") or ""),
        "currentSteamId64": str(identity.get("steamId64") or ""),
    }


def _ticket_overview_build():
    global _TICKET_INSTALLED_NAMES, _TICKET_INSTALLED_AT
    steam_root = detect_steam_root()
    sls_dir = detect_sls_dir()
    base = _ticket_base_dir()
    installed = _ticket_scan_installed(steam_root, sls_dir)
    _TICKET_INSTALLED_NAMES = dict(installed)
    _TICKET_INSTALLED_AT = time.time()
    state = ticket_store.load_state(base)
    records = ticket_store.load_records(base)
    backups = ticket_store.list_backups(base)
    last_by = {}
    for rec in records:
        appid = str(rec.get("appId") or "").strip()
        if appid and appid not in last_by:
            last_by[appid] = rec
    installed_ids = set(installed.keys())
    extras = []
    try:
        for appid in ticket_store.cache_appids(sls_dir):
            if appid not in installed_ids and appid not in extras:
                extras.append(appid)
    except Exception:
        pass
    for item in backups:
        appid = str(item.get("appId") or "")
        if (item.get("kind") == "snapshot" and appid.isdigit()
                and appid not in installed_ids and appid not in extras):
            extras.append(appid)
    suppressed = state.get("suppressed") or {}

    def _row(appid, is_installed, fallback_name):
        st = ticket_store.read_cache_state(sls_dir, appid)
        snap = ticket_store.load_snapshot_meta(base, appid)
        last = last_by.get(appid)
        source = ""
        if st.get("full"):
            if isinstance(last, dict):
                op = str(last.get("operation") or "")
                src = str(last.get("source") or "")
                if op == "apply":
                    source = "manual" if src in ("txt", "cw") else "auto"
                elif op == "auto_restore":
                    source = "auto_restore"
                elif op == "restore":
                    source = "restored"
                else:
                    source = "cache"
            elif snap.get("exists"):
                source = "auto"
            else:
                source = "cache"
        name = str(fallback_name or "").strip()
        if not name and isinstance(last, dict):
            name = str(last.get("gameName") or "").strip()
        if not name:
            name = str(snap.get("gameName") or "").strip()
        if not name and not is_installed:
            name = _ticket_game_name(appid, steam_root)
        return {
            "appId": appid,
            "name": name,
            "installed": bool(is_installed),
            "status": str(st.get("status") or "none"),
            "full": bool(st.get("full")),
            "error": str(st.get("error") or ""),
            "ownerSteamId": str(st.get("ownerSteamId") or ""),
            "yamlSteamId": str(st.get("yamlSteamId") or ""),
            "identityMismatch": bool(st.get("identityMismatch")),
            "ticket": dict(st.get("ticket") or {}),
            "encryptedTicket": dict(st.get("encryptedTicket") or {}),
            "source": source,
            "lastRecord": last if isinstance(last, dict) else None,
            "snapshot": snap,
            "suppressed": appid in suppressed,
            "inCache": bool(st.get("status") not in ("none",)),
        }

    rows = []
    for appid, name in installed.items():
        rows.append(_row(appid, True, name))
    for appid in extras:
        rows.append(_row(appid, False, ""))
    identity = _ticket_current_identity(steam_root)
    return {
        "ok": True,
        "steamRoot": str(steam_root or ""),
        "slsDir": str(sls_dir or ""),
        "cacheDir": str(ticket_store.cache_dir(sls_dir)),
        "baseDir": base,
        "currentAccount": str(identity.get("accountId") or ""),
        "currentSteamId64": str(identity.get("steamId64") or ""),
        "autoRestore": bool(state.get("autoRestore", False)),
        "rows": rows,
        "backups": backups[:60],
        "records": records[:50],
    }


def _ticket_auto_tick():
    if not _ensure_engine() or ticket_store is None or ticket_auth is None:
        return
    sls_dir = detect_sls_dir()
    base = _ticket_base_dir()
    try:
        if not bool(ticket_store.load_state(base).get("autoRestore", False)):
            return
    except Exception:
        return
    names = _ticket_installed_names_cached()
    try:
        changed = ticket_store.auto_capture(sls_dir, base, names=names)
        if changed:
            decky.logger.info("[D加密授权] 自动捕获票据快照：%s",
                              ", ".join(changed))
    except Exception as exc:
        decky.logger.info("[D加密授权] 自动捕获失败：%s", exc)
    try:
        result = ticket_store.auto_restore(
            sls_dir, base, list(names.keys()), names=names)
        for item in result.get("restored") or []:
            decky.logger.info("[D加密授权] 已自动恢复缓存票据：%s",
                              item.get("appId"))
        for item in result.get("errors") or []:
            decky.logger.info("[D加密授权] 自动恢复失败 %s：%s",
                              item.get("appId"), item.get("message"))
    except Exception as exc:
        decky.logger.info("[D加密授权] 自动恢复检查失败：%s", exc)


def _ticket_watchdog_loop(stop_event):
    while not stop_event.is_set():
        try:
            _ticket_auto_tick()
        except Exception as exc:
            decky.logger.info("[D加密授权] watchdog tick 异常：%s", exc)
        if stop_event.wait(_TICKET_TICK_SECONDS):
            break


def _start_ticket_watchdog():
    global _TICKET_WATCHDOG_THREAD, _TICKET_WATCHDOG_STOP
    if (_TICKET_WATCHDOG_THREAD is not None
            and _TICKET_WATCHDOG_THREAD.is_alive()
            and not _TICKET_WATCHDOG_STOP.is_set()):
        return
    _TICKET_WATCHDOG_STOP = threading.Event()
    stop_event = _TICKET_WATCHDOG_STOP
    _TICKET_WATCHDOG_THREAD = threading.Thread(
        target=_ticket_watchdog_loop, args=(stop_event,),
        name="sff-ticket-watchdog", daemon=True)
    _TICKET_WATCHDOG_THREAD.start()


# ---------------- key 池（depotkeys.db）后台刷新 ----------------
# 设置页按钮 → start_key_pool_refresh 起后台线程下载 JSON 并重建 SQLite；
# 前端轮询 key_pool_refresh_status 显示阶段/百分比（下载 66MB 需要 15–60 秒）。
_KEYPOOL_LOCK = threading.Lock()
_KEYPOOL_STATE = {
    "phase": "idle",      # idle / download / build / done / error
    "got": 0,
    "total": 0,
    "error": "",
    "url": "",
    "count": 0,
    "started": 0,
    "finished": 0,
}


def _keypool_snapshot():
    with _KEYPOOL_LOCK:
        return dict(_KEYPOOL_STATE)


def _keypool_progress(phase, got=0, total=0, extra=None):
    with _KEYPOOL_LOCK:
        _KEYPOOL_STATE["phase"] = phase
        _KEYPOOL_STATE["got"] = int(got or 0)
        _KEYPOOL_STATE["total"] = int(total or 0)
        if phase == "done" and isinstance(extra, dict):
            _KEYPOOL_STATE["url"] = str(extra.get("url") or "")
            _KEYPOOL_STATE["count"] = int(extra.get("db_count") or 0)


def _keypool_worker():
    try:
        res = depotkeys.refresh_pool(progress=_keypool_progress)
        with _KEYPOOL_LOCK:
            _KEYPOOL_STATE.update({
                "phase": "done",
                "got": int(res.get("bytes") or 0),
                "total": int(res.get("bytes") or 0),
                "url": str(res.get("url") or ""),
                "count": int(res.get("db_count") or 0),
                "error": "",
                "finished": int(time.time()),
            })
        decky.logger.info("key 池刷新完成：%s 条（来源 %s）",
                          res.get("db_count"), res.get("url"))
    except Exception as exc:  # noqa: BLE001
        with _KEYPOOL_LOCK:
            _KEYPOOL_STATE["phase"] = "error"
            _KEYPOOL_STATE["error"] = str(exc)
            _KEYPOOL_STATE["finished"] = int(time.time())
        decky.logger.error("key 池刷新失败：%s", exc)


class Plugin:
    async def _unload(self):
        _CLOUD_WATCHDOG_STOP.set()
        decky.logger.info("SFF Deck backend stopped")

    async def _uninstall(self):
        decky.logger.info("SFF Deck backend uninstalled")

    # ---------------- 环境与状态 ----------------
    async def get_environment(self) -> dict:
        """环境自检（快速路径）：引擎是否分发 + steam/sls 目录探测。

        注意：这里绝不做 CDN 测速——pick_fastest_host 最多 4 节点 × 6 秒
        超时，网络差时把请求拖死 30 秒以上，前端会一直显示"正在读取"。
        测速独立成 probe_cdn，由设置页按钮显式触发。
        探测结果进程内缓存：detect 是全盘扫描，DroidDeck 上可能 >8s，
        不能每次轮询都跑。
        """
        engine_ok = _ensure_engine()
        aes_backend = ""
        if engine_ok and chunk_dl is not None:
            try:
                aes_backend = chunk_dl.aes_backend()
            except Exception:
                aes_backend = ""
        cdn_host = ""
        cdn_hosts = []
        if engine_ok and cdn is not None:
            try:
                cdn_host = cdn.pinned_host() or ""
                cdn_hosts = list(cdn.HOSTS)
            except Exception:
                pass
        settings = load_settings()
        w_setting = workers_setting(settings)
        w_auto = auto_workers()
        env = {"ok": True, "engine": engine_ok,
               "steamRoot": self._env_cache.get("steamRoot", ""),
               "slsDir": self._env_cache.get("slsDir", ""),
               "cdnHost": cdn_host,
               "cdnHosts": cdn_hosts,
               "workDir": _work_dir(),
               "workers": resolve_workers(settings, w_auto),
               "workersSetting": w_setting,
               "workersAuto": w_auto,
               "workersChoices": list(WORKERS_CHOICES),
               "userKeys": len(load_userkeys().get("keys") or {}),
               "pythonVersion": sys.version.split()[0],
               "aesBackend": aes_backend,
               "engineError": _ENGINE_ERROR,
               "probing": False}
        if engine_ok and not self._env_cache.get("probing"):
            self._env_cache["probing"] = True
            try:
                self._env_cache["steamRoot"] = detect_steam_root() or ""
                self._env_cache["slsDir"] = detect_sls_dir()
            except Exception:
                decky.logger.exception("detect paths failed")
            finally:
                self._env_cache["probing"] = False
            env["steamRoot"] = self._env_cache["steamRoot"]
            env["slsDir"] = self._env_cache["slsDir"]
        # 首次还没探完时 probing=True，前端显示探测中而不是错误
        env["probing"] = bool(self._env_cache.get("probing"))
        return _json_safe(env)

    _env_cache = {"steamRoot": "", "slsDir": "", "cdnHost": "", "probing": False}

    _cdn_probe_cache = {"host": "", "probing": False}

    async def probe_cdn(self) -> dict:
        """显式触发 CDN 节点测速（设置页按钮）。结果缓存在实例上。"""
        if not _ensure_engine():
            return {"ok": False, "host": "", "message": _ENGINE_ERROR}
        try:
            pinned = cdn.pinned_host()
        except Exception:
            pinned = None
        if pinned:
            # 已固定节点：不做测速（固定结果优先）
            return {"ok": True, "host": pinned, "probing": False}
        cache = self._cdn_probe_cache
        if cache["probing"]:
            return {"ok": True, "host": cache["host"], "probing": True}
        cache["probing"] = True
        try:
            host = await asyncio.to_thread(cdn.pick_fastest_host) or ""
            cache["host"] = host
            return {"ok": True, "host": host, "probing": False}
        except Exception as exc:
            decky.logger.exception("cdn probe failed")
            return {"ok": False, "host": "", "message": str(exc), "probing": False}
        finally:
            cache["probing"] = False

    async def set_cdn_host(self, host: str = "") -> dict:
        """设置固定 CDN 节点（空串 = 恢复自动测速），并持久化到 settings.json。"""
        if not _ensure_engine():
            return {"ok": False, "message": _ENGINE_ERROR}
        try:
            host = str(host or "").strip()
            if host and host not in cdn.HOSTS:
                return {"ok": False, "message": "未知 CDN 节点：" + host}
            cdn.set_pinned_host(host)
            data = load_settings()
            data["cdnHost"] = host
            saved = save_settings(data)
            decky.logger.info("CDN 节点设置：%s", host or "自动")
            if not saved:
                return {"ok": False, "host": host,
                        "message": "设置保存失败（本次进程内已生效）"}
            return {"ok": True, "host": host}
        except Exception as exc:
            decky.logger.exception("set_cdn_host failed")
            return {"ok": False, "message": str(exc)}

    async def set_workers(self, value: int = 0) -> dict:
        """设置下载并发线程（0=自动，1~16=固定），持久化到 settings.json。"""
        try:
            v = int(value)
        except (TypeError, ValueError):
            return {"ok": False, "message": "并发数必须是整数"}
        if v != 0 and not (1 <= v <= WORKERS_MAX):
            return {"ok": False,
                    "message": "并发数范围 1~{}（0=自动）".format(WORKERS_MAX)}
        data = load_settings()
        data["workers"] = v
        if not save_settings(data):
            return {"ok": False, "message": "设置保存失败"}
        effective = v or auto_workers()
        decky.logger.info("下载并发设置：%s", effective if v else "自动（{}）".format(effective))
        return {"ok": True, "workers": v, "effective": effective}

    # ---------------- key 池（depotkeys.db） ----------------
    async def get_key_pool(self) -> dict:
        """设置页：key 池现状（条数/时间/大小）+ 刷新进度快照。"""
        if not _ensure_engine():
            return {"ok": False, "message": _ENGINE_ERROR, "refresh": _keypool_snapshot()}
        try:
            info = await asyncio.to_thread(depotkeys.pool_info)
        except Exception as exc:  # noqa: BLE001
            decky.logger.exception("get_key_pool failed")
            return {"ok": False, "message": str(exc), "refresh": _keypool_snapshot()}
        return {"ok": True, "info": info, "refresh": _keypool_snapshot()}

    async def start_key_pool_refresh(self) -> dict:
        """设置页「刷新 key 池」：后台线程下载 JSON 并重建 depotkeys.db。"""
        if not _ensure_engine():
            return {"ok": False, "message": _ENGINE_ERROR}
        with _KEYPOOL_LOCK:
            if _KEYPOOL_STATE["phase"] in ("download", "build"):
                return {"ok": True, "already": True, "refresh": dict(_KEYPOOL_STATE)}
            _KEYPOOL_STATE.update({
                "phase": "download", "got": 0, "total": 0, "error": "",
                "url": "", "count": 0,
                "started": int(time.time()), "finished": 0,
            })
        t = threading.Thread(target=_keypool_worker, name="keypool-refresh", daemon=True)
        t.start()
        decky.logger.info("开始刷新 key 池（后台线程）")
        return {"ok": True, "refresh": _keypool_snapshot()}

    async def key_pool_refresh_status(self) -> dict:
        """设置页轮询：key 池刷新进度快照。"""
        return {"ok": True, "refresh": _keypool_snapshot()}

    async def _main(self):
        """Decky 生命周期：插件加载完成、开始接收 RPC 之前调用（模板必需）。"""
        os.makedirs(_work_dir(), exist_ok=True)
        # 中断任务持久化目录
        job_manager.job_manager.set_persist_dir(
            os.path.join(decky.DECKY_PLUGIN_RUNTIME_DIR, "jobs"))
        interrupted = job_manager.job_manager.load_interrupted()
        # Steam 式语义：启动后自动把上次的队列恢复出来，但全部停在「已暂停」，
        # 由用户手工点「继续」（不再弹「是否恢复队列」的提示条）。
        # 0.1.37：恢复出来的任务没有 submit 时注册的 on_cancel，这里补上，
        # 否则「取消」暂停中的任务只改状态、不删已下载的缓存。
        restored = job_manager.job_manager.restore_paused(
            interrupted, on_cancel=_cancel_cleanup_for_restored)
        if restored:
            decky.logger.info(
                "已把 %d 个上次未完成的任务恢复为「已暂停」（队列页可继续）", restored)
        if _ENGINE_ERROR:
            decky.logger.error("sff_dd 引擎加载失败：%s", _ENGINE_ERROR)
        else:
            decky.logger.info("SFF Deck backend started（引擎已加载）")
        # 0.1.21：自动同步 watchdog（游戏退出 → 自动上传；每 5 分钟 → 自动拉取）
        try:
            _start_cloud_watchdog()
            decky.logger.info("云同步 watchdog 已启动（周期 %s 秒）", _CLOUD_TICK_SECONDS)
        except Exception:
            decky.logger.exception("start cloud watchdog failed")
        # D加密授权：自动模式默认关闭（不启动 watchdog）；开启后每 60 秒自动捕获/恢复
        try:
            if _ensure_engine() and ticket_store is not None:
                auto_on = bool(
                    ticket_store.load_state(_ticket_base_dir()).get(
                        "autoRestore", False))
                if auto_on:
                    _start_ticket_watchdog()
                    decky.logger.info(
                        "D加密授权 自动模式已开启（周期 %s 秒）",
                        _TICKET_TICK_SECONDS)
                else:
                    decky.logger.info("D加密授权 自动模式默认关闭（后台 watchdog 未启动）")
        except Exception:
            decky.logger.exception("start ticket watchdog failed")

    async def _unload(self):
        _CLOUD_WATCHDOG_STOP.set()
        _TICKET_WATCHDOG_STOP.set()
        decky.logger.info("SFF Deck backend stopped")

    async def _uninstall(self):
        decky.logger.info("SFF Deck backend uninstalled")

    async def _migration(self):
        pass

    async def get_jobs(self) -> dict:
        try:
            # job_manager 模块级单例是 job_manager.job_manager（JobManager 实例），
            # prune/snapshot_all 都是实例方法——曾误写成模块级调用导致
            # AttributeError 每秒刷屏（实机 BUG1 真因：队列永远为空）。
            job_manager.job_manager.prune()
            return {"ok": True, "jobs": job_manager.job_manager.snapshot_all()}
        except Exception as exc:
            decky.logger.exception("get_jobs failed")
            return {"ok": False, "message": str(exc), "jobs": []}

    async def get_interrupted(self) -> dict:
        """上次未完成的任务列表（供队列页显示「继续」）。

        过滤掉本进程内存中仍活跃（running/queued）的任务——jobs.json
        里同时存着它们（持久化设计如此），但正在跑的不能算「中断」，
        否则重进插件页面就会误报「恢复队列」（实机反馈 2026-12-18）。
        """
        try:
            active = job_manager.job_manager.active_appids()
            items = [
                e for e in job_manager.job_manager.load_interrupted()
                if str(e.get("appid", "")) not in active
            ]
            return {"ok": True, "items": items}
        except Exception as exc:
            return {"ok": False, "message": str(exc), "items": []}

    async def dismiss_interrupted(self) -> dict:
        """忽略中断任务（清空持久化文件）。"""
        try:
            job_manager.job_manager.clear_interrupted()
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    # ---------------- 搜索与元数据 ----------------
    async def search_games(self, query: str, lang: str = "schinese") -> dict:
        if not _ensure_engine():
            return {"ok": False, "message": _ENGINE_ERROR, "results": []}
        try:
            q = str(query or "").strip()
            if not q:
                return {"ok": True, "results": []}
            results = await asyncio.to_thread(_run_search, q, lang)
            return {"ok": True, "results": results}
        except Exception as exc:
            decky.logger.exception("search_games failed")
            return {"ok": False, "message": str(exc), "results": []}

    async def get_steam_manifest_ids(self, app_id: str) -> dict:
        return await asyncio.to_thread(get_steam_manifest_ids, str(app_id))

    # ---------------- 论坛 lua 导入（补 key / 固定版本） ----------------
    async def list_lua_files(self, dirs: list = None) -> dict:
        """扫描下载目录里的 .lua 文件（按修改时间倒序，最多 50 条）。"""
        try:
            result = await asyncio.to_thread(find_lua_files, dirs)
            return _json_safe({"ok": True,
                               "dirs": result.get("dirs") or [],
                               "files": result.get("files") or []})
        except Exception as exc:
            decky.logger.exception("list_lua_files failed")
            return {"ok": False, "message": str(exc), "dirs": [], "files": []}

    async def preview_lua(self, text: str = "", path: str = "") -> dict:
        """解析 lua（只读）：返回 appid、depot key / gid 摘要与新 key 数。"""
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing", "message": _ENGINE_ERROR}
        try:
            content, filename = await asyncio.to_thread(
                read_lua_source, text, path)
            if not content.strip():
                return {"ok": False, "message": "lua 内容为空"}
            parsed = lua_parse.parse_lua(content, filename=filename)
            userkeys = load_userkeys()
            known_user = userkeys.get("keys") or {}
            # 批量查内置 key 池（逐条 get_key 会为每个 depot 开一次 sqlite）
            builtin_ids = set()
            try:
                _ids = list(parsed["keys"].keys())
                if hasattr(depotkeys, "get_keys"):
                    builtin_ids = set((depotkeys.get_keys(_ids) or {}).keys())
                else:
                    builtin_ids = {d for d in _ids if depotkeys.get_key(d)}
            except Exception:
                builtin_ids = set()
            depots = []
            new_keys = 0
            for depot_id, _key in sorted(parsed["keys"].items()):
                in_builtin = depot_id in builtin_ids
                in_user = depot_id in known_user
                depots.append({
                    "depotId": depot_id,
                    "hasKey": True,
                    "keyKnown": in_builtin or in_user,
                    "gid": parsed["gids"].get(depot_id, ""),
                })
                if not in_builtin and not in_user:
                    new_keys += 1
            for depot_id, gid in sorted(parsed["gids"].items()):
                if depot_id in parsed["keys"]:
                    continue
                depots.append({"depotId": depot_id, "hasKey": False,
                               "keyKnown": False, "gid": gid})
            target = parsed.get("appid") or ""
            grouped = (await asyncio.to_thread(classify_lua, parsed, target)
                       if target else {"dlc_info": [], "warnings": []})
            # lua 配套 manifest（同目录散放 / zip 内）：只读校验，统计命中
            local_manifests = {"sources": [], "found": 0, "matched": [],
                               "invalid": [], "wouldPin": [],
                               "conflicts": [], "warnings": []}
            if str(path or "").strip():
                try:
                    local_manifests = await asyncio.to_thread(
                        _scan_local_manifests, parsed, path, target, grouped)
                except Exception as exc:  # 扫描失败不影响预览本身
                    local_manifests["warnings"].append(
                        "本地 manifest 扫描失败：{}".format(exc))
            return _json_safe({
                "ok": True,
                "appid": target,
                "filename": filename,
                "keysCount": len(parsed["keys"]),
                "newKeys": new_keys,
                "gidsCount": len(parsed["gids"]),
                "tokensCount": len(parsed["tokens"]),
                "appids": parsed.get("appids") or [],
                "depots": depots,
                "dlcs": grouped.get("dlc_info") or [],
                "localManifests": local_manifests,
                "warnings": (parsed.get("warnings") or [])
                            + (grouped.get("warnings") or [])
                            + (local_manifests.get("warnings") or []),
            })
        except Exception as exc:
            decky.logger.exception("preview_lua failed")
            return {"ok": False, "message": str(exc)}

    async def import_lua(self, app_id: str = "", text: str = "",
                         path: str = "") -> dict:
        """解析 lua → 保存 depot key 到用户库 + 该 appid 的固定 gid。"""
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing", "message": _ENGINE_ERROR}
        try:
            content, filename = await asyncio.to_thread(
                read_lua_source, text, path)
            if not content.strip():
                return {"ok": False, "message": "lua 内容为空"}
            parsed = lua_parse.parse_lua(content, filename=filename)
            target = str(app_id or "").strip() or parsed.get("appid") or ""
            if not target.isdigit():
                return {"ok": False,
                        "message": "无法识别 AppID：请用 <appid>.lua 命名或手动填入"}
            if not parsed["keys"] and not parsed["gids"]:
                return {"ok": False,
                        "message": "lua 里没有可用的 depot key / setManifestid 行"}
            # 按归属拆分：父 app 的 gid 写 pins[父]；DLC 的 gid 写 pins[DLC]，
            # 并记录 dlcs[父] 供安装父游戏后连带独立安装 DLC（不能并入父 ACF）。
            grouped = await asyncio.to_thread(classify_lua, parsed, target)
            lua_path = str(path or "").strip()
            local_manifests = {"sources": [], "found": 0, "matched": [],
                               "invalid": [], "wouldPin": [],
                               "conflicts": [], "warnings": []}
            if lua_path:
                try:
                    local_manifests = await asyncio.to_thread(
                        _scan_local_manifests, parsed, lua_path, target, grouped)
                except Exception as exc:
                    local_manifests["warnings"].append(
                        "本地 manifest 扫描失败：{}".format(exc))
            # wouldPin：lua 没写 setManifestid，但同目录/zip 只有该 depot 一个
            # gid 的 manifest → 固定到这个版本（等价 lua 的 setManifestid）
            would_pins = {}
            for item in (local_manifests.get("wouldPin") or []):
                owner = str(item.get("appid") or target)
                would_pins.setdefault(owner, {})[str(item["depotId"])] = str(item["gid"])
            parent_gids = dict(grouped.get("parent_gids") or {})
            parent_gids.update(would_pins.get(str(target)) or {})
            pins_map = {dlc_id: dict(gmap)
                        for dlc_id, gmap in (grouped.get("dlc_gids") or {}).items()
                        if gmap}
            for owner, gmap in would_pins.items():
                if owner in (grouped.get("dlc_gids") or {}):
                    pins_map.setdefault(owner, {}).update(gmap)
            dlc_ids = [str(d) for d in (grouped.get("dlc_gids") or {}).keys()]
            # 只记 lua 原件位置（同目录 / zip），安装时按它找配套 manifest；
            # 不存任何 manifest 字节（用一次即走）
            source_info = {}
            if lua_path:
                if _is_zip_path(lua_path):
                    source_info = {"zip": lua_path}
                else:
                    source_info = {"dir": os.path.dirname(os.path.abspath(lua_path))}
            sources_map = {}
            if source_info:
                sources_map[str(target)] = source_info
                for dlc_id in dlc_ids:
                    sources_map[str(dlc_id)] = source_info
            added, updated, saved = await asyncio.to_thread(
                merge_user_keys, parsed["keys"], target, parent_gids, None,
                pins_map, dlc_ids, sources_map)
            if not saved:
                return {"ok": False, "message": "用户 key 库保存失败"}
            decky.logger.info(
                "lua 导入：appid=%s 新增 key=%d 更新=%d gid=%d（父 %d / DLC %d 个）"
                " 本地 manifest 命中 %d / 将固定 %d",
                target, added, updated, len(parsed["gids"]),
                len(parent_gids), len(dlc_ids),
                len(local_manifests.get("matched") or []),
                len(local_manifests.get("wouldPin") or []))
            return _json_safe({
                "ok": True,
                "appid": target,
                "addedKeys": added,
                "updatedKeys": updated,
                "gidsCount": len(parsed["gids"]),
                "tokensCount": len(parsed["tokens"]),
                "dlcs": dlc_ids,
                "localManifests": local_manifests,
                "warnings": (parsed.get("warnings") or [])
                            + (grouped.get("warnings") or [])
                            + (local_manifests.get("warnings") or []),
            })
        except Exception as exc:
            decky.logger.exception("import_lua failed")
            return {"ok": False, "message": str(exc)}

    # ---------------- 长任务 ----------------
    async def start_install(self, app_id: str, name: str = "") -> dict:
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR}
        try:
            normalized = str(app_id).strip()
            if not normalized.isdigit():
                return {"ok": False, "code": "invalid_app_id",
                        "message": "AppID 必须是数字"}
            job, error = job_manager.job_manager.submit(
                "install", normalized, name,
                target=lambda j: _run_install_job(j, normalized),
                on_cancel=lambda j: _cleanup_install_work(j.appid))
            if error:
                message = ("该游戏已在队列中，未重复添加" if error == "duplicate"
                           else "已有任务进行中" if error == "busy"
                           else error)
                return {"ok": False, "code": error, "message": message}
            # 重试 / 继续场景：新任务已入队 → 清掉同 appid 的旧失败/取消/已暂停记录
            try:
                job_manager.job_manager.drop_finished(
                    normalized, ("failed", "cancelled", "paused"))
            except Exception:
                pass
            return {"ok": True, "jobId": job.id}
        except Exception as exc:
            decky.logger.exception("start_install failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def start_uninstall(self, app_id: str, deep: bool = False) -> dict:
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR}
        try:
            normalized = str(app_id).strip()
            if not normalized.isdigit():
                return {"ok": False, "code": "invalid_app_id",
                        "message": "AppID 必须是数字"}
            job, error = job_manager.job_manager.submit(
                "deep_clean" if deep else "uninstall", normalized,
                target=lambda j: _run_uninstall_job(j, normalized, bool(deep)))
            if error:
                message = ("该游戏已在队列中，未重复添加" if error == "duplicate"
                           else "已有任务进行中" if error == "busy"
                           else error)
                return {"ok": False, "code": error, "message": message}
            try:
                job_manager.job_manager.drop_finished(
                    normalized, ("failed", "cancelled"))
            except Exception:
                pass
            return {"ok": True, "jobId": job.id}
        except Exception as exc:
            decky.logger.exception("start_uninstall failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def start_verify(self, app_id: str, name: str = "") -> dict:
        """校验已安装游戏的文件完整性（发现坏块直接修复）——Steam 同款。"""
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR}
        try:
            normalized = str(app_id).strip()
            if not normalized.isdigit():
                return {"ok": False, "code": "invalid_app_id",
                        "message": "AppID 必须是数字"}
            job, error = job_manager.job_manager.submit(
                "verify", normalized, name,
                target=lambda j: _run_verify_job(j, normalized))
            if error:
                message = ("该游戏已在队列中，未重复添加" if error == "duplicate"
                           else "已有任务进行中" if error == "busy"
                           else error)
                return {"ok": False, "code": error, "message": message}
            return {"ok": True, "jobId": job.id}
        except Exception as exc:
            decky.logger.exception("start_verify failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def probe_steamstub(self, app_id: str) -> dict:
        """检查已安装游戏是否带 SteamStub 壳（.bind 段）——只读 exe 头，毫秒级。"""
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR}
        try:
            normalized = str(app_id).strip()
            if not normalized.isdigit():
                return {"ok": False, "code": "invalid_app_id",
                        "message": "AppID 必须是数字"}

            def _probe():
                info = _installed_game_info(normalized)
                if not info or not info.get("game_dir"):
                    return {"ok": False, "code": "not_installed",
                            "message": "找不到已安装的游戏（没有 ACF 或 installdir）"}
                game_dir = info["game_dir"]
                if not os.path.isdir(game_dir):
                    return {"ok": False, "code": "no_game_dir",
                            "message": "游戏目录不存在：{}".format(game_dir)}
                res = steamstub.probe_game_dir(game_dir)
                return {
                    "ok": True,
                    "hasSteamstub": bool(res.get("has_steamstub")),
                    "packedCount": len(res.get("packed") or []),
                    # 0.1.43：已脱壳（exe 无 .bind 但留着 .bak_stub）——菜单显示「已脱壳」
                    "unpackedCount": len(res.get("unpacked") or []),
                    "unpackedExes": [e.get("rel") for e in (res.get("unpacked") or [])],
                    "exeCount": len(res.get("exes") or []),
                    "exes": [{"rel": e.get("rel"), "size": e.get("size"),
                              "packed": bool(e.get("packed")),
                              "unpacked": bool(e.get("unpacked"))}
                             for e in (res.get("exes") or [])],
                    "gameDir": game_dir,
                }

            return _json_safe(await asyncio.to_thread(_probe))
        except Exception as exc:
            decky.logger.exception("probe_steamstub failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def start_unpack(self, app_id: str, name: str = "") -> dict:
        """一键脱壳：检测 SteamStub 壳并调用 Steamless 脱壳（后台任务）。"""
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR}
        try:
            normalized = str(app_id).strip()
            if not normalized.isdigit():
                return {"ok": False, "code": "invalid_app_id",
                        "message": "AppID 必须是数字"}
            job, error = job_manager.job_manager.submit(
                "unpack", normalized, name,
                target=lambda j: _run_unpack_job(j, normalized))
            if error:
                message = ("该游戏已在队列中，未重复添加" if error == "duplicate"
                           else "已有任务进行中" if error == "busy"
                           else error)
                return {"ok": False, "code": error, "message": message}
            return {"ok": True, "jobId": job.id}
        except Exception as exc:
            decky.logger.exception("start_unpack failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def ack_steamstub_prompt(self, job_id: str) -> dict:
        """0.1.42：前端弹过「一键脱壳」提示后调用，清掉 job.extra 标记（不再重复提示）。"""
        try:
            job = job_manager.job_manager.get(str(job_id))
            if job is None:
                return {"ok": False, "code": "not_found"}
            try:
                job.extra.pop("steamstub", None)
            except Exception:
                pass
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    # ---------------- 方案 A：存档手动云同步（WebDAV） ----------------

    async def get_cloud_sync(self) -> dict:
        """存档同步页：WebDAV 配置 + 本地/远端总览 + 备份 + 风险提示。"""
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR}
        try:
            steam_root = detect_steam_root()
            if not steam_root:
                return {"ok": False, "code": "no_steam_root",
                        "message": "找不到 Steam 根目录"}
            conf = _cloud_conf()
            url = str(conf.get("url") or "").strip()
            configured = bool(url)
            remote_error = ""
            client = None
            # 只填了地址没填账号时先只列本地（否则一保存默认地址就会因 401 弹红框）
            if configured and str(conf.get("username") or "").strip():
                try:
                    client = _cloud_client()
                except Exception as exc:
                    remote_error = str(exc)
                    client = None

            # 0.1.31：只列 / 只同步「当前登录账号」的存档
            account = _cloud_current_account(steam_root)
            only_accounts = [account] if account else None

            # 0.1.48：addpath 落盘缓存 —— 磁盘也没记录的 Auto-Cloud 已安装游戏
            # 在这里补一次 AppInfo 并落盘；之后打开页面全程只读缓存不联网。
            try:
                missing = await asyncio.to_thread(
                    cloud_sync.missing_override_appids, steam_root)
                if missing:
                    await asyncio.to_thread(_cloud_warm_overrides, missing)
            except Exception:
                pass

            def _build():
                t0 = time.time()
                cache_key = (steam_root, account or "", url,
                             str(conf.get("username") or ""))
                cached = _CLOUD_OVERVIEW_CACHE.get(cache_key)
                if cached is not None and (t0 - cached[0]) < _CLOUD_OVERVIEW_TTL:
                    decky.logger.info("[云同步] 总览命中缓存（%.0f 秒内不重复请求远端）",
                                      _CLOUD_OVERVIEW_TTL)
                    return cached[1], cached[2]
                overview = cloud_sync.build_overview(
                    steam_root, client, accounts=only_accounts)
                t1 = time.time()
                backups = cloud_sync.list_backups(
                    _cloud_backup_dir(), account=account or None)
                t2 = time.time()
                # 0.1.29：耗时日志 —— 页面卡顿时能直接从 Decky 日志看瓶颈在哪一段
                decky.logger.info(
                    "[云同步] 总览耗时 %.2fs（%d 行）/ 备份耗时 %.2fs（%d 条）",
                    t1 - t0, len(overview.get("rows") or []), t2 - t1, len(backups))
                result = (overview, backups[:50])
                # 0.1.49：没有远端错误才缓存（有 remote_error 不缓存 → 红框不会卡 60 秒）
                if not overview.get("remote_error"):
                    _CLOUD_OVERVIEW_CACHE[cache_key] = (t0, result[0], result[1])
                    if len(_CLOUD_OVERVIEW_CACHE) > 8:
                        for old in list(_CLOUD_OVERVIEW_CACHE)[:-8]:
                            _CLOUD_OVERVIEW_CACHE.pop(old, None)
                return result

            overview, backups = await asyncio.to_thread(_build)
            if overview.get("remote_error"):
                remote_error = overview.get("remote_error")
            rows = overview.get("rows") or []
            # 0.1.21：Steam 真拥有 → 自动禁用（除非用户手动强制）；正在运行 → 标记（禁用拉取）
            appids = sorted({str(r.get("appid")) for r in rows if r.get("appid")})
            t_owned = time.time()
            try:
                owned_map = await asyncio.to_thread(
                    _cloud_owned_map, steam_root, detect_sls_dir(), appids)
                decky.logger.info("[云同步] 真拥有判定耗时 %.2fs（%d 个 appid）",
                                  time.time() - t_owned, len(appids))
            except Exception:
                owned_map = {}
            forced = _cloud_force_appids(conf)
            running = _cloud_running_games(steam_root)
            for row in rows:
                appid = str(row.get("appid") or "")
                owned = bool(owned_map.get(appid, True))
                row["ownedBySteam"] = bool(owned and appid not in forced)
                row["forced"] = bool(appid in forced)
                row["running"] = bool(appid in running)
            state = _load_cloud_state()
            return {
                "ok": True,
                "configured": configured,
                "config": {
                    "url": url,
                    "username": str(conf.get("username") or ""),
                    "password": str(conf.get("password") or ""),
                    "key_prefix": str(conf.get("key_prefix") or "sff-deck"),
                    "allow_insecure_http": bool(conf.get("allow_insecure_http", True)),
                    "allow_insecure_tls": bool(conf.get("allow_insecure_tls", True)),
                },
                "steamRoot": steam_root,
                "steamRunning": cloud_sync.steam_running(),
                "cloudredirect": cloud_sync.cloudredirect_status(),
                "currentAccount": account,
                "rows": rows,
                "localAccounts": overview.get("local_accounts") or [],
                "remoteAccounts": overview.get("remote_accounts") or [],
                "remoteError": remote_error,
                "backups": backups,
                "backupDir": _cloud_backup_dir(),
                "autoSync": _cloud_auto_enabled(conf),
                "runningAppids": sorted(running),
                "lastSync": state.get("last") if isinstance(state.get("last"), dict) else {},
                "forceAppids": sorted(forced),
            }
        except Exception as exc:
            decky.logger.exception("get_cloud_sync failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def set_cloud_sync_config(self, url: str = "", username: str = "",
                                    password: str = "", key_prefix: str = "sff-deck",
                                    allow_insecure_http: bool = True,
                                    allow_insecure_tls: bool = True) -> dict:
        """保存方案 A 的 WebDAV 配置到 settings.json 的 ``cloud`` 字段。"""
        try:
            url = str(url or "").strip()
            if url and not url.lower().startswith(("http://", "https://")):
                return {"ok": False, "code": "bad_url",
                        "message": "地址必须以 http:// 或 https:// 开头"}
            if url.lower().startswith("http://") and not allow_insecure_http:
                return {"ok": False, "code": "insecure_http",
                        "message": "已关闭「允许 HTTP」：请改用 HTTPS"}
            settings = load_settings()
            old = settings.get("cloud")
            conf = dict(old) if isinstance(old, dict) else {}
            conf.update({
                "url": url,
                "username": str(username or ""),
                "password": str(password or ""),
                "key_prefix": (str(key_prefix or "sff-deck").strip("/")
                               or "sff-deck"),
                "allow_insecure_http": bool(allow_insecure_http),
                "allow_insecure_tls": bool(allow_insecure_tls),
            })
            settings["cloud"] = conf
            if not save_settings(settings):
                return {"ok": False, "code": "save_failed",
                        "message": "设置写盘失败"}
            return {"ok": True, "config": conf}
        except Exception as exc:
            decky.logger.exception("set_cloud_sync_config failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def set_cloud_sync_auto(self, enabled: bool = True) -> dict:
        """「自动同步」开关：游戏退出自动上传 + 定时自动拉取。"""
        try:
            settings = load_settings()
            old = settings.get("cloud")
            conf = dict(old) if isinstance(old, dict) else {}
            conf["auto_sync"] = bool(enabled)
            settings["cloud"] = conf
            if not save_settings(settings):
                return {"ok": False, "code": "save_failed",
                        "message": "设置写盘失败"}
            return {"ok": True, "autoSync": bool(enabled)}
        except Exception as exc:
            decky.logger.exception("set_cloud_sync_auto failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def set_cloud_sync_force(self, app_id: str = "", force: bool = True) -> dict:
        """对「Steam 真拥有」的游戏强制允许方案 A（写 settings.cloud.force_appids）。"""
        try:
            appid = str(app_id or "").strip()
            if not appid.isdigit():
                return {"ok": False, "code": "invalid_app_id",
                        "message": "AppID 必须是数字"}
            settings = load_settings()
            old = settings.get("cloud")
            conf = dict(old) if isinstance(old, dict) else {}
            force_list = [str(x) for x in (conf.get("force_appids") or [])
                          if str(x).isdigit()]
            if force and appid not in force_list:
                force_list.append(appid)
            elif not force and appid in force_list:
                force_list.remove(appid)
            conf["force_appids"] = force_list
            settings["cloud"] = conf
            if not save_settings(settings):
                return {"ok": False, "code": "save_failed",
                        "message": "设置写盘失败"}
            return {"ok": True, "appid": appid, "force": bool(force),
                    "forceAppids": force_list}
        except Exception as exc:
            decky.logger.exception("set_cloud_sync_force failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def test_cloud_sync(self) -> dict:
        """WebDAV 连通性自检（必要时创建 key_prefix 目录）。"""
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR}
        try:
            client = _cloud_client()
        except Exception as exc:
            return {"ok": False, "code": "not_configured", "message": str(exc)}
        try:
            info = await asyncio.to_thread(client.test_connection)
            result = {"ok": True}
            result.update(info)
            return result
        except cloud_sync.WebDavError as exc:
            return {"ok": False, "code": "dav_error", "message": exc.message}
        except Exception as exc:
            decky.logger.exception("test_cloud_sync failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def start_cloud_sync(self, account: str, app_id: str = "",
                               op: str = "upload", name: str = "",
                               prune: bool = False) -> dict:
        """把某游戏的存档「上传 / 拉取」入队（队列页显示进度）。"""
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR}
        try:
            op = str(op or "").strip().lower()
            if op not in ("upload", "download"):
                return {"ok": False, "code": "bad_op",
                        "message": "未知操作：{}".format(op)}
            account = str(account or "").strip()
            appid = str(app_id or "").strip()
            if not account.isdigit():
                return {"ok": False, "code": "invalid_account",
                        "message": "账号目录必须是数字（userdata/<账号>）"}
            if not appid.isdigit():
                return {"ok": False, "code": "invalid_app_id",
                        "message": "AppID 必须是数字"}
            # 0.1.46：存档同步只对本机已安装的游戏生效（没装/卸载的不再同步）
            try:
                installed = await asyncio.to_thread(
                    cloud_sync.installed_appids, detect_steam_root())
            except Exception:
                installed = set()
            if installed and appid not in installed:
                return {"ok": False, "code": "not_installed",
                        "message": "存档同步只对本机已安装的游戏生效：{} 未安装".format(appid)}
            # 0.1.21：Steam 真拥有的游戏自动禁用（官方云接管）；用户「强制启用」后可放行
            conf = _cloud_conf()
            forced = _cloud_force_appids(conf)
            if appid not in forced:
                try:
                    owned_map = await asyncio.to_thread(
                        _cloud_owned_map, detect_steam_root(), detect_sls_dir(), [appid])
                except Exception:
                    owned_map = {}
                if owned_map.get(appid, True):
                    return {"ok": False, "code": "steam_owned",
                            "message": "该游戏是 Steam 真拥有（官方云已接管），本插件已自动禁用；"
                                       "如确需同步请先在列表里点「强制启用」"}
            job, error = job_manager.job_manager.submit(
                "cloud_" + op, appid, name or "",
                target=lambda j: _run_cloud_sync_job(j, account, appid, op, prune))
            if error:
                message = ("该游戏已在队列中，未重复添加" if error == "duplicate"
                           else "已有任务进行中" if error == "busy"
                           else error)
                return {"ok": False, "code": error, "message": message}
            return {"ok": True, "jobId": job.id}
        except Exception as exc:
            decky.logger.exception("start_cloud_sync failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def restore_cloud_backup(self, account: str, app_id: str,
                                   backup_name: str) -> dict:
        """把某个本地备份快照覆盖回 userdata（覆盖前会给当前状态再备份）。"""
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR}
        try:
            steam_root = detect_steam_root()
            if not steam_root:
                return {"ok": False, "code": "no_steam_root",
                        "message": "找不到 Steam 根目录"}
            steam_running = cloud_sync.steam_running()
            res = await asyncio.to_thread(
                cloud_sync.restore_backup, _cloud_backup_dir(), steam_root,
                str(account), str(app_id), str(backup_name))
            out = {"ok": True, "restored": res.get("restored"),
                   "target": res.get("target"),
                   "safetyBackup": res.get("safety_backup")}
            if steam_running:
                out["warning"] = ("Steam 正在运行：恢复的文件可能被后续写入覆盖，"
                                  "建议重启 Steam 后再进该游戏")
            _CLOUD_OVERVIEW_CACHE.clear()      # 0.1.49：恢复后总览缓存作废
            return out
        except cloud_sync.WebDavError as exc:
            return {"ok": False, "code": "backup_error", "message": exc.message}
        except Exception as exc:
            decky.logger.exception("restore_cloud_backup failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    # ---------------- D加密授权（SLS 票据缓存） ----------------
    async def get_ticket_overview(self) -> dict:
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR,
                    "rows": [], "backups": [], "records": []}
        try:
            return _json_safe(await asyncio.to_thread(_ticket_overview_build))
        except Exception as exc:
            decky.logger.exception("get_ticket_overview failed")
            return {"ok": False, "code": "internal", "message": str(exc),
                    "rows": [], "backups": [], "records": []}

    async def scan_ticket_files(self) -> dict:
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR, "dirs": [], "files": []}
        try:
            dirs = _ticket_scan_dirs()
            result = await asyncio.to_thread(
                ticket_store.scan_ticket_files, dirs, 50)
            return _json_safe({
                "ok": True,
                "dirs": result.get("dirs") or [],
                "files": result.get("files") or [],
            })
        except Exception as exc:
            decky.logger.exception("scan_ticket_files failed")
            return {"ok": False, "code": "internal", "message": str(exc),
                    "dirs": [], "files": []}

    async def preview_ticket(self, text: str = "", path: str = "") -> dict:
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR}
        try:
            result = await asyncio.to_thread(
                _ticket_preview, str(text or ""), str(path or ""))
            return _json_safe(result)
        except ticket_auth.TicketFormatError as exc:
            return {"ok": False, "code": getattr(exc, "kind", "invalid_ticket"),
                    "message": str(exc)}
        except ticket_auth.TicketCryptoError as exc:
            return {"ok": False, "code": "crypto_unavailable",
                    "message": str(exc)}
        except ticket_store.TicketStoreError as exc:
            return {"ok": False, "code": exc.code, "message": str(exc)}
        except Exception as exc:
            decky.logger.exception("preview_ticket failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def apply_ticket(self, text: str = "", path: str = "",
                           identity: str = "ticket", name: str = "") -> dict:
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR}
        try:
            def _apply():
                ticket = ticket_auth.parse_ticket_input(
                    str(text or ""), str(path or ""))
                steam_root = detect_steam_root()
                game_name = (str(name or "").strip()
                             or _ticket_game_name(str(ticket.app_id), steam_root))
                identity_info = _ticket_current_identity(steam_root)
                result = ticket_store.apply_ticket(
                    ticket, detect_sls_dir(), _ticket_base_dir(),
                    identity=str(identity or "ticket"),
                    current_steam_id=identity_info.get("steamId64") or None,
                    game_name=game_name)
                result["gameName"] = game_name
                result["ticket"] = ticket_auth.ticket_summary(ticket)
                return result

            res = await asyncio.to_thread(_apply)
            out = {"ok": True}
            out.update(res)
            out["message"] = _TICKET_NOTICE
            return _json_safe(out)
        except ticket_auth.TicketCryptoError as exc:
            return {"ok": False, "code": "crypto_unavailable",
                    "message": str(exc)}
        except ticket_auth.TicketFormatError as exc:
            return {"ok": False, "code": getattr(exc, "kind", "invalid_ticket"),
                    "message": str(exc)}
        except ticket_store.TicketStoreError as exc:
            return {"ok": False, "code": exc.code, "message": str(exc)}
        except Exception as exc:
            decky.logger.exception("apply_ticket failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def clear_ticket(self, app_id: str, name: str = "") -> dict:
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR}
        try:
            def _clear():
                normalized = str(app_id or "").strip()
                if not normalized.isdigit():
                    raise ticket_store.TicketStoreError(
                        "AppID 必须是正整数", "invalid_app_id")
                game_name = (str(name or "").strip()
                             or _ticket_game_name(normalized))
                result = ticket_store.clear_ticket(
                    detect_sls_dir(), _ticket_base_dir(), normalized,
                    game_name=game_name)
                result["gameName"] = game_name
                return result

            res = await asyncio.to_thread(_clear)
            out = {"ok": True}
            out.update(res)
            out["message"] = ("已清除该游戏的缓存票据，并抑制自动恢复；"
                              "若已启动游戏，请先退出。")
            return _json_safe(out)
        except ticket_store.TicketStoreError as exc:
            return {"ok": False, "code": exc.code, "message": str(exc)}
        except Exception as exc:
            decky.logger.exception("clear_ticket failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def export_ticket(self, app_id: str, format: str = "txt",
                            path: str = "") -> dict:
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR}
        try:
            def _export():
                normalized = str(app_id or "").strip()
                if not normalized.isdigit():
                    raise ticket_store.TicketStoreError(
                        "AppID 必须是正整数", "invalid_app_id")
                fmt = str(format or "txt").strip().lower()
                if fmt not in ("txt", "cw"):
                    raise ticket_store.TicketStoreError(
                        "导出格式只支持 txt 或 cw", "bad_export_format")
                ticket = ticket_store.build_export_ticket(
                    detect_sls_dir(), normalized)
                data = ticket_store.export_ticket_bytes(ticket, fmt)
                explicit = str(path or "").strip()
                if explicit:
                    target = os.path.abspath(os.path.expanduser(explicit))
                    if os.path.isdir(target):
                        filename = ("tickets.txt" if fmt == "txt"
                                    else "{}.cw".format(ticket.app_id))
                        target = os.path.join(target, filename)
                else:
                    target = _ticket_export_default_path(
                        str(ticket.app_id), fmt)
                written = ticket_store.write_export_file(target, data)
                warning = ""
                if fmt == "cw":
                    warning = ("CW 声明有效期为 30 分钟，请尽快分享/使用；"
                               "过期后仍可尝试导入，是否生效以实际启动为准。")
                return {
                    "appId": str(ticket.app_id),
                    "steamId": str(ticket.steam_id),
                    "format": fmt,
                    "path": written,
                    "bytes": len(data),
                    "warning": warning,
                }

            res = await asyncio.to_thread(_export)
            out = {"ok": True}
            out.update(res)
            out["message"] = "已导出到：" + str(res.get("path") or "")
            return _json_safe(out)
        except ticket_auth.TicketCryptoError as exc:
            return {"ok": False, "code": "crypto_unavailable",
                    "message": str(exc)}
        except ticket_auth.TicketFormatError as exc:
            return {"ok": False, "code": "invalid_ticket", "message": str(exc)}
        except ticket_store.TicketStoreError as exc:
            return {"ok": False, "code": exc.code, "message": str(exc)}
        except Exception as exc:
            decky.logger.exception("export_ticket failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def list_ticket_backups(self, app_id: str = "") -> dict:
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR, "items": []}
        try:
            items = await asyncio.to_thread(
                ticket_store.list_backups, _ticket_base_dir(),
                str(app_id or "").strip() or None)
            return _json_safe({"ok": True, "items": items})
        except ticket_store.TicketStoreError as exc:
            return {"ok": False, "code": exc.code, "message": str(exc),
                    "items": []}
        except Exception as exc:
            decky.logger.exception("list_ticket_backups failed")
            return {"ok": False, "code": "internal", "message": str(exc),
                    "items": []}

    async def restore_ticket_backup(self, backup_id: str,
                                    name: str = "") -> dict:
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR}
        try:
            def _restore():
                result = ticket_store.restore_backup(
                    _ticket_base_dir(), detect_sls_dir(),
                    str(backup_id or ""), game_name=str(name or ""))
                result["gameName"] = _ticket_game_name(result["appId"])
                return result

            res = await asyncio.to_thread(_restore)
            out = {"ok": True}
            out.update(res)
            out["message"] = ("已从备份恢复 SLS 缓存票据：退出并重新启动游戏"
                              "即可生效（若仍未生效，再重启 Steam）。")
            return _json_safe(out)
        except ticket_store.TicketStoreError as exc:
            return {"ok": False, "code": exc.code, "message": str(exc)}
        except Exception as exc:
            decky.logger.exception("restore_ticket_backup failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def set_ticket_auto(self, enabled: bool = True) -> dict:
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR}
        try:
            value = await asyncio.to_thread(
                ticket_store.set_auto_restore, _ticket_base_dir(), bool(enabled))
            if value:
                _start_ticket_watchdog()
            else:
                _TICKET_WATCHDOG_STOP.set()
            return {"ok": True, "autoRestore": bool(value)}
        except Exception as exc:
            decky.logger.exception("set_ticket_auto failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def cancel_job(self, job_id: str) -> dict:
        """取消任务：与 Steam 的 Cancel 一致 —— 同时删掉已下载的缓存。

        0.1.37：放到工作线程执行 —— 取消「已暂停」的安装会同步删掉
        <work>/<appid>（可能是几十 GB），不能阻塞 Decky 的事件循环。
        """
        ok = await asyncio.to_thread(
            job_manager.job_manager.cancel, str(job_id), "cancel")
        return {"ok": ok}

    async def pause_job(self, job_id: str) -> dict:
        """暂停任务：与 Steam 的 Pause 一致 —— 保留已下载内容，可随时继续。"""
        ok = await asyncio.to_thread(
            job_manager.job_manager.cancel, str(job_id), "pause")
        return {"ok": ok}

    async def resume_job(self, job_id: str) -> dict:
        """继续一个已暂停的安装任务（重新入队 → 走 verify 续传）。"""
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR}
        job = job_manager.job_manager.get(str(job_id))
        if job is None:
            return {"ok": False, "code": "not_found", "message": "任务不存在"}
        if job.status != "paused":
            return {"ok": False, "code": "not_paused",
                    "message": "只有「已暂停」的任务可以继续"}
        if job.kind != "install":
            return {"ok": False, "code": "bad_kind",
                    "message": "只有安装任务支持继续"}
        return await self.start_install(job.appid, job.name)

    async def remove_job(self, job_id: str) -> dict:
        """队列页「清理」：移除一条已结束的任务记录。"""
        if not job_manager.job_manager.remove(str(job_id)):
            return {"ok": False, "message": "任务不存在或未结束（请先取消）"}
        return {"ok": True}

    # ---------------- 已装列表 ----------------
    async def list_installed(self) -> dict:
        # sff_dd 返回的 info 里 library_path/acf_path/game_dir 都是 Path，
        # 必须过 _json_safe，否则 RPC 序列化 TypeError（同 get_environment）
        try:
            result = await asyncio.to_thread(_list_installed)
            return _json_safe(result)
        except Exception as exc:
            decky.logger.exception("list_installed failed")
            return {"ok": False, "message": str(exc), "items": []}

    # ---------------- 全库扫描 + 版本固定 ----------------
    async def list_all_games(self) -> dict:
        """全库扫描（含 Steam 自装游戏），标注版本固定（pinned）状态。"""
        if not _ensure_engine():
            return {"ok": False, "message": _ENGINE_ERROR, "items": []}
        try:
            def _scan():
                steam_root = detect_steam_root()
                sls_dir = detect_sls_dir()
                decky.logger.info(
                    "list_all_games: steam_root=%s sls_dir=%s",
                    steam_root, sls_dir)
                items = sff_library.list_all_installed(steam_root, sls_dir)
                decky.logger.info("list_all_games: %d 个游戏", len(items))
                return {"ok": True, "items": items,
                        "steamRoot": str(steam_root or "")}
            result = await asyncio.to_thread(_scan)
            return _json_safe(result)
        except Exception as exc:
            decky.logger.exception("list_all_games failed")
            return {"ok": False, "message": str(exc), "items": []}

    async def pin_manifests(self, app_id: str, pinned: bool = True) -> dict:
        """固定（true）/解除（false）版本锁。固定会清残留 manifest。"""
        if not _ensure_engine():
            return {"ok": False, "message": _ENGINE_ERROR}
        try:
            normalized = str(app_id).strip()
            if pinned:
                report = await asyncio.to_thread(
                    register.pin_manifests, normalized)
                return {"ok": True, "report": report.describe(),
                        "warnings": report.warnings}
            report = await asyncio.to_thread(
                register.unpin_manifests, normalized)
            return {"ok": True, "report": report.describe()}
        except Exception as exc:
            decky.logger.exception("pin_manifests failed")
            return {"ok": False, "message": str(exc)}


# decky 后端导出
plugin = Plugin()
