import { DialogButton, Menu, MenuItem, showContextMenu } from "@decky/ui";
import { FaGamepad, FaListUl } from "react-icons/fa";
import { removeJob, startInstall } from "../../backend";
import type { JobSnapshot } from "../../lib/types";
import { cancelJobById, formatBytes, pauseJobById, resumeJobById, useJobs } from "../../lib/store";
import { Column, EmptyState, Muted, Row, SectionTitle, Tag, ToneTag, UiStyles } from "../ui/primitives";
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
  // Steam 式语义：运行中可「暂停」或「取消（删已下载）」；已暂停可「继续」或「取消」
  const canPause = job.status === "queued" || job.status === "running";
  const canResume = job.status === "paused";
  const canCancel = job.status === "queued" || job.status === "running" || job.status === "paused";
  const canRetry = (job.status === "failed" || job.status === "cancelled") && job.kind === "install";
  const canClear = job.status === "done" || job.status === "failed" || job.status === "cancelled";
  const progress = job.bytesTotal > 0
    ? Math.min(100, Math.round((job.bytesDone / job.bytesTotal) * 100))
    : 0;
  const kindLabel = job.kind === "install" ? "安装"
    : job.kind === "uninstall" ? "卸载"
    : job.kind === "verify" ? "校验"
    : job.kind === "unpack" ? "脱壳"
    : job.kind === "cloud_upload" ? "存档上传"
    : job.kind === "cloud_download" ? "存档拉取"
    : "彻底清理";

  const openMenu = (e: MouseEvent) => {
    showContextMenu(
      <Menu label={job.name || ("AppID " + job.appId)}>
        {canPause ? (
          <MenuItem onSelected={() => void pauseJobById(job.id)}>
            暂停
          </MenuItem>
        ) : null}
        {canResume ? (
          <MenuItem onSelected={() => void resumeJobById(job.id)}>
            继续
          </MenuItem>
        ) : null}
        {canCancel ? (
          <MenuItem tone="destructive" onSelected={() => void cancelJobById(job.id)}>
            取消（并删除已下载）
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

// SFF: 「上次未完成的任务」不再用提示条——后端启动时已把它们恢复成队列里的
// paused 记录（Steam 式语义：自动恢复队列，全部暂停，手工「继续」）。
export function QueuePage() {
  const [jobs, refreshJobs, rpcError] = useJobs();
  const visible = [...jobs].reverse(); // 最近的在前

  return (
    <div style={{ padding: "4px 20px" }}>
      <UiStyles />
      <SectionTitle aside={visible.length ? <Muted>{visible.length} 条记录</Muted> : undefined}>
        任务队列
      </SectionTitle>
      {rpcError && visible.length === 0 ? (
        <EmptyState icon={<FaListUl />} title="后端通信失败" body={rpcError} />
      ) : visible.length === 0 ? (
        <EmptyState
          icon={<FaGamepad />}
          title="没有任务"
          body="去「获取游戏」搜索并点击封面安装。安装中可暂停（保留进度）或取消（删掉已下载）；重启后未完成的任务会以「已暂停」恢复，点「继续」即可续传。"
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
