import { callable } from "@decky/api";

// SFF: 后端方法面全部重定义（原上游 provider/key/CDP 接口已删除）。
// 对应后端 main.py Plugin 类的 async 方法。

export interface EnvironmentResult {
  ok: boolean;
  engine: boolean;
  steamRoot: string;
  slsDir: string;
  cdnHost: string;
  cdnHosts?: string[];
  workDir: string;
  workers?: number;
  workersSetting?: number;
  workersAuto?: number;
  workersChoices?: number[];
  userKeys?: number;
  pythonVersion?: string;
  engineError?: string;
}

export interface GameSearchResult {
  appId: string;
  name: string;
  image: string;
  price: string;
}

export interface SearchGamesResponse {
  ok: boolean;
  message?: string;
  results: GameSearchResult[];
}

export interface JobSnapshot {
  id: string;
  kind: string;
  appId: string;
  name: string;
  status: "queued" | "running" | "done" | "failed" | "cancelled";
  phase: string;
  bytesDone: number;
  bytesTotal: number;
  speed?: number;
  error: string;
  startedAt: number;
  finishedAt: number;
  cancelled: boolean;
  extra?: Record<string, any>;
  logs: string[];
}

export interface JobsResponse {
  ok: boolean;
  jobs: JobSnapshot[];
}

export interface InstalledGame {
  appid: string;
  name: string;
  installdir: string;
  library_index: number | null;
  library_path: string | null;
  acf_path: string | null;
  size_on_disk: number;
  size_from_depots: number;
  depots: string[];
  game_dir: string | null;
  files_present: boolean;
}

export interface InstalledResponse {
  ok: boolean;
  message?: string;
  items?: InstalledGame[];
}

export interface SteamManifestIdsResponse {
  ok: boolean;
  code?: string;
  message?: string;
  appId?: string;
  gids?: Record<string, string>;
  sizes?: Record<string, string>;
  depots?: Record<string, { dlcAppId?: string; target?: string }>;
  dlcChecked?: string[];
  dlcFailed?: string[];
  branchUpdated?: Record<string, number>;
}

export const getEnvironment = callable<[], EnvironmentResult>("get_environment");
export const probeCdn = callable<
  [], { ok: boolean; host: string; probing?: boolean; message?: string }
>("probe_cdn");
export const setCdnHost = callable<
  [host: string], { ok: boolean; host?: string; message?: string }
>("set_cdn_host");
export const setWorkers = callable<
  [value: number],
  { ok: boolean; workers?: number; effective?: number; message?: string }
>("set_workers");

// ---------------- key 池（depotkeys.db） ----------------
export interface KeyPoolInfo {
  json_path: string;
  json_exists: boolean;
  json_size: number;
  json_mtime: number;
  db_path: string;
  db_exists: boolean;
  db_size: number;
  db_mtime: number;
  db_count: number;
}

export interface KeyPoolRefreshState {
  phase: "idle" | "download" | "build" | "done" | "error";
  got: number;
  total: number;
  error: string;
  url: string;
  count: number;
  started: number;
  finished: number;
}

export interface KeyPoolResponse {
  ok: boolean;
  message?: string;
  info?: KeyPoolInfo;
  refresh?: KeyPoolRefreshState;
}

export const getKeyPool = callable<[], KeyPoolResponse>("get_key_pool");
export const startKeyPoolRefresh = callable<
  [], { ok: boolean; message?: string; already?: boolean; refresh?: KeyPoolRefreshState }
>("start_key_pool_refresh");
export const keyPoolRefreshStatus = callable<
  [], { ok: boolean; refresh?: KeyPoolRefreshState }
>("key_pool_refresh_status");

// 全库扫描 / 版本固定
export interface AllGameItem {
  appid: string;
  name: string;
  installdir: string;
  library_index: number | null;
  size_on_disk: number;
  files_present: boolean;
  pinned: boolean; // 该游戏各 depot 是否已在 config.yaml 的 ManifestIds 锁定
  buildid: string;
}

