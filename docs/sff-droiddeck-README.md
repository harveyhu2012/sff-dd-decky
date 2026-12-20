# sff-droiddeck

> **归档说明（2026-12-20）**：本目录已并入 `sff-dd-decky`，引擎 `sff_dd/` 与 `docs/` 现随该仓库分发；
> 原文保留于此仅作历史记录（Tkinter 旧 GUI `sff-dd.sh` 等已停止演进）。

DroidDeck 上的**游戏获取**能力补齐方案（SLSsteam 半移植）。

> 运行游戏的问题已由 [`sls-upstream/`](../sls-upstream) + [`slssteam-decky/`](../slssteam-decky) 解决。
> 本目录解决**另一件事**：让游戏出现在库里、能下载到完整文件、并能点「玩」启动。
>
> **v3（2026-12-13）**：主线已按实测反转——不再依赖 Steam 下载，改为脚本自己下载。
> 证据链见 [`实测结论.md`](实测结论.md)。

---

## 一句话定位

**不复用 SteaMidra 的注入与 GUI，只复用它的下载侧数据源与文件格式。**
**产品形态（2026-12-16 起）：Decky 插件 [`sff-dd-decky/`](../README.md)** —— 获取游戏（含 Lua 导入）/
任务队列 / 已装游戏 / 设置 + QAM 当前游戏卡片；Tkinter 单文件 `sff-dd.sh` 转为**维护模式**（仍可用，不再演进）。
两者共用本目录的 `sff_dd/` 引擎。

理由见 [`决策记录.md`](决策记录.md)（换壳反转见「2026-12-19 追加（二）」）；
实施计划见 [`半移植方案.md`](半移植方案.md) 与 [`plans/sff-dd-decky-换壳计划.md`](../plans/sff-dd-decky-换壳计划.md)（工作区文档，不随本仓库分发）；
提交与排除约定见 [`版本管理.md`](版本管理.md)。

> 本目录是**独立 git 仓库**，只跟踪源码与文档。
> 测试输出、manifest、key 池、打包产物均已加入 `.gitignore`。

---

## 关键结论（实测得出）

| 方案 | 判定 | 依据 |
|---|---|---|
| **让 Steam 自己从 CDN 下载** | ❌ **No-Go** | Steam 申请 ownership ticket 被 CM 拒绝，静默跳过所有 depot |
| **脚本用 depot key 直连 CDN 拉 chunk** | ✅ **Go，已跑通** | Vampire Survivors 完整下载并成功运行 |
| **＋ `osarch` 过滤 ＋ `ManifestIds` 版本锁定** | ✅ **Go，双 depot 游戏亦通过** | Slay the Spire（646570）只装 64 位 depot 646571，照常进入游戏（2026-12-13） |

### 为什么 Steam 不下载

```
AppID 504230 finished update, 1 mounted depots : 504231 (708531128774243067),
AppID 504230 failed to update ownership ticket (Access Denied)
AppID 504230 scheduler finished : result Missing decryption key
```

manifest 被接受了（`1 mounted depots`）、depot key 也齐全，但**一个 chunk 都不下**。
根因是 SLS 只改客户端查询返回值（[`hooks.cpp:659`](../sls-upstream/src/hooks.cpp:659)），
而下载管理器依赖 Steam 内部的 **license 表**——那是 Windows 上 LumaCore 才做的事。

### 为什么脚本能下

```
http://steampipe.akamaized.net/depot/<depot>/chunk/<sha1>   →  200，无需任何 token
```

**chunk 接口本身不需要授权。** Steam 客户端不走这条路，只是因为它更早的授权检查就停了。
拿到的字节再用 depot key 解密即可，实测与 Valve 原文件 SHA1 完全一致。

---

## 完整链路

```
① appid → depot + gid     api.steamcmd.net/v1/info/{appid}
② gid   → 请求码           gmrc.wudrm.com/manifest/{gid}
③ 请求码 → manifest 字节   <cdn>/depot/{depot}/manifest/{gid}/5/{code}
④ manifest 解密            本地，AES-256（key 就是 depot key）
⑤ chunk 下载              <cdn>/depot/{depot}/chunk/{sha1}     ← 免授权
⑥ chunk 解密 + 解压        本地，AES + LZMA/Zstd
⑦ 按 offset 组装 + SHA1    本地
⑧ 落盘                    文件 + ACF + config.yaml 的 ManifestIds（版本锁）
⑨ 重启 Steam              库里出现「玩」，Proton(FEX) 启动 .exe
```

