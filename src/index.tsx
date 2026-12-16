import { DialogButton, Focusable, staticClasses } from "@decky/ui";
import { definePlugin, routerHook } from "@decky/api";
import { FaDownload, FaGamepad, FaListUl, FaTools } from "react-icons/fa";
import { useEffect, useState } from "react";
import { ROUTE, getPendingTab, openTab } from "./nav";
import type { PageTab } from "./nav";
import { DownloaderPage } from "./components/pages/DownloaderPage";
import { QueuePage } from "./components/pages/QueuePage";
import { LibraryPage } from "./components/pages/LibraryPage";
import { SettingsPage } from "./components/pages/SettingsPage";
import { useJobs } from "./lib/store";
import { UiStyles } from "./components/ui/primitives";

// SFF: 入口。页头 tab 用原版 mdl-nav 行样式（激活项蓝色 rail + 悬停反白）。

const TABS: { id: PageTab; label: string; icon: React.ReactNode }[] = [
  { id: "downloader", label: "获取游戏", icon: <FaGamepad /> },
  { id: "queue", label: "任务队列", icon: <FaListUl /> },
  { id: "library", label: "已装游戏", icon: <FaDownload /> },
  { id: "settings", label: "设置", icon: <FaTools /> },
];

function TabBar({ current }: { current: PageTab }) {
  const [jobs] = useJobs();
  const activeCount = jobs.filter(
    (j) => j.status === "queued" || j.status === "running").length;

  return (
    <Focusable style={{ display: "grid", gridTemplateColumns: "repeat(2, 1fr)", gap: 8, margin: "8px 20px" }}>
      {TABS.map((tab) => (
        <DialogButton
          key={tab.id}
          className={`mdl-btn mdl-nav${current === tab.id ? " on" : ""}`}
          noFocusRing
          onClick={() => openTab(tab.id)}
        >
          {tab.icon}
          <span style={{ flex: 1 }}>{tab.label}</span>
          {tab.id === "queue" && activeCount > 0 ? (
            <span className="mdl-badge mdl-tag" style={{ color: "#fff", background: "#1a9fff" }}>{activeCount}</span>
          ) : null}
        </DialogButton>
      ))}
    </Focusable>
  );
}

function SffDeckPage() {
  const [tab, setTab] = useState<PageTab>(getPendingTab() || "downloader");

  // TabBar 点击走 openTab（全局导航），这里订阅 CustomEvent 同步高亮
  useEffect(() => {
    const onNav = () => setTab(getPendingTab());
    window.addEventListener("sff-deck:navigate", onNav);
    return () => window.removeEventListener("sff-deck:navigate", onNav);
  }, []);

  return (
    // SFF: 页头/TabBar 固定，内容区独立滚动——否则列表滚动会连
    // Steam 大屏的底部菜单一起推走（实机 BUG：整页滚动）。
    // height 用视口近似值：Decky 路由页在 Steam 的 WebView 里占满窗口。
    <div style={{ display: "flex", flexDirection: "column", height: "calc(100vh - 56px)", minHeight: 0 }}>
      <UiStyles />
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", margin: "4px 20px 0", color: "#5b6470", fontSize: "12px", flex: "0 0 auto" }}>
        <span>build 20261216-104901-8400</span>
        <span>SFF Deck v0.1.0</span>
      </div>
      <div style={{ flex: "0 0 auto" }}>
        <TabBar current={tab} />
      </div>
      <div style={{ flex: "1 1 auto", minHeight: 0, overflowY: "auto", overflowX: "hidden" }}>
        {tab === "downloader" ? <DownloaderPage /> : null}
        {tab === "queue" ? <QueuePage /> : null}
        {tab === "library" ? <LibraryPage /> : null}
        {tab === "settings" ? <SettingsPage /> : null}
        <div style={{ height: 24 }} />
      </div>
    </div>
  );
}

// QAM 快捷面板：四个入口按钮直达对应页（原版 QuickAccessPanel 模式）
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
        <FaTools /> <span style={{ flex: 1 }}>设置</span>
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
