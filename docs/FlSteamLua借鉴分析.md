# FlSteamLua 可借鉴点分析（面向 sff-droiddeck）

> 对象：[`ORIGIN/FlSteamLua-master/`](../../ORIGIN/FlSteamLua-master/README.md) —— Windows 上的 Flutter 桌面 Steam 库伴侣（GPL-3.0）。
> 目的：在**不引入 Flutter/QuickJS 依赖**的前提下，把它的**契约、流程、诊断模型**迁移到本项目的 Python + Tkinter 实现。
> 分析日期：2026-12-12

---

## 一、先划清可比性

| 维度 | FlSteamLua | sff-droiddeck | 结论 |
|---|---|---|---|
| 平台 | Windows 10/11 x64 | Android 容器（DroidDeck，native userland） | 只搬逻辑，不搬平台层 |
| 技术栈 | Flutter + Dart + Riverpod + 原生 worker | Python 3 标准库 + Tkinter | 不搬框架，只搬设计 |
| 注入/内核 | 注入 `OpenSteamTool`（`dwmapi.dll`/`version.dll`） | 已跑通的 `LD_AUDIT` SLSsteam | 不搬内核，只搬「组件管理」思路 |
| 依赖约束 | 可引入 QuickJS、FFI、原生 exe | **零编译依赖**，只有 `python3-tk` | 见第五节「不适用项」 |
| Steam 控制 | 会启停 Steam、写注册表 | **明确不控制 Steam**，写盘后由用户重启 | 冲突点，需要裁剪 |

一句话：它是**同类问题的高完成度参考实现**，价值在「它踩过的边界」而不是「它的代码」。

---

## 二、最值得借鉴的六个设计（按收益排序）

### 1. 内容源 = 可插拔定义 + 能力声明（收益最高）

出处：[`content_source_registry.dart`](../../ORIGIN/FlSteamLua-master/lib/features/content_sources/content_source_registry.dart:21)、[`manifest_source_service.dart`](../../ORIGIN/FlSteamLua-master/lib/features/manifests/manifest_source_service.dart:61)、[`public_content_sources.md`](../../ORIGIN/FlSteamLua-master/docs/public_content_sources.md)

它的做法：

- 内置 9 个清单源以 `assets/manifest_sources/*.js` 形式随包分发，用户脚本放 `data/manifest-scripts/*.js`，**同名时用户版覆盖内置版**，内置版只继承元信息；
- 每个源声明 **capability**：`lua` / `manifestIds` / `manifestFiles`，导入计划按「Lua 源 + 清单源」分别选择；
- 双能力源（同时给 Lua 和清单文件）时，清单来源**跟随该 Lua**；
- 文档明确写死一条语义：**「明确请求清单时，缺失清单会报错，不改用其他版本替代」**；
- 公开源文档逐条标注「能力 / 下载行为 / 可能的失败模式（访问验证、未验证占位响应）」。

对 sff-droiddeck 的直接价值：

- 当前 [`README.md`](../README.md:192) 把 4 个数据源写死在「数据源（公开）」表里，而 [`实测结论.md`](实测结论.md:106) 已实测其中多个源失效或参数口径不同（`manifest.steam.run` 参数是 **gid** 不是 appid）。这正是「硬编码源 = 一失效就发版」的典型症状。
- 建议建立 `sff_dd/sources/`：每个源一个 JSON 描述（`id` / `name` / `capabilities` / `endpoint` 模板 / 参数 / 解析规则 / 已知失败模式），内置源随包，用户可放同名覆盖文件；`fetch` 流程只认声明，不认硬编码分支。
- 配合你的 [`半移植方案.md`](半移植方案.md:154) 的 M3 分水岭：**源可用性可逐源测试**，把「档位 A 是否 Go」从一次性实测变成可重复的 `--test-sources` 输出。

### 2. 「配置写入成功」与「运行期生效」必须分开建模

