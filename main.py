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
import hashlib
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
                    "verify", "steamstub", "ticket_auth", "ticket_store",
                    "stats_schema")  # 新版引擎必须含的模块（升级完整性检查）
_ENGINE_ERROR = ""                # 惰性加载的错误信息（空 = 未尝试或成功）
_engine_loaded = False

appinfo = cdn = chunk_dl = deep_clean = depotkeys = installer = register = None
lua_parse = lua_sources = manifest_sources = None
sff_library = sff_manifest = manifest_ids = pipeline = None
storesearch = uninstaller = None
sff_verify = None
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
            from sff_dd import (appinfo, cdn, chunk_dl, deep_clean,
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
            return True
        except Exception as _exc:
            import traceback as _tb
            _ENGINE_ERROR = _exc.__class__.__name__ + ": " + str(_exc) + "\n" + _tb.format_exc()
            appinfo = cdn = chunk_dl = deep_clean = depotkeys = installer = register = None
            lua_parse = lua_sources = manifest_sources = None
            sff_library = sff_manifest = manifest_ids = pipeline = None
            storesearch = uninstaller = sff_verify = None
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
    return {"keys": {}, "pins": {}, "dlcs": {}, "sources": {}, "tokens": {}}


def load_userkeys(path=None):
    """读取 userkeys.json；缺失/损坏返回空结构。

    结构：``{"keys": {depot_id: key}, "pins": {appid: {depot_id: gid}},
    "dlcs": {parent_appid: [dlc_appid, ...]}, "sources": {appid: {"dir" /
    "zip": ...}}, "tokens": {appid: access_token}}``。``sources`` 只记
    lua 原件所在位置（同目录 / zip），不存任何 manifest 字节；元件没了
    就忽略。``tokens`` 来自 lua 的 ``addtoken``，安装时写入 SLS
    ``config.yaml`` 的 ``AppTokens``。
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
    tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
    return {"keys": {str(k): str(v) for k, v in keys.items() if v},
            "pins": {str(a): {str(d): str(g) for d, g in (m or {}).items() if g}
                     for a, m in pins.items() if isinstance(m, dict)},
            "dlcs": {str(a): [str(d) for d in (lst or []) if str(d).isdigit()]
                     for a, lst in dlcs.items() if isinstance(lst, list)},
            "sources": {str(a): {str(k): str(v)
                                 for k, v in (src or {}).items() if v}
                        for a, src in sources.items()
                        if isinstance(src, dict)},
            "tokens": {str(a): str(t) for a, t in tokens.items()
                       if str(a).isdigit() and str(t).isdigit()}}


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
                    pins_map=None, dlcs=None, sources=None, tokens=None):
    """把 lua 解析结果合并进用户 key 库。

    返回 ``(新增 key 数, 更新 key 数, 保存成功)``；``gids`` 非空时同时
    写 ``pins[appid]``（该 appid 的固定版本覆盖）；``pins_map`` 可一次写
    多个 appid 的 pins（DLC）；``dlcs`` 非 None 时写 ``dlcs[appid]``；
    ``sources`` 是 ``{appid: {"dir"/"zip": ...}}``（lua 原件位置，供本次
    安装找配套 manifest 用；不存 manifest 字节）；``tokens`` 是
    ``{appid: access_token}``（lua 的 ``addtoken``），合并进 ``tokens``。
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
    for app_id, token in (tokens or {}).items():
        app_id = str(app_id)
        token = str(token or "").strip()
        if app_id.isdigit() and token.isdigit():
            data["tokens"][app_id] = token
    saved = save_userkeys(data, path)
    return added, updated, saved


def lua_overrides_for(appid):
    """该 appid 安装时传给引擎的 lua 覆盖：``{"keys", "gids", "tokens"}``。"""
    data = load_userkeys()
    keys = data.get("keys") or {}
    gids = (data.get("pins") or {}).get(str(appid)) or {}
    token = (data.get("tokens") or {}).get(str(appid)) or ""
    if not keys and not gids and not token:
        return None
    out = {"keys": keys, "gids": gids}
    if token:
        out["tokens"] = {str(appid): str(token)}
    return out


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


# ---------------- 方案 B：WebDAV 配置（CloudRedirect 使用） ----------------

def _cloud_conf():
    """settings.json 里的 ``cloud`` 子对象（WebDAV 配置；缺失返回 {}）。"""
    settings = load_settings()
    conf = settings.get("cloud") if isinstance(settings, dict) else None
    return dict(conf) if isinstance(conf, dict) else {}


def _webdav_test_connection(conf):
    """用标准库探测 WebDAV（OPTIONS），不依赖已移除的方案 A 客户端。"""
    import base64
    import ssl
    import urllib.error
    import urllib.request

    url = str((conf or {}).get("url") or "").strip()
    if not url:
        raise ValueError("还没有配置 WebDAV 地址")
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("WebDAV 地址必须 http:// 或 https:// 开头")
    if url.lower().startswith("http://") and not bool(conf.get("allow_insecure_http", True)):
        raise ValueError("已关闭「允许 HTTP」：请改用 HTTPS")
    user = str(conf.get("username") or "")
    pwd = str(conf.get("password") or "")
    headers = {"User-Agent": "CloudRedirect/1.0"}
    if user or pwd:
        token = base64.b64encode("{}:{}".format(user, pwd).encode("utf-8")).decode("ascii")
        headers["Authorization"] = "Basic " + token
    req = urllib.request.Request(url, method="OPTIONS", headers=headers)
    if url.lower().startswith("https://"):
        ctx = (ssl._create_unverified_context()
               if bool(conf.get("allow_insecure_tls", True))
               else ssl.create_default_context())
    else:
        ctx = None
    try:
        with urllib.request.urlopen(req, timeout=12, context=ctx) as resp:
            return resp.status, "WebDAV 连接正常（HTTP {}）".format(resp.status)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return exc.code, "WebDAV 认证失败（HTTP {}），请检查账号/应用密码".format(exc.code)
        return exc.code, "WebDAV 返回 HTTP {}（请确认地址为 WebDAV 服务）".format(exc.code)
    except Exception as exc:
        raise RuntimeError("WebDAV 连接失败：{}".format(exc))



# ---------------- 方案 B：CloudRedirect 注入（DroidDeck arm64 移植版） ----------------
# WebDAV 配置复用 settings.json 的 cloud 字段；启用时写 CloudRedirect 配置/凭据/名单，
# 注入 droiddeck-env 的 LD_PRELOAD，并把 SLSsteam DisableCloud 设为 no。
# 启用/停用都需要完全退出并重启 Steam 会话后生效。

_DD_PACKAGES = ("com.antutu.benchmark.full", "com.ludashi.benchmark",
                "com.tencent.ig", "com.droiddeck.launcher")
_CR_LOCK = threading.Lock()
_CR_STATE_FILE = "cloudredirect_state.json"


def _cr_plugin_so():
    return os.path.join(_PLUGIN_DIR, "third_party", "cloud_redirect",
                        "cloud_redirect.so")


def _cr_state_path():
    return os.path.join(decky.DECKY_PLUGIN_RUNTIME_DIR, _CR_STATE_FILE)


def _cr_config_dir():
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = xdg if xdg.startswith("/") else os.path.join(HOME, ".config")
    return os.path.join(base, "CloudRedirect")


def _cr_install_dir():
    return os.path.join(HOME, ".local", "share", "CloudRedirect")


def _cr_installed_so():
    return os.path.join(_cr_install_dir(), "cloud_redirect.so")


def _cr_atomic_write(path, text, mode=None):
    path = str(path)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".sfftmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    if mode is not None:
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
    elif os.path.isfile(path):
        try:
            shutil.copymode(path, tmp)
        except OSError:
            pass
    os.replace(tmp, path)


def _cr_load_state():
    try:
        with open(_cr_state_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _cr_save_state(state):
    try:
        os.makedirs(os.path.dirname(_cr_state_path()), exist_ok=True)
        _cr_atomic_write(_cr_state_path(),
                         json.dumps(state, ensure_ascii=False, indent=1),
                         0o600)
    except Exception:
        pass


def _cr_pkg_from_path(path):
    text = str(path or "")
    marker = "/data/data/"
    if marker in text:
        name = text.rsplit(marker, 1)[1].split("/", 1)[0]
        if name:
            return name
    marker = "/data/user/"
    if marker in text:
        parts = text.rsplit(marker, 1)[1].split("/")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1]:
            return parts[1]
    return ""


def _cr_host_prefix():
    """定位 DroidDeck 宿主的 linuxfs 前缀（用于 droiddeck-env 的 LD_PRELOAD 路径）。"""
    override = os.environ.get("SFF_CR_HOST_PREFIX", "").strip()
    if override:
        return override.rstrip("/")
    try:
        hf = os.path.join(HOME, ".config", "slssteam-decky", "host-prefix")
        if os.path.isfile(hf):
            val = open(hf, "r", encoding="utf-8").read().strip()
            if val:
                return val.rstrip("/")
    except Exception:
        pass
    try:
        env_root = (os.environ.get("DDNATV_ROOT") or "").strip()
        if env_root.rstrip("/").endswith("/files/linuxfs"):
            return env_root.rstrip("/")
    except Exception:
        pass
    for pkg in _DD_PACKAGES:
        for cand in ("/data/data/%s/files/linuxfs" % pkg,
                     "/data/user/0/%s/files/linuxfs" % pkg):
            try:
                if os.path.isdir(cand):
                    return cand
            except Exception:
                continue
    try:
        sls = detect_sls_dir() or ""
        marker = "/files/linuxfs"
        if marker in sls:
            cand = sls.split(marker, 1)[0] + marker
            if os.path.isdir(cand):
                return cand
    except Exception:
        pass
    return ""


def _cr_env_candidates():
    pkg = _cr_pkg_from_path(_cr_host_prefix())
    pkgs = [pkg] if pkg else list(_DD_PACKAGES)
    out = []
    for p in pkgs:
        out.extend([
            "/root/Storage/Android/data/%s/files/droiddeck-env" % p,
            "/storage/emulated/0/Android/data/%s/files/droiddeck-env" % p,
            "/data/data/%s/files/droiddeck-env" % p,
            "/data/user/0/%s/files/droiddeck-env" % p,
        ])
    return out


def _cr_env_file():
    override = os.environ.get("SFF_CR_DROIDDECK_ENV", "").strip()
    if override:
        return override
    cands = _cr_env_candidates()
    for cand in cands:
        try:
            if os.path.isfile(cand):
                return cand
        except Exception:
            continue
    return cands[0] if cands else ""


def _cr_read_env_preload():
    path = _cr_env_file()
    try:
        if path and os.path.isfile(path):
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    line = line.strip()
                    if line.startswith("LD_PRELOAD="):
                        return line.split("=", 1)[1]
    except Exception:
        pass
    return ""


def _cr_host_so():
    """droiddeck-env 里要写入的宿主侧 cloud_redirect.so 路径。"""
    prefix = _cr_host_prefix()
    if not prefix:
        raise RuntimeError(
            "无法定位 DroidDeck linuxfs 宿主路径，不能写入 LD_PRELOAD "
            "（可设置 SFF_CR_HOST_PREFIX）")
    return prefix.rstrip("/") + _cr_installed_so()


def _cr_env_update(inject):
    """在 droiddeck-env 的 LD_PRELOAD 中加入/移除 cloud_redirect.so（保留其它项）。"""
    path = _cr_env_file()
    if not path or not os.path.isfile(path):
        raise ValueError("找不到 droiddeck-env：{}".format(path or "(无候选)"))
    with open(path, "r", encoding="utf-8", errors="ignore") as fh:
        raw_lines = [ln.rstrip("\r\n") for ln in fh]
    host_so = _cr_host_so() if inject else ""
    out = []
    found = False
    for line in raw_lines:
        if line.startswith("LD_PRELOAD="):
            found = True
            vals = [v for v in line.split("=", 1)[1].split(":")
                    if v and "cloud_redirect" not in v]
            if inject:
                # 必须插到 LD_PRELOAD 最前面：glibc 对 preload 的构造函数按列表
                # 反序初始化（且符号查找偏向靠后的库）。cloud_redirect.so 的
                # OnLoad 依赖 DroidDeck 的 libddnatv-hook/fopen 钩子已完成初始化，
                # 放在末尾会导致它最先构造，fopen("/proc/...") 被未初始化的钩子
                # 拦下，判断失败、OnLoad 提前返回，同时子进程继续继承本库。
                vals.insert(0, host_so)
            if vals:
                out.append("LD_PRELOAD=" + ":".join(vals))
            continue
        out.append(line)
    if inject and not found:
        out.append("LD_PRELOAD=" + host_so)
    text = "\n".join(out) + "\n"
    _cr_atomic_write(path, text, None)
    return {"envPath": path, "hostSo": host_so}


def _cr_sls_config_path():
    try:
        sls_dir = detect_sls_dir() or ""
    except Exception:
        sls_dir = ""
    return os.path.join(sls_dir, "config.yaml") if sls_dir else ""


def _cr_get_sls_disable_line(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                if re.match(r"^\s*DisableCloud\s*:", line):
                    return line.rstrip("\r\n")
    except Exception:
        pass
    return ""


def _cr_set_sls_disable_line(path, replacement):
    """把 config.yaml 的 DisableCloud 行替换为 replacement（空串 = 删除该行）。"""
    if not path or not os.path.isfile(path):
        raise ValueError("找不到 SLSsteam 配置：{}".format(path or "(空)"))
    with open(path, "r", encoding="utf-8") as fh:
        text = fh.read()
    had_trailing = text.endswith("\n")
    lines = text.splitlines()
    out = []
    found = False
    for line in lines:
        if re.match(r"^\s*DisableCloud\s*:", line):
            found = True
            if replacement:
                out.append(replacement)
            continue
        out.append(line)
    if replacement and not found:
        out.append(replacement)
    new_text = "\n".join(out) + ("\n" if (had_trailing or replacement) else "")
    _cr_atomic_write(path, new_text, None)


def _cr_namespace_appids():
    """已安装且判定为「非 Steam 真拥有」的 AppID（交给 CloudRedirect 接管）。"""
    try:
        steam_root = detect_steam_root()
        sls_dir = detect_sls_dir()
    except Exception:
        steam_root, sls_dir = None, ""
    if not steam_root:
        return []
    if sff_library is None and not _ensure_engine():
        raise RuntimeError("sff_dd 引擎未加载：无法计算 CloudRedirect 接管名单")
    installed = []
    try:
        if sff_library is not None:
            installed = [str(g.get("appid")) for g in
                         (sff_library.list_installed(steam_root, sls_dir) or [])]
    except Exception:
        installed = []
    installed = [a for a in installed if a.isdigit()]
    owned = {}
    try:
        owned = _cloud_owned_map(steam_root, sls_dir, installed)
    except Exception:
        owned = {}
    return [a for a in installed if not bool((owned or {}).get(a, False))]


def _cr_write_namespace_file():
    """写 CloudRedirect 可读的未拥有 AppID 名单，返回数量与列表。"""
    config_dir = _cr_config_dir()
    os.makedirs(config_dir, exist_ok=True)
    names = _cr_namespace_appids()
    ns_lines = ["# SFF Deck 方案 B：CloudRedirect 接管的未拥有 AppID（每行一个）"]
    ns_lines.extend(names)
    ns_path = os.path.join(config_dir, "namespace_apps.txt")
    _cr_atomic_write(ns_path, "\n".join(ns_lines) + "\n", 0o600)
    return {"namespacePath": ns_path, "namespaceCount": len(names),
            "namespaceAppids": names}


def _cr_refresh_namespace_if_enabled():
    """方案 B 配置存在时刷新接管名单（CloudRedirect 运行中也能热加载新增 AppID）。"""
    cfg_path = os.path.join(_cr_config_dir(), "config.json")
    if not os.path.isfile(cfg_path):
        return None
    return _cr_write_namespace_file()


def _cr_refresh_namespace_after_change():
    """安装/卸载后刷新接管名单；未启用或失败时只记日志，不影响主流程。"""
    try:
        info = _cr_refresh_namespace_if_enabled()
        if info:
            decky.logger.info("[CloudRedirect] 已刷新接管名单：%s 个 AppID",
                              info.get("namespaceCount", 0))
        return info
    except Exception as exc:
        decky.logger.info("[CloudRedirect] 刷新接管名单失败：%s", exc)
        return None


def _cr_config_files():
    return ("config.json", "webdav_credentials.json", "namespace_apps.txt")


def _cr_remove_config_files():
    """删除插件写入的 CloudRedirect 配置/凭据/名单；返回错误列表（忽略不存在）。"""
    config_dir = _cr_config_dir()
    errors = []
    for name in _cr_config_files():
        try:
            os.unlink(os.path.join(config_dir, name))
        except FileNotFoundError:
            pass
        except Exception as exc:
            errors.append("删除 {} 失败：{}".format(name, exc))
    return errors


def _cr_so_digest(path):
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""


def _cr_is_enabled_hint():
    """不依赖当前进程环境判断 CloudRedirect 是否处于启用态。"""
    if bool(_cr_load_state().get("enabled")):
        return True
    if os.path.isfile(os.path.join(_cr_config_dir(), "config.json")):
        return True
    try:
        return "cloud_redirect" in _cr_read_env_preload()
    except Exception:
        return False


def _cr_sync_installed_so_if_enabled():
    """升级插件后同步已安装的 cloud_redirect.so（CloudRedirect 已启用时）。

    实际注入的是 ``~/.local/share/CloudRedirect/cloud_redirect.so``，它不会随
    插件目录升级自动更新；这里按内容比较后覆盖，避免旧 .so 继续生效。
    """
    if not _cr_is_enabled_hint():
        return None
    src = _cr_plugin_so()
    if not os.path.isfile(src):
        raise RuntimeError("插件包缺少 third_party/cloud_redirect/cloud_redirect.so"
                           "（请重新安装完整插件 zip）")
    dst = _cr_installed_so()
    if os.path.isfile(dst):
        try:
            if (os.path.getsize(src) == os.path.getsize(dst)
                    and _cr_so_digest(src) == _cr_so_digest(dst)):
                return {"soPath": dst, "soSize": os.path.getsize(dst),
                        "updated": False}
        except OSError:
            pass
    info = _cr_install_so()
    info["updated"] = True
    return info


def _cr_write_cloudredirect_files():
    """写 CloudRedirect config.json / webdav_credentials.json / namespace_apps.txt。"""
    conf = _cloud_conf()
    url = str(conf.get("url") or "").strip()
    if not url:
        raise ValueError("还没有配置 WebDAV 地址：请先在下方「WebDAV 配置」填写并保存")
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("WebDAV 地址必须 http:// 或 https:// 开头")
    config_dir = _cr_config_dir()
    os.makedirs(config_dir, exist_ok=True)
    try:
        os.chmod(config_dir, 0o700)
    except OSError:
        pass
    # 先写名单/凭据，config.json 最后写：它是「已配置」标记，失败时不留下
    # 半启用状态（_cr_refresh_namespace_if_enabled / 页面都看 config.json）。
    ns_info = _cr_write_namespace_file()
    creds = {
        "url": url,
        "username": str(conf.get("username") or ""),
        "password": str(conf.get("password") or ""),
        "auth": "basic",
        "key_prefix": str(conf.get("key_prefix") or "sff-deck"),
        "allow_insecure_http": bool(conf.get("allow_insecure_http", True)),
        "allow_insecure_tls": bool(conf.get("allow_insecure_tls", True)),
        "timeout_sec": 0,
        "extra_headers": [],
    }
    creds_path = os.path.join(config_dir, "webdav_credentials.json")
    _cr_atomic_write(creds_path, json.dumps(creds, ensure_ascii=False, indent=1),
                     0o600)
    cfg = {
        "provider": "webdav",
        "token_paths": {"webdav": creds_path},
        "notifications_enabled": False,
        "stats_sync_enabled": False,
    }
    cfg_path = os.path.join(config_dir, "config.json")
    _cr_atomic_write(cfg_path, json.dumps(cfg, ensure_ascii=False, indent=1),
                     0o600)
    return {"configDir": config_dir, "configPath": cfg_path,
            "credentialsPath": creds_path,
            "namespacePath": ns_info["namespacePath"],
            "namespaceCount": ns_info["namespaceCount"],
            "namespaceAppids": ns_info["namespaceAppids"]}


def _cr_install_so():
    src = _cr_plugin_so()
    if not os.path.isfile(src):
        raise RuntimeError("插件包缺少 third_party/cloud_redirect/cloud_redirect.so"
                           "（请重新安装完整插件 zip）")
    dst = _cr_installed_so()
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".sfftmp"
    shutil.copyfile(src, tmp)
    try:
        os.chmod(tmp, 0o755)
    except OSError:
        pass
    os.replace(tmp, dst)
    return {"soPath": dst, "soSize": os.path.getsize(dst)}


def _cr_enable():
    """启用方案 B：安装 .so + 写配置/凭据/名单 + SLS DisableCloud=no + LD_PRELOAD。"""
    with _CR_LOCK:
        state = _cr_load_state()
        was_enabled = bool(state.get("enabled"))
        # 先校验 SLS 配置路径，避免校验失败时留下 config.json/凭据/名单。
        sls_path = _cr_sls_config_path()
        if not sls_path or not os.path.isfile(sls_path):
            raise ValueError("找不到 SLSsteam config.yaml：{}".format(
                sls_path or "(未知路径)"))
        so_info = _cr_install_so()
        try:
            files_info = _cr_write_cloudredirect_files()
        except Exception:
            if not was_enabled:
                _cr_remove_config_files()
            raise
        rt_dir = decky.DECKY_PLUGIN_RUNTIME_DIR
        os.makedirs(rt_dir, exist_ok=True)
        backup = os.path.join(rt_dir, "cloudredirect_sls_config.bak")
        if not state.get("slsBackupPath"):
            try:
                shutil.copy2(sls_path, backup)
                state["slsBackupPath"] = backup
            except Exception:
                pass
        if "slsDisableLine" not in state:
            state["slsDisableLine"] = _cr_get_sls_disable_line(sls_path)
        old_line = _cr_get_sls_disable_line(sls_path)
        env_done = False
        try:
            _cr_set_sls_disable_line(sls_path, "DisableCloud: no")
            env_info = _cr_env_update(True)
            env_done = True
        except Exception:
            try:
                _cr_set_sls_disable_line(sls_path, old_line)
            except Exception:
                pass
            if env_done:
                try:
                    _cr_env_update(False)
                except Exception:
                    pass
            if not was_enabled:
                _cr_remove_config_files()
            raise
        state["enabled"] = True
        state["enabledAt"] = int(time.time())
        _cr_save_state(state)
        return {"so": so_info, "files": files_info, "env": env_info,
                "slsConfigPath": sls_path}


def _cr_disable():
    """停用方案 B：移除 LD_PRELOAD、恢复 SLS DisableCloud、删除 CloudRedirect 配置。"""
    with _CR_LOCK:
        state = _cr_load_state()
        errors = []
        try:
            _cr_env_update(False)
        except Exception as exc:
            errors.append("移除 LD_PRELOAD 失败：{}".format(exc))
        sls_path = _cr_sls_config_path()
        if sls_path and os.path.isfile(sls_path):
            try:
                prev = state.get("slsDisableLine", "")
                _cr_set_sls_disable_line(sls_path, prev)
            except Exception as exc:
                errors.append("恢复 SLS 配置失败：{}".format(exc))
        errors.extend(_cr_remove_config_files())
        state["enabled"] = False
        state.pop("slsDisableLine", None)
        state["disabledAt"] = int(time.time())
        _cr_save_state(state)
        if errors:
            raise RuntimeError("；".join(errors))
        return {"envPath": _cr_env_file(), "slsConfigPath": sls_path}


def _cr_sync_webdav_if_enabled():
    """B 启用状态时，把方案 A 页保存的 WebDAV 配置同步给 CloudRedirect。"""
    try:
        cfg_path = os.path.join(_cr_config_dir(), "config.json")
        if not os.path.isfile(cfg_path):
            return None
        with open(cfg_path, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        if str((cfg or {}).get("provider") or "").lower() not in ("webdav", "dav"):
            return None
        return _cr_write_cloudredirect_files()
    except Exception:
        return None


def _cloudredirect_status(home=None, env=None):
    """CloudRedirect（方案 B）是否已配置注入；插件状态展示/测试用。"""
    reasons = []
    env = dict(env if env is not None else os.environ)
    home_dir = home or env.get("HOME") or os.path.expanduser("~")
    xdg = env.get("XDG_CONFIG_HOME") or os.path.join(home_dir, ".config")
    config_path = os.path.join(xdg, "CloudRedirect", "config.json")
    provider = ""
    if os.path.isfile(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                provider = str(data.get("provider") or "").strip()
        except Exception:
            provider = ""
        if provider and provider.lower() != "local":
            reasons.append("CloudRedirect 已配置 provider={}".format(provider))
        elif provider.lower() == "local":
            reasons.append("CloudRedirect 当前为 provider=local（仅本地/未启用远端）")
    if "cloud_redirect" in env.get("LD_PRELOAD", ""):
        reasons.append("LD_PRELOAD 包含 cloud_redirect.so")
    enabled = any(("provider=" in r and "local" not in r) or "LD_PRELOAD" in r
                  for r in reasons)
    return {
        "enabled": bool(enabled),
        "reasons": reasons,
        "config_path": config_path,
        "provider": provider,
    }


def _cr_status_extra():
    """CloudRedirect 状态 + 插件侧诊断字段（云存档页面展示用）。"""
    base = {}
    try:
        base = dict(_cloudredirect_status() or {})
    except Exception:
        base = {}
    config_dir = _cr_config_dir()
    cfg_path = os.path.join(config_dir, "config.json")
    provider = ""
    try:
        if os.path.isfile(cfg_path):
            with open(cfg_path, "r", encoding="utf-8") as fh:
                cfg = json.load(fh)
            if isinstance(cfg, dict):
                provider = str(cfg.get("provider") or "").strip()
    except Exception:
        provider = ""
    env_path = _cr_env_file()
    preload = _cr_read_env_preload()
    env_injected = "cloud_redirect" in preload
    so_path = _cr_installed_so()
    so_exists = os.path.isfile(so_path)
    ns_path = os.path.join(config_dir, "namespace_apps.txt")
    ns_count = 0
    try:
        if os.path.isfile(ns_path):
            with open(ns_path, "r", encoding="utf-8") as fh:
                ns_count = sum(1 for ln in fh
                               if ln.strip() and not ln.lstrip().startswith("#"))
    except Exception:
        ns_count = 0
    sls_line = _cr_get_sls_disable_line(_cr_sls_config_path())
    sls_value = sls_line.split(":", 1)[1].split("#", 1)[0].strip().lower() if ":" in sls_line else ""
    try:
        webdav_ready = bool(str(_cloud_conf().get("url") or "").strip())
    except Exception:
        webdav_ready = False
    base.update({
        "pluginManaged": bool(provider) or env_injected,
        "provider": provider or str(base.get("provider") or ""),
        "configPath": cfg_path,
        "configDir": config_dir,
        "envPath": env_path,
        "envInjected": bool(env_injected),
        "soInstalled": bool(so_exists),
        "soSize": os.path.getsize(so_path) if so_exists else 0,
        "namespaceCount": ns_count,
        "slsDisableCloud": sls_value,
        "webdavReady": bool(webdav_ready),
        "hostPrefix": _cr_host_prefix(),
    })
    base["enabled"] = bool(
        env_injected or (provider and provider.lower() not in ("local", "none")))
    return base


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


def _steam_owned_state(pinned_depots, app_depots, cloud_enabled=False):
    """判断游戏是否 Steam 真拥有/应跳过 CloudRedirect 接管（D 授权复用）。

    口径（已确认）：ACF 的 depot **任意一个**命中 SLSsteam ManifestIds，即视为
    sff_dd 安装的「假装拥有」→ False（与 library.pinned 展示用的「全部 depot
    都锁定」不同，拥有判定按任意命中）；真拥有但云开关关闭仍不接管；
    没有 depot 信息且未开云 → 不接管。
    """
    depot_ids = set(str(d) for d in (app_depots or {}).keys())
    pinned = set(str(d) for d in (pinned_depots or ()))
    if depot_ids & pinned:
        return False
    if not depot_ids:
        return bool(cloud_enabled)
    return True


def _current_steam_account(steam_root):
    """当前登录的 Steam 账号（userdata 下的账号目录名）；判断不出返回空串。

    顺序：config/loginusers.vdf 里 MostRecent=1 的 SteamID64（减去 76561197960265728
    得到账号 ID）→ userdata 里 config/localconfig.vdf 最近修改的账号。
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
    """``{appid: bool}``；True = 视作 Steam 真拥有（官方云接管 → 方案 B 不接管）。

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
            out[appid] = bool(_steam_owned_state(
                pinned, depots, cloud_enabled=cloud_on))
        else:
            # 读不到 ManifestIds（SLS 配置缺失/路径不对）→ 退回只看云开关，
            # 否则「没锁」会把整张表误判成 Steam 真拥有而全部禁用
            out[appid] = bool(cloud_on)
    return out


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
    # 0.1.59：public_only 游戏即使已有 gid，缺 AppTokens 时也再取一次 lua 补 token
    need_token = (gap == "depots" and not
                  (((overrides or {}).get("tokens") or {}).get(str(appid))))
    need_lua = ((gap == "depots"
                 and (not ((overrides or {}).get("gids") or {}) or need_token))
                or gap == "keys")
    if need_lua:
        try:
            got = lua_sources.fetch_lua(appid, require_gid=(gap == "depots"))
            if got:
                got_tokens = got.get("tokens") or {}
                _added, _updated, _saved = merge_user_keys(
                    got["keys"], appid, got["gids"], tokens=got_tokens)
                if got.get("gids"):
                    job.log("[lua] 自动获取 lua（来源 {}）：depot {} / gid {}".format(
                        got["source"], ", ".join(sorted(got["gids"])),
                        ", ".join(got["gids"].values())))
                else:
                    job.log("[lua] 自动获取 lua（来源 {}）：depot {}（补 key）".format(
                        got["source"], ", ".join(sorted(got.get("keys") or {}))))
                if got_tokens:
                    job.log("[lua] 自动获取 lua 的 AppTokens：{}".format(
                        ", ".join(sorted(got_tokens))))
                decky.logger.info(
                    "[安装 %s] 自动 lua：source=%s keys=%d gids=%s tokens=%d saved=%s",
                    appid, got["source"], len(got.get("keys") or {}),
                    got["gids"], len(got_tokens), _saved)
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
    _cr_refresh_namespace_after_change()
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
    _cr_refresh_namespace_after_change()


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
_TICKET_EXIT_POLL_SECONDS = 15
_TICKET_WATCHER_STOP = threading.Event()
_TICKET_WATCHER_THREAD = None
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
            account = str(_current_steam_account(root) or "").strip()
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


def _ticket_owned_appids(steam_root, sls_dir, appids):
    """返回 appids 中 Steam 真拥有的集合（D 授权导入/自动票据都应跳过）。"""
    ids = [str(a) for a in (appids or []) if str(a).isdigit()]
    if not ids:
        return set()
    try:
        owned = _cloud_owned_map(steam_root, sls_dir, ids)
    except Exception:
        owned = {}
    return {a for a in ids if bool((owned or {}).get(a, False))}


def _ticket_is_owned(appid, steam_root=None, sls_dir=None):
    appid = str(appid or "").strip()
    if not appid.isdigit():
        return False
    root = steam_root if steam_root is not None else detect_steam_root()
    sls = sls_dir if sls_dir is not None else detect_sls_dir()
    return appid in _ticket_owned_appids(root, sls, [appid])


def _ticket_installed_names_cached():
    """退出事件监听用的已装游戏名缓存（60 秒 TTL，过滤 Steam 真拥有游戏）。"""
    global _TICKET_INSTALLED_NAMES, _TICKET_INSTALLED_AT
    now = time.time()
    if _TICKET_INSTALLED_NAMES and (now - _TICKET_INSTALLED_AT) < _TICKET_INSTALLED_TTL:
        return dict(_TICKET_INSTALLED_NAMES)
    if now - _TICKET_INSTALLED_AT < _TICKET_INSTALLED_TTL and _TICKET_INSTALLED_AT:
        return dict(_TICKET_INSTALLED_NAMES)
    root = detect_steam_root()
    sls_dir = detect_sls_dir()
    names = _ticket_scan_installed(root, sls_dir)
    owned = _ticket_owned_appids(root, sls_dir, list(names.keys()))
    names = {a: n for a, n in names.items() if a not in owned}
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
    installed_all = _ticket_scan_installed(steam_root, sls_dir)
    state = ticket_store.load_state(base)
    records = ticket_store.load_records(base)
    backups = ticket_store.list_backups(base)
    candidates = set(installed_all.keys())
    owned = _ticket_owned_appids(steam_root, sls_dir, list(candidates))
    extra_candidates = set()
    try:
        extra_candidates.update(ticket_store.cache_appids(sls_dir) or [])
    except Exception:
        pass
    for item in backups:
        aid = str(item.get("appId") or "")
        if aid.isdigit():
            extra_candidates.add(aid)
    for rec in records:
        aid = str(rec.get("appId") or "")
        if aid.isdigit():
            extra_candidates.add(aid)
    extra_candidates -= candidates
    if extra_candidates:
        owned |= _ticket_owned_appids(
            steam_root, sls_dir, sorted(extra_candidates))
    installed = {a: n for a, n in installed_all.items() if a not in owned}
    _TICKET_INSTALLED_NAMES = dict(installed)
    _TICKET_INSTALLED_AT = time.time()
    records = [r for r in records
               if str(r.get("appId") or "").strip() not in owned]
    backups = [b for b in backups
               if str(b.get("appId") or "").strip() not in owned]
    last_by = {}
    for rec in records:
        appid = str(rec.get("appId") or "").strip()
        if appid and appid not in last_by:
            last_by[appid] = rec
    installed_ids = set(installed.keys())
    extras = []
    try:
        for appid in ticket_store.cache_appids(sls_dir):
            if appid not in owned and appid not in installed_ids and appid not in extras:
                extras.append(appid)
    except Exception:
        pass
    for item in backups:
        appid = str(item.get("appId") or "")
        if (item.get("kind") == "snapshot" and appid.isdigit()
                and appid not in owned and appid not in installed_ids
                and appid not in extras):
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
    root = detect_steam_root()
    installed_all = _ticket_scan_installed(root, sls_dir)
    ids = set(installed_all.keys())
    try:
        ids.update(ticket_store.cache_appids(sls_dir) or [])
    except Exception:
        pass
    owned = _ticket_owned_appids(root, sls_dir, sorted(ids))
    names = {a: n for a, n in installed_all.items() if a not in owned}
    try:
        changed = ticket_store.auto_capture(
            sls_dir, base, names=names, exclude_appids=sorted(owned))
        if changed:
            decky.logger.info("[D加密授权] 自动捕获票据快照：%s",
                              ", ".join(changed))
    except Exception as exc:
        decky.logger.info("[D加密授权] 自动捕获失败：%s", exc)
    try:
        result = ticket_store.auto_restore(
            sls_dir, base, list(names.keys()), names=names,
            exclude_appids=sorted(owned))
        for item in result.get("restored") or []:
            decky.logger.info("[D加密授权] 已自动恢复缓存票据：%s",
                              item.get("appId"))
        for item in result.get("errors") or []:
            decky.logger.info("[D加密授权] 自动恢复失败 %s：%s",
                              item.get("appId"), item.get("message"))
    except Exception as exc:
        decky.logger.info("[D加密授权] 自动恢复检查失败：%s", exc)


_GAME_PROCESS_REMOVED_RE = re.compile(
    r"Game process removed\s*:\s*AppID\s*(\d+)", re.I)


def _ticket_extract_exit_appids(text):
    """从 console_log 文本里提取游戏退出事件（Game process removed）的 AppID。"""
    out = []
    seen = set()
    for m in _GAME_PROCESS_REMOVED_RE.finditer(str(text or "")):
        appid = m.group(1)
        if appid not in seen:
            seen.add(appid)
            out.append(appid)
    return out


def _ticket_process_app_exit(appid):
    """游戏退出后只处理该 AppID：缓存有变化就更新快照；缓存缺失则用快照恢复。"""
    appid = str(appid or "").strip()
    if not appid.isdigit():
        return
    if not _ensure_engine() or ticket_store is None or ticket_auth is None:
        return
    base = _ticket_base_dir()
    try:
        if not bool(ticket_store.load_state(base).get("autoRestore", False)):
            return
    except Exception:
        return
    sls_dir = detect_sls_dir()
    if _ticket_is_owned(appid, detect_steam_root(), sls_dir):
        decky.logger.info("[D加密授权] 跳过 Steam 已拥有游戏：%s", appid)
        return
    names = _ticket_installed_names_cached()
    name = names.get(appid, "")
    try:
        changed = ticket_store.auto_capture_app(sls_dir, base, appid, name)
        if changed:
            decky.logger.info("[D加密授权] 自动更新票据快照：%s", changed)
    except Exception as exc:
        decky.logger.info("[D加密授权] 自动捕获失败 %s：%s", appid, exc)
    try:
        result = ticket_store.auto_restore(
            sls_dir, base, [appid], names={appid: name})
        for item in result.get("restored") or []:
            decky.logger.info("[D加密授权] 已自动恢复缓存票据：%s",
                              item.get("appId"))
        for item in result.get("errors") or []:
            decky.logger.info("[D加密授权] 自动恢复失败 %s：%s",
                              item.get("appId"), item.get("message"))
    except Exception as exc:
        decky.logger.info("[D加密授权] 自动恢复启动失败：%s", exc)


def _ticket_console_log_path():
    root = detect_steam_root()
    if not root:
        return ""
    return os.path.join(str(root), "logs", "console_log.txt")


def _ticket_watch_console_log(stop_event, run_initial=False):
    """轻量监听 Steam console_log：每 15 秒只 stat 一次，有变化才处理退出事件。"""
    if run_initial:
        try:
            _ticket_auto_tick()
        except Exception as exc:
            decky.logger.info("[D加密授权] 启动兜底同步异常：%s", exc)
    path = ""
    offset = None
    pending = ""
    while not stop_event.is_set():
        try:
            new_path = _ticket_console_log_path()
            if new_path != path:
                path = new_path
                offset = None
                pending = ""
            if path and os.path.isfile(path):
                try:
                    size = os.path.getsize(path)
                except OSError:
                    size = -1
                if size >= 0:
                    if offset is None:
                        offset = size
                        pending = ""
                    elif size < offset:
                        offset = 0
                        pending = ""
                    if size > offset:
                        with open(path, "rb") as fh:
                            fh.seek(offset)
                            chunk = fh.read(min(size - offset, 512 * 1024))
                        offset += len(chunk)
                        chunk_text = pending + chunk.decode("utf-8", "ignore")
                        cut = chunk_text.rfind("\n")
                        if cut >= 0:
                            complete = chunk_text[:cut + 1]
                            pending = chunk_text[cut + 1:]
                            for appid in _ticket_extract_exit_appids(complete):
                                _ticket_process_app_exit(appid)
                        else:
                            pending = chunk_text[-65536:]
        except Exception as exc:
            decky.logger.info("[D加密授权] 退出事件监听异常：%s", exc)
        if stop_event.wait(_TICKET_EXIT_POLL_SECONDS):
            break


def _start_ticket_watcher(run_initial=True):
    global _TICKET_WATCHER_THREAD, _TICKET_WATCHER_STOP
    if (_TICKET_WATCHER_THREAD is not None
            and _TICKET_WATCHER_THREAD.is_alive()
            and not _TICKET_WATCHER_STOP.is_set()):
        return
    _TICKET_WATCHER_STOP = threading.Event()
    stop_event = _TICKET_WATCHER_STOP
    _TICKET_WATCHER_THREAD = threading.Thread(
        target=_ticket_watch_console_log, args=(stop_event, bool(run_initial)),
        name="sff-ticket-watcher", daemon=True)
    _TICKET_WATCHER_THREAD.start()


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
        # 必须先触发引擎惰性加载，下面 CloudRedirect 刷新接管名单需要
        # sff_library 扫已装库；否则会在启动瞬间把 namespace_apps.txt 写成空名单
        if not _ensure_engine():
            decky.logger.error("sff_dd 引擎加载失败：%s", _ENGINE_ERROR)
        else:
            decky.logger.info("SFF Deck backend started（引擎已加载）")
        # 升级后同步 CloudRedirect 已安装 .so（仅启用时），并刷新接管名单
        try:
            so_sync = _cr_sync_installed_so_if_enabled()
            if so_sync and so_sync.get("updated"):
                decky.logger.info("[CloudRedirect] 已同步安装新版 cloud_redirect.so：%s",
                                  so_sync.get("soPath"))
            ns_info = _cr_refresh_namespace_if_enabled()
            if ns_info:
                decky.logger.info("[CloudRedirect] 启动刷新接管名单：%s 个 AppID",
                                  ns_info.get("namespaceCount", 0))
        except Exception:
            decky.logger.exception("startup cloudredirect sync failed")
        # D加密授权：自动模式默认关闭；开启后启动兜底同步 + 监听游戏退出事件
        try:
            if _ensure_engine() and ticket_store is not None:
                auto_on = bool(
                    ticket_store.load_state(_ticket_base_dir()).get(
                        "autoRestore", False))
                if auto_on:
                    _start_ticket_watcher()
                    decky.logger.info(
                        "D加密授权 自动模式已开启（启动兜底 + 退出事件监听，%s 秒轮询日志）",
                        _TICKET_EXIT_POLL_SECONDS)
                else:
                    decky.logger.info("D加密授权 自动模式默认关闭（票据监听未启动）")
        except Exception:
            decky.logger.exception("start ticket watcher failed")

    async def _unload(self):
        _TICKET_WATCHER_STOP.set()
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
            tokens_map = {str(k): str(v)
                          for k, v in (parsed.get("tokens") or {}).items()
                          if str(k).isdigit() and str(v).isdigit()}
            added, updated, saved = await asyncio.to_thread(
                merge_user_keys, parsed["keys"], target, parent_gids, None,
                pins_map, dlc_ids, sources_map, tokens=tokens_map)
            if not saved:
                return {"ok": False, "message": "用户 key 库保存失败"}
            # 0.1.59：导入 lua 时若 SLS config.yaml 存在，立即写 AppTokens
            # （已装好的 public_only 游戏不用重装，重启 Steam 即可生效）
            app_tokens_written = []
            if tokens_map:
                try:
                    from sff_dd import sls_config as _sls_config
                    sls_dir = detect_sls_dir()
                    if sls_dir and os.path.isfile(
                            os.path.join(sls_dir, "config.yaml")):
                        _tok_changed, _tok_written = _sls_config.add_app_tokens(
                            sls_dir, tokens_map)
                        app_tokens_written = list(_tok_written)
                        if _tok_written:
                            decky.logger.info(
                                "lua 导入：AppTokens 已写入 %s",
                                ", ".join(_tok_written))
                except Exception as _exc:
                    decky.logger.warning("lua 导入写 AppTokens 失败：%s", _exc)
            decky.logger.info(
                "lua 导入：appid=%s 新增 key=%d 更新=%d gid=%d（父 %d / DLC %d 个）"
                " token=%d 本地 manifest 命中 %d / 将固定 %d",
                target, added, updated, len(parsed["gids"]),
                len(parent_gids), len(dlc_ids), len(tokens_map),
                len(local_manifests.get("matched") or []),
                len(local_manifests.get("wouldPin") or []))
            return _json_safe({
                "ok": True,
                "appid": target,
                "addedKeys": added,
                "updatedKeys": updated,
                "gidsCount": len(parsed["gids"]),
                "tokensCount": len(parsed["tokens"]),
                "appTokensWritten": app_tokens_written,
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

    # ---------------- 云存档：方案 B（CloudRedirect） ----------------

    async def get_cloud_sync(self) -> dict:
        """云存档页：WebDAV 配置 + CloudRedirect 状态。"""
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR}
        try:
            try:
                await asyncio.to_thread(_cr_refresh_namespace_if_enabled)
            except Exception:
                decky.logger.exception("refresh cloudredirect namespace failed")
            conf = _cloud_conf()
            url = str(conf.get("url") or "").strip()
            return {
                "ok": True,
                "configured": bool(url),
                "config": {
                    "url": url,
                    "username": str(conf.get("username") or ""),
                    "password": str(conf.get("password") or ""),
                    "key_prefix": str(conf.get("key_prefix") or "sff-deck"),
                    "allow_insecure_http": bool(conf.get("allow_insecure_http", True)),
                    "allow_insecure_tls": bool(conf.get("allow_insecure_tls", True)),
                },
                "cloudredirect": _cr_status_extra(),
            }
        except Exception as exc:
            decky.logger.exception("get_cloud_sync failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def set_cloud_sync_config(self, url: str = "", username: str = "",
                                    password: str = "", key_prefix: str = "sff-deck",
                                    allow_insecure_http: bool = True,
                                    allow_insecure_tls: bool = True) -> dict:
        """保存方案 B 的 WebDAV 配置到 settings.json 的 ``cloud`` 字段。"""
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
            try:
                _cr_sync_webdav_if_enabled()
            except Exception:
                decky.logger.exception("sync cloudredirect webdav failed")
            return {"ok": True, "config": conf}
        except Exception as exc:
            decky.logger.exception("set_cloud_sync_config failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def test_cloud_sync(self) -> dict:
        """用已保存的 WebDAV 配置做 OPTIONS 连通性/认证检查。"""
        try:
            conf = _cloud_conf()
            status, message = await asyncio.to_thread(_webdav_test_connection, conf)
            return {"ok": 200 <= int(status) < 400, "status": int(status),
                    "message": message}
        except ValueError as exc:
            return {"ok": False, "code": "not_configured", "message": str(exc)}
        except Exception as exc:
            decky.logger.exception("test_cloud_sync failed")
            return {"ok": False, "code": "webdav_error", "message": str(exc)}

    async def enable_cloudredirect(self) -> dict:
        """启用方案 B（CloudRedirect 注入）：写配置/凭据/名单 + LD_PRELOAD + SLS DisableCloud=no。"""
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR}
        try:
            info = await asyncio.to_thread(_cr_enable)
            return _json_safe({
                "ok": True,
                "code": "ok",
                "message": ("方案 B（CloudRedirect）已启用：WebDAV 配置与接管列表已写入，"
                            "droiddeck-env 已注入 cloud_redirect.so，SLSsteam DisableCloud=no。"
                            "请完全退出并重启 Steam 会话后生效。"),
                "cloudredirect": _cr_status_extra(),
                "detail": info,
            })
        except ValueError as exc:
            return {"ok": False, "code": "not_ready", "message": str(exc)}
        except Exception as exc:
            decky.logger.exception("enable_cloudredirect failed")
            return {"ok": False, "code": "internal", "message": str(exc)}

    async def disable_cloudredirect(self) -> dict:
        """停用方案 B：移除 LD_PRELOAD、恢复 SLS 配置并删除 CloudRedirect 配置。"""
        if not _ensure_engine():
            return {"ok": False, "code": "engine_missing",
                    "message": _ENGINE_ERROR}
        try:
            info = await asyncio.to_thread(_cr_disable)
            return _json_safe({
                "ok": True,
                "code": "ok",
                "message": ("方案 B（CloudRedirect）已停用：droiddeck-env 注入已移除、"
                            "SLSsteam 配置已恢复；请完全退出并重启 Steam 会话后生效。"),
                "cloudredirect": _cr_status_extra(),
                "detail": info,
            })
        except Exception as exc:
            decky.logger.exception("disable_cloudredirect failed")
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
                sls_dir = detect_sls_dir()
                if _ticket_is_owned(str(ticket.app_id), steam_root, sls_dir):
                    raise ticket_store.TicketStoreError(
                        "该游戏当前 Steam 账号已拥有，无需 D 加密授权",
                        "steam_owned")
                game_name = (str(name or "").strip()
                             or _ticket_game_name(str(ticket.app_id), steam_root))
                identity_info = _ticket_current_identity(steam_root)
                result = ticket_store.apply_ticket(
                    ticket, sls_dir, _ticket_base_dir(),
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
                if _ticket_is_owned(normalized):
                    raise ticket_store.TicketStoreError(
                        "该游戏当前 Steam 账号已拥有，无需 D 加密授权",
                        "steam_owned")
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
                if _ticket_is_owned(normalized):
                    raise ticket_store.TicketStoreError(
                        "该游戏当前 Steam 账号已拥有，无需 D 加密授权",
                        "steam_owned")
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
            target_app = str(app_id or "").strip()
            items = await asyncio.to_thread(
                ticket_store.list_backups, _ticket_base_dir(),
                target_app or None)
            ids = sorted({str(it.get("appId") or "").strip()
                          for it in items} - {""})
            if ids:
                owned = await asyncio.to_thread(
                    _ticket_owned_appids, detect_steam_root(),
                    detect_sls_dir(), ids)
                items = [it for it in items
                         if str(it.get("appId") or "").strip() not in owned]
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
                base = _ticket_base_dir()
                target = None
                try:
                    for item in ticket_store.list_backups(base):
                        if str(item.get("id") or "") == str(backup_id or ""):
                            target = item
                            break
                except Exception:
                    target = None
                if target is not None:
                    appid = str(target.get("appId") or "")
                    if appid and _ticket_is_owned(appid):
                        raise ticket_store.TicketStoreError(
                            "该游戏当前 Steam 账号已拥有，无需 D 加密授权",
                            "steam_owned")
                result = ticket_store.restore_backup(
                    base, detect_sls_dir(),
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
                _start_ticket_watcher()
            else:
                _TICKET_WATCHER_STOP.set()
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