---

## 落盘步骤（缺一不可）

| # | 目标 | 作用 |
|---|---|---|
| 1 | `<lib>/steamapps/common/<installdir>/` | 游戏文件 |
| 2 | `<lib>/steamapps/appmanifest_<appid>.acf` | **`InstalledDepots` 必须带正确 gid**，否则 Steam 装 0 个 depot |
| 3 | `$SLSSTEAM_CONFIG_DIR/config.yaml` 的 `ManifestIds` | **版本锁**（防 Steam 提示更新后更新报错）；授权由 slssteam 的 `auto-apps.lua` 扫 ACF 自动注入，无需再写 `AdditionalApps` |
| 4 | `<Steam>/config/libraryfolders.vdf` 的 `apps.<appid> = "1"` | **漏了 Steam 可能不认这个库里有游戏** |
| 5 | （可选）`config.vdf` 的 `DecryptionKey` | 只有 Steam 要「验证文件」时才需要 |

> `<lib>` 是选定的 Steam 库，**可能不是主库**——DroidDeck 支持 SD 卡多库。
> 详见 [`半移植方案.md`](半移植方案.md) §5.4、§5.5。

---

## 清理与重装（彻底清理）

普通「卸载」删除 ACF、库登记与 `ManifestIds` 版本锁，**不删文件**（见 [`uninstaller.py`](sff_dd/uninstaller.py)）。
因为 slssteam 的 `auto-apps.lua` 每次启动都扫 `appmanifest_*.acf` 自动解锁，卸载必须删掉 ACF，否则重启后游戏会重新出现。
遇到「更新一直不消失 / 每次从 1/4 重来 / 装上后启动崩溃」时，必须**彻底清理**：

| # | 清理项 |
|---|---|
| 1 | `<lib>/steamapps/common/<installdir>/` 游戏文件 |
| 2 | `<lib>/steamapps/appmanifest_<appid>.acf` 及 `.bak` / `.bak2` |
| 3 | 三处 depotcache：`<Steam>/depotcache`、`config/depotcache`、`steamapps/depotcache` |
| 4 | `<Steam>/appcache/librarycache/<appid>` |
| 5 | ~~`<lib>/steamapps/compatdata/<appid>`~~ **默认保留**（Proton 前缀 = 游戏存档，删了不可恢复；确需清空时用 `remove_compatdata=True`） |
| 6 | `<lib>/steamapps/shadercache/<appid>` 与 `downloading/<appid>` |
| 7 | `config.yaml` 的 `ManifestIds` 里的 depot（`AdditionalApps` 由 auto-apps.lua 接管，不写） |
| 8 | `libraryfolders.vdf` 的 `apps."<appid>"` |
| 9 | `~/.sff-dd-work/<appid>/` |

实现见 [`sff_dd/deep_clean.py`](sff_dd/deep_clean.py)。GUI「已装列表」里**选中一个游戏**
后点右侧**「彻底清理」**，流程是**先预演列出清单、确认后才执行**；zenity 后端
（已装 → 选择操作）同样支持。

> **刻意不提供「清理全部」**——误操作代价过高（会删掉所有游戏文件），
> 逐个选中清理更安全。

> 三处 `depotcache` **互相独立、不是符号链接**，只清一处等于没清——见
> [`手工验证记录.md`](手工验证记录.md) §8.3。

---

## 界面

左侧导航 + 右侧内容，深色主题（配色取自 DroidDeck 的 GRAPHITE：
`bg #0A0B0D` / `surface #121417` / `line #262A31` / 主色 `#1A9FFF`），
控件尺寸与字号随窗口缩放，小屏不再「字太小」。

