# -*- coding: utf-8 -*-
"""总入口（Phase 7）：appid → AppInfo → manifest → chunk → 落盘。

验收（docs/半移植方案.md Phase 7）：``python3 -m sff_dd.pipeline --appid <id>``
能完成全流程。

默认 **只下载 + 规划**，不写 Steam 目录；加 ``--apply`` 才真正落盘。
"""

import argparse
import json
import re
import shutil
import sys
from pathlib import Path

from . import (appinfo, cdn, chunk_dl, depotkeys, installer, lua_parse,
               manifest, manifest_ids, manifest_sources)

__all__ = ["prepare_stage", "download_all", "run", "main", "format_event"]


def _emit(progress, event):
    if progress is None:
        return
    try:
        progress(event)
    except Exception:
        pass


def format_event(event):
    """把进度事件格式化为一行文本（CLI 与 GUI 共用）。"""
    if isinstance(event, str):
        return event

    kind = event.get("type")
    if kind == "host":
        return "[CDN] 使用节点：{}".format(event.get("host"))
    if kind == "start":
        return "[下载] depot {}: 文件 {} / chunk {} / 字节 {}".format(
            event.get("depot"), event.get("files"),
            event.get("chunks"), event.get("bytes"))
    if kind == "verified":
        return "[续传] 已存在校验通过 {}，仍需下载 {}".format(
            event.get("present"), event.get("remaining"))
    if kind == "chunk_ok":
        return "  [{}/{}] {} ({}) 累计 {:.1f} MB".format(
            event.get("done"), event.get("total"), event.get("rel"),
            event.get("mode"), (event.get("bytes") or 0) / 1048576.0)
    if kind == "chunk_fail":
        return "  [失败] {} @{}: {}".format(
            event.get("rel"), event.get("done"), event.get("reason"))
    if kind == "done":
        return "[完成] depot {}: ok={} fail={} 本次 {:.1f} MB".format(
            event.get("depot"), event.get("ok"), event.get("fail"),
            (event.get("bytes") or 0) / 1048576.0)
    return str(event)


def _print_event(event):
    """CLI 用的进度输出（chunk_ok 做抽稀，避免刷屏）。"""
    if isinstance(event, dict) and event.get("type") == "chunk_ok":
        done, total = event.get("done"), event.get("total")
        if not (done == total or done % 50 == 0):
            return
    print(format_event(event), flush=True)


# ---------------------------------------------------------------------------
# 阶段函数
# ---------------------------------------------------------------------------
def _sanitize_installdir(name):
    """把名字净化为可用的 Steam installdir（字母数字、空格、下划线、连字符）。"""
    cleaned = re.sub(r"[^A-Za-z0-9 _-]+", "_", str(name or "")).strip(" _-")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:64]