export interface RegisterResult {
  ok: boolean;
  message?: string;
  report?: string[];
  warnings?: string[];
}

export const listAllGames = callable<
  [], { ok: boolean; message?: string; items?: AllGameItem[] }
>("list_all_games");
export const pinManifests = callable<
  [appId: string, pinned: boolean], RegisterResult
>("pin_manifests");
export const getJobs = callable<[], JobsResponse>("get_jobs");
export const searchGames = callable<
  [query: string, lang: string], SearchGamesResponse
>("search_games");
export const getSteamManifestIds = callable<
  [appId: string], SteamManifestIdsResponse
>("get_steam_manifest_ids");
export const startInstall = callable<
  [appId: string, name: string], { ok: boolean; jobId?: string; code?: string; message?: string }
>("start_install");
export const startUninstall = callable<
  [appId: string, deep: boolean], { ok: boolean; jobId?: string; code?: string; message?: string }
>("start_uninstall");
export const cancelJob = callable<
  [jobId: string], { ok: boolean }
>("cancel_job");
export const pauseJob = callable<
  [jobId: string], { ok: boolean }
>("pause_job");
export const resumeJob = callable<
  [jobId: string], { ok: boolean; jobId?: string; code?: string; message?: string }
>("resume_job");
export const startVerify = callable<
  [appId: string, name: string], { ok: boolean; jobId?: string; code?: string; message?: string }
>("start_verify");

// 0.1.42：SteamStub 壳（.bind 段）检测 / 一键脱壳
export interface SteamstubExe {
  rel: string;
  size: number;
  packed: boolean;
  /** 0.1.43：exe 当前无 .bind 且旁边留着 .bak_stub（之前脱过壳） */
  unpacked?: boolean;
}

export interface SteamstubProbeResponse {
  ok: boolean;
  code?: string;
  message?: string;
  hasSteamstub?: boolean;
  packedCount?: number;
  /** 0.1.43：已脱壳的 exe 数量 / 相对路径列表（A 键菜单显示「已脱壳」） */
  unpackedCount?: number;
  unpackedExes?: string[];
  exeCount?: number;
  exes?: SteamstubExe[];
  gameDir?: string;
}

export const probeSteamstub = callable<
  [appId: string], SteamstubProbeResponse
>("probe_steamstub");
export const startUnpack = callable<
  [appId: string, name: string], { ok: boolean; jobId?: string; code?: string; message?: string }
>("start_unpack");
export const ackSteamstubPrompt = callable<
  [jobId: string], { ok: boolean; code?: string }
>("ack_steamstub_prompt");
export const removeJob = callable<
  [jobId: string], { ok: boolean; message?: string }
>("remove_job");
export const listInstalled = callable<[], InstalledResponse>("list_installed");

// 中断任务（上次未完成，可断点续传）
export interface InterruptedJob {
  id: string;
  kind: string;
  appid: string;
  name: string;
  bytesDone: number;
  bytesTotal: number;
  startedAt: number;
}
export const getInterrupted = callable<
  [], { ok: boolean; message?: string; items?: InterruptedJob[] }
>("get_interrupted");
export const dismissInterrupted = callable<
  [], { ok: boolean; message?: string }
>("dismiss_interrupted");

// 论坛 lua 导入（SteamTools 语法）：提取 depot key 存用户库 + setManifestid 固定版本
export interface LuaDepotSummary {
  depotId: string;
  hasKey: boolean;
  keyKnown: boolean;
  gid: string;
}

export interface LuaDlcSummary {
  appid: string;
  name: string;
  installdir: string;
  depots: string[];
  gids: number;
}

// lua 配套的本地 manifest（同目录散放 / zip 内）——只在本次安装用
export interface LuaLocalManifestItem {
  depotId: string;
  gid: string;
  file: string;
  from?: string;
  appid?: string;
}