| 页面 | 内容 |
|---|---|
| **搜索安装** | 搜索框支持「游戏名（中/英）」或「AppID」；结果以**卡片网格**展示，点卡片选中；打开时先展示 99 个常用游戏，点一下就能装 |
| **游戏管理** | 已装列表（表格）+ 卸载（删 ACF）/ 彻底清理 / 清理缓存 |
| **工具** | 字号 A- / A+ / 恢复默认、日志开关、重置本工具 |

窗口**启动即最大化**（Windows 走 `state("zoomed")`，DroidDeck 容器走 X11 的
`-zoomed` 属性，两者都不支持时退回真正全屏）；要无标题栏全屏按 **F11**，
或点「工具 → 全屏 / 窗口」，**Esc** 退出全屏。

几点实现取舍：

- **字号自适应**：按窗口尺寸自动放大（小于基准 1180×760 时最多 1.6×），
  手动调节写入 `~/.sff-dd-ui.json`，下次启动沿用。
- **搜索数据源**：两段式 —— ① 先查**本地常用表**（99 个游戏，中英双语，
  离线可用）；② 再请求官方 `store.steampowered.com/api/storesearch`（免 key）
  补充，成功则合并（本地在前、appid 去重），失败**不打扰用户**（本地已可用）。
- **在线接口实测是「能用但被限速」，不是「不可达」**（2026-12-13 本机）：
  - 低频单发：正常返回，约 0.5 秒；
  - 短时间连发 8 次：6 次成功、2 次卡到 10 秒超时；
  - 0.8 秒间隔连发 30 次：**0/30 全部超时**（IP 进入冷却）；
  - 停止约 40 秒后单发：**又成功**。

  所以策略与常见做法**相反**：不猛重试，而是「6 秒超时 + 只重试 1 次
  （间隔 3 秒）+ 结果缓存（成功 10 分钟 / 失败 60 秒）」。限速时若手里有
  上一次的旧结果，直接返回旧结果而不是报错。
- **中文召回限制**：该接口只匹配 Steam 商店的「游戏名」字段，英文名命中率高
  （`hades` / `Stardew Valley` / `ELDEN` 都是一次命中），但中文简称常搜不到
  （实测「杀戮尖塔」「星露谷」「空洞骑士」「泰拉瑞亚」「只狼」均 0 结果，
  而「吸血鬼幸存者」「艾尔登法环」「黑神话」有结果）。本地 99 条表已覆盖
  这些常见译名，未收录的游戏建议用英文名或 AppID。
- **卡片封面**：tkinter 的 `PhotoImage` 不支持 JPG，设备上也没有 Pillow，
  因此用「按 appid 稳定生成的色块 + 首字母」占位（DroidDeck 对无封面条目同样处理）。
- **管理页保留表格**：卸载 / 彻底清理需要看 AppID、库、字节、文件是否缺失，
  表格的信息密度比卡片更高。
- **手柄操作（自己读 evdev）**：设备实测（2026-12-15，`app/input_probe.py`）
  我们的 Tk 窗口是**纯 X11**（`DISPLAY=:0`、`XDG_SESSION_TYPE=x11`、
  `WAYLAND_DISPLAY` 为空），而 DroidDeck 的「手柄→键盘/鼠标」注入走它自己的
  Wayland 合成器（`SessionActivity.kt:261` → `WaylandCompositor.nativeSendKey`），
  **到不了 X11** —— 所以 Tk 的键盘绑定对手柄永远无效。
  但它的虚拟手柄（`FAKE_EVDEV_UINPUT=1`）会把事件送进容器：
  `/dev/input/event0  Xbox 360 Controller (0)`，`BTN_SOUTH(A)=304`、
  方向键是 `ABS_HAT0X/HAT0Y`（16/17）。
  因此 [`app/gamepad.py`](app/gamepad.py:1) 自己只读打开 `/dev/input/event*`
  解析 evdev，映射成逻辑动作（长按可重复，支持热插拔）：

  | 手柄 | 作用 |
  |---|---|
  | 十字键 / 左摇杆 | 卡片网格、已装表格里上下左右移动；**在第一行按「上」跳到顶部控件行**（输入框 → 搜索 → 目标库 → 获取并安装），按「左/右」切换控件、按「下」回网格；管理页同理（表格第一行 → 按钮行）；**到最左边界按「左」进入左侧栏**（搜索安装 / 游戏管理 / 工具 / 日志），左栏内上/下选、A 激活、右或 B 回内容区 |
  | A | 卡片上 = 确认安装；顶部控件行 = 激活该控件（**输入框 → 弹出软键盘** / 搜索 / 换目标库 / 安装）；左栏 = 激活该项；工具页 = 手柄诊断 |
  | B | 返回一步 / 从控件行回网格 / 管理页回搜索页 / 软键盘收起 / 左栏回内容区 |
  | LB / RB | 在 搜索安装 ↔ 游戏管理 ↔ 工具 之间翻页 |
  | X | **退格**（删输入框最后一个字符）；软键盘打开时也是退格 |
  | Y | **切到日志页**；软键盘打开时 = 确定（收起并搜索） |
  | START / MODE | 工具页 / 回搜索页 |
  | SELECT | 弹出软键盘（聚焦搜索输入框） |