def prepare_stage(appid, stage_dir, progress=None, steam_root=None,
                  lua_overrides=None, installdir_fallback=None,
                  extra_manifest_dirs=None):
    """查询 AppInfo、规划 depot、下载 manifest、写 depots.json。

    :param lua_overrides: 可选，来自 lua 脚本的覆盖：
        ``{"keys": {depot_id: key}, "gids": {depot_id: gid},
        "tokens": {appid: access_token}}``。
        * ``keys`` 覆盖内置 key 池（新游缺 key 靠它）；
        * ``tokens`` 会写入 ``depots.json``，安装时落到 SLS 的
          ``AppTokens``（``public_only`` 游戏取完整启动配置用）；
        * ``gids`` 对 AppInfo 规划里已有的 depot 覆盖 gid（固定版本）。
        * **0.1.35 起**：AppInfo 的 ``depots`` 为空（Valve 只给 ``public_only``，
          如 2786680）时，用 ``gids`` 的 depot_id/gid **构造** depot 计划兜底
          （没有 gid 无法定版本，所以仅有 ``keys`` 不够）。
        * AppInfo 有 depots 时，不在本 app AppInfo 里的 depot（例如 DLC 的
          depot）**不并入** —— Steam 认为它们不属于本 app（hasdepotsindlc），
          写进父游戏 ACF 会被移除并触发「Update Required」；DLC 应按 DLC
          AppID 单独安装。
    :param steam_root: 可选，用于在 Steam 三处 depotcache 里复用
        已存在的 ``<depot>_<gid>.manifest``（免联网）。
    :param installdir_fallback: AppInfo 缺 ``installdir``（DLC 常见）时的
        回退目录名；缺省用 name 净化后的字符串或 ``app_<appid>``。
    :param extra_manifest_dirs: 可选，额外的本地 manifest 查找目录
        （例如 lua 所在目录 / zip 物化目录），排在 stage 之后、
        Steam depotcache 之前；命中的仍要过 manifest 校验。

    返回 ``plan`` 字典；``plan["depots"]`` 每项补充了
    ``manifest`` / ``key`` / ``size_on_disk``。
    """
    stage_dir = Path(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)
    overrides = lua_overrides or {}
    override_keys = {str(k): str(v)
                     for k, v in (overrides.get("keys") or {}).items() if v}
    override_gids = {str(k): str(v)
                     for k, v in (overrides.get("gids") or {}).items() if v}
    override_tokens = {str(k): str(v)
                       for k, v in (overrides.get("tokens") or {}).items()
                       if str(k).isdigit() and str(v).isdigit()}

    _emit(progress, "查询 AppInfo：{}".format(appid))
    app = appinfo.fetch_info(appid)
    plan = appinfo.plan_depots(appid, app)
    for warning in plan["warnings"]:
        _emit(progress, "[警告] " + warning)

    if not (plan.get("installdir") or "").strip():
        fallback = (installdir_fallback
                    or _sanitize_installdir(plan.get("name") or "")
                    or "app_{}".format(appid))
        plan["installdir"] = fallback
        _emit(progress, "[警告] AppInfo 缺 installdir，改用目录名：{}".format(fallback))

    depots = plan["depots"]
    # 0.1.35：AppInfo 只有 public_only（depots 为空）时，允许用 lua 的 gid 兜底
    # 构造 depot 计划（社区 lua 的 addappid(depot,key) + setManifestid(depot,gid)）。
    # 光有 key 定不了版本，所以只有 override_gids 非空才兜底。
    needs_stats_schema = bool(app.get("public_only"))
    if not depots and override_gids:
        needs_stats_schema = True
        for depot_id, gid in override_gids.items():
            depots[depot_id] = {
                "gid": gid,
                "branch": "public",
                "os": "",
                "size": None,
            }
        _emit(progress, "[lua] AppInfo 无 depots，使用 lua 提供的 {} 个 depot（{}）".format(
            len(override_gids), ", ".join(sorted(override_gids))))
    # 说明：AppInfo 有 depots 时，不把 lua 里「不在本 app AppInfo」的 depot 补进 plan。
    # 那些是 DLC/其它 app 的 depot（hasdepotsindlc），混进父游戏 ACF 会被
    # Steam 移除（config changed : removed depots ...）并置 Update Required。
    for depot_id in override_gids:
        if depot_id not in depots and depot_id not in (plan.get("shared") or {}):
            _emit(progress, "[lua] depot {} 不属于 app {} 的 AppInfo，忽略（"
                            "DLC 请按 DLC AppID 单独安装）".format(depot_id, appid))

    if not depots:
        if override_keys:
            raise RuntimeError(
                "没有可下载的 windows depot：AppInfo 只有 public_only，"
                "且 lua 只有 depot key、缺 gid（setManifestid）")
        raise RuntimeError("没有可下载的 windows depot（检查 AppInfo / oslist）")

    try:
        keys = depotkeys.get_keys(list(depots.keys()))
    except FileNotFoundError as exc:
        _emit(progress, "[警告] depot key 池不可用：{}".format(exc))
        keys = {}
    # lua 提供的 key 覆盖内置 key 池（新游没有 key 就靠这条）
    for depot_id, key in override_keys.items():
        if depot_id in depots:
            keys[depot_id] = key
            _emit(progress, "[lua] depot {} 使用 lua 提供的 key".format(depot_id))

    # 本地 manifest 复用来源：stage 缓存 + 调用方给的额外目录 + Steam 三处 depotcache
    local_dirs = [stage_dir]
    for extra in (extra_manifest_dirs or ()):
        if extra:
            local_dirs.append(Path(extra))
    if steam_root:
        sr = Path(steam_root)
        local_dirs.extend(sr.joinpath(*parts)
                          for parts in manifest_sources.DEPOTCACHE_RELATIVE)

    for depot_id, info in depots.items():
        gid = override_gids.get(depot_id) or info["gid"]
        if depot_id in override_gids and override_gids[depot_id] != info["gid"]:
            _emit(progress, "[lua] depot {} 版本固定为 gid={}（AppInfo 是 {}）".format(
                depot_id, gid, info["gid"]))
        info["gid"] = gid
        _emit(progress, "depot {}: gid={} 获取 manifest".format(depot_id, gid))
        data, source = manifest_sources.fetch_manifest_bytes(
            depot_id, gid, local_dirs=local_dirs, progress=progress)
        fname = "{}_{}.manifest".format(depot_id, gid)
        path = stage_dir / fname
        path.write_bytes(data)

        # 完整校验：缺 signature/结尾 magic 的 manifest 会被 Steam 判 corrupt
        meta, _mappings = manifest.validate(path)
        problems = manifest.verify_identity(meta, depot_id, gid)
        if problems:
            raise RuntimeError("manifest 校验失败：{}（文件 {}）".format(
                "; ".join(problems), fname))

        info["manifest"] = fname
        info["key"] = keys.get(depot_id, "")
        info["size_on_disk"] = int(
            meta.get(manifest.META_CB_DISK_ORIGINAL) or 0)
        _emit(progress, "  manifest {} 字节（来源 {}），安装后 {} 字节，key {}".format(
            len(data), source, info["size_on_disk"],
            "有" if info["key"] else "缺失"))

    plan["tokens"] = override_tokens
    plan["needs_stats_schema"] = needs_stats_schema
    if needs_stats_schema:
        _emit(progress, "[stats] AppInfo 公开信息不完整（public_only），"
                        "安装时补齐最小 stats schema")
    _dedup_contained_depots(plan, stage_dir, progress)
    write_depots_json(plan, stage_dir)
    return plan


