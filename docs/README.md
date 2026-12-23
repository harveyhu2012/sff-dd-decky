# 现行文档索引

`docs/` 只保留与当前实现一致的文档；历史设计、实测流水与旧计划统一移到工作区 `HISTORY/docs/`。

| 文件 | 内容 |
|---|---|
| [`架构与落盘.md`](架构与落盘.md) | 用大白话解释这套工具怎么工作：模块分工、下载链路、Lua 兜底、五步落盘、清理、CloudRedirect、SteamStub |
| [`D加密授权.md`](D加密授权.md) | D 加密授权说明（先用大白话介绍，再讲缓存格式、TXT / CW 3.0、自动恢复、身份选择与安全落盘） |
| [`决策记录.md`](决策记录.md) | 关键取舍与结论反转记录（含 2026-12-19 换壳、CloudRedirect、D 加密授权） |

历史归档位置：

- 工作区 `HISTORY/docs/sff-dd-decky/`：旧版 `半移植方案.md`、`实测结论.md`、`手工验证记录.md`、`版本管理.md`、`FlSteamLua借鉴分析.md`、旧 `sff-droiddeck-README.md`
- 工作区 `HISTORY/docs/plans/`：已完成 / 已作废的计划
- `sff-droiddeck/docs/`：旧 `sff-droiddeck` 仓库只读归档（与上述历史副本内容基本一致）

引擎模块清单见 [`../sff_dd/__init__.py`](../sff_dd/__init__.py)；插件后端入口见 [`../main.py`](../main.py)。
