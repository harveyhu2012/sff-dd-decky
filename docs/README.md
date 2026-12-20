# docs/ — 设计与实测记录

本目录原属 `sff-droiddeck`（2026-12-20 随引擎 `sff_dd/` 一起并入 `sff-dd-decky`）。

| 文件 | 内容 |
|---|---|
| [`实测结论.md`](实测结论.md) | 为什么 Steam 不下内容、脚本直连 CDN 的实测证据链 |
| [`半移植方案.md`](半移植方案.md) | 引擎链路、五步落盘（文件 / ACF / `ManifestIds` / 库登记）、各模块设计（含 §6 Phase 7） |
| [`决策记录.md`](决策记录.md) | 关键取舍（含 2026-12-19 换壳反转记录、`AdditionalApps` 交给 `auto-apps.lua`） |
| [`手工验证记录.md`](手工验证记录.md) | 真机手工验收步骤 |
| [`版本管理.md`](版本管理.md) | 提交与排除约定（哪些生成物不入库） |
| [`FlSteamLua借鉴分析.md`](FlSteamLua借鉴分析.md) | FlSteamLua 可借鉴点（TaskCenter 等） |
| [`sff-droiddeck-README.md`](sff-droiddeck-README.md) | 旧的 `sff-droiddeck` 主 README（历史归档） |

引擎模块清单见 [`../sff_dd/__init__.py`](../sff_dd/__init__.py)；插件后端入口见 [`../main.py`](../main.py)。

> 这些文档里的 `../sls-upstream/…`、`../plans/…`、`../../ORIGIN/…` 等链接指向本地工作区的其它目录，
> 不随本仓库分发（`sls-upstream` 另有独立仓库 `SLSsteam-droiddeck`）。
