import { ConfirmModal, DialogButton, Focusable, Menu, MenuItem, TextField, showContextMenu, showModal } from "@decky/ui";
import { useEffect, useState, type CSSProperties } from "react";
import {
  FaCheckCircle, FaExclamationTriangle, FaFileAlt, FaHistory, FaKey, FaLock,
  FaSyncAlt,
} from "react-icons/fa";
import {
  applyTicket, clearTicket, exportTicket, getTicketOverview, previewTicket,
  restoreTicketBackup, scanTicketFiles, setTicketAuto,
} from "../../backend";
import type {
  TicketBackupItem, TicketFileItem, TicketOverviewResponse, TicketPreviewResponse,
  TicketRow,
} from "../../backend";
import { formatBytes, usePollingAny } from "../../lib/store";
import { GameArt } from "../ui/GameArt";
import {
  ActionButton, Chip, Column, EmptyState, Muted, Row, SectionTitle, Tag,
  UiStyles,
} from "../ui/primitives";

// SFF: D加密授权（Denuvo Authorization）页。
// 主线是 SLSsteam 自带的票据缓存自动流程：拥有者账号启动游戏一次 → SLS 落盘
// ticket_<appid>.yaml / encryptedTicket_<appid>.yaml；本插件后台自动快照、
// 缓存缺失时自动补回。手动导入/导出（FlSteamLua TXT / CW 3.0）作为兜底与迁移。

const STATUS_META: Record<string, { label: string; color: string }> = {
  full: { label: "授权可用", color: "#5cba47" },
  partial: { label: "票据不完整", color: "#f5a623" },
  invalid: { label: "缓存无效", color: "#e05a5a" },
  none: { label: "无票据", color: "#8b929a" },
};

const SOURCE_LABELS: Record<string, string> = {
  manual: "手动导入",
  auto: "自动捕获",
  auto_restore: "自动恢复",
  restored: "备份恢复",
  cache: "本机缓存",
};

const OP_LABELS: Record<string, string> = {
  apply: "导入应用",
  clear: "清除授权",
  restore: "恢复备份",
  auto_restore: "自动恢复",
};

const RECORD_SOURCE_LABELS: Record<string, string> = {
  txt: "TXT",
  cw: "CW",
  auto: "自动捕获",
  backup: "备份",
  snapshot: "自动快照",
  cache: "本机缓存",
};

function fmtTime(ts?: number): string {
  if (!ts) return "-";
  try {
    return new Date(ts * 1000).toLocaleString();
  } catch {
    return "-";
  }
}

function banner(color: string): CSSProperties {
  return {
    borderRadius: 8, padding: "8px 12px", marginBottom: 10, fontSize: "12px",
    lineHeight: 1.4, color, background: `${color}1f`, border: `1px solid ${color}55`,
    whiteSpace: "pre-wrap",
  };
}

function statusMeta(status: string): { label: string; color: string } {
  return STATUS_META[status] ?? { label: status || "未知", color: "#8b929a" };
}

function rowTitle(row: Pick<TicketRow, "name" | "appId">): string {
  return row.name ? `${row.name}（${row.appId}）` : `AppID ${row.appId}`;
}

function backupKindLabel(kind: string): string {
  return kind === "snapshot" ? "自动快照" : "操作前备份";
}

function backupContentLabel(b: TicketBackupItem): string {
  if (b.hasTicket && b.hasEncrypted) return "完整票据";
  if (b.hasTicket) return "仅 AppTicket";
  if (b.hasEncrypted) return "仅 ETicket";
  return "空（无票据文件）";
}

function opLabel(op: string): string {
  return OP_LABELS[op] ?? (op || "-");
}

function sourceText(source: string): string {
  return RECORD_SOURCE_LABELS[source] ?? (source || "-");
}

