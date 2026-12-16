# SFF Deck（sff-dd-decky）

DroidDeck 上的 **Decky 插件形态** 游戏获取与库管理工具。

> 由 [`decky-manifest-downloader`](https://github.com/Hintay/decky-manifest-downloader) 的壳改造而来，
> 下载引擎复用 [`sff-droiddeck/sff_dd/`](../sff-droiddeck/sff_dd)（纯标准库）。
> 决策与实施细节见 [`plans/sff-dd-decky-换壳计划.md`](../plans/sff-dd-decky-换壳计划.md)。

## 功能

- **获取游戏**：游戏名 / AppID 搜索（中文可搜，走 sff_dd 的 storesearch，限速敏感）→ 一键安装
  （AppInfo → manifest → chunk 下载 → AES 解密 → 组装 → ACF/SLS/库登记五步落盘）
- **队列**：任务进度、取消、失败重试；Steam 重启后重新发起即续传（sff_dd 自带断点续传）
- **已装**：AdditionalApps 登记列表、文件状态、卸载（保留文件）与彻底清理（dry_run 预检后执行）
- **设置**：环境自检（引擎 / Steam 根目录 / SLS 配置 / CDN 节点 / 工作目录）

## 与上游壳的差异

| 上游（decky-manifest-downloader） | 本项目 |
|---|---|
| Hubcap / Ryuu / ManifestHub2 三源 + API key + CDP 取 key | 全部删除（gmrc + steamcmd 免 key） |
| 只下载 Lua/manifest，游戏靠 Steam 客户端下载 | sff_dd 引擎直接从 CDN 下载组装（Steam 不下载内容是 DroidDeck 实测结论） |
| Lua 文件管理 / import / pin | 已装列表 + 卸载/清理（sff_dd installer/uninstaller/deep_clean） |
| localStorage 任务队列 | 后端 job_manager 单并发任务 + 轮询快照 |

## 开发

```powershell
pnpm install
pnpm run build          # 产出 dist/index.js
powershell -ExecutionPolicy Bypass -File pack.ps1
# 产物：d:\code\decksteamtools\sff-dd-decky.zip（自动从 sff-droiddeck 复制 sff_dd 引擎）
```

Python 单测（离线）：

```powershell
python -m unittest discover -s tests -v
```

## 打包注意事项

- `pack.ps1` 必须保存为 **UTF-8 with BOM**（PowerShell 5.1 无 BOM 按 GBK 解析中文注释会报语法错误，与 slssteam-decky/pack-decky.ps1 同坑）。
- 引擎 key 池 `sff_dd/cache/depotkeys.db`（约 40 MB）**必须随包**；`fallback_depotkeys.json` 是它的冗余源，打包脚本会自动排除。
- 装机后先看「设置」页：引擎 / Steam / SLS 三行应为绿色标签。

## 安装

1. 把 `sff-dd-decky.zip` 传到手机
2. DroidDeck → More → Decky → 插件 → **从 ZIP 安装**

## License

GPL-3.0-or-later（沿用上游壳与 sff_dd 的许可证）。