出处：[`ARCHITECTURE.md`](../../ORIGIN/FlSteamLua-master/docs/ARCHITECTURE.md:28)、[`FEATURES.md`](../../ORIGIN/FlSteamLua-master/docs/FEATURES.md:37)

它的做法：

- 设置分「目标值」与「确认值」，`AsyncSetting` 记录等待/运行/失败，较早失败不覆盖较晚目标；
- 文档反复强调「文件导入、配置保存或下载成功各表示对应步骤完成」「配置写入与内核运行结果分开显示」；
- 功能条件单独一章：「账号、游戏授权、插件能力、远端服务、设备网络会影响实际操作」。

对 sff-droiddeck 的直接价值（**这正好命中交接记录里的坑**）：

- [`HISTORY/明天继续-交接记录.md`](../../HISTORY/明天继续-交接记录.md:42) 的状态面板里，「steam 为原版 ELF：Y」与「SLS 注入生效：N」混在一个列表里，用户无法判断是「没写成功」还是「写了但没生效」。
- [`决策记录.md`](决策记录.md:58) 已经明确 5 类产物 `Lua / config.yaml / ACF / manifest / vdf` 的「能否热生效」矩阵——这本身就是 FlSteamLua 的同款信息，只是还没有变成 UI 结构。
- 建议落盘结果对象分三组返回：`written`（文件已写、路径、摘要）、`effective`（是否需重启 / 是否需 `Plugins: yes` / 是否需 SLS 已注入）、`blocked`（缺 key、缺源、Steam 运行中）。Tkinter 面板按这三组分色渲染，不要合并成一列 Y/N。

### 3. 统一任务模型（进度 / 取消 / 日志 / 输出路径 / 重试）

出处：[`task_center.dart`](../../ORIGIN/FlSteamLua-master/lib/core/task_center.dart:90)

它的做法：`TaskCenter.run(title, action, retryable, exclusive)`，任务对象持有 `progress / message / logs / error / resultSummary / outputPath / cancellationRequested / canRetry`；页面离开后任务仍可在任务中心打开；`checkCancelled()` 在长流程每步抛出。

对 sff-droiddeck 的直接价值：

- Phase 7 的 `pipeline.py` + Phase 8 的 Tkinter 进度条，天然需要一个 `Job` 抽象：`sff_dd/jobs.py` 定义 `Job(id, title, status, progress, logs[], output_paths{}, error, retry)`；
- 你的 GUI 草图（[`半移植方案.md`](半移植方案.md:87)）已有「进度 + 日志 + 写入路径」三块，正好对应三字段；
- 实现要点：工作线程只写 Job，UI 用 `root.after(100, ...)` 拉取快照，**绝不让工作线程直接碰 Tk 控件**；取消用 `threading.Event`，每个网络/写盘步骤前 `if job.cancelled: return`。

### 4. 事务化落盘 + 快照回滚（写前备份、失败恢复）

出处：[`ARCHITECTURE.md`](../../ORIGIN/FlSteamLua-master/docs/ARCHITECTURE.md:65)「写入前保存原字节、摘要与不存在状态，失败回滚」；[`KERNEL_MANAGEMENT.md`](../../ORIGIN/FlSteamLua-master/docs/KERNEL_MANAGEMENT.md:21) 快照保留 10 份、失败备份不受数量限制

对 sff-droiddeck 的直接价值：

- 四条落盘通道里，`<Steam>/config/config.vdf`（depot key）与 `appmanifest_<appid>.acf` 都是**改用户既有文件**，写坏就是「Steam 库打不开」。你已确认必须停 Steam 才能写 vdf（[`半移植方案.md`](半移植方案.md:52)），这恰好给了做「备份 → 写 → 校验 → 失败回滚」的窗口。
- 建议 `sff_dd/txn.py`：`Transaction` 记录 `(path, existed, original_bytes, sha256)`，提供 `commit()` / `rollback()`；每个通道单独一个事务，pipeline 失败时逐层回滚，而不是「写一半退不回去」。

### 5. 下载器：`.part` + 断点 + 长度/摘要校验 + 原子提升