function PreviewBox({ preview, identity, setIdentity }: {
  preview: TicketPreviewResponse;
  identity: string;
  setIdentity: (key: string) => void;
}) {
  const ticket = preview.ticket;
  if (!ticket) return null;
  const current = preview.current;
  const options = Object.entries(preview.identityOptions ?? {}).filter(
    ([, opt]) => opt.available);
  return (
    <div style={{
      border: "1px solid rgba(255,255,255,0.12)", borderRadius: 8,
      padding: 10, display: "flex", flexDirection: "column", gap: 6,
      background: "rgba(255,255,255,0.03)",
    }}>
      <Row style={{ flexWrap: "wrap", gap: 6 }}>
        <Tag color="#1a9fff">AppID {ticket.appId}</Tag>
        <Tag>{ticket.format}</Tag>
        <Tag>所有者 {ticket.steamId}</Tag>
        <Tag>AppTicket {ticket.appTicketBytes} B</Tag>
        <Tag>ETicket {ticket.eTicketBytes} B</Tag>
        <Tag>ETicket v{ticket.eTicketVersion}</Tag>
        {ticket.hasValidity ? (
          ticket.expired
            ? <Tag color="#e05a5a">CW 已过期</Tag>
            : <Tag color="#5cba47">CW 有效</Tag>
        ) : (
          <Tag color="#8b929a">无有效期字段</Tag>
        )}
      </Row>
      {ticket.hasValidity ? (
        <Muted>
          CW 声明有效期：创建 {fmtTime(ticket.createdAt)} → 到期 {fmtTime(ticket.expiresAt)}
          {ticket.expired
            ? "（已过期，仍可应用，是否生效需启动游戏验证）"
            : `（剩余约 ${Math.max(0, Math.floor(ticket.remainingSeconds / 60))} 分钟）`}
        </Muted>
      ) : (
        <Muted>TXT 不含有效期信息；本机缓存与自动快照不受 CW 30 分钟声明限制。</Muted>
      )}
      {current ? (
        <Row style={{ flexWrap: "wrap", gap: 6 }}>
          <Muted>当前缓存：</Muted>
          <Tag color={statusMeta(current.status).color}>{statusMeta(current.status).label}</Tag>
          {current.ownerSteamId ? <Tag>所有者 {current.ownerSteamId}</Tag> : null}
          {current.yamlSteamId && current.yamlSteamId !== current.ownerSteamId
            ? <Tag color="#f5a623">显示身份 {current.yamlSteamId}</Tag> : null}
          {current.error ? <Muted style={{ color: "#e05a5a" }}>{current.error}</Muted> : null}
        </Row>
      ) : null}
      {(preview.warnings ?? []).map((w, i) => (
        <Row key={i} style={{ alignItems: "flex-start", gap: 6 }}>
          <FaExclamationTriangle color="#f5a623" style={{ marginTop: 2, flex: "0 0 auto" }} />
          <Muted style={{ color: "#f5a623" }}>{w}</Muted>
        </Row>
      ))}
      <div>
        <Muted style={{ marginBottom: 4 }}>写入 SLS 缓存时使用的 SteamID：</Muted>
        <Row style={{ flexWrap: "wrap", gap: 6 }}>
          {options.map(([key, opt]) => (
            <Chip
              key={key}
              label={`${opt.label ?? key} · ${opt.steamId}`}
              selected={identity === key}
              onClick={() => setIdentity(key)}
            />
          ))}
        </Row>
      </div>
    </div>
  );
}

