# -*- coding: utf-8 -*-
"""已装游戏「验证文件完整性」+ 自动修复（Steam 同款语义）。

事实源（与安装时一致，绝不用 steamcmd 的最新 gid）：
  1. ACF 的 ``InstalledDepots``（``depot_id -> gid``）—— 磁盘文件就是按它组装的；
  2. Steam 三处 depotcache 里的 ``<depot>_<gid>.manifest``。

流程：
  * 每个 depot：解析 manifest → 解密文件名 → 用 :func:`chunk_dl.chunk_present`
    逐 chunk 对比 ``<游戏目录>/<rel>`` 的对应区间（文件缺失 / 内容不符都算坏块）；
  * ``repair=True``（默认）时，把坏块重新从 CDN 取下（解密 / 解压 + ``write_at``）
    写回原位置 —— 这就是 Steam「验证完整性」顺手修复的行为。

只做「读 → 校验 → 补」：不动 ACF / depotcache / 下载缓存。
"""

import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import chunk_dl, depotkeys, library, manifest as manifest_mod, manifest_sources

__all__ = ["find_manifest", "verify_depot", "verify_game"]

# sampling 上限：报告里最多列这么多个坏块路径（避免把日志撑爆）
_MAX_SAMPLES = 20

# 每多少个 chunk 回报一次进度（也是「暂停/取消」在 verify 阶段的检查点）
_PROGRESS_EVERY = 500


def _manifest_dirs(steam_root):
    """Steam 三处 depotcache 目录（与 manifest_sources.DEPOTCACHE_RELATIVE 一致）。"""
    root = Path(steam_root)
    return [root.joinpath(*parts) for parts in manifest_sources.DEPOTCACHE_RELATIVE]


def find_manifest(steam_root, depot_id, gid, extra_dirs=()):
    """找 ``<depot>_<gid>.manifest``（先 extra_dirs，再 Steam 三处 depotcache）。"""
    name = "{}_{}.manifest".format(depot_id, gid)
    for d in list(extra_dirs or ()) + _manifest_dirs(steam_root):
        try:
            p = Path(d) / name
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def _plan_for(manifest_path, key_hex):
    """解析 manifest + 解密文件名 → ``(plan, sizes)``。

    plan = ``[(chunk, rel), ...]``；sizes = ``{rel: file_size}``（修复时用来预分配）。
    """
    meta, mappings = manifest_mod.load(manifest_path)
    names = chunk_dl.decrypt_names(manifest_path, key_hex,
                                   meta=meta, mappings=mappings)
    plan = []
    sizes = {}
    for idx, m in enumerate(mappings):
        if m["flags"] & 0x40:
            continue
        name = names[idx] if idx < len(names) else (m.get("filename") or "")
        rel = chunk_dl.safe_relpath(name)
        if not rel:
            continue
        sizes[rel] = int(m.get("size") or 0)
        for ch in m["chunks"]:
            plan.append((ch, rel))
    return plan, sizes


