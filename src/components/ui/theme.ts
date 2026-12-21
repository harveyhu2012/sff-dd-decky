// SFF: 样式系统整体移植自上游 theme.ts（原 GPL-3.0，保留观感与类名）。
// Steam 用 gpfocus 标记手柄焦点元素；所有 .mdl-* 规则靠它点亮焦点环。

export const ACCENT = "#1a9fff";
export const WARNING = "#f0a63a";

// 任务状态色（SFF：把上游 ItemTone 九态裁成 JobStatus 五态 + 已装文件态）
export const TONE_COLORS: Record<string, string> = {
  running: ACCENT,
  queued: "#b0b8c1",
  done: "#5cba47",
  failed: "#e05a5a",
  cancelled: "#8b929a",
  paused: WARNING,
  files_ok: "#5cba47",
  files_missing: "#e05a5a",
};

export const TONE_LABELS: Record<string, string> = {
  running: "进行中",
  queued: "排队中",
  done: "完成",
  failed: "失败",
  cancelled: "已取消",
  paused: "已暂停",
};

export const UI_CSS = `
.mdl-btn.mdl-btn { min-width: 0 !important; width: auto; padding: 0 !important; margin: 0; background: transparent !important; border: none !important; box-shadow: none; text-align: left; color: inherit !important; line-height: normal; }
/* SFF: 焦点兜底——DroidDeck 的 Steam WebView 对 .gpfocus 类名机制不一致，
   所有 mdl 组件统一加 :focus 规则，确保手柄焦点一定看得见（实机 BUG2/3）。 */
.mdl-card.mdl-card { display: block; width: 100%; border-radius: 6px; overflow: hidden; background: #1f2630 !important; transition: transform 120ms ease, box-shadow 120ms ease; position: relative; outline: none; }
.mdl-card.mdl-card.gpfocus, .mdl-card.mdl-card:focus, .mdl-card.mdl-card:hover { transform: scale(1.035); box-shadow: 0 0 0 3px #1a9fff, 0 0 0 6px rgba(255,255,255,0.5), 0 10px 24px rgba(0,0,0,0.55); z-index: 2; }
.mdl-chip.mdl-chip { display: inline-flex; align-items: center; gap: 6px; height: 30px; padding: 0 12px !important; border-radius: 15px; font-size: 13px; color: #c7d0d9 !important; background: rgba(255,255,255,0.06) !important; border: 1px solid rgba(255,255,255,0.12) !important; white-space: nowrap; outline: none; }
.mdl-chip.mdl-chip.on { color: #ffffff !important; background: rgba(26,159,255,0.22) !important; border-color: #1a9fff !important; }
.mdl-chip.mdl-chip.dim { opacity: 0.4; }
.mdl-chip.mdl-chip.gpfocus, .mdl-chip.mdl-chip:focus, .mdl-chip.mdl-chip:hover { color: #0e141b !important; background: #ffffff !important; border-color: #1a9fff !important; box-shadow: 0 0 0 3px #1a9fff; }
.mdl-nav.mdl-nav { display: flex; align-items: center; gap: 10px; width: 100%; height: 40px; padding: 0 12px !important; border-radius: 6px; font-size: 14px; color: #b8bcbf !important; outline: none; }
.mdl-nav.mdl-nav.on { color: #ffffff !important; background: rgba(255,255,255,0.08) !important; box-shadow: inset 3px 0 0 #1a9fff; }
.mdl-nav.mdl-nav.gpfocus, .mdl-nav.mdl-nav:focus, .mdl-nav.mdl-nav:hover { color: #0e141b !important; background: #ffffff !important; box-shadow: 0 0 0 3px #1a9fff; }
.mdl-action.mdl-action { display: flex; align-items: center; justify-content: center; gap: 8px; min-height: 40px; padding: 0 14px !important; border-radius: 6px; font-size: 14px; color: #dfe3e6 !important; background: rgba(255,255,255,0.08) !important; text-align: center; outline: none; }
.mdl-action.mdl-action.primary { color: #ffffff !important; background: #1a9fff !important; }
.mdl-action.mdl-action.danger { color: #ff8f8f !important; }
.mdl-action.mdl-action.gpfocus, .mdl-action.mdl-action:focus, .mdl-action.mdl-action:hover { color: #0e141b !important; background: #ffffff !important; box-shadow: 0 0 0 3px #1a9fff; }
.mdl-action.mdl-action[disabled], .mdl-action.mdl-action.disabled { opacity: 0.45; }
.mdl-row.mdl-row { display: flex; align-items: center; gap: 12px; width: 100%; padding: 8px !important; border-radius: 6px; background: rgba(255,255,255,0.04) !important; outline: none; }
.mdl-row.mdl-row.gpfocus, .mdl-row.mdl-row:focus, .mdl-row.mdl-row:hover { background: rgba(255,255,255,0.14) !important; box-shadow: 0 0 0 3px #1a9fff; }
.mdl-block { border-radius: 8px; outline: none; }
.mdl-block.gpfocus, .mdl-block:focus { box-shadow: 0 0 0 3px #1a9fff; }
.mdl-icon.mdl-icon { display: flex; align-items: center; justify-content: center; width: 32px; height: 32px; min-width: 32px !important; padding: 0 !important; border-radius: 6px; color: #b8bcbf !important; background: transparent !important; outline: none; }
.mdl-icon.mdl-icon.gpfocus, .mdl-icon.mdl-icon:focus, .mdl-icon.mdl-icon:hover { color: #0e141b !important; background: #ffffff !important; box-shadow: 0 0 0 3px #1a9fff; }
.mdl-icon.mdl-icon[disabled] { opacity: 0.2; }
.mdl-tag { display: inline-flex; align-items: center; gap: 4px; height: 18px; padding: 0 6px; border-radius: 4px; font-size: 11px; line-height: 18px; color: #c7d0d9; background: rgba(255,255,255,0.09); white-space: nowrap; }
.mdl-muted { color: #8b929a; font-size: 12px; }
@keyframes mdl-pulse { 50% { opacity: 0.45; } }
.mdl-pulse { animation: mdl-pulse 1.4s ease-in-out infinite; }
.mdl-spin { animation: mdl-spin 1s linear infinite; }
@keyframes mdl-spin { to { transform: rotate(360deg); } }
`;