def _dedup_contained_depots(plan, stage_dir, progress=None):
    """包含关系去重：depot X 的文件集合 ⊇ depot Y 时丢弃 Y（INSIDE 案例）。

    背景（2026-12-16 实测）：INSIDE 有两个 windows depot（304431/304432），
    config 完全相同无法从 AppInfo 区分；下载两个后 304432 完全覆盖 304431
    （923 个文件全重叠），多浪费 2.16 GB。文件清单在 manifest 里现成——
    解密文件名后对比集合，完全包含者去小留大。
    条件：两个 depot 都有 key（文件名解密需要）。没 key 时跳过去重
    （宁可多下不可错删）。
    """
    depots = plan["depots"]
    if len(depots) < 2:
        return
    from . import chunk_dl as _chunk_dl

    # 先判 key：只要有 depot 缺 key 就无法做包含关系比较，直接返回。
    # 老实现是边解密边判断——先把上一个 depot 的几千个文件名全解完
    # （无 pycryptodome 时每名 2 次 openssl，Hades 4673 个名字实测 ~235 秒）
    # 才在缺 key 的 depot 处放弃，纯白烧。
    missing = [d for d, i in depots.items() if not (i.get("key") or "")]
    if missing:
        _emit(progress, "[去重] 缺 key 的 depot: {}，跳过包含关系去重".format(
            ", ".join(missing)))
        return

    lists = {}
    for depot_id, info in depots.items():
        key_hex = info.get("key") or ""
        try:
            # decrypt_names 带磁盘缓存，dedup 与 download_depot 共用同一份
            mf = Path(stage_dir) / info["manifest"]
            names = set()
            for name in _chunk_dl.decrypt_names(mf, key_hex):
                if name:
                    names.add(name.replace("\\", "/"))
            lists[depot_id] = names
        except Exception as exc:
            _emit(progress, "[去重] depot {} 清单解析失败：{}，跳过去重".format(
                depot_id, exc))
            return

    ids = sorted(lists)
    drop = set()
    for i, a in enumerate(ids):
        if a in drop:
            continue
        for b in ids[i + 1:]:
            if b in drop:
                continue
            la, lb = lists[a], lists[b]
            if not la or not lb:
                continue
            if la >= lb and len(la) >= len(lb):
                drop.add(b)
                _emit(progress, "[去重] depot {} 的文件完全包含 depot {}，"
                               "跳过后者（省 {:.1f} MB）".format(
                                   a, b, (depots[b].get("size_on_disk") or 0) / 1048576.0))
            elif lb >= la and len(lb) >= len(la):
                drop.add(a)
                _emit(progress, "[去重] depot {} 的文件完全包含 depot {}，"
                               "跳过后者（省 {:.1f} MB）".format(
                                   b, a, (depots[a].get("size_on_disk") or 0) / 1048576.0))
                break
    for d in drop:
        plan["depots"].pop(d, None)