出处：[`download_manager.dart`](../../ORIGIN/FlSteamLua-master/lib/core/download_manager.dart:51)

它的做法：写 `${dest}.part`，`resume` 时按已有长度续传；`expectedBytes` 不符即报错；`verify` 回调（SHA-256）失败删除；成功后 `rename` 原子提升，再设 `outputPath`，重定向有回调校验。

对 sff-droiddeck 的直接价值：

- Phase 3 的 `.manifest` 下载、以及档位 B 的 chunk 下载，都可以直接照这个语义实现（纯标准库：`urllib.request` + `Range` 头 + `hashlib.sha256` + `os.replace`）；
- 尤其在 DroidDeck 上，网络中断是常态，`.part` 续传 + 原子 `os.replace` 能避免「manifest 半截落盘，Steam 读坏状态」。

### 6. 日志聚合 + 有界读取（诊断面板的正确做法）

出处：[`log_service.dart`](../../ORIGIN/FlSteamLua-master/lib/features/logs/log_service.dart:25)

它的做法：聚合「应用内存日志」与「各原生组件实际日志文件」，`maxEntries=2000`、`maxReadBytes=512KB`，按游标做增量读取，日志滚动后自动全量对账；读取失败作为 `LogReadIssue` 展示，而不是静默吞掉。

对 sff-droiddeck 的直接价值：

- [`HISTORY/明天继续-交接记录.md`](../../HISTORY/明天继续-交接记录.md:72) 的「方案 1：把 install.log 显示到面板」就是这个思路的最小版；建议做成通用组件 `read_log_tail(path, max_bytes=64KB)`，面板统一渲染「应用日志 + install.log + .SLSsteam.log」三个来源；
- 关键细节可照抄：**读取失败必须显示为一条 issue**，不要让异常变成空字符串（当前诊断区空白正是异常被吞的后果）。

---

## 三、次级借鉴点

| 点 | 出处 | 对 sff-droiddeck 的用法 |
|---|---|---|
| 清单固定（pin） | [`manifest_pins.dart`](../../ORIGIN/FlSteamLua-master/lib/features/library/manifest_pins.dart) | 生成 `ManifestIds` 时把 gid 记入固定表，源漂移时可复现；提供「固定/解除固定」 |
| 资源冲突排队 | [`resource_coordinator.dart`](../../ORIGIN/FlSteamLua-master/lib/core/resource_coordinator.dart:71) | 多通道写 `config.vdf` / `depotcache` / `plugins` 时，按路径前缀重叠检测串行化，避免并发写坏 |
| 组件来源抽象（GitHub/Gitee/自定义，包身份不共享） | [`KERNEL_MANAGEMENT.md`](../../ORIGIN/FlSteamLua-master/docs/KERNEL_MANAGEMENT.md:7) | 后续给 SLSsteam 做版本管理时，别把「同名版本」当同一包 |
| 残留清理与「净化」 | [`KERNEL_MANAGEMENT.md`](../../ORIGIN/FlSteamLua-master/docs/KERNEL_MANAGEMENT.md:29) | 「恢复原版 ELF / 清理旧 wrapper」已有雏形，可抽象为「组件恢复 + 残留扫描」两段 |
| 上游来源与许可留档 | [`UPSTREAMS.md`](../../ORIGIN/FlSteamLua-master/docs/UPSTREAMS.md) | 你已引用 SFF-main / DroidDeck-main，建议补一份「来源 / 版本 / 许可」表 |
| 每功能一份文档 + 双语 + 决策记录 | [`docs/`](../../ORIGIN/FlSteamLua-master/docs/README.md) | 你现在已有「方案 / 决策 / 实测 / 交接」四件套，只需把「验收判据」固化成每 Phase 一节 |
| 交付校验和 | [`README.md`](../../ORIGIN/FlSteamLua-master/README.md:52) | 发版附 SHA-256，设备侧安装前校验（尤其 `.so`） |

---

## 四、工程方法上的两条硬规则（值得写进本项目 `.agent`/文档）