export interface LuaLocalManifests {
  sources?: string[];
  found?: number;
  matched?: LuaLocalManifestItem[];
  invalid?: { file: string; reason: string }[];
  wouldPin?: LuaLocalManifestItem[];
  conflicts?: { depotId: string; gids: string[]; files: string[] }[];
  warnings?: string[];
}

export interface LuaPreviewResponse {
  ok: boolean;
  message?: string;
  appid?: string;
  filename?: string;
  keysCount?: number;
  newKeys?: number;
  gidsCount?: number;
  tokensCount?: number;
  appids?: string[];
  depots?: LuaDepotSummary[];
  dlcs?: LuaDlcSummary[];
  localManifests?: LuaLocalManifests;
  warnings?: string[];
}

export interface LuaImportResponse {
  ok: boolean;
  message?: string;
  appid?: string;
  addedKeys?: number;
  updatedKeys?: number;
  gidsCount?: number;
  tokensCount?: number;
  dlcs?: string[];
  localManifests?: LuaLocalManifests;
  warnings?: string[];
}

// 自动扫描下载目录里的 lua / 含 lua 的 zip（避免手输路径）
export interface LuaFileItem {
  path: string;
  name: string;
  size: number;
  mtime: number;
  appid: string;
  kind?: string;
  luaName?: string;
  manifestCount?: number;
}

export interface LuaFileListResponse {
  ok: boolean;
  message?: string;
  dirs?: string[];
  files?: LuaFileItem[];
}

export const listLuaFiles = callable<[], LuaFileListResponse>("list_lua_files");
export const previewLua = callable<
  [text: string, path: string], LuaPreviewResponse
>("preview_lua");
export const importLua = callable<
  [appId: string, text: string, path: string], LuaImportResponse
>("import_lua");

// ---------------- 方案 A：存档手动云同步（WebDAV） ----------------
// 与 Steam 自己的云无关：只把 userdata/<账号>/<appid>/remote 与 WebDAV 双向搬运。
export interface CloudSyncConfig {
  url: string;
  username: string;
  password: string;
  key_prefix: string;
  allow_insecure_http: boolean;
  allow_insecure_tls: boolean;
}

export interface CloudSaveFile {
  rel: string;
  size: number;
  sha256?: string;
  mtime: number;
}

export interface CloudSaveSide {
  account: string;
  appid: string;
  files: CloudSaveFile[];
  file_count: number;
  total_size: number;
  latest_mtime: number;
}

export type CloudSyncState =
  | "empty" | "in_sync" | "local_only" | "remote_only"
  | "local_newer" | "remote_newer" | "conflict";

export interface CloudCompareResult {
  state: CloudSyncState;
  local_only: string[];
  remote_only: string[];
  same: string[];
  changed_local: string[];
  changed_remote: string[];
  conflict: string[];
}

export interface CloudSyncRow {
  account: string;
  appid: string;
  local: CloudSaveSide | null;
  remote: CloudSaveSide | null;
  state: string;
  compare: CloudCompareResult;
  /** Steam 真拥有（官方云接管）→ 方案 A 自动禁用 */
  ownedBySteam?: boolean;
  /** 用户对该 appid 手动「强制启用」过 */
  forced?: boolean;
  /** 该游戏此刻正在运行（拉取会被禁用） */
  running?: boolean;
}

export interface CloudBackupItem {
  account: string;
  appid: string;
  name: string;
  path: string;
  file_count: number;
  total_size: number;
  mtime: number;
}

export interface CloudRedirectStatus {
  enabled: boolean;
  reasons: string[];
  config_path: string;
  provider: string;
}

