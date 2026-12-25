# SFF Deck（sff-dd-decky）

DroidDeck 上的 **Decky 插件形态** 游戏获取与库管理工具。

> 由 [`decky-manifest-downloader`](https://github.com/Hintay/decky-manifest-downloader) 的壳改造而来，
> 下载引擎 [`sff_dd/`](sff_dd)（纯标准库）**已随本仓库分发**（2026-12-20 从 `sff-droiddeck` 并入）。
> 现行架构与设计见 [`docs/架构与落盘.md`](docs/架构与落盘.md)、[`docs/决策记录.md`](docs/决策记录.md)、[`docs/README.md`](docs/README.md)；
> 旧版方案/实测/验证文档已归档到工作区 `HISTORY/docs/sff-dd-decky/`（未随仓库分发）。

**一句话说明**：在 Steam 大屏里装一个插件，搜游戏 → 点封面 → 插件自己把游戏文件下好并写进 Steam 库 → 重启 Steam 就能看到。安装、暂停续传、固定版本、DLC、脱壳、云存档、D 加密凭证都在插件里管理。

## 能做什么（当前版本 0.1.60）

- **获取游戏**：游戏名 / AppID 搜索（中文可搜，走 sff_dd 的 storesearch，限速敏感）→ 一键安装
  （AppInfo → manifest → chunk 下载 → AES 解密 → 组装 → ACF/SLS/库登记五步落盘）。
- **从 Lua 导入**（补 key / 固定版本）：
  - 自动扫描 `/sdcard/Download`（深度 2）里的 `.lua` 与「含 lua 的 zip」；
  - 解析 SteamTools 语法的 lua（`addappid` / `setManifestid` / `addtoken`），把 depot key / 固定版本 /
    access token 存进 `userkeys.json`（插件 runtime 目录）；`addtoken` 会写入 SLS `AppTokens`，
    `public_only` 游戏安装时还会补最小 `UserGameStatsSchema_<appid>.bin`（缺文件才补）；
  - **lua 配套 manifest 三形态**都可用（只在本次安装临时使用，不保留副本）：
    ① lua 与 manifest 散放同目录；② lua + manifest 打进同一个 zip；③ lua 单文件 + 同目录
    只装 manifest 的 zip；
  - 如果查不到完整游戏信息或缺少钥匙（AppInfo 只有 `public_only`，或缺 depot key），会自动去 maniluahub / trionine 找 Lua 补上缺的 gid / key（写进 `userkeys.json`）；还是不行就退回手动导入；
  - 预览会显示 key / gid 摘要、DLC 分组、本地 manifest 命中数（`N/M`）、「将固定 gid」与冲突提示；
  - 解析 / 导入期间有状态提示（正在解析 zip / 正在保存 lua / 正在建立下载任务 / 正在跳转队列）。
- **SteamStub 脱壳**（0.1.42+）：打开已装游戏的 A 键菜单时会先检查 exe 有没有 `.bind` 壳；有壳才显示「脱 SteamStub 壳」，调用随包 Steamless 脱壳并保留 `.bak_stub` 备份；已脱壳显示「已脱壳」，无壳不显示。
- **云存档同步（方案 B：CloudRedirect 注入）**：把 CloudRedirect（arm64 移植版）注入 Steam，
  让 Steam 自身的云存档请求走 WebDAV（坚果云 / AList / OpenList / Nextcloud / 自建等；支持 Basic/Bearer
  预授权和 Digest/NTLM/Negotiate 协商认证）。
  - 插件负责管理 WebDAV 配置、CloudRedirect 配置/凭据、`namespace_apps.txt` 接管名单、
    `droiddeck-env` 的 `LD_PRELOAD` 注入和 SLSsteam `DisableCloud: no`；启用/停用都需要**完全退出并重启 Steam 会话**。
  - 接管名单只包含「已安装且非 Steam 真拥有」的游戏（按 SLSsteam `ManifestIds` 版本锁 + `localconfig.vdf` 云开关判定）；
    插件启用时 `namespace_apps.txt` 为权威名单（CloudRedirect 不再合并 SLS `AdditionalApps`，名单变化时重建集合），
    接管后的存档状态以 Steam 客户端云图标为准。插件启动时（已启用状态下）会同步安装新版 `cloud_redirect.so`
    并刷新名单，安装/卸载游戏完成后也会自动刷新。兼容 DroidDeck 0.9：其 native 加载器通过 `libddexec.so` 启动
    程序，早期 `/proc/self/comm` 与 `/proc/self/cmdline` 还是加载器信息，`cloud_redirect.so` 现在同时通过
    `/proc/self/exe` 与 `DDNATV_REAL_EXE` 识别 Steam 主程序，不再依赖早期 `comm`/`cmdline`。
  - 远端布局为 `<WebDAV 根>/CloudRedirect/<key_prefix>/<账号>/<AppID>/`（`state.cloudredirect`、`cn.cloudredirect`、`blobs/`）。
  - 新 App 首次接管采用按需上传：启动并退出一次游戏后，Steam AutoCloud 扫描本地存档并上传生成远端 state。
  - 当前仅接管云存档，不启用时长/成就同步；注入顺序必须把 `cloud_redirect.so` 放在 `LD_PRELOAD` 最前面
    （glibc 反序初始化构造函数，需晚于 DroidDeck 的 `libddnatv-hook`/`libddsession`）。
- **D 加密授权（Denuvo Authorization，2026-12-23）**：`sff_dd/ticket_auth.py` + `ticket_store.py`
  - **自动授权（主线）**：真正拥有游戏的账号在 SLSsteam 启动并进入游戏一次 → SLS 自带
    `ticket.cpp` 自动落盘 `<slsDir>/cache/ticket_<appid>.yaml` 与 `encryptedTicket_<appid>.yaml`
    （AppTicket 原始字节 / 序列化 `EncryptedAppTicket` protobuf，`version: 2`）；切回未购买账号后
    SLS 启动时自动注入/改写加密票据（SLS 自身行为，不依赖插件后台）。
    「自动模式」默认关闭：关闭时不启动票据监听，手动导入导出/恢复仍可用；
    打开后启动时做一次兜底同步（捕获快照 + 补回缺失缓存），之后轻量监听 Steam `console_log.txt`
    的 `Game process removed : AppID N` 退出事件（15 秒 stat 一次），只对退出的 AppID 更新快照，
    缓存缺失/不完整时用最新快照恢复（手动「清除授权」会抑制自动恢复，直到再次捕获或手动恢复）。
    Steam 真拥有的游戏会被过滤：不显示在授权列表、拒绝手动导入/清除/导出/恢复，自动捕获/恢复与退出监听也会跳过。
  - **手动导入/导出（兜底/迁移）**：支持 FlSteamLua 的 TXT 与 CW 3.0（AES-256-CBC + `CWSQ` 头 +
    JSON，声明有效期 30 分钟仅作警告，不阻止应用）；扫描 `/sdcard/Download`（深度 2）里的
    `.cw` 与票据特征 `.txt`，也支持手输路径或粘贴 TXT；预览显示 AppID/所有者 SteamID/票据长度/
    当前缓存状态/身份选择（票据所有者、保留现有缓存身份、当前登录账号）。
  - 写缓存前自动备份（`<runtime>/tickets/backups/`），原子写 + 回读校验，失败整组回滚；
    自动快照存 `snapshots/<appid>.json`，使用记录 `records.json`（最多 100 条）；票据字节不写日志。
  - CW 加解密复用 `_aes_native.py` 的 libcrypto EVP 通道（新增 CBC 加解密）；不可用时 TXT/缓存路径不受影响。
- **队列**：任务进度、暂停 / 继续、取消、失败重试、存档同步任务；Steam 重启后未完成任务以「已暂停」恢复，点「继续」续传（sff_dd 自带断点续传）。
- **已装**：全库扫描 `appmanifest_*.acf`；固定 / 取消固定版本（写 / 删 SLS `ManifestIds`）；SteamStub 按需探测与脱壳；「卸载游戏」走彻底清理（dry_run 预检后执行，默认保留 Proton 前缀 / 存档）。
- **设置**：环境自检（引擎 / Steam 根目录 / SLS 配置 / CDN 节点 / 工作目录）、CDN 测速、下载并发、刷新 key 池。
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

## 使用前需要知道的事（2026-12-23）

- **`AdditionalApps` 由 `slssteam-decky` 的 `auto-apps.lua` 在 SLS 启动时注入内存**，本插件不再写 `config.yaml` 的 `AdditionalApps`；未装 `slssteam-decky` 时库内授权不会生效。
- **多语言 depot 优先级**：简体中文 → 繁体中文 → 英文（0.1.51+）。
- **DLC 独立安装**：父游戏 AppInfo 之外的 depot（`hasdepotsindlc`）不并入父 ACF
  （Steam 会移除并置「Update Required」）；lua 里的 DLC 按 DLC AppID 各自安装（独立 ACF/目录）。
- **manifest 不持久化**：lua 同目录 / zip 内的 manifest 只在本次安装临时使用
  （zip 内命中的条目临时解到 `<work>/<appid>/local-manifests`，装完随 work 清理）；
  安装时仍会把本次用到的 manifest 写进 Steam 三处 depotcache（Steam 认账必需，`deep_clean` 会清）。
- **AppInfo 缓存**：`sff_dd.appinfo.fetch_info` 进程内 TTL 600 秒；lua 预览 → 导入 → 安装（含 DLC）
  只查一次 steamcmd（设备实测首次约 1.3s，缓存后 0.0000s）。
- 媒体类 DLC（OST / Artbook，Steam 内无法播放）不跳过下载；父游戏卸载不连带清 DLC。
- **云存档注入**：`cloud_redirect.so` 通过 `LD_PRELOAD` 注入主 Steam 进程，其他子进程会自动清理该注入；
  启用/停用和 WebDAV 配置修改后需要完全退出并重启 Steam 会话才生效。

## 开发

```powershell
pnpm install
pnpm run build          # 产出 dist/index.js
powershell -ExecutionPolicy Bypass -File pack.ps1
# 产物：d:\code\decksteamtools\sff-dd-decky-<buildid>.zip（引擎 sff_dd/ 已在仓库内，无需再复制）
```

`pack.ps1` 每次打包自动递增 `package.json` 的 patch 版本，并重写 `src/index.tsx` 的 `VERSION` / `BUILD_ID`。
提交与排除约定：仓库只跟踪源码与现行文档；`dist/`、zip、`sff_dd/cache/`（`depotkeys.db` / `fallback_depotkeys.json`）、`cloudredirect/build/` 等生成物已在 `.gitignore` 排除。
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
├─ docs/                                          # 现行文档：架构与落盘 / D加密授权 / 决策记录
├─ cloudredirect/                                 # CloudRedirect arm64 移植版源码
├─ third_party/                                   # CloudRedirect 预编译 so、Steamless 脱壳工具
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
