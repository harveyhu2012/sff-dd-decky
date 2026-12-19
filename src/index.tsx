import { DialogButton, Focusable, staticClasses, type GamepadEvent, GamepadButton } from "@decky/ui";
import { definePlugin, routerHook } from "@decky/api";
import { FaCog, FaDownload, FaGamepad, FaListUl } from "react-icons/fa";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { ROUTE, getPendingTab, openTab, NAV_EVENT } from "./nav";
import type { PageTab } from "./nav";
import { DownloaderPage } from "./components/pages/DownloaderPage";
import { QueuePage } from "./components/pages/QueuePage";
import { LibraryPage } from "./components/pages/LibraryPage";
import { SettingsPage } from "./components/pages/SettingsPage";
import { useJobs } from "./lib/store";
import { UiStyles } from "./components/ui/primitives";

// SFF: 布局整体对齐原版 DownloaderPage——左侧 196px 侧栏（banner + 四个竖排
// 入口）+ 右侧内容区独立滚动；L1/R1 切页（Steam 原生 tab 习惯）。

const PLUGIN_NAME = "Sff-DroidDeck Downloader";
// pack.ps1 打包时替换此标记（buildid，zip 文件名 == 侧栏显示）
const BUILD_ID = "20261219-142036-8091";
// 插件版本号：pack.ps1 每次打包自动 patch +1 并替换此常量
const VERSION = "0.1.6";

const PAGES: PageTab[] = ["downloader", "queue", "library", "settings"];

const TITLES: Record<PageTab, string> = {
  downloader: "获取游戏",
  queue: "任务队列",
  library: "已装游戏",
  settings: "设置",
};

function NavItem({ icon, label, badge, active, onClick, buttonRef }: {
  icon: ReactNode; label: string; badge?: number; active: boolean;
  onClick: () => void; buttonRef?: (el: HTMLDivElement | null) => void;
}) {
  return (
    <DialogButton ref={buttonRef} className={`mdl-btn mdl-nav${active ? " on" : ""}`} noFocusRing onClick={onClick}>
      <span style={{ display: "flex", width: 18, justifyContent: "center" }}>{icon}</span>
      <span style={{ flex: 1 }}>{label}</span>
      {badge ? (
        <span className="mdl-badge" style={{
          minWidth: 20, height: 20, padding: "0 6px", borderRadius: 10, fontSize: "11px",
          lineHeight: "20px", textAlign: "center", color: "#dfe3e6", background: "rgba(255,255,255,0.12)",
        }}>{badge}</span>
      ) : null}
    </DialogButton>
  );
}