- **日志独立一页**（[`LogView`](app/views.py:482)）：日志不再是底部可折叠的面板，
  而是左栏的第四项「日志」—— 只有选中它才显示。手柄按键动作**不再写进日志**
  （日志只留安装 / 清理 / 诊断这类真正的运行信息）。
- **自绘确认框**（[`app/dialogs.py`](app/dialogs.py:1)）：不再用 `tkinter.messagebox`
  —— 它在 X11 下按系统字号画得又大又挤，而且手柄点不到它。自绘的宽度按主窗
  比例取（360~520px），字号沿用本程序主题；**左右切按钮、A 确认、B 取消**
  （键盘 ←/→ + Enter/Esc 也行），触摸照样能点。对外接口与 `messagebox`
  同名（`askyesno` / `showinfo` / `showwarning` / `showerror`），调用处只换了
  前缀。

- **自绘软键盘**（[`app/softkeyboard.py`](app/softkeyboard.py:1)，仿 Steam 大屏）：
  在输入框上按 A 就**自动弹出**贴底小键盘（固定 10 号字 + 紧凑内边距，
  顶部一行提示「X 清空 · Y 确定 · B 收起」），十字键选键、A 输入、
  **X 清空**、**Y 确定**（收起并立刻搜索）、B 收起；键盘本身也有
  「清空 / 确定 / 收起」三个键。每次输入都会把输入框真正聚焦并把插入
  光标移到末尾。只做 A-Z / 0-9 / 空格 / `-`：X11 下用不了 DroidDeck 的
  键盘（它同样往 Wayland 注入），X11 也没有输入法，所以中文无法输入；
  中文名仍可通过触摸或常用卡片选中（本地 99 条表里有中英文）。

---

## 分发形态与安装位置

> **现行形态（2026-12-16 起）**：Decky 插件 `sff-dd-decky-<buildid>.zip`
> （DroidDeck → More → Decky → 插件 → 从 ZIP 安装），见 [`sff-dd-decky/README.md`](../README.md)。
> 以下 `sff-dd.sh` 为 **Tkinter 维护形态**（仍可用，不再演进）。

### Tkinter 维护形态：`sff-dd.sh`

> **zip 形态已停用**（0.10.1 之后）。解压目录、找 `run.sh`、目录名带版本号
> 这几步都出过错（历史 log 里 `sff-dd-0.8.0/app/main.py` 找不到就是这原因），
> 单文件一步到位。

| 产物 | DroidDeck 里怎么用 | 体积 |
|---|---|---|
| `sff-dd.sh` | 「添加脚本」直接选它，**无需解压** | ≈24.5 MB |
| `sff-dd-clean.sh` | 单独添加为脚本：清理缓存 / 重置本工具 | 几 KB |

一条命令同时产出这两个文件：

```sh
cd sff-droiddeck && python tools/build_single.py
# 产出 ../sff-dd.sh 与 ../sff-dd-clean.sh
```

载荷是 `base64(gzip(tar))`，**只依赖 python3**（不需要 `unzip` / `tar` / `base64` 命令），
运行时按版本标记解包一次，之后启动零开销：