def verify_depot(manifest_path, key_hex, depot_id, game_dir, repair=True,
                 workers=8, progress=None, only_rels=None):
    """校验一个 depot（并可选修复）。返回 ``{checked, bad, repaired, failed, samples}``。

    :param key_hex: 该 depot 的 64 位 hex key（要解密文件名 + 修复时解密 chunk）
    :param game_dir: 游戏安装目录（``steamapps/common/<installdir>``）
    :param only_rels: 可选，只校验这些相对路径（0.1.50 合并映射：被后面 depot
        覆盖的同名文件归后面的 depot 校验，避免两个 depot 互相判坏）。
    """
    out = Path(game_dir)
    if len(key_hex or "") != 64:
        raise ValueError("depot {} 的 key 缺失或长度异常，无法校验".format(depot_id))
    key = bytes.fromhex(key_hex)

    def emit(msg):
        if progress is not None:
            try:
                progress(msg)
            except Exception:
                pass

    plan, sizes = _plan_for(manifest_path, key_hex)
    if only_rels is not None:
        keep = set(str(r) for r in only_rels)
        plan = [(ch, rel) for ch, rel in plan if rel in keep]
        sizes = {rel: sz for rel, sz in sizes.items() if rel in keep}
    # 0.1.50：修复前先把「比本 depot 期望大」的文件截断 —— 同名文件被另一个
    # depot 覆盖时，_ensure_size 旧实现只扩不缩会留下前版尾字节（UE 报
    # "Pak chunk signature check failed!"）。只截大不截小：偏小由 chunk 检查补。
    if repair:
        for rel, sz in sizes.items():
            target = out / rel
            try:
                if target.is_file() and target.stat().st_size > sz:
                    chunk_dl._ensure_size(target, sz)
            except OSError:
                pass
    total = len(plan)
    total_bytes = sum(int(ch.get("cb_original") or 0) for ch, _rel in plan)
    # 先告诉上层「总量」，队列页进度条立刻有底（bytesDone/bytesTotal）
    emit({"type": "verify_start", "depot": depot_id, "files": len(sizes),
          "chunks": total, "bytes": 0, "bytes_total": total_bytes})
    emit("  校验 {} 个文件 / {} 个 chunk …".format(len(sizes), total))

    bad = []
    done_bytes = 0
    pool = ThreadPoolExecutor(max_workers=max(4, workers * 2))
    try:
        futures = {
            pool.submit(chunk_dl.chunk_present, out / rel,
                        ch.get("offset", 0), ch.get("cb_original", 0),
                        ch["sha"]): (ch, rel)
            for ch, rel in plan
        }
        for n, fut in enumerate(as_completed(futures), 1):
            ch, _rel = futures[fut]
            done_bytes += int(ch.get("cb_original") or 0)
            try:
                ok = fut.result()
            except Exception:
                ok = False
            if not ok:
                bad.append(futures[fut])
            if n % _PROGRESS_EVERY == 0 or n == total:
                # 结构化进度（字节 + chunk 计数）；sink 据此推进度条，同时
                # 检查 cancelled → 暂停/取消能在校验阶段生效。
                emit({"type": "verify_progress", "depot": depot_id,
                      "done": n, "total": total, "bad": len(bad),
                      "bytes": done_bytes, "bytes_total": total_bytes})
    finally:
        # 暂停/取消：不等剩余 future 立刻返回（with 块会 wait=True 卡死）
        chunk_dl._shutdown_pool(pool)

    samples = [rel for _ch, rel in bad[:_MAX_SAMPLES]]
    repaired = 0
    failed = 0
    if repair and bad:
        emit("  发现 {} 个坏块/缺失，开始修复 …".format(len(bad)))
        # 写之前先保证目标文件存在且长度对（缺失的文件要新建）
        for rel in sorted({r for _c, r in bad}):
            target = out / rel
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
            chunk_dl._ensure_size(target, sizes.get(rel, 0))

        errors = []
        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            futures = {
                pool.submit(chunk_dl._process_one, (ch, rel), key, depot_id, out):
                    (ch, rel)
                for ch, rel in bad
            }
            for n, fut in enumerate(as_completed(futures), 1):
                try:
                    fut.result()
                    repaired += 1
                except Exception as exc:  # noqa: BLE001
                    failed += 1
                    if len(errors) < 10:
                        errors.append("{}: {}".format(futures[fut][1], exc))
                if n % 100 == 0 or n == len(bad):
                    emit("  修复进度 {}/{}（成功 {} 失败 {}）".format(
                        n, len(bad), repaired, failed))
        finally:
            chunk_dl._shutdown_pool(pool)
        for line in errors:
            emit("  [修复失败] " + line)

    return {"checked": total, "files": len(sizes), "bad": len(bad),
            "repaired": repaired, "failed": failed, "samples": samples,
            "bytes_total": total_bytes}