function SffDeckPage() {
  const [tab, setTab] = useState<PageTab>(getPendingTab() || "downloader");
  const [jobs] = useJobs();
  const activeCount = jobs.filter(
    (j) => j.status === "queued" || j.status === "running").length;

  const sidebarRef = useRef<HTMLDivElement>(null);
  const navRefs = useRef<Partial<Record<PageTab, HTMLDivElement | null>>>({});
  const navRef = (t: PageTab) => (el: HTMLDivElement | null) => { navRefs.current[t] = el; };

  // L1/R1 在页面间循环切换；焦点在侧栏时焦点跟随切换（上游同款）
  const onButtonDown = (evt: GamepadEvent) => {
    const step = evt.detail.button === GamepadButton.BUMPER_LEFT ? -1
      : evt.detail.button === GamepadButton.BUMPER_RIGHT ? 1 : 0;
    if (!step) return;
    const next = PAGES[(PAGES.indexOf(tab) + step + PAGES.length) % PAGES.length];
    const sidebar = sidebarRef.current;
    const focusInSidebar = Boolean(sidebar && sidebar.contains(sidebar.ownerDocument.activeElement));
    setTab(next);
    if (focusInSidebar) window.setTimeout(() => navRefs.current[next]?.focus(), 0);
  };

  // QAM 快捷入口仍走 openTab（全局导航事件），这里订阅同步高亮
  useEffect(() => {
    const onNav = () => setTab(getPendingTab());
    window.addEventListener(NAV_EVENT, onNav);
    return () => window.removeEventListener(NAV_EVENT, onNav);
  }, []);

  return (
    // 上下 padding 避开 Steam 的 40px 手柄系统栏与 40px 底部按键提示栏（原版注释同款）
    <Focusable flow-children="row" onButtonDown={onButtonDown}
      style={{ height: "100%", boxSizing: "border-box", padding: "40px 0", display: "flex", background: "#0e141b" }}>
      <UiStyles />
      <Focusable
        ref={sidebarRef}
        flow-children="column"
        style={{
          width: 196, flex: "0 0 196px", boxSizing: "border-box", padding: "18px 12px",
          display: "flex", flexDirection: "column", gap: 4,
          background: "linear-gradient(180deg, #17202b, #10161e)",
          borderRight: "1px solid rgba(255,255,255,0.06)",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 10, padding: "0 8px 16px", color: "#ffffff" }}>
          <span style={{ display: "flex", padding: 8, borderRadius: 8, background: "rgba(26,159,255,0.18)", color: "#1a9fff" }}>
            <FaDownload />
          </span>
          <span style={{ fontSize: "13px", fontWeight: 700, lineHeight: 1.25 }}>{PLUGIN_NAME}</span>
        </div>
        <NavItem icon={<FaGamepad />} label={TITLES.downloader} active={tab === "downloader"}
          onClick={() => setTab("downloader")} buttonRef={navRef("downloader")} />
        <NavItem icon={<FaListUl />} label={TITLES.queue} badge={activeCount}
          active={tab === "queue"} onClick={() => setTab("queue")} buttonRef={navRef("queue")} />
        <NavItem icon={<FaDownload />} label={TITLES.library} active={tab === "library"}
          onClick={() => setTab("library")} buttonRef={navRef("library")} />
        <NavItem icon={<FaCog />} label={TITLES.settings} active={tab === "settings"}
          onClick={() => setTab("settings")} buttonRef={navRef("settings")} />
        <div style={{ flex: 1 }} />
        <div className="mdl-muted" style={{ padding: "8px 8px 0", fontSize: "11px" }}>
          L1/R1 切换页面 · v{VERSION} · build {BUILD_ID}
        </div>
      </Focusable>
      <Focusable flow-children="column"
        style={{ flex: 1, minWidth: 0, overflowY: "auto", padding: "14px 20px 24px", boxSizing: "border-box" }}>
        <div style={{ fontSize: "22px", fontWeight: 700, color: "#ffffff", marginBottom: 12 }}>
          {TITLES[tab]}
        </div>
        {tab === "downloader" ? <DownloaderPage /> : null}
        {tab === "queue" ? <QueuePage /> : null}
        {tab === "library" ? <LibraryPage /> : null}
        {tab === "settings" ? <SettingsPage /> : null}
      </Focusable>
    </Focusable>
  );
}

// QAM 快捷面板：四个入口按钮直达对应页
function QuickAccessContent() {
  const [jobs] = useJobs();
  const activeCount = jobs.filter(
    (j) => j.status === "queued" || j.status === "running").length;

  return (
    <Focusable style={{ display: "flex", flexDirection: "column", gap: 8, padding: 8 }}>
      <DialogButton className="mdl-btn mdl-nav" noFocusRing onClick={() => openTab("downloader")}>
        <FaGamepad /> <span style={{ flex: 1 }}>获取游戏</span>
      </DialogButton>
      <DialogButton className="mdl-btn mdl-nav" noFocusRing onClick={() => openTab("queue")}>
        <FaListUl /> <span style={{ flex: 1 }}>任务队列</span>
        {activeCount > 0 ? <span className="mdl-tag" style={{ color: "#fff", background: "#1a9fff" }}>{activeCount}</span> : null}
      </DialogButton>
      <DialogButton className="mdl-btn mdl-nav" noFocusRing onClick={() => openTab("library")}>
        <FaDownload /> <span style={{ flex: 1 }}>已装游戏</span>
      </DialogButton>
      <DialogButton className="mdl-btn mdl-nav" noFocusRing onClick={() => openTab("settings")}>
        <FaCog /> <span style={{ flex: 1 }}>设置</span>
      </DialogButton>
    </Focusable>
  );
}

export default definePlugin(() => {
  routerHook.addRoute(ROUTE, () => <SffDeckPage />, { exact: true });

  return {
    name: "SFF Deck",
    titleView: (
      <div className={staticClasses.Title} style={{ display: "flex", alignItems: "center" }}>
        SFF Deck
      </div>
    ),
    content: <QuickAccessContent />,
    icon: <FaDownload />,
    onDismount() {
      routerHook.removeRoute(ROUTE);
    },
  };
});