```sh
sh sff-dd.sh                   # 启动 GUI
sh sff-dd.sh --cli --appid X   # CLI 透传
sh sff-dd.sh --uninstall       # 删程序目录 ~/.local/share/sff-dd
sh sff-dd.sh --clean-work      # 只删下载暂存 ~/.sff-dd-work
sh sff-dd.sh --uninstall-all   # 两者都删
```

### 装在哪儿、DroidDeck 卸载后会怎样

| 内容 | 路径 | 归属 |
|---|---|---|
| 程序（单文件形态解包后） | `~/.local/share/sff-dd`（`SFF_DD_HOME` 可覆盖） | **DroidDeck 容器私有卷** |
| 下载暂存 | `~/.sff-dd-work/<appid>/{stage,out}` | 同上 |
| 游戏文件 / ACF / manifest | Steam 库内 | 同上 |
| 分发包本身（zip / sh） | `内部存储/Download/` | **Android 共享存储** |

DroidDeck 的容器卷是 `/data/data/com.antutu.benchmark.full/files/linuxfs/`，因此
**卸载 DroidDeck 或「清除数据」会连 Steam、游戏、程序、缓存一起清空**，不会残留；
而 `Download/` 里的分发包属于 Android 共享存储，卸载后仍在，需手动删。

> **「在 DroidDeck 里删掉脚本条目」≠ 卸载 DroidDeck**：前者只移除启动项，**不删任何文件**。
> 这条路径下用 GUI 的「清理缓存」/「重置本工具」，或把
> [`tools/sff-dd-clean.sh`](tools/sff-dd-clean.sh) 单独添加为脚本点击清理。

### 下载缓存（安装成功后自动清理）

`pipeline.run()` 落盘成功后会**自动删除** `~/.sff-dd-work/<appid>/`（`stage` 与 `out`
一并删）。原因：`out/` 是一整份解包后的游戏副本，装好之后留着几乎没用，实测三款游戏
合计约 **2.7 GB**：

| 游戏 | 冗余 |
|---|---|
| Celeste | ≈1.1 GB |
| Slay the Spire | ≈0.4 GB |
| Vampire Survivors | ≈1.19 GB |
| **合计** | **≈2.7 GB** |

需要保留（换库重装 / `force` 覆盖落盘时免于重新下载）就加 `--keep-cache`：

```sh
python3 -m sff_dd.pipeline --appid <id> --apply --keep-cache
```

旧版本留下的缓存目录，用 GUI「已装列表」右侧 **「清理缓存」**、
`sh sff-dd-clean.sh` 选「清理下载缓存」，或 `sh sff-dd.sh --clean-work` 释放。
**只删副本，不影响 Steam 里已装的游戏。**

> 曾经的「强制覆盖落盘」依赖 `out/` 存在；现在默认不保留，所以 GUI 若检测到
> `out/` 已被清理，会直接提示「下载暂存已被清理，请重新下载一次」。

---

## 数据源（实测可用性）

| 用途 | 地址 | 状态 |
|---|---|---|
| appid → depot + gid | `https://api.steamcmd.net/v1/info/{appid}` | ✅ **不可替代**（进程内缓存 600s，见下） |
| manifest 字节（多源回退） | 本地 → GitHub raw 三镜像（`qwe213312` / `mejikuhibiniu1` / `Sainan` 的 `k25FCdfEOoEJ42S6` 仓库，`/main/<depot>_<gid>.manifest`，免请求码）→ `gmrc` → `manifest.steam.run` / `manifest.opensteamtool.com` | ✅（2026-12-19 实测：`qwe213312` 快、`mejikuhibiniu1` 慢但可用、`Sainan` 404；后两个镜像是兜底） |
| gid → manifest 请求码 | `http://gmrc.wudrm.com/manifest/{gid}` | ✅（作为第 3 顺位） |
| depot key 池 | `raw.githubusercontent.com/KoriaPolis/Steam-Depot/main/fallback_depotkeys.json` | ✅（国内慢，优先用本地副本） |
| ~~manifest.steam.run~~ | — | ❌ 500，且参数是 gid 不是 appid（仅当兜底镜像试一下） |
| ~~api.luagen.revobd.club~~ | — | ❌ 域名已不解析 |

### Lua 作为数据源（2026-12-19）