export function DenuvoPage() {
  const [data, refresh, loading, rpcError] = usePollingAny<TicketOverviewResponse>(
    () => getTicketOverview().then((r) => {
      if (!r.ok) throw new Error(r.message || "读取 D 加密授权状态失败");
      return r;
    }),
    15000,
  );
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const [errMsg, setErrMsg] = useState("");

  const [importOpen, setImportOpen] = useState(false);
  const [ticketFiles, setTicketFiles] = useState<TicketFileItem[]>([]);
  const [scanDirs, setScanDirs] = useState<string[]>([]);
  const [scanning, setScanning] = useState(false);
  const [scanMsg, setScanMsg] = useState("");
  const [selectedPath, setSelectedPath] = useState("");
  const [pathInput, setPathInput] = useState("");
  const [textInput, setTextInput] = useState("");
  const [previewBusy, setPreviewBusy] = useState(false);
  const [previewMsg, setPreviewMsg] = useState("");
  const [preview, setPreview] = useState<TicketPreviewResponse | null>(null);
  const [identity, setIdentity] = useState("ticket");
  const [showRecords, setShowRecords] = useState(false);

  const clearBanners = () => {
    setMsg("");
    setErrMsg("");
  };

  const doScan = async () => {
    if (scanning) return;
    setScanning(true);
    setScanMsg("");
    try {
      const r = await scanTicketFiles();
      if (!r.ok) {
        setTicketFiles([]);
        setScanDirs(r.dirs ?? []);
        setScanMsg("扫描失败：" + (r.message ?? "未知错误"));
        return;
      }
      const files = r.files ?? [];
      setTicketFiles(files);
      setScanDirs(r.dirs ?? []);
      if (!files.length) {
        setScanMsg("下载目录里没找到 .cw 或授权 TXT 文件（已查："
          + ((r.dirs ?? []).join("、") || "无可用目录") + "）");
      }
    } catch (e) {
      setTicketFiles([]);
      setScanMsg("扫描失败：" + String(e));
    } finally {
      setScanning(false);
    }
  };

  useEffect(() => {
    if (importOpen) void doScan();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [importOpen]);

  const doPreview = async (pathOverride?: string) => {
    if (previewBusy) return;
    const usePath = (pathOverride !== undefined ? pathOverride : pathInput).trim();
    const useText = pathOverride !== undefined ? "" : textInput;
    if (pathOverride !== undefined) {
      setSelectedPath(pathOverride);
      setPathInput(pathOverride);
      setTextInput("");
    }
    if (!useText.trim() && !usePath) {
      setPreviewMsg("请选择扫描到的文件，或填写/粘贴授权内容。");
      return;
    }
    setPreviewBusy(true);
    setPreviewMsg("");
    setPreview(null);
    clearBanners();
    try {
      const r = await previewTicket(useText, usePath);
      if (!r.ok) {
        setPreviewMsg("解析失败：" + (r.message ?? "未知错误"));
        return;
      }
      setPreview(r);
      setIdentity(r.defaultIdentity || "ticket");
    } catch (e) {
      setPreviewMsg("解析失败：" + String(e));
    } finally {
      setPreviewBusy(false);
    }
  };

  const doApply = async () => {
    if (busy || previewBusy || !preview?.ticket) return;
    const option = preview.identityOptions?.[identity];
    if (option && !option.available) {
      setPreviewMsg("所选身份当前不可用，请换一个身份。");
      return;
    }
    setBusy(true);
    setPreviewMsg("");
    clearBanners();
    try {
      const r = await applyTicket(textInput, pathInput.trim(), identity, "");
      if (!r.ok) {
        setPreviewMsg("应用失败：" + (r.message ?? "未知错误"));
        return;
      }
      const warn = (r.warnings ?? []).length ? "（" + (r.warnings ?? []).join("；") + "）" : "";
      setMsg((r.message ?? "已写入 SLS 票据缓存。") + " " + (r.gameName || ("AppID " + (r.appId ?? ""))) + warn);
      setPreview(null);
      setTextInput("");
      setPathInput("");
      setSelectedPath("");
      setImportOpen(false);
      refresh();
    } catch (e) {
      setPreviewMsg("应用失败：" + String(e));
    } finally {
      setBusy(false);
    }
  };

  const runClear = async (row: TicketRow) => {
    if (busy) return;
    setBusy(true);
    clearBanners();
    try {
      const r = await clearTicket(row.appId, row.name);
      if (!r.ok) {
        setErrMsg("清除失败：" + (r.message ?? "未知错误"));
        return;
      }
      const warn = (r.warnings ?? []).length ? "（" + (r.warnings ?? []).join("；") + "）" : "";
      setMsg((r.message ?? "已清除授权。") + " " + rowTitle(row) + warn);
      refresh();
    } catch (e) {
      setErrMsg("清除失败：" + String(e));
    } finally {
      setBusy(false);
    }
  };

  const doClear = (row: TicketRow) => {
    if (busy) return;
    showModal(
      <ConfirmModal
        strTitle={"清除「" + rowTitle(row) + "」的授权？"}
        strDescription={"将删除 SLS 缓存里的 AppTicket / ETicket，并抑制自动恢复，直到有账号再次启动该游戏或你手动恢复。清除前会自动备份。已启动的游戏请先退出。"}
        strOKButtonText="清除授权"
        strCancelButtonText="取消"
        bDestructiveWarning
        onOK={() => { void runClear(row); }}
        onCancel={() => undefined}
      />
    );
  };

  const doExport = async (row: TicketRow, format: "txt" | "cw") => {
    if (busy) return;
    setBusy(true);
    clearBanners();
    try {
      const r = await exportTicket(row.appId, format, "");
      if (!r.ok) {
        setErrMsg("导出失败：" + (r.message ?? "未知错误"));
        return;
      }
      setMsg((r.message ?? "已导出") + (r.warning ? "\n" + r.warning : ""));
    } catch (e) {
      setErrMsg("导出失败：" + String(e));
    } finally {
      setBusy(false);
    }
  };

  const runRestore = async (b: TicketBackupItem) => {
    if (busy) return;
    setBusy(true);
    clearBanners();
    try {
      const r = await restoreTicketBackup(b.id, b.gameName || "");
      if (!r.ok) {
        setErrMsg("恢复失败：" + (r.message ?? "未知错误"));
        return;
      }
      const warn = (r.warnings ?? []).length ? "（" + (r.warnings ?? []).join("；") + "）" : "";
      setMsg((r.message ?? "已恢复缓存。") + " AppID " + (r.appId ?? b.appId) + warn);
      refresh();
    } catch (e) {
      setErrMsg("恢复失败：" + String(e));
    } finally {
      setBusy(false);
    }
  };

  const doRestore = (b: TicketBackupItem) => {
    if (busy) return;
    const title = b.gameName ? `${b.gameName}（${b.appId}）` : `AppID ${b.appId}`;
    const content = backupContentLabel(b);
    showModal(
      <ConfirmModal
        strTitle={"恢复「" + title + "」的" + backupKindLabel(b.kind) + "？"}
        strDescription={"备份时间：" + fmtTime(b.createdAt) + "；内容：" + content
          + "。恢复前会再次备份当前缓存；恢复后退出并重新启动游戏生效。"}
        strOKButtonText="恢复"
        strCancelButtonText="取消"
        onOK={() => { void runRestore(b); }}
        onCancel={() => undefined}
      />
    );
  };

  const doToggleAuto = async () => {
    if (busy) return;
    setBusy(true);
    clearBanners();
    try {
      const next = !(data?.autoRestore ?? false);
      const r = await setTicketAuto(next);
      if (!r.ok) {
        setErrMsg("设置失败：" + (r.message ?? "未知错误"));
        return;
      }
      setMsg(next
        ? "自动模式已打开：启动兜底同步 + 监听游戏退出事件"
        : "自动模式已关闭：退出事件监听已停止，手动导入/导出/恢复仍可用");
      refresh();
    } catch (e) {
      setErrMsg("设置失败：" + String(e));
    } finally {
      setBusy(false);
    }
  };

  const openRowMenu = (row: TicketRow, e: MouseEvent) => {
    const title = rowTitle(row);
    showContextMenu(
      <Menu label={title}>
        <MenuItem onSelected={() => {
          setImportOpen(true);
          clearBanners();
        }}>
          导入授权文件（TXT / CW）
        </MenuItem>
        <MenuItem disabled={busy || !row.full} onSelected={() => void doExport(row, "txt")}>
          导出 TXT（长期保存/自用）
        </MenuItem>
        <MenuItem disabled={busy || !row.full} onSelected={() => void doExport(row, "cw")}>
          导出 CW（分享用，30 分钟声明）
        </MenuItem>
        <MenuItem
          tone="destructive"
          disabled={busy || row.status === "none"}
          onSelected={() => void doClear(row)}
        >
          清除授权（自动备份）
        </MenuItem>
      </Menu>,
      e.currentTarget ?? undefined,
    );
  };

  const rows = data?.rows ?? [];
  const backups = data?.backups ?? [];
  const records = data?.records ?? [];
  const autoRestore = data?.autoRestore ?? false;

  return (
    <div style={{ padding: "4px 20px" }}>
      <UiStyles />

      {rpcError ? <div style={banner("#e05a5a")}>{rpcError}</div> : null}
      {errMsg ? <div style={banner("#e05a5a")}>{errMsg}</div> : null}
      {msg ? <div style={banner("#1a9fff")}>{msg}</div> : null}

      <SectionTitle
        aside={(
          <ActionButton onClick={() => { clearBanners(); refresh(); }} disabled={loading || busy}>
            {loading ? <FaSyncAlt className="mdl-spin" /> : <FaSyncAlt />} 刷新
          </ActionButton>
        )}
      >
        自动授权（SLS 票据缓存）
      </SectionTitle>
      <Column style={{ gap: 6, marginBottom: 10 }}>
        <Muted>
          用真正拥有 D 加密游戏的账号在 SLS 启动并进入游戏一次，SLS 会把 AppTicket / ETicket
          写入缓存；切回未购买账号后启动游戏会自动复用（SLS 自身行为，不依赖本开关）。
          本页「自动模式」默认关闭：开启后启动时做一次兜底同步（捕获完整票据快照，缺失时补回），之后监听 Steam console_log 的退出事件，只对退出游戏更新快照并按需恢复；
          关闭时不做后台扫描（手动导入/导出/恢复仍可用）。
          当前账号已真实拥有的游戏会自动隐藏，也不会参与自动捕获/恢复或手动导入。
        </Muted>
        <Row style={{ flexWrap: "wrap", gap: 8 }}>
          <ActionButton
            variant={autoRestore ? "primary" : undefined}
            disabled={busy}
            onClick={() => void doToggleAuto()}
          >
            <FaSyncAlt /> 自动模式：{autoRestore ? "开" : "关"}
          </ActionButton>
          <ActionButton
            onClick={() => { setImportOpen((v) => !v); clearBanners(); }}
            disabled={busy}
          >
            <FaKey /> {importOpen ? "收起导入" : "导入授权文件"}
          </ActionButton>
          <Muted>
            当前账号：{data?.currentSteamId64 ? data.currentSteamId64 : "未识别（需登录过 Steam）"}
          </Muted>
        </Row>
        {data?.slsDir ? <Muted>SLS 缓存目录：{data.cacheDir || data.slsDir}</Muted> : null}
      </Column>

      {importOpen ? (
        <div style={{
          border: "1px solid rgba(255,255,255,0.10)", borderRadius: 10,
          padding: 12, marginBottom: 10, display: "flex", flexDirection: "column", gap: 8,
          background: "rgba(255,255,255,0.03)",
        }}>
          <Muted>
            导入 FlSteamLua 导出的 TXT 或 CW 3.0 授权文件（CW 的 30 分钟只是声明时效，
            过期仍可应用，是否生效需启动游戏验证）。
          </Muted>
          <Row style={{ width: "100%", flexWrap: "wrap", gap: 8 }}>
            <ActionButton onClick={() => void doScan()} disabled={scanning}>
              {scanning ? <FaSyncAlt className="mdl-spin" /> : <FaFileAlt />} 扫描下载目录
            </ActionButton>
            {ticketFiles.length > 0 ? (
              <Muted>找到 {ticketFiles.length} 个候选（点名字直接解析；已查：{scanDirs.join("、")}）</Muted>
            ) : null}
          </Row>
          {scanMsg ? <Muted style={{ color: "#f5a623" }}>{scanMsg}</Muted> : null}
          {ticketFiles.length > 0 ? (
            <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
              {ticketFiles.map((f) => (
                <Chip
                  key={f.path}
                  label={`${f.name}${f.kind === "cw" ? " · CW" : " · TXT"}${f.appid ? " · " + f.appid : ""} · ${formatBytes(f.size)}`}
                  selected={selectedPath === f.path}
                  onClick={() => void doPreview(f.path)}
                />
              ))}
            </div>
          ) : null}
          <Row style={{ width: "100%" }}>
            <Focusable style={{ flex: 1 }}>
              <TextField
                placeholder="或手动填路径，如 /sdcard/Download/2852190.cw"
                value={pathInput}
                onChange={(e) => { setPathInput(e.target.value); setSelectedPath(""); }}
              />
            </Focusable>
            <ActionButton onClick={() => void doPreview()} disabled={previewBusy}>
              {previewBusy ? <FaSyncAlt className="mdl-spin" /> : <FaKey />} 解析预览
            </ActionButton>
          </Row>
          <textarea
            placeholder="或直接粘贴 TXT 授权内容（appid / appticket / eticket 行）"
            value={textInput}
            onChange={(e) => setTextInput(e.target.value)}
            rows={5}
            spellCheck={false}
            style={{
              width: "100%", boxSizing: "border-box", resize: "vertical",
              borderRadius: 6, padding: 8, fontSize: "12px", lineHeight: 1.4,
              color: "#dfe3e6", background: "rgba(0,0,0,0.35)",
              border: "1px solid rgba(255,255,255,0.12)", fontFamily: "monospace",
            }}
          />
          {previewMsg ? <Muted style={{ color: "#f5a623" }}>{previewMsg}</Muted> : null}
          {preview ? (
            <>
              <PreviewBox preview={preview} identity={identity} setIdentity={setIdentity} />
              <Row style={{ flexWrap: "wrap", gap: 8 }}>
                <ActionButton
                  variant="primary"
                  disabled={busy || previewBusy || !preview.ticket}
                  onClick={() => void doApply()}
                >
                  <FaCheckCircle /> 确认写入 SLS 缓存
                </ActionButton>
                <Muted>写入后退出并重新启动游戏即可生效；若仍未生效再重启 Steam。</Muted>
              </Row>
            </>
          ) : null}
        </div>
      ) : null}

      <SectionTitle aside={<Muted>{rows.length} 个游戏</Muted>}>授权状态</SectionTitle>
      {!data && loading ? (
        <EmptyState icon={<FaSyncAlt className="mdl-spin" />} title="正在读取…" />
      ) : rows.length === 0 ? (
        <EmptyState
          icon={<FaLock />}
          title="尚无游戏或票据记录"
          body="在「获取游戏」安装游戏后会出现在这里。也可以用「导入授权文件」直接写入任意 AppID 的票据；拥有者账号启动过游戏后会自动捕获。"
        />
      ) : (
        <Column style={{ gap: 6 }}>
          {rows.map((row, idx) => {
            const meta = statusMeta(row.status);
            const source = SOURCE_LABELS[row.source] ?? "";
            const last = row.lastRecord;
            return (
              <DialogButton
                key={row.appId}
                className="mdl-btn mdl-row"
                noFocusRing
                preferredFocus={idx === 0 && !importOpen}
                onClick={(e: MouseEvent) => openRowMenu(row, e)}
                style={{ position: "relative" }}
              >
                <GameArt appId={row.appId} name={row.name} style={{ width: 96, flex: "0 0 96px", borderRadius: 4 }} />
                <Column style={{ flex: 1, gap: 4, minWidth: 0 }}>
                  <div style={{ fontSize: "14px", fontWeight: 600, color: "#e6eaee", whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
                    {row.name || ("AppID " + row.appId)}
                  </div>
                  <Row style={{ flexWrap: "wrap", gap: 4 }}>
                    <Tag color={meta.color}>{meta.label}</Tag>
                    {row.full && source ? <Tag color="#1a9fff">{source}</Tag> : null}
                    {!row.installed ? <Tag color="#8b929a">未安装</Tag> : null}
                    {row.ownerSteamId ? <Tag>所有者 {row.ownerSteamId}</Tag> : null}
                    {row.identityMismatch ? <Tag color="#f5a623">身份与票据不同</Tag> : null}
                    {row.snapshot?.exists ? <Tag color="#5cba47">已自动快照</Tag> : null}
                    {row.suppressed ? <Tag color="#f5a623">已抑制自动恢复</Tag> : null}
                  </Row>
                  {last ? (
                    <Muted>
                      {fmtTime(last.appliedAt)} · {opLabel(last.operation)} · 来源 {sourceText(last.source)}
                      {last.expiredAtApply ? " · 应用时 CW 已过期" : ""}
                    </Muted>
                  ) : (
                    <Muted>AppID {row.appId} · A 键打开操作菜单</Muted>
                  )}
                </Column>
                <Muted style={{ padding: "0 6px", flex: "0 0 auto" }}>A 操作</Muted>
              </DialogButton>
            );
          })}
        </Column>
      )}

      <SectionTitle aside={<Muted>{backups.length} 条</Muted>}>备份与自动快照</SectionTitle>
      {backups.length === 0 ? (
        <Muted>暂无备份。导入/清除/恢复前会自动保存原缓存；自动捕获会生成快照。</Muted>
      ) : (
        <Column style={{ gap: 4 }}>
          {backups.slice(0, 15).map((b) => {
            const title = b.gameName ? `${b.gameName}（${b.appId}）` : `AppID ${b.appId}`;
            const full = b.hasTicket && b.hasEncrypted;
            return (
              <Row key={b.id} style={{ flexWrap: "wrap", gap: 8, padding: "4px 0" }}>
                <FaHistory />
                <span style={{ fontWeight: 600, fontSize: 13 }}>{title}</span>
                <Tag color={b.kind === "snapshot" ? "#5cba47" : undefined}>{backupKindLabel(b.kind)}</Tag>
                {b.operation && b.kind === "backup" ? <Tag>{opLabel(b.operation)}</Tag> : null}
                <Tag color={full ? "#5cba47" : b.hasTicket || b.hasEncrypted ? "#f5a623" : "#8b929a"}>
                  {backupContentLabel(b)}
                </Tag>
                <Muted>{fmtTime(b.createdAt)}{b.ownerSteamId ? " · " + b.ownerSteamId : ""}</Muted>
                <ActionButton disabled={busy} onClick={() => doRestore(b)}>
                  恢复
                </ActionButton>
              </Row>
            );
          })}
          {backups.length > 15 ? <Muted>…另有 {backups.length - 15} 条更早记录未显示</Muted> : null}
        </Column>
      )}

      <SectionTitle
        aside={(
          <ActionButton onClick={() => setShowRecords((v) => !v)}>
            <FaHistory /> {showRecords ? "收起记录" : "展开记录"}
          </ActionButton>
        )}
      >
        使用记录
      </SectionTitle>
      {showRecords ? (
        records.length === 0 ? (
          <Muted>暂无使用记录。</Muted>
        ) : (
          <Column style={{ gap: 4 }}>
            {records.slice(0, 30).map((rec, i) => (
              <Row key={rec.appliedAt + "/" + rec.appId + "/" + i} style={{ flexWrap: "wrap", gap: 6 }}>
                <Muted>{fmtTime(rec.appliedAt)}</Muted>
                <Tag>{opLabel(rec.operation)}</Tag>
                <span style={{ fontSize: 13 }}>{rec.gameName ? `${rec.gameName}（${rec.appId}）` : `AppID ${rec.appId}`}</span>
                <Tag>来源 {sourceText(rec.source)}</Tag>
                {rec.identityMode ? <Muted>身份 {rec.identityMode}</Muted> : null}
                {rec.ownerSteamId ? <Muted>所有者 {rec.ownerSteamId}</Muted> : null}
                {rec.expiredAtApply ? <Tag color="#f5a623">应用时 CW 已过期</Tag> : null}
              </Row>
            ))}
            {records.length > 30 ? <Muted>…另有 {records.length - 30} 条更早记录</Muted> : null}
          </Column>
        )
      ) : null}
    </div>
  );
}