export interface CloudSyncResponse {
  ok: boolean;
  code?: string;
  message?: string;
  configured?: boolean;
  config?: CloudSyncConfig;
  steamRoot?: string;
  steamRunning?: boolean;
  cloudredirect?: CloudRedirectStatus;
  /** 0.1.31：当前登录的 Steam 账号（页面只列 / 只同步这个账号的存档） */
  currentAccount?: string;
  rows?: CloudSyncRow[];
  localAccounts?: string[];
  remoteAccounts?: string[];
  remoteError?: string;
  backups?: CloudBackupItem[];
  backupDir?: string;
  /** 自动同步开关（游戏退出自动上传 + 定时自动拉取） */
  autoSync?: boolean;
  runningAppids?: string[];
  /** {"账号/AppID": {upload, download}} 上次同步时间（POSIX 秒） */
  lastSync?: Record<string, { upload?: number; download?: number }>;
  forceAppids?: string[];
}

export const getCloudSync = callable<[], CloudSyncResponse>("get_cloud_sync");
export const setCloudSyncConfig = callable<
  [url: string, username: string, password: string, keyPrefix: string,
   allowHttp: boolean, allowTls: boolean],
  { ok: boolean; code?: string; message?: string; config?: CloudSyncConfig }
>("set_cloud_sync_config");
export const testCloudSync = callable<
  [],
  { ok: boolean; code?: string; message?: string; url?: string;
    prefix?: string; prefix_created?: boolean; entries?: number }
>("test_cloud_sync");
export const startCloudSync = callable<
  [account: string, appId: string, op: string, name: string, prune: boolean],
  { ok: boolean; jobId?: string; code?: string; message?: string }
>("start_cloud_sync");
export const restoreCloudBackup = callable<
  [account: string, appId: string, backupName: string],
  { ok: boolean; code?: string; message?: string;
    restored?: string; target?: string; safetyBackup?: string; warning?: string }
>("restore_cloud_backup");
export const setCloudSyncAuto = callable<
  [enabled: boolean],
  { ok: boolean; code?: string; message?: string; autoSync?: boolean }
>("set_cloud_sync_auto");
export const setCloudSyncForce = callable<
  [appId: string, force: boolean],
  { ok: boolean; code?: string; message?: string; forceAppids?: string[] }
>("set_cloud_sync_force");

// ---------------- D加密授权（SLS 票据缓存 / 自动快照 / 手动导入导出） ----------------
export interface TicketInfo {
  appId: string;
  steamId: string;
  source: string;
  format: string;
  formatVersion: string;
  appTicketBytes: number;
  eTicketBytes: number;
  eTicketVersion: number;
  encryptedPayloadBytes: number;
  createdAt: number;
  expiresAt: number;
  hasValidity: boolean;
  expired: boolean;
  remainingSeconds: number;
}

export interface TicketSlotState {
  exists: boolean;
  valid: boolean;
  bytes: number;
  yamlSteamId: string;
  ownerSteamId: string;
  error: string;
}

export interface TicketCacheState {
  appId: string;
  cacheDir: string;
  ticketPath: string;
  encryptedPath: string;
  status: "full" | "partial" | "invalid" | "none" | string;
  full: boolean;
  ownerSteamId: string;
  yamlSteamId: string;
  identityMismatch: boolean;
  error: string;
  ticket: TicketSlotState;
  encryptedTicket: TicketSlotState;
}

export interface TicketRecord {
  appId: string;
  gameName: string;
  steamId: string;
  ownerSteamId: string;
  source: string;
  formatVersion: string;
  formatLabel?: string;
  operation: string;
  identityMode: string;
  appliedAt: number;
  createdAt: number;
  expiresAt: number;
  expiredAtApply: boolean;
  appTicketBytes: number;
  eTicketBytes: number;
  eTicketVersion?: number;
}

export interface TicketSnapshotMeta {
  exists: boolean;
  error?: string;
  createdAt?: number;
  ownerSteamId?: string;
  steamId?: string;
  gameName?: string;
  id?: string;
}

export interface TicketRow {
  appId: string;
  name: string;
  installed: boolean;
  status: string;
  full: boolean;
  error: string;
  ownerSteamId: string;
  yamlSteamId: string;
  identityMismatch: boolean;
  ticket: TicketSlotState;
  encryptedTicket: TicketSlotState;
  source: string;
  lastRecord?: TicketRecord | null;
  snapshot?: TicketSnapshotMeta;
  suppressed: boolean;
  inCache?: boolean;
}