`sff_dd` **不执行** lua，只做静态解析（[`lua_parse.py`](sff_dd/lua_parse.py:1)）：

- `addappid(depot, 1, "key")` → depot key（覆盖内置 key 池，新游缺 key 靠它）；
- `setManifestid(depot, "gid")` → 固定版本（传入 `lua_overrides["gids"]`；**只对本 app AppInfo
  里已有的 depot 生效**，DLC 的 depot 不并入父 ACF，要按 DLC AppID 单独装——否则 Steam 会
  `config changed : removed depots` 并置「Update Required」）；
- `addtoken` 解析但暂不使用。

manifest 查找顺序（[`manifest_sources.py`](sff_dd/manifest_sources.py:91)）：

```
stage 缓存 → extra_manifest_dirs（lua 同目录 / zip 物化目录）→ Steam 三处 depotcache
→ GitHub raw 三镜像 → gmrc → 其它镜像
```

每个来源都要过 `manifest.validate` + `verify_identity`；全部失败才抛错（消息列出每源原因）。

AppInfo 在进程内 TTL 600 秒缓存（[`appinfo.py`](sff_dd/appinfo.py:42)）：
lua 预览 → 导入 → 安装（含 DLC）只查一次 `steamcmd`；设备实测首次约 1.29s、缓存后 0.0000s。
DLC 的 AppInfo 用线程池并发拉取（最多 8 线程），`listofdlc` 只在仍有未归属 depot 时才查（兜底）。

---

## 依赖（几乎为零）

| 能力 | 首选 | 退化方案 |
|---|---|---|
| AES-256 | `pycryptodome` | **系统 `openssl` 命令** |
| Zstd | `zstandard` | 系统 `zstd` 命令 |
| LZMA | 标准库 `lzma` | — |
| protobuf | **自写裸解析** | — |
| HTTP | 标准库 `urllib` | — |

**不需要 `steam` 包，不需要 `pip install`。**
设备实测：没有 `pip3`，但 `openssl` 与 `zstd` 都在，零依赖即可运行。

---

## 已验证成绩

| 项 | Celeste (504230) | Vampire Survivors (1794680) |
|---|---|---|
| 引擎 | FNA / Monocle | **Unity** |
| 下载 | 452 chunk，失败 0 | 2449 chunk，失败 0 |
| 完整性 | 1218 文件零缺失，4 个 SHA1 全匹配 | **字节数零误差 1185884845** |
| Steam 显示 | 「玩」 | 「玩」 |
| 运行 | ✅ **正常运行**（需先让 Steam 装完 228980） | ✅ **正常运行** |

> **勘误（2026-12-13）**：上表曾记 Celeste「纹理上传崩溃」，并据此建议
> 「避开 FNA / Monocle 引擎」。**这个结论是错的。**
> 真实原因是 Celeste 的 ACF 带共享 depot（`SharedDepots`：`228983` → 父 app
> `228980` = Steamworks Common Redistributables），而 228980 没装；
> **让 Steam 把 228980 下载完，Celeste 就能正常进入游戏**——
> FNA 在 ARM64 + FEX + DXVK 下没有问题。
>
> **带 `SharedDepots` 的游戏，首次启动前要等 Steam 补装父 app**（通常就是
> 228980），不要把这一步当成「游戏崩了」。

**2026-12-13 追加**：Slay the Spire（646570）端到端成功。该游戏含 32/64 位双 depot，
只装 64 位的 `646571`（`osarch` 过滤）并用 `ManifestIds` 锁定 gid，重启 Steam 后
「开始」直接进游戏。此前的 `A JNI ERROR` 是**安装污染**（32 位 depot 混装 +
三处 depotcache 残留旧 gid），**不是**引擎不兼容——所以「彻底清理」是必备能力。

---

## 分步规划（v3）

