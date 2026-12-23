# D 加密授权（Denuvo Authorization）

> 2026-12-23 加入。参考 FlSteamLua `lib/features/patching/`（TXT / CW 3.0 / 票据校验 / 身份策略 / 备份记录），
> 落盘位置按 DroidDeck + SLSsteam 实际环境改为 SLS 票据缓存。
> 真实样本验证：`DEBUG/ticket/tickets.txt`（appid 2852190）与 `DEBUG/ticket/2358720.cw`（CW 3.0）均通过解析。

## 先用大白话说

有些游戏启动时会向 Steam 要一张“授权凭证”（票据）。只要用**真正拥有游戏的账号**在 SLSsteam 环境里启动并进入游戏一次，SLS 就会把这张凭证存进本机缓存（`~/.config/SLSsteam/cache/`）。之后切回**没有购买**的账号再启动游戏，SLS 会自动拿缓存的凭证来用。

这个插件页负责四件事：

1. 让你看到哪些游戏已经有凭证、来自谁；
2. 可选择导入别人导出的 TXT / CW 3.0 凭证（备份或迁移用）；
3. 导出本机凭证、清除凭证、恢复历史备份；
4. 可选的「自动模式」：启动时兜底检查一次，之后根据 Steam 日志里的游戏退出事件更新快照；默认关闭，避免在你不想要的时候后台操作。

## 1. 机制

SLSsteam（`sls-upstream/src/feats/ticket.cpp`）已内置票据缓存：

| 缓存文件（`<slsDir>/cache/`） | 字段 | 内容 |
|---|---|---|
| `ticket_<appid>.yaml` | `steamId`、`ticket` | AppTicket 原始字节（base64） |
| `encryptedTicket_<appid>.yaml` | `steamId`、`encryptedTicket`、`version: 2` | 序列化 `EncryptedAppTicket` protobuf（base64） |

* 拥有游戏的账号启动游戏时，SLS 收到成功响应即写缓存；
* 启动游戏前 `Ticket::launchApp` 读取 AppTicket 缓存并注入；加密票据请求失败时
  `recvEncryptedAppTicket` 用缓存改写响应；`hkClientUser_GetSteamId` 按缓存 `steamId` 自动伪装；
* 缓存按 AppID 命名、不按账号区分：切回未购买账号后文件仍在，因此「拥有者玩一次 → 切回 → 自动授权」成立；
* 「自动模式」默认关闭：关闭时不启动票据监听（不捕获、不恢复）；
  打开后启动时做一次兜底同步（捕获快照 + 补回缺失缓存），之后轻量监听 Steam `console_log.txt`
  的游戏退出事件（15 秒 stat 一次，有变化才解析 `Game process removed`），只对退出的 AppID
  更新 `<runtime>/tickets/snapshots/<appid>.json`，缓存缺失/不完整时用快照补回。
  手动「清除授权」会设置抑制标记，直到再次捕获到新票据或手动恢复。
* Steam 真拥有的游戏不参与 D 授权导入/导出/清除/恢复与自动票据：本轮列表隐藏、手动 RPC 返回
  `steam_owned` 拒绝，自动捕获/恢复和退出监听跳过（官方 Steam/SLS 直接处理，无需插件介入）。

## 2. 授权文件格式

### TXT

```text
appid: <数字>
appticket (<字节数> bytes): <hex>
eticket (<字节数> bytes): <hex>
```

* 兼容 UTF-8 BOM、`Extracted by FlSteamLua...` / `由 FlSteamLua...` 头部行、`#`/`//` 注释；
* 上限 2 MiB；校验字节数、AppTicket 内嵌 AppID（偏移表 → offset 16 → 全量扫描）、SteamID（offset 8 起 u64 LE）；
* 校验 ETicket 为合法 `EncryptedAppTicket` protobuf 且含字段 5（`encrypted_ticket`）。

### CW 3.0

* 文件：16 字节 IV + AES-256-CBC/PKCS7 密文；
* 密钥：`sha256(ASCII("af0a3329787c9e6a6f3a1b69f841fd09a67cdfcade8b182d67a4442357815f60"))`；
* 明文：16 字节头（`CWSQ` + created_timestamp u64 LE + json_length u32 LE）+ UTF-8 JSON；
* JSON：`format_version: "3.0"`、`metadata`（appid/steam_id/created_timestamp/expires_timestamp）、
  `auth_data`（app_ticket/encrypted_ticket/ticket_sizes）、`lua_script`、`extensions`；
* `expires_timestamp = created_timestamp + 1800` 是声明时效：**过期仅警告，不阻止应用**，
  是否生效需实际启动游戏验证；TXT 无有效期字段。

## 3. 模块

* `sff_dd/ticket_auth.py`：模型 / TXT / CW / 校验 / 加解密；
* `sff_dd/ticket_store.py`：SLS 缓存读写、备份回滚、自动快照与恢复、使用记录、文件扫描；
* `sff_dd/_aes_native.py`：新增 `encrypt_cbc` / `decrypt_cbc`（libcrypto EVP，PKCS7）；
* `main.py`：RPC `get_ticket_overview` / `scan_ticket_files` / `preview_ticket` / `apply_ticket` /
  `clear_ticket` / `export_ticket` / `list_ticket_backups` / `restore_ticket_backup` / `set_ticket_auto`；
* `src/components/pages/DenuvoPage.tsx`：侧栏「D加密授权」页。

## 4. 身份

`apply_ticket(identity=...)`：

* `ticket`（默认）：写入票据 AppTicket 内嵌所有者 SteamID；
* `preserve`：沿用现有缓存的 `steamId`（没有则用票据所有者）；
* `current`：写入当前登录账号的 SteamID64（来自 `loginusers.vdf` 的 `MostRecent=1` 或 `userdata` 兜底）。

## 5. 落盘与安全

* 插件目录（`<DECKY_PLUGIN_RUNTIME_DIR>/tickets/`）：
  * `backups/<appid>/<ns>.json`：改动前原始缓存文件（含不存在状态），权限 0600；
  * `snapshots/<appid>.json`：自动捕获的最新完整快照；
  * `records.json`：使用记录，最多 100 条；
  * `state.json`：`autoRestore` 自动模式开关（默认 `false`，不启动票据监听）、`suppressed`（手动清除抑制）；
* 所有写操作串行（可重入锁），先备份再原子写（tmp + fsync + os.replace），回读校验失败整组回滚；
* 不记录票据字节到日志，备份/导出文件按 0600 创建，不联网上传。

## 6. 测试

`tests/test_tickets.py`：TXT/CW 往返与错误分支、真实样本（存在时）、缓存 YAML/状态/身份、备份回滚、
清除/抑制/自动快照/自动恢复、记录上限、扫描过滤、RPC 全流程。
