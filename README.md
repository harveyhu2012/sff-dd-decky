# SFF Deck（sff-dd-decky）

DroidDeck 上的 **Decky 插件形态** 游戏获取与库管理工具。

> 由 [`decky-manifest-downloader`](https://github.com/Hintay/decky-manifest-downloader) 的壳改造而来，
> 下载引擎 [`sff_dd/`](sff_dd)（纯标准库）**已随本仓库分发**（2026-12-20 从 `sff-droiddeck` 并入）。
> 设计与实测记录见 [`docs/决策记录.md`](docs/决策记录.md)、[`docs/半移植方案.md`](docs/半移植方案.md)、[`docs/README.md`](docs/README.md)；
> 换壳计划 [`plans/sff-dd-decky-换壳计划.md`](../plans/sff-dd-decky-换壳计划.md) 属本地工作区文档，未随仓库分发。

## 功能（v0.1.11，2026-12-19）

- **获取游戏**：游戏名 / AppID 搜索（中文可搜，走 sff_dd 的 storesearch，限速敏感）→ 一键安装
  （AppInfo → manifest → chunk 下载 → AES 解密 → 组装 → ACF/SLS/库登记五步落盘）。
- **从 Lua 导入**（补 key / 固定版本）：
  - 自动扫描 `/sdcard/Download`（深度 2）里的 `.lua` 与「含 lua 的 zip」；
  - 解析 SteamTools 语法的 lua（`addappid` / `setManifestid` / `addtoken`），把 depot key 存进
    `userkeys.json`（插件 runtime 目录），`setManifestid` 作为 `pins` 固定版本；
  - **lua 配套 manifest 三形态**都可用（只在本次安装临时使用，不保留副本）：
    ① lua 与 manifest 散放同目录；② lua + manifest 打进同一个 zip；③ lua 单文件 + 同目录
    只装 manifest 的 zip；
  - 预览会显示 key / gid 摘要、DLC 分组、本地 manifest 命中数（`N/M`）、「将固定 gid」与冲突提示；
  - 解析 / 导入期间有状态提示（正在解析 zip / 正在保存 lua / 正在建立下载任务 / 正在跳转队列）。
- **D 加密授权（Denuvo Authorization，2026-12-23）**：`sff_dd/ticket_auth.py` + `ticket_store.py`
  - **自动授权（主线）**：真正拥有游戏的账号在 SLSsteam 启动并进入游戏一次 → SLS 自带
    `ticket.cpp` 自动落盘 `<slsDir>/cache/ticket_<appid>.yaml` 与 `encryptedTicket_<appid>.yaml`
    （AppTicket 原始字节 / 序列化 `EncryptedAppTicket` protobuf，`version: 2`）；切回未购买账号后
    SLS 启动时自动注入/改写加密票据（SLS 自身行为，不依赖插件后台）。
    「自动模式」默认关闭：关闭时后台 watchdog 不启动/不扫描，手动导入导出/恢复仍可用；
    打开后每 60 秒自动快照完整票据，并在缓存缺失或不完整时以最新快照补回
    （手动「清除授权」会抑制自动恢复，直到再次捕获或手动恢复）。
  - **手动导入/导出（兜底/迁移）**：支持 FlSteamLua 的 TXT 与 CW 3.0（AES-256-CBC + `CWSQ` 头 +
    JSON，声明有效期 30 分钟仅作警告，不阻止应用）；扫描 `/sdcard/Download`（深度 2）里的
    `.cw` 与票据特征 `.txt`，也支持手输路径或粘贴 TXT；预览显示 AppID/所有者 SteamID/票据长度/
    当前缓存状态/大写身份选择（票据所有者、保留现有缓存身份、当前登录账号）。
  - 写缓存前自动备份（`<runtime>/tickets/backups/`），原子写 + 回读校验，失败整组回滚；
    自动快照存 `snapshots/<appid>.json`，使用记录 `records.json`（最多 100 条）；票据字节不写日志。
  - CW 加解密复用 `_aes_native.py` 的 libcrypto EVP 通道（新增 CBC 加解密）；不可用时 TXT/缓存路径不受影响。
- **存档同步（v0.1.18 起，方案 A）**：把 `userdata/<账号>/<AppID>/remote` 与 WebDAV
  （坚果云 / AList / OpenList / Nextcloud / 自建）双向搬运。实现是 `sff_dd/cloud_sync.py`（纯标准库），
  **不动 Steam 进程**：上传按 sha256 跳过未变文件；**拉取是两阶段提交**（先下到 `.sff_staging`
  并按清单 sha256 校验，全过才一次性替换，失败/取消本地原样不动；另有一份拉取前整份备份）；
  远端布局 `<目录>/<账号>/<AppID>/<文件>`，外加 `_sff_manifest.json`（记 sha256/size/mtime）。
  - **v0.1.21 自动同步**：后端 watchdog 每 10 秒检测「游戏运行/退出」，游戏退出 → 比较后
    自动上传（只有本地更新才传）；**空闲时每 15 分钟**扫远端清单（有游戏在跑就跳过本轮），
    远端 `uploaded_at` 比上次拉取新才去比对本地，判定 `remote_newer/remote_only` 才自动拉取；
    常规轮询不哈希本地文件（省 IO / 省电）。可在页面上开关。
  - **v0.1.24 两处实机修复（Animal Well 实测发现）**：
    1. **Steam Auto-Cloud 支持**：`userdata/<acct>/<appid>/remote/` 为空的游戏（Auto-Cloud，
       `remotecache.vdf` 里 `root != 0`）现在按 `remotecache.vdf` 的 rel 到 Proton 前缀里定位
       真实存档（如 Animal Well 的 `root=12` → `compatdata/<appid>/pfx/drive_c/users/steamuser/AppData/LocalLow/Billy Basso/Animal Well/AnimalWell.sav`）；
       上传/拉取/备份/恢复都走同一套 `resolve_local_files()`。
    2. **游戏退出检测加 console_log 兜底**：Decky 后端 `/proc` 里看不到 Steam 的 `reaper`
       （DroidDeck 只有 `gamescopereaper`），改为同时读 Steam 的 `logs/console_log.txt`
       里 `Game process added/updated/removed : AppID N` 事件。
  - **Steam 真拥有自动禁用**：以 SLSsteam `ManifestIds` 版本锁 + `localconfig.vdf` 云开关判定；
    真拥有的游戏由 Steam 官方云接管，方案 A 默认禁用（可逐行「强制启用」）。
  - **正在运行的 appid 禁止拉取**（`/proc` 里 reaper 的 `AppId=` / `SteamAppId`），上传放行。
  - 与「方案 B」（CloudRedirect 注入 Steam）互斥 —— 检测到 B 已启用时后端直接拒绝任务。
- **队列**：任务进度、取消、失败重试；Steam 重启后重新发起即续传（sff_dd 自带断点续传）。
- **已装**：AdditionalApps 登记列表、文件状态、卸载（保留文件）与彻底清理（dry_run 预检后执行）。
- **设置**：环境自检（引擎 / Steam 根目录 / SLS 配置 / CDN 节点 / 工作目录）。
- **QAM（快速访问菜单）**：正在查看库详情页 / 内嵌商店页的某个游戏时，显示该游戏的封面卡片
  （已装 / 未装 / 队列进度）并提供「下载」「查看进度」「已安装（管理）」「打开 SFF」；
  没有当前游戏时只显示「进入获取游戏」入口（有活跃任务时多一个队列入口）。

## 与上游壳的差异

| 上游（decky-manifest-downloader） | 本项目 |
|---|---|
| Hubcap / Ryuu / ManifestHub2 三源 + API key + CDP 取 key | 全部删除（lua key 库 + 内置 key 池 + steamcmd 免 key） |
| 只下载 Lua/manifest，游戏靠 Steam 客户端下载 | sff_dd 引擎直接从 CDN 下载组装（Steam 不下载内容是 DroidDeck 实测结论） |
| Lua 文件管理 / import / pin | 重新实现为「从 Lua 导入」：解析 key / 固定 gid，并按 DLC 拆组；不写 SLS 脚本 |
| localStorage 任务队列 | 后端 job_manager 单并发任务 + 轮询快照 |

## 已知事实与限制（2026-12-19）

- **DLC 独立安装**：父游戏 AppInfo 之外的 depot（`hasdepotsindlc`）不并入父 ACF
  （Steam 会移除并置「Update Required」）；lua 里的 DLC 按 DLC AppID 各自安装（独立 ACF/目录）。
- **manifest 不持久化**：lua 同目录 / zip 内的 manifest 只在本次安装临时使用
  （zip 内命中的条目临时解到 `<work>/<appid>/local-manifests`，装完随 work 清理）；
  安装时仍会把本次用到的 manifest 写进 Steam 三处 depotcache（Steam 认账必需，`deep_clean` 会清）。
- **AppInfo 缓存**：`sff_dd.appinfo.fetch_info` 进程内 TTL 600 秒；lua 预览 → 导入 → 安装（含 DLC）
  只查一次 steamcmd（设备实测首次约 1.3s，缓存后 0.0000s）。
- 媒体类 DLC（OST / Artbook，Steam 内无法播放）不跳过下载；父游戏卸载不连带清 DLC。
- **存档同步不强制退出 Steam**（v0.1.20 改）：DroidDeck 的 Decky 界面只能从 Steam 的 QAM 进入，
  「退出 Steam 再同步」做不到 —— 检测到 `steam` / `steamwebhelper` 时只在队列日志里提示风险；
  上传只读磁盘，拉取前整份备份本地（被 Steam 后续写入覆盖可从「本地备份」恢复）。

## 开发

```powershell
pnpm install
pnpm run build          # 产出 dist/index.js
powershell -ExecutionPolicy Bypass -File pack.ps1
# 产物：d:\code\decksteamtools\sff-dd-decky-<buildid>.zip（引擎 sff_dd/ 已在仓库内，无需再复制）
```

`pack.ps1` 每次打包自动递增 `package.json` 的 patch 版本，并重写 `src/index.tsx` 的 `VERSION` / `BUILD_ID`。
`-EngineFrom <path>` 仅在需要从旧的 `sff-droiddeck` 归档仓库覆盖刷新引擎时使用；默认直接用本目录 `sff_dd/`。

Python 单测（离线）：

```powershell
python -m unittest discover -s tests -v
```

> 仓库**不含** key 池缓存 `sff_dd/cache/`（`fallback_depotkeys.json` 约 64 MB、`depotkeys.db` 约 40 MB，已 gitignore）。
> clone 后首次打包前补一次（纯标准库，PC 或设备上都能跑）：
>
> ```powershell
> cd sff-dd-decky
> python -m sff_dd.depotkeys download   # 从公开源下载 key 池 JSON 并生成 depotkeys.db
> # 已有 fallback_depotkeys.json 时只需：
> python -m sff_dd.depotkeys build      # 只把 JSON 转成 depotkeys.db
> python -m sff_dd.depotkeys info       # 查看当前条数 / 更新时间
> ```
>
> 也可以直接从旧设备或旧 `sff-droiddeck` 拷 `sff_dd/cache/` 下的两个文件。
> 缺 `depotkeys.db` 时 `pack.ps1` 会直接中止（没有 key 池无法解密 chunk）。
>
> 装好插件后在设备「设置」页也能一键刷新：点「刷新 key 池」——后台线程下载 JSON 并重建
> `depotkeys.db`，界面显示阶段与下载百分比（约 15–60 秒），常驻显示当前条数与更新时间。

## 打包注意事项

- `pack.ps1` 必须保存为 **UTF-8 with BOM**（PowerShell 5.1 无 BOM 按 GBK 解析中文注释会报语法错误，与 slssteam-decky/pack-decky.ps1 同坑）。
- 引擎 key 池 `sff_dd/cache/depotkeys.db`（约 40 MB，本地生成、不进 git）**必须随包**；`fallback_depotkeys.json` 是它的冗余源，打包脚本会自动排除。
- 装机后先看「设置」页：引擎 / Steam / SLS 三行应为绿色标签。

## 目录与文档

```text
sff-dd-decky/
├─ main.py / job_manager.py / manifest_tools.py   # 插件后端（Decky 以 root 在 guest 内运行）
├─ sff_dd/                                        # 下载引擎（2026-12-20 从 sff-droiddeck 并入，纯标准库）
│  └─ cache/                                      # key 池缓存（本地生成，gitignore）
├─ docs/                                          # 设计与实测记录（同样来自 sff-droiddeck）
├─ src/ + dist/                                   # 前端（pnpm run build → dist/index.js）
├─ tests/                                         # 离线单测（插件 + 引擎）
└─ pack.ps1                                       # 打包脚本
```

> `sff-droiddeck/` 本地目录保留为**只读归档**（Tkinter 旧 GUI `sff-dd.sh` 已停止演进）。

## 安装

1. 把 `sff-dd-decky-<buildid>.zip` 传到手机
2. DroidDeck → More → Decky → 插件 → **从 ZIP 安装**

## License 与致谢

[GPL-3.0-or-later](LICENSE)（沿用上游壳与 sff_dd 的许可证）。

- **壳**：来自 [`Hintay/decky-manifest-downloader`](https://github.com/Hintay/decky-manifest-downloader)（GPL-3.0）——借鉴其 Decky 插件工程结构、部分 UI 组件与后端骨架；
- **引擎**：`sff_dd/` 为本项目自研（原 `sff-droiddeck` 仓库，现随本仓库分发；纯标准库，直连 CDN 下载与解密）；
- 另有设计参考 Windows 版 SFF 与 FlSteamLua，见 [`docs/`](docs/README.md)。