| Phase | 内容 | 状态 |
|---|---|---|
| 0 | 地基 | ✅ |
| 0.5 | 机制验证（M0） | ✅ 结论反转 |
| 1 | depot key 获取 | ✅ 已实现（Phase 7 已转 SQLite） |
| 2 | manifest 元信息与下载 | ✅ 已实现（分支回退 + oslist 过滤已补） |
| 3 | **chunk 下载 + 解密 + 解压** | ✅ 已实现（已迁入 `chunk_dl.py`） |
| 4 | ACF 生成器（含 `SharedDepots` / `buildid="0"`） | ✅ `acf_gen.py` |
| **4.5** | **`libraryfolders.vdf` 的 `apps` 登记** | ✅ `libraries.py` |
| 5 | SLS `ManifestIds` 版本锁读写（授权由 auto-apps.lua 自动注入） | ✅ `sls_config.py` |
| 6 | 落盘编排（含多库选库 + 残留目录预检） | ✅ `installer.py` |
| 6.5 | 已装列表（全库扫 ACF + pinned）+ 卸载（删 ACF / 库登记 / 版本锁，保留文件） | ✅ `library.py` / `uninstaller.py` |
| **6.6** | **彻底清理**（文件 / ACF* / 三处 depotcache / 前缀 / ManifestIds / 库登记） | ✅ `deep_clean.py` + GUI「彻底清理」按钮 |
| **6.7** | **分发形态**：zip / 单文件 `sff-dd.sh`（自解压）+ 清理缓存 / 移除工具 | ✅ `build_single.py` + `workcache.py` + `sff-dd-clean.sh` |
| 7 | 模块化（`sff_dd/`，含 SQLite key 池） | ✅ `pipeline.py` 可跑通 |
| 8 | Tkinter GUI（多库下拉 + 已装列表页） | ✅ 已实现（维护模式，不再演进） |
| 9 | 设备闭环（GUI + 单文件形态） | ✅ 设备通过（多库（SD 卡）为可选补充；9.4 已取消） |
| **UI（Tkinter）** | 深色主题 / 三页导航 / 字号自适应 / 按名搜索 / 卡片网格 | ✅ 0.10.0（维护模式） |
| **UI（Decky）** | `sff-dd-decky`：获取游戏（含 Lua 导入）/ 队列 / 已装 / 设置 + QAM 当前游戏卡片 | ✅ v0.1.11（2026-12-19 设备验证） |

**入口**：

- GUI（设备，DroidDeck「添加脚本」）：`./run.sh`
- GUI（本机回归）：`python app/main.py`；冒烟：`python app/main.py --selftest`
- CLI：`python -m sff_dd.pipeline --appid <id>`（默认只下载 + 规划；`--apply` 才写 Steam）
- 离线自测：`python -m unittest discover -s tests -v`

详细验收判据见 [`半移植方案.md`](半移植方案.md) 第 6 节。

---

## 现有工具（验证阶段产物）

| 文件 | 用途 |
|---|---|
| [`m0/m0-tools/prepare.py`](m0/m0-tools/prepare.py) | 取数：appid → manifest + gid + key，生成 stage |
| [`m0/m0-tools/dl.py`](m0/m0-tools/dl.py) | 下载器：并发 + 续传 + 解密 + 解压 + 校验 |
| [`m0/m0-tools/inspect_manifest.py`](m0/m0-tools/inspect_manifest.py) | manifest 结构与大小核对 |
| [`m0/m0-tools/install.py`](m0/m0-tools/install.py) | 落盘（manifest / ACF / 适配映射） |

这些会在 Phase 7 整理进 `sff_dd/`。

---

## 硬边界

1. **绝不触碰 `droiddeck-env`** —— 注入命脉
2. **绝不动 `steam` 二进制** —— 必须保持原版 ELF，否则 deck 模式虚拟按键失效
3. **不跑 SteaMidra 的 `Set up Linux tools`** —— 会破坏现有部署
4. **应用不用 PyQt6** —— 用 Tkinter
5. **应用不做 Steam 生命周期控制** —— 不 kill、不 exec，只提示重启
6. **不写 `config/stplug-in/`** —— SLS 不读（v2 的做法已作废）
7. **不生成 / 不执行 SteamTools 语法的 Lua** —— SLS 的 Lua 环境里没有 `addappid` / `setManifestid`；
   仅把它当数据源静态解析（key / 固定 gid / 本地 manifest 提示），见 [`lua_parse.py`](sff_dd/lua_parse.py:1)
