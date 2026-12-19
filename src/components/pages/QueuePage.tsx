import { DialogButton, Menu, MenuItem, showContextMenu } from "@decky/ui";
import { FaGamepad, FaListUl, FaRedo } from "react-icons/fa";
import { useEffect, useState } from "react";
import {
  dismissInterrupted, getInterrupted, removeJob, startInstall,
} from "../../backend";
import type { InterruptedJob } from "../../backend";
import type { JobSnapshot } from "../../lib/types";
import { cancelJobById, formatBytes, useJobs } from "../../lib/store";
import { ActionButton, Column, EmptyState, Muted, Row, SectionTitle, Tag, ToneTag, UiStyles } from "../ui/primitives";
import { GameArt } from "../ui/GameArt";

// SFF: 方案 B——队列行 A 键打开菜单（取消/重试入菜单），
// 行内不再嵌套按钮（嵌套按钮手柄焦点不可达的实机教训）。

async function clearJobRecord(jobId: string, refresh?: () => void) {
  try { await removeJob(jobId); } catch { /* ignore */ }
  refresh?.();
}

async function retryJobRecord(job: JobSnapshot, refresh?: () => void) {
  // 先清掉旧的失败/取消记录，再开新任务（后端入队后也会清一次兜底）
  try { await removeJob(job.id); } catch { /* ignore */ }
  try { await startInstall(job.appId, job.name); } catch { /* ignore */ }
  refresh?.();
}

