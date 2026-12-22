# -*- coding: utf-8 -*-
"""manifest 字节获取（多源回退）。

链路（2026-12-19 实测）：

  1. 本地已有 ``<depot>_<gid>.manifest``（stage 缓存 / Steam 三处 depotcache）；
  2. GitHub raw 镜像仓库（直接存放 ``<depot>_<gid>.manifest``，**免请求码**）；
  3. ``gmrc.wudrm.com`` 取请求码 → CDN 下载（原唯一来源）；
  4. 其它请求码镜像（0.1.36 起支持 ``{depot}`` 占位符：``20770407.xyz``
     实测可用；``manifest.steam.run`` / ``manifest.opensteamtool.com`` 常挂兜底）。

每个源拿到的字节都要过 :func:`manifest.validate` + ``verify_identity``，
不合法的直接丢，换下一个源；全部失败才抛 RuntimeError（带每个源的原因）。
"""

import os
import tempfile
from pathlib import Path

from . import cdn, manifest, manifest_ids

__all__ = [
    "GITHUB_REPOS",
    "MANIFEST_MIRRORS",
    "DEPOTCACHE_RELATIVE",
    "validate_manifest_bytes",
    "local_candidates",
    "fetch_manifest_bytes",
]

# 上游 SFF-main 的 .manifest 镜像仓库（raw.githubusercontent.com/<repo>/main/<depot>_<gid>.manifest）
GITHUB_REPOS = (
    "qwe213312/k25FCdfEOoEJ42S6",
    "mejikuhibiniu1/k25FCdfEOoEJ42S6",
    "Sainan/k25FCdfEOoEJ42S6",
)

# 请求码镜像（gid → 纯数字请求码）；模板里可用 {depot} / {gid}，排 gmrc 之后。
# 20770407（depot+gid）0.1.36 实测可用；后两个常挂（500/403），仅兜底。
MANIFEST_MIRRORS = (
    ("20770407", "https://20770407.xyz/manifest/{depot}/{gid}"),
    ("manifest.steam.run", "https://manifest.steam.run/api/manifest/{gid}"),
    ("manifest.opensteamtool.com", "https://manifest.opensteamtool.com/{gid}"),
)

# Steam 三处 depotcache（互相独立，见 deep_clean.py 说明）
DEPOTCACHE_RELATIVE = (
    ("depotcache",),
    ("config", "depotcache"),
    ("steamapps", "depotcache"),
)

# GitHub 在移动网络可能慢：单仓库超时给 15 秒，超时立刻换下一个
GITHUB_TIMEOUT = 15
MIRROR_TIMEOUT = 12


def validate_manifest_bytes(data, depot_id, gid):
    """校验 manifest 字节，返回 ``(meta, mappings)``；不合法抛 ValueError。"""
    if not data:
        raise ValueError("数据为空")
    fd, tmp = tempfile.mkstemp(prefix="sff-manifest-", suffix=".manifest")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        meta, mappings = manifest.validate(tmp)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    problems = manifest.verify_identity(meta, depot_id, gid)
    if problems:
        raise ValueError("; ".join(problems))
    return meta, mappings


def local_candidates(depot_id, gid, dirs):
    """按给定目录顺序列出本地已存在的 ``<depot>_<gid>.manifest``。"""
    name = "{}_{}.manifest".format(depot_id, gid)
    seen = set()
    for d in dirs or []:
        if not d:
            continue
        path = Path(d) / name
        if path in seen:
            continue
        seen.add(path)
        if path.is_file():
            yield path


def fetch_manifest_bytes(depot_id, gid, local_dirs=None, progress=None):
    """按 本地 → GitHub raw → gmrc → 其他镜像 的顺序获取 manifest 字节。

    :return: ``(data, source)``，``source`` 形如 ``local:<path>`` /
        ``github:<repo>`` / ``gmrc`` / ``manifest.steam.run``。
    :raises RuntimeError: 所有源都失败（消息里列出每个源的失败原因）。
    """
    depot_id = str(depot_id)
    gid = str(gid)
    tries = []

    def emit(msg):
        if progress is not None:
            try:
                progress(msg)
            except Exception:
                pass

    # 1) 本地已有文件（stage 缓存 / Steam depotcache）
    for path in local_candidates(depot_id, gid, local_dirs):
        try:
            data = path.read_bytes()
            validate_manifest_bytes(data, depot_id, gid)
            emit("[manifest] 本地命中：{}".format(path))
            return data, "local:{}".format(path)
        except Exception as exc:
            tries.append("本地 {} 无效：{}".format(path, exc))

    # 2) GitHub raw 镜像（直接 .manifest 文件，无需请求码）
    for repo in GITHUB_REPOS:
        url = "https://raw.githubusercontent.com/{}/main/{}_{}.manifest".format(
            repo, depot_id, gid)
        try:
            data = cdn.get(url, timeout=GITHUB_TIMEOUT, headers=cdn.BROWSER_UA)
            validate_manifest_bytes(data, depot_id, gid)
            emit("[manifest] GitHub 镜像命中：{}".format(repo))
            return data, "github:" + repo
        except Exception as exc:
            tries.append("github {}：{}".format(repo, exc))

    # 3) gmrc 请求码 → CDN（原唯一来源）
    try:
        code = manifest_ids.request_code(gid)
        data = cdn.fetch_manifest(depot_id, gid, code)
        validate_manifest_bytes(data, depot_id, gid)
        emit("[manifest] gmrc 请求码 + CDN 命中")
        return data, "gmrc"
    except Exception as exc:
        tries.append("gmrc：{}".format(exc))

    # 4) 其他请求码镜像（20770407 可用；余下常挂兜底）
    for label, template in MANIFEST_MIRRORS:
        try:
            url = template.format(depot=depot_id, gid=gid)
            raw = cdn.get(url, timeout=MIRROR_TIMEOUT,
                          headers=cdn.BROWSER_UA)
            code = raw.decode("utf-8", "ignore").strip()
            if not code.isdigit():
                raise ValueError("返回不是数字请求码：{!r}".format(code[:40]))
            data = cdn.fetch_manifest(depot_id, gid, code)
            validate_manifest_bytes(data, depot_id, gid)
            emit("[manifest] {} 命中".format(label))
            return data, label
        except Exception as exc:
            tries.append("{}：{}".format(label, exc))

    raise RuntimeError(
        "manifest 获取失败（depot={} gid={}），已尝试：\n  {}".format(
            depot_id, gid, "\n  ".join(tries)))
