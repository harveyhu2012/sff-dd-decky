import { DialogButton, Menu, MenuItem, showContextMenu } from "@decky/ui";
import { FaGamepad, FaListUl } from "react-icons/fa";
import { startInstall } from "../../backend";
import type { JobSnapshot } from "../../lib/types";
import { cancelJobById, formatBytes, useJobs } from "../../lib/store";
import { Column, EmptyState, Muted, Row, SectionTitle, Tag, ToneTag, UiStyles } from "../ui/primitives";
import { GameArt } from "../ui/GameArt";

// SFF: 方案 B——队列行 A 键打开菜单（取消/重试入菜单），
// 行内不再嵌套按钮（嵌套按钮手柄焦点不可达的实机教训）。

function JobRow({ job, autoFocus }: { job: JobSnapshot; autoFocus: boolean }) {
  const canCancel = job.status === "queued" || job.status === "running";
  const canRetry = (job.status === "failed" || job.status === "cancelled") && job.kind === "install";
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
            onSelected={() => { void startInstall(job.appId, job.name); }}
          >
            重新安装（重试）
          </MenuItem>
        ) : null}
        {!canCancel && !canRetry ? (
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
        </Row>
        <Muted style={{ whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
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

export function QueuePage() {
  const [jobs, , rpcError] = useJobs();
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
          body="去「获取游戏」搜索并点击封面安装。安装中可随时取消；Steam 重启后重新发起即从断点续传。"
        />
      ) : (
        <Column style={{ gap: 6 }}>
          {visible.map((job, i) => (
            <JobRow key={job.id} job={job} autoFocus={i === 0 && job.status === "failed"} />
          ))}
        </Column>
      )}
    </div>
  );
}