出处：[`architecture.md`](../../ORIGIN/FlSteamLua-master/.agent/rules/architecture.md:24)

1. **边界只校验一次**：「在系统边界校验不可信输入（文件、网络负载、进程参数、持久化状态），内部调用只接收已校验的类型化值」。对 Python 侧意味着：解析 manifest 只读字节、校验长度/指纹，业务函数不再重复 try/except 兜底。
2. **禁止投机性兜底与兼容别名**：「不要加推测性的 fallback 路径、catch-all 包装、兼容别名」。这条与你当前的教训互补：**入口函数必须整体 `try/except` 防 UI 崩溃，但业务分支不要写「猜它可能是什么格式」的兜底**——两者不是一回事，别混淆。

另外它的 `DEBUGGING.md` 有两处细节值得抄：按「受影响核心逻辑」选择测试、用清单文件驱动测试集合（[`DEBUGGING.md`](../../ORIGIN/FlSteamLua-master/docs/DEBUGGING.md:52)），可以直接对应你 Windows 侧的 `--cli` 回归。

---

## 五、明确不建议照搬的部分

| 不要搬 | 原因 |
|---|---|
| Flutter + Riverpod + `prism_ui`/`flapp_ui` 分层 | 与「零打包成本、一个 shebang 脚本」的产品定案冲突 |
| QuickJS 沙箱脚本源（`flutter_qjs_next`） | 引入编译依赖，违反「只用标准库」；用**声明式 JSON 源 + 少量内置 Python hook** 替代即可覆盖 90% 场景 |
| Windows 专属边界（DPAPI、注册表、命名管道、`steam_worker.exe`） | DroidDeck 用文件权限 + 单进程即可；SecretStore 用「文件 600 + 不落盘明文」实现 |
| 启停 Steam / 改注册表 / 改 `steam.cfg` | 与「应用不控制 Steam、不改 droiddeck-env」的既有边界冲突，且插件侧已负责 |
| 成就 / 云存档 / 商店 / LAN 传输 / 补丁 | 超出「获取游戏」范围，是另一条产品线 |

---

## 六、落到本项目的实施建议（最小改动集）

按你的 Phase 计划插入，不改既有定案：

| 优先级 | 动作 | 对应 Phase | 产出文件 |
|---|---|---|---|
| P0 | 内容源声明化 + `--test-sources` | Phase 1/2 | `sff_dd/sources/` + `fetch.py` 子命令 |
| P0 | `Job` + 日志缓冲 + Tk 拉取 | Phase 7/8 | `sff_dd/jobs.py` |
| P0 | `.part` 下载 + 长度/摘要校验 + `os.replace` | Phase 3 | `sff_dd/manifest_dl.py` |
| P0 | 事务化写 vdf/acf + 备份回滚 | Phase 5/6 | `sff_dd/txn.py` |
| P1 | 结果三分区（written / effective / blocked） | Phase 8 | `app/main.py` 渲染层 |
| P1 | 通用日志尾部读取 + issue 展示 | Phase 8 | `sff_dd/logs.py` |
| P2 | 清单 pin 表 | Phase 4/6 | `sff_dd/pins.py` |
| P2 | 多通道写锁（路径前缀重叠检测） | Phase 7 | `sff_dd/locks.py` |
| P3 | 来源/许可/校验和文档 | 发布前 | `docs/上游与许可.md` |

---

## 七、结论

FlSteamLua 真正可迁移的是三件事，而不是代码：

1. **把「易变的东西」声明化**（内容源、能力、参数）——直接缓解你已实测的「源失效」痛点；
2. **把「写了」与「生效了」分开**——直接缓解交接记录里 N/Y 混淆、诊断空白的痛点；
3. **把落盘当事务做**（备份、校验、回滚、原子提升）——直接保护 `config.vdf`/`acf` 这类「写坏就开不了库」的文件。

其余（Flutter 架构、QuickJS、原生 worker）属于它的平台红利，对你只有参考意义。