def write_depots_json(plan, stage_dir):
    meta = {
        "appid": plan["appid"],
        "name": plan["name"],
        "installdir": plan["installdir"],
        "buildid": plan["buildid"],
        "depots": plan["depots"],
        "shared": plan["shared"],
        "tokens": plan.get("tokens") or {},
        "needs_stats_schema": bool(plan.get("needs_stats_schema")),
    }
    path = Path(stage_dir) / "depots.json"
    path.write_text(json.dumps(meta, indent=2, ensure_ascii=False),
                    encoding="utf-8")
    return path


def _depot_locale_rank(rels):
    """depot 的地区/语言优先级（数值越小越优先）。

    0.1.51（用户确认）：简中 → 繁中 → 英文/US → 看不出：
      * 0 = 简体中文（GSDK_CN / schinese / simplified）
      * 1 = 繁体中文（GSDK_TW/HK / tchinese / traditional）
      * 2 = 国际版（GSDK_I18N / international）
      * 3 = 美版英文（GSDK_US / english）
      * 4 = 看不出（同 rank 按「后者胜」）
    AppInfo 的 depot config 为空时只能靠内容目录/文件名标记。
    """
    text = " ".join(str(r) for r in rels).lower()
    if ("gsdk_cn" in text or "schinese" in text or "simplified" in text
            or "/chinese" in text):
        return 0
    if ("gsdk_tw" in text or "gsdk_hk" in text or "tchinese" in text
            or "traditional" in text):
        return 1
    if "gsdk_i18n" in text or "international" in text:
        return 2
    if "gsdk_us" in text or "/english" in text:
        return 3
    return 4


def choose_owners(depots_rels):
    """给每个 rel 选「最终归属」的 depot（0.1.51）。

    ``depots_rels`` = ``[(depot_id, set_of_rel), ...]``（按安装/ACF 顺序）。
    同一 rel 出现在多个 depot（同名冲突）时：地区优先级高的胜出（CN 优先，
    其次 I18N/US/EN）；优先级相同按「后者胜」（与落盘顺序一致）。
    返回 ``{rel: depot_id}``。
    """
    winner = {}
    for idx, (depot_id, rels) in enumerate(depots_rels or ()):
        # -rank：数值越大越优先（CN rank0 → 0 > US rank2 → -2）；同 rank 取后者
        base = (-_depot_locale_rank(rels), idx)
        for rel in rels or ():
            cur = winner.get(rel)
            if cur is None or base >= cur[0]:
                winner[rel] = (base, depot_id)
    return {rel: item[1] for rel, item in winner.items()}