function JobRow({ job, autoFocus, refresh }: {
  job: JobSnapshot; autoFocus: boolean; refresh?: () => void;
}) {
  const canCancel = job.status === "queued" || job.status === "running";
  const canRetry = (job.status === "failed" || job.status === "cancelled") && job.kind === "install";
  const canClear = job.status === "done" || job.status === "failed" || job.status === "cancelled";
  const progress = job.bytesTotal > 0
    ? Math.min(100, Math.round((job.bytesDone / job.bytesTotal) * 100))
    : 0;
  const kindLabel = job.kind === "install" ? "安装" : job.kind === "uninstall" ? "卸载" : "彻底清理";

  const openMenu = (e: MouseEvent) => {
    showContextMenu(
      <Menu label={job.name || ("AppID " + job.appId)}>
        {canCancel ? (
          <MenuItem onSelected={() => void cancelJobById(job.id)}>
            取消任务
          </MenuItem>
        ) : null}
        {canRetry ? (
          <MenuItem
            tone="destructive"
            onSelected={() => { void retryJobRecord(job, refresh); }}
          >
            重新安装（重试）
          </MenuItem>
        ) : null}
        {canClear ? (
          <MenuItem onSelected={() => { void clearJobRecord(job.id, refresh); }}>
            清理记录
          </MenuItem>
        ) : null}
        {!canCancel && !canRetry && !canClear ? (
          <MenuItem onSelected={() => undefined} disabled>
            无可用操作
          </MenuItem>
        ) : null}
      </Menu>,
      e.currentTarget ?? undefined
    );
  };

  return (
    <DialogButton
      className="mdl-btn mdl-row"
      noFocusRing
      preferredFocus={autoFocus}
      onClick={openMenu}
      style={{ position: "relative", overflow: "hidden" }}
    >
      <GameArt appId={job.appId} name={job.name} style={{ width: 110, flex: "0 0 110px", borderRadius: 4 }} />
      <Column style={{ flex: 1, gap: 5, minWidth: 0 }}>
        <div style={{ fontSize: "14px", fontWeight: 600, color: "#e6eaee", whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
          {job.name || ("AppID " + job.appId)}
        </div>
        <Row style={{ flexWrap: "wrap", gap: 4 }}>
          <ToneTag tone={job.status} />
          <Tag>{kindLabel}</Tag>
          {job.bytesTotal > 0 ? <Tag>{formatBytes(job.bytesDone)} / {formatBytes(job.bytesTotal)}</Tag> : null}
          {job.status === "running" && (job.speed ?? 0) > 0 ? (
            <Tag color="#5cba47">{formatBytes(job.speed ?? 0)}/s</Tag>
          ) : null}
        </Row>
        {/* 报错常常是两行（"下载未完成…：\n depot x: 原因"），以前单行省略
            把第二行原因整个截掉了 —— 改成最多 4 行 pre-wrap 显示 */}
        <Muted style={{ whiteSpace: "pre-wrap", wordBreak: "break-word", maxHeight: 76, overflow: "hidden" }}>
          {job.error || job.phase || "…"}
        </Muted>
      </Column>
      {progress > 0 ? (
        <div style={{ position: "absolute", left: 0, bottom: 0, height: 3, width: progress + "%", background: "#1a9fff" }} />
      ) : null}
      <Muted style={{ padding: "0 6px" }}>A 操作</Muted>
    </DialogButton>
  );
}

// 中断任务提示条：上次未完成的安装，一键继续（断点续传）。
// activeAppIds：当前内存中仍在跑/排队的 appid——同一 appid 的正
// 在下载任务不算「中断」（重进插件页面误报的实机修复 2026-12-18）。
function InterruptedBar({ onDismiss, activeAppIds }: {
  onDismiss: () => void; activeAppIds: Set<string>;
}) {
  const [items, setItems] = useState<InterruptedJob[]>([]);
  useEffect(() => {
    getInterrupted().then((r) => {
      if (r.ok && r.items) {
        setItems(r.items.filter((it) => !activeAppIds.has(String(it.appid))));
      }
    }).catch(() => undefined);
    // 只在挂载时拉一次；activeAppIds 由父组件每轮轮询更新
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  if (!items.length) return null;
  const first = items[0];
  const resume = async () => {
    for (const it of items) {
      await startInstall(it.appid, it.name);
    }
    onDismiss();
  };
  const ignore = async () => {
    await dismissInterrupted();
    onDismiss();
  };

  return (
    <Column style={{
      background: "rgba(240,166,58,0.12)", border: "1px solid rgba(240,166,58,0.4)",
      borderRadius: 6, padding: 10, gap: 8,
    }}>
      <Row>
        <Muted style={{ flex: 1 }}>
          上次有 {items.length} 个未完成的任务（{first.name || "AppID " + first.appid}
          {items.length > 1 ? " 等" : ""}）。已下载的进度已保留，继续即从断点续传。
        </Muted>
      </Row>
      <Row style={{ gap: 6 }}>
        <ActionButton variant="primary" onClick={() => void resume()}>
          <FaRedo /> 继续
        </ActionButton>
        <ActionButton onClick={() => void ignore()}>忽略</ActionButton>
      </Row>
    </Column>
  );
}

export function QueuePage() {
  const [jobs, refreshJobs, rpcError] = useJobs();
  const visible = [...jobs].reverse(); // 最近的在前
  const [interruptedGone, setInterruptedGone] = useState(false);
  // 当前活跃任务的 appid 集合（running/queued）——防误报中断条
  const activeAppIds = new Set(
    jobs.filter((j) => j.status === "running" || j.status === "queued")
        .map((j) => String(j.appId)));

  return (
    <div style={{ padding: "4px 20px" }}>
      <UiStyles />
      <SectionTitle aside={visible.length ? <Muted>{visible.length} 条记录</Muted> : undefined}>
        任务队列
      </SectionTitle>
      {!interruptedGone && !rpcError && activeAppIds.size === 0 ? (
        <InterruptedBar onDismiss={() => setInterruptedGone(true)} activeAppIds={activeAppIds} />
      ) : null}
      {rpcError && visible.length === 0 ? (
        <EmptyState icon={<FaListUl />} title="后端通信失败" body={rpcError} />
      ) : visible.length === 0 ? (
        <EmptyState
          icon={<FaGamepad />}
          title="没有任务"
          body="去「获取游戏」搜索并点击封面安装。安装中可随时取消；Steam 重启后重新发起即从断点续传。"
        />
      ) : (
        <Column style={{ gap: 6 }}>
          {visible.map((job, i) => (
            <JobRow key={job.id} job={job}
              autoFocus={i === 0 && job.status === "failed"} refresh={refreshJobs} />
          ))}
        </Column>
      )}
    </div>
  );
}