def verify_game(appid, steam_root, repair=True, workers=8, progress=None):
    """校验一个已安装游戏（其 ACF 里的全部 ``InstalledDepots``）+ 修复。

    0.1.50：按 depot 顺序（sorted）**合并文件映射**（同名文件以后面的 depot
    为准，与安装落盘顺序一致）；每个 depot 只校验/修复「最终归属它」的文件 ——
    否则 CN/US 两套发行 depot 的同名 pak 会互相判坏、每轮修复重下几十 GB。

    :return: 汇总报告 ``{appid, game_dir, checked, bad, repaired, failed,
             depots: [...], seconds}``
    :raises RuntimeError: 找不到游戏目录 / ACF 没有 InstalledDepots
    """
    appid = str(appid)
    steam_root = Path(steam_root)

    def emit(msg):
        if progress is not None:
            try:
                progress(msg)
            except Exception:
                pass

    info = library.describe(appid, steam_root)
    game_dir = info.get("game_dir")
    if not game_dir or not Path(game_dir).is_dir():
        raise RuntimeError("找不到游戏目录（ACF 未安装 / installdir 缺失 / 目录被删）")
    depots = library.list_acf_depots(steam_root, appid)
    if not depots:
        raise RuntimeError("ACF 里没有 InstalledDepots（未安装或 ACF 损坏）")

    try:
        keys = depotkeys.get_keys(list(depots.keys()))
    except Exception as exc:  # noqa: BLE001
        emit("[警告] depot key 池不可用：{}".format(exc))
        keys = {}

    report = {
        "appid": appid, "game_dir": str(game_dir), "depots": [],
        "checked": 0, "bad": 0, "repaired": 0, "failed": 0,
    }
    t0 = time.time()

    # 0.1.50：先收集每个 depot 的 manifest 与文件集合，再按 depot 顺序合并映射
    entries = []
    for depot_id, gid in sorted(depots.items()):
        manifest_path = find_manifest(steam_root, depot_id, gid)
        if manifest_path is None:
            emit("[警告] depot {} gid {} 找不到 manifest（跳过）".format(
                depot_id, gid))
            report["depots"].append({"depot": depot_id, "gid": gid,
                                     "error": "manifest missing"})
            continue
        key_hex = str(keys.get(str(depot_id)) or "")
        if len(key_hex) != 64:
            emit("[警告] depot {} 缺 depot key（跳过）".format(depot_id))
            report["depots"].append({"depot": depot_id, "gid": gid,
                                     "error": "key missing"})
            continue
        try:
            _plan, sizes = _plan_for(manifest_path, key_hex)
        except Exception as exc:  # noqa: BLE001
            emit("[警告] depot {} 读 manifest 失败（跳过）：{}".format(
                depot_id, exc))
            report["depots"].append({"depot": depot_id, "gid": gid,
                                     "error": str(exc)})
            continue
        entries.append({"depot": depot_id, "gid": gid,
                        "manifest": manifest_path, "key": key_hex,
                        "rels": set(sizes)})

    # 0.1.51：归属规则与安装一致（CN 优先，其次 I18N/US/EN；同优先级后者胜）
    from . import pipeline as _pipeline
    winner = _pipeline.choose_owners([(e["depot"], e["rels"]) for e in entries])

    base_bytes = 0          # 已完成 depot 的字节数（跨 depot 累加，进度条不倒退）
    for ent in entries:
        depot_id = ent["depot"]
        gid = ent["gid"]
        only = {rel for rel in ent["rels"] if winner.get(rel) == depot_id}
        if not only:
            emit("== depot {} (gid {}) == 全部文件被后面的 depot 覆盖，跳过".format(
                depot_id, gid))
            report["depots"].append({"depot": depot_id, "gid": gid,
                                     "checked": 0, "bad": 0, "repaired": 0,
                                     "failed": 0, "skipped": "shadowed"})
            continue
        emit("== depot {} (gid {}) ==".format(depot_id, gid))

        def dep_progress(ev, _base=base_bytes):
            """把单 depot 的字节进度换算成任务级（加已完成 depot 的 base）。"""
            if isinstance(ev, dict) and ev.get("type") in (
                    "verify_start", "verify_progress"):
                ev = dict(ev)
                ev["bytes"] = _base + int(ev.get("bytes") or 0)
                ev["bytes_total"] = _base + int(ev.get("bytes_total") or 0)
            emit(ev)

        r = verify_depot(ent["manifest"], ent["key"], depot_id, game_dir,
                         repair=repair, workers=workers, progress=dep_progress,
                         only_rels=only)
        base_bytes += int(r.get("bytes_total") or 0)
        r["depot"] = depot_id
        r["gid"] = gid
        report["depots"].append(r)
        for k in ("checked", "bad", "repaired", "failed"):
            report[k] += int(r.get(k) or 0)

    report["seconds"] = round(time.time() - t0, 1)
    return report
