# -*- coding: utf-8 -*-
"""下载缓存（``~/.sff-dd-work``）的统计与清理。

背景
----
:func:`sff_dd.pipeline.run` 把解密后的完整游戏写在
``<work>/<appid>/out/``，再由 installer 复制进 Steam 库；
**安装完成后 ``out/`` 不会自动删除**，因此磁盘上会同时存在两份游戏：

    Steam 库内一份  +  ``~/.sff-dd-work/<appid>/out`` 一份

实测三款游戏合计冗余约 2.7 GB（Celeste 1.1 GB + Slay the Spire 0.4 GB
+ Vampire Survivors 1.19 GB）。

本模块只做两件事：

  * :func:`scan`  —— 列出每个 appid 的占用（``stage`` = 清单，``out`` = 完整副本）
  * :func:`clean` —— 删除 ``stage`` / ``out``，**不碰 Steam 任何文件**

设计取舍：安装成功后**不自动删** ``out``——多库重装 / 强制覆盖落盘时直接
复用 ``out`` 比重新下载快得多。什么时候删交给用户（GUI 按钮或 ``--clean-work``）。
"""

import os
import shutil
import stat
from pathlib import Path

__all__ = [
    "default_work_dir",
    "WorkEntry",
    "scan",
    "total_bytes",
    "clean",
    "clean_all",
]


def default_work_dir():
    """工作目录（与 GUI / pipeline 一致）。"""
    return Path.home() / ".sff-dd-work"


def _dir_size(path):
    """递归统计目录字节数（只在用户主动点按钮时执行一次）。"""
    total = 0
    for root, _dirs, files in os.walk(str(path)):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def _rmtree(path):
    """删除目录树；Windows 只读文件先改权限再重试。"""
    def _onerror(func, target, exc_info):  # noqa: ANN001
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            raise

    shutil.rmtree(str(path), onerror=_onerror)


class WorkEntry:
    """单个 appid 的缓存占用。"""

    def __init__(self, appid, path, stage_bytes, out_bytes):
        self.appid = str(appid)
        self.path = Path(path)
        self.stage_bytes = int(stage_bytes)
        self.out_bytes = int(out_bytes)

    @property
    def total(self):
        return self.stage_bytes + self.out_bytes

    @property
    def has_out(self):
        return (self.path / "out").is_dir()

    def describe(self):
        return ("{}: 合计 {:.1f} MB（清单 {:.1f} MB，游戏副本 {:.1f} MB）"
                .format(self.appid, self.total / 1048576.0,
                        self.stage_bytes / 1048576.0,
                        self.out_bytes / 1048576.0))


def scan(work_dir=None):
    """扫描工作目录，返回 :class:`WorkEntry` 列表（按 appid 排序）。"""
    root = Path(work_dir) if work_dir is not None else default_work_dir()
    entries = []
    if not root.is_dir():
        return entries
    for child in sorted(root.iterdir(), key=lambda p: p.name):
        if not child.is_dir() or not child.name.isdigit():
            continue
        stage = child / "stage"
        out = child / "out"
        entries.append(WorkEntry(
            child.name, child,
            _dir_size(stage) if stage.is_dir() else 0,
            _dir_size(out) if out.is_dir() else 0))
    return entries


def total_bytes(work_dir=None):
    """工作目录总占用（字节）。"""
    return sum(entry.total for entry in scan(work_dir))


def clean(appid, work_dir=None, keep_stage=False):
    """删除 ``<work>/<appid>``。

    :param keep_stage: True 时只删 ``out``，保留 ``stage``（manifest +
        depots.json，几 MB），便于之后不重新下载直接「强制覆盖落盘」。
    :return: 释放的字节数（目录不存在返回 0）
    """
    appid = str(appid)
    if not appid.isdigit():
        raise ValueError("appid 必须是数字：{!r}".format(appid))

    root = Path(work_dir) if work_dir is not None else default_work_dir()
    target = root / appid
    if not target.is_dir():
        return 0

    if keep_stage:
        out = target / "out"
        if not out.is_dir():
            return 0
        freed = _dir_size(out)
        try:
            _rmtree(out)
        except OSError:
            return 0
        return freed

    freed = _dir_size(target)
    try:
        _rmtree(target)
    except OSError:
        return 0
    return freed


def clean_all(work_dir=None, keep_stage=False):
    """清理所有 appid 的缓存。

    :return: ``(cleaned: list[str], freed: int)``
    """
    cleaned = []
    freed = 0
    for entry in scan(work_dir):
        size = clean(entry.appid, work_dir, keep_stage=keep_stage)
        if size:
            cleaned.append(entry.appid)
            freed += size
    return cleaned, freed