def _manifest_rels(manifest_path, key_hex):
    """该 manifest 的文件相对路径集合（0.1.50 合并映射用）；读不了返回 None。"""
    try:
        from . import verify as _verify
        _plan, sizes = _verify._plan_for(manifest_path, key_hex)
        return set(sizes)
    except Exception:
        return None


def download_all(plan, stage_dir, out_dir, workers=8,
                 verify_existing=True, limit=None, progress=None):
    """逐 depot 下载并组装到 out_dir，返回 ``{depot_id: result}``。

    缺 depot key 的 depot 记为 ``{"skipped": ...}`` 并跳过，**不再当成
    致命错误**（与 docs/半移植方案.md §3.4 的约定一致；M0 老脚本也是
    只告警不中止）。

    0.1.50：按 depot 顺序（sorted）**合并文件映射**（同名文件以后面的 depot
    为准，与落盘顺序一致）。被后面 depot 覆盖的同名文件不再由前面的 depot
    下载 —— 既省流量（Mistfall Hunter 两套发行版 41GB 同名 pak 只下一份），
    队列页的总量/进度也不再虚高一倍（以前 43.7+43.5=87GB）。
    """
    stage_dir = Path(stage_dir)
    results = {}
    rels_by_depot = {}
    usable = [d for d in sorted(plan["depots"])
              if (plan["depots"][d].get("key") or "")]
    for depot_id in usable:
        info = plan["depots"][depot_id]
        rels = _manifest_rels(stage_dir / info["manifest"], info.get("key") or "")
        if rels is None:
            rels_by_depot = {}          # 任一 depot 读不了 → 退回不合并（宁可多下）
            break
        rels_by_depot[depot_id] = rels
    owner = choose_owners([(d, rels_by_depot.get(d) or set())
                           for d in usable])

    for depot_id in sorted(plan["depots"]):
        info = plan["depots"][depot_id]
        key = info.get("key") or ""
        if not key:
            results[depot_id] = {"skipped": "缺 depot key，跳过该 depot"}
            _emit(progress, "[警告] depot {} 缺 key，跳过（不阻塞其它 depot）".format(
                depot_id))
            continue
        only = None
        if rels_by_depot:
            only = {rel for rel in (rels_by_depot.get(depot_id) or ())
                    if owner.get(rel) == depot_id}
            shadowed = len(rels_by_depot.get(depot_id) or ()) - len(only)
            if shadowed:
                _emit(progress,
                      "[合并] depot {}: {} 个同名文件由后面的 depot 提供，跳过".format(
                          depot_id, shadowed))
        results[depot_id] = chunk_dl.download_depot(
            stage_dir / info["manifest"], key, out_dir, depot_id=depot_id,
            workers=workers, verify_existing=verify_existing, limit=limit,
            progress=progress, only_rels=only)
    return results


def _drop_skipped_depots(plan, stage_dir, skipped):
    """把缺 key 被跳过的 depot 从 plan 剔除并重写 depots.json。

    不剔除的话 installer 会把它们写进 ACF 的 InstalledDepots、SLS 的
    ManifestIds、depotcache —— Steam 以为这些 depot 装着（gid 对得上）
    但文件缺着，一「验证完整性」就 Missing decryption key。
    返回实际剔除的 depot 列表。
    """
    removed = []
    for depot_id in skipped or []:
        if depot_id in plan.get("depots", {}):
            plan["depots"].pop(depot_id, None)
            removed.append(depot_id)
    if removed:
        try:
            write_depots_json(plan, stage_dir)
        except OSError:
            pass
    return removed