export interface TicketBackupItem {
  id: string;
  appId: string;
  kind: "backup" | "snapshot" | string;
  operation: string;
  createdAt: number;
  hasTicket: boolean;
  hasEncrypted: boolean;
  ticketBytes: number;
  eTicketBytes: number;
  ownerSteamId: string;
  steamId: string;
  gameName: string;
  source: string;
}

export interface TicketOverviewResponse {
  ok: boolean;
  code?: string;
  message?: string;
  steamRoot?: string;
  slsDir?: string;
  cacheDir?: string;
  baseDir?: string;
  currentAccount?: string;
  currentSteamId64?: string;
  autoRestore?: boolean;
  rows?: TicketRow[];
  backups?: TicketBackupItem[];
  records?: TicketRecord[];
}

export interface TicketFileItem {
  path: string;
  name: string;
  size: number;
  mtime: number;
  kind: "cw" | "txt" | string;
  appid?: string;
}

export interface TicketScanResponse {
  ok: boolean;
  code?: string;
  message?: string;
  dirs?: string[];
  files?: TicketFileItem[];
}

export interface TicketIdentityOption {
  steamId: string;
  available: boolean;
  label?: string;
}

export interface TicketPreviewResponse {
  ok: boolean;
  code?: string;
  message?: string;
  ticket?: TicketInfo;
  current?: TicketCacheState;
  identityOptions?: Record<string, TicketIdentityOption>;
  defaultIdentity?: string;
  warnings?: string[];
  currentAccount?: string;
  currentSteamId64?: string;
}

export interface TicketApplyResponse {
  ok: boolean;
  code?: string;
  message?: string;
  appId?: string;
  gameName?: string;
  ownerSteamId?: string;
  yamlSteamId?: string;
  identityMismatch?: boolean;
  backupId?: string;
  warnings?: string[];
  ticket?: TicketInfo;
}

export interface TicketClearResponse {
  ok: boolean;
  code?: string;
  message?: string;
  appId?: string;
  gameName?: string;
  changed?: boolean;
  suppressed?: boolean;
  backupId?: string;
  warnings?: string[];
}

export interface TicketExportResponse {
  ok: boolean;
  code?: string;
  message?: string;
  appId?: string;
  steamId?: string;
  format?: string;
  path?: string;
  bytes?: number;
  warning?: string;
}

export interface TicketRestoreResponse {
  ok: boolean;
  code?: string;
  message?: string;
  appId?: string;
  gameName?: string;
  backupId?: string;
  kind?: string;
  changed?: boolean;
  hasTicket?: boolean;
  hasEncrypted?: boolean;
  warnings?: string[];
}

export interface TicketBackupListResponse {
  ok: boolean;
  code?: string;
  message?: string;
  items?: TicketBackupItem[];
}

export const getTicketOverview = callable<[], TicketOverviewResponse>("get_ticket_overview");
export const scanTicketFiles = callable<[], TicketScanResponse>("scan_ticket_files");
export const previewTicket = callable<
  [text: string, path: string], TicketPreviewResponse
>("preview_ticket");
export const applyTicket = callable<
  [text: string, path: string, identity: string, name: string], TicketApplyResponse
>("apply_ticket");
export const clearTicket = callable<
  [appId: string, name: string], TicketClearResponse
>("clear_ticket");
export const exportTicket = callable<
  [appId: string, format: string, path: string], TicketExportResponse
>("export_ticket");
export const listTicketBackups = callable<
  [appId: string], TicketBackupListResponse
>("list_ticket_backups");
export const restoreTicketBackup = callable<
  [backupId: string, name: string], TicketRestoreResponse
>("restore_ticket_backup");
export const setTicketAuto = callable<
  [enabled: boolean], { ok: boolean; code?: string; message?: string; autoRestore?: boolean }
>("set_ticket_auto");
