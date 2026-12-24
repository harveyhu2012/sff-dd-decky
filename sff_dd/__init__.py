# -*- coding: utf-8 -*-
"""sff_dd 核心模块（原 sff-droiddeck 引擎，2026-12-20 起并入 sff-dd-decky；Phase 7 已实施）。

目录（对应 docs/架构与落盘.md；旧版设计已归档至 HISTORY/docs/sff-dd-decky/）：

======= ============================================================
模块     职责
======= ============================================================
vdf.py          VDF 读写 + ``.bak`` + 原子写 + 回读校验
acf_gen.py      ACF 生成与校验（含 ``SharedDepots``、``buildid="0"``）
manifest.py     manifest 容器解析（protobuf 裸解析）
appinfo.py      api.steamcmd.net 查询 + depot 规划（分支回退、oslist 过滤）
manifest_ids.py gid → manifest 请求码
manifest_sources.py manifest 字节多源获取（本地 depotcache → GitHub raw → gmrc → 镜像）
lua_parse.py    SteamTools 语法 lua 静态解析（depot key / setManifestid / addtoken）
cdn.py          CDN HOSTS 并集 + chunk/manifest 抓取
depotkeys.py    depot key 池（SQLite，常数级内存）
chunk_dl.py     chunk 下载 + AES 解密 + VZ 解压 + 组装（支持进度回调）
libraries.py    ``libraryfolders.vdf`` 解析与 ``apps`` 登记
sls_config.py   ``config.yaml`` 的 ``ManifestIds`` / ``AppTokens`` 读写
stats_schema.py ``appcache/stats/UserGameStatsSchema_<appid>.bin`` 最小 schema 兜底
ticket_auth.py  FlSteamLua TXT / CW 3.0 D 加密授权文件解析与导出
ticket_store.py SLS 票据缓存读写 / 备份回滚 / 自动快照恢复 / 使用记录
installer.py    落盘编排（plan / apply 两段）
library.py      已装列表（全库扫 ACF + 版本固定状态）
uninstaller.py  卸载（删 ACF 与库登记，不动游戏文件）
deep_clean.py   彻底清理（游戏文件 / ACF* / 三处 depotcache / 前缀 / ManifestIds / 库登记）
pipeline.py     appid → 下载 → 落盘 总入口
======= ============================================================

命令::

    python -m sff_dd.pipeline --appid <id>              # 下载 + 规划（不写 Steam）
    python -m sff_dd.pipeline --appid <id> --apply      # 真正落盘
    python -m unittest discover -s tests -v             # 离线自测

前端：``src/``（Decky 插件页面）；后端入口 ``main.py``。Tkinter 旧 GUI 只读归档在 ``sff-droiddeck/``。

``m0/m0-tools/`` 保留为验证与诊断工具；正式实现已迁移到本包。
"""

__version__ = "0.11.0"