def run(appid, work_dir, steam_root=None, sls_dir=None, lib_index=None,
        workers=8, download_only=False, apply=False, force=False,
        verify_existing=True, limit=None, progress=None, keep_cache=False,
        lua_overrides=None, installdir_fallback=None,
        extra_manifest_dirs=None):
    """完整流水线。

    :param lua_overrides: 来自 lua 的覆盖（key / gid），透传给 prepare_stage。
    :param installdir_fallback: AppInfo 缺 installdir 时的回退目录名（DLC 常见）。
    :param extra_manifest_dirs: 额外的本地 manifest 查找目录（lua 同目录 /
        zip 内条目物化目录），透传给 prepare_stage。
    :param keep_cache: 落盘成功后是否保留 ``<work>/<appid>``。
        默认 **False**——装好的游戏不需要那份「整份游戏副本」，留着只是白占
        一个游戏体积的磁盘（实测三款游戏合计约 2.7 GB）。需要之后「换库重装 /
        强制覆盖落盘」时传 True。
    :return: ``{"plan", "download", "install"}``（``install`` 在 download_only 时为 None）
    """
    work_dir = Path(work_dir)
    stage_dir = work_dir / "stage"
    out_dir = work_dir / "out"

    _emit(progress, "== 1/4 查询 AppInfo 与下载 manifest ==")
    # 提前选节点：prepare 阶段的 fetch_manifest 立刻就要用（以前是第一个
    # download_depot 里才选，manifest 恒走 HOSTS 第一位 alibaba）。
    try:
        host = cdn.pick_fastest_host()
        if host:
            _emit(progress, "[CDN] 准备阶段先选节点：{}".format(host))
    except Exception:
        pass
    plan = prepare_stage(appid, stage_dir, progress=progress,
                         steam_root=steam_root, lua_overrides=lua_overrides,
                         installdir_fallback=installdir_fallback,
                         extra_manifest_dirs=extra_manifest_dirs)

    _emit(progress, "== 2/4 下载 chunk ==")
    results = download_all(plan, stage_dir, out_dir, workers=workers,
                           verify_existing=verify_existing, limit=limit,
                           progress=progress)

    failed = [d for d, r in results.items()
              if r.get("error") or r.get("fail")]
    skipped = [d for d, r in results.items() if r.get("skipped")]
    if skipped:
        _emit(progress, "[警告] 以下 depot 缺 key 已跳过，安装后该部分内容缺失："
                        + ", ".join(skipped))
        _drop_skipped_depots(plan, stage_dir, skipped)
        # 0.1.39：全部 depot 都因缺 key 被跳过 → 下载阶段什么都没下，
        # 继续落盘只会得到「找不到源目录 out」这种误导性报错
        if not (plan.get("depots") or {}):
            message = (
                "所有 depot 缺 depot key：{}\n"
                "key 池里没有这些 key，无法下载。可尝试：设置页「刷新 key 池」"
                " / 手动导入该游戏的 lua / 等社区收录".format(
                    ", ".join(sorted(skipped))))
            _emit(progress, "[错误] " + message)
            raise RuntimeError(message)
    if failed:
        parts = []
        for depot_id in failed:
            result = results[depot_id]
            if result.get("error"):
                parts.append("depot {}: {}".format(depot_id, result["error"]))
            else:
                samples = "; ".join((result.get("errors") or [])[:5])
                parts.append("depot {}: 失败 {}/{} {}".format(
                    depot_id, result.get("fail"), result.get("total"), samples))
        message = ("下载未完成，已中止落盘（避免 Steam 提示更新）：\n"
                   + "\n".join(parts))
        if skipped:
            message += "\n（另有缺 key 被跳过的 depot：" + ", ".join(skipped) + "）"
        _emit(progress, "[错误] " + message)
        raise RuntimeError(message)

    if download_only:
        _emit(progress, "== 仅下载模式，输出：{} ==".format(out_dir))
        return {"plan": plan, "download": results, "install": None}

    _emit(progress, "== 3/4 落盘 ==")
    report = installer.install(
        stage_dir / "depots.json", out_dir, steam_root=steam_root,
        sls_dir=sls_dir, lib_index=lib_index, manifests_dir=stage_dir,
        force=force, dry_run=not apply,
        progress=lambda msg: _emit(progress, msg))

    # 落盘成功：默认删掉下载暂存（<work>/<appid>），否则磁盘上会多留一整份游戏。
    if apply and not keep_cache:
        freed = _clean_work(work_dir)
        if freed:
            _emit(progress, "[清理] 已删除下载暂存（释放 {:.1f} MB）".format(
                freed / 1048576.0))
        else:
            _emit(progress, "[清理] 下载暂存删除失败，可稍后用「清理缓存」")
    elif not apply:
        _emit(progress, "[提示] 预演模式保留下载暂存：{}".format(out_dir))

    _emit(progress, "== 4/4 结束 ==")
    return {"plan": plan, "download": results, "install": report}


def _clean_work(work_dir):
    """删除 ``<work>/<appid>`` 并返回释放字节数；删除失败返回 0。"""
    path = Path(work_dir)
    if not path.is_dir():
        return 0
    freed = installer.dir_size(path)
    try:
        shutil.rmtree(str(path))
    except OSError:
        return 0
    return freed


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m sff_dd.pipeline",
        description="DroidDeck 游戏获取流水线：appid → AppInfo → manifest → chunk → 落盘")
    parser.add_argument("--appid", default="",
                        help="Steam AppID（给了 --lua 时可省略，自动从 lua 识别）")
    parser.add_argument("--lua", default=None,
                        help="论坛/工具分发的 lua 文件：提取 depot key 与固定 gid")
    parser.add_argument("--work-dir", default=None,
                        help="工作目录（stage/out），默认 ./sff-dd-work/<appid>")
    parser.add_argument("--steam", default=None, help="Steam 根目录")
    parser.add_argument("--sls", default=None, help="SLS 配置目录")
    parser.add_argument("--lib-index", default=None, help="目标库索引（多库时）")
    parser.add_argument("--workers", type=int, default=8, help="下载并发数")
    parser.add_argument("--cdn", default=None,
                        help="指定 CDN 节点（逗号分隔；默认自动测速）")
    parser.add_argument("--download-only", action="store_true",
                        help="只下载，不落盘")
    parser.add_argument("--apply", action="store_true",
                        help="真正写入 Steam 目录（默认只规划）")
    parser.add_argument("--force", action="store_true",
                        help="目标目录非空时允许继续")
    parser.add_argument("--no-verify", action="store_true",
                        help="跳过续传的 chunk 校验")
    parser.add_argument("--limit", type=int, default=None,
                        help="只下载前 N 个 chunk（测试用）")
    parser.add_argument("--keep-cache", action="store_true",
                        help="落盘成功后保留下载暂存（换库重装 / 覆盖落盘时用）")
    args = parser.parse_args(argv)

    if args.cdn:
        cdn.set_preferred_hosts([h for h in args.cdn.split(",") if h.strip()])

    appid = (args.appid or "").strip()
    lua_overrides = None
    if args.lua:
        lua_path = Path(args.lua)
        parsed = lua_parse.parse_lua(
            lua_path.read_text(encoding="utf-8", errors="ignore"),
            filename=lua_path.name)
        lua_overrides = {"keys": parsed["keys"], "gids": parsed["gids"],
                         "tokens": parsed.get("tokens") or {}}
        if not appid:
            appid = parsed.get("appid") or ""
        print("[lua] {}：depot key {} 个，固定 gid {} 个，token {} 个，主 appid {}".format(
            lua_path.name, len(parsed["keys"]), len(parsed["gids"]),
            len(parsed.get("tokens") or {}), appid or "未识别"), flush=True)
    if not appid:
        parser.error("需要 --appid（或在 --lua 文件里能识别出 appid）")

    work_dir = (Path(args.work_dir) if args.work_dir
                else Path.cwd() / "sff-dd-work" / str(appid))

    outcome = run(
        appid, work_dir, steam_root=args.steam, sls_dir=args.sls,
        lib_index=args.lib_index, workers=max(1, args.workers),
        download_only=args.download_only, apply=args.apply, force=args.force,
        verify_existing=not args.no_verify, limit=args.limit,
        keep_cache=args.keep_cache, progress=_print_event,
        lua_overrides=lua_overrides)

    report = outcome.get("install")
    if report is not None:
        print("", flush=True)
        for line in report.describe():
            print(line, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
