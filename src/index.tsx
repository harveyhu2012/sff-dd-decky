import { ConfirmModal, DialogButton, Focusable, showModal, staticClasses, type GamepadEvent, GamepadButton } from "@decky/ui";
import { definePlugin, routerHook } from "@decky/api";
import { FaCloud, FaCog, FaDownload, FaGamepad, FaListUl, FaLock } from "react-icons/fa";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { ROUTE, getPendingTab, openTab, NAV_EVENT } from "./nav";
import type { PageTab } from "./nav";
import { DownloaderPage } from "./components/pages/DownloaderPage";
import { QueuePage } from "./components/pages/QueuePage";
import { LibraryPage } from "./components/pages/LibraryPage";
import { CloudSyncPage } from "./components/pages/CloudSyncPage";
import { DenuvoPage } from "./components/pages/DenuvoPage";
import { SettingsPage } from "./components/pages/SettingsPage";
import { formatBytes, useJobs } from "./lib/store";
import { ActionButton, Muted, Row, Tag, UiStyles } from "./components/ui/primitives";
import { GameArt } from "./components/ui/GameArt";
import { getSteamAppName, useCurrentAppId } from "./steam";
import { ackSteamstubPrompt, listAllGames, startInstall, startUnpack } from "./backend";
import type { AllGameItem } from "./backend";

// SFF: 布局整体对齐原版 DownloaderPage——左侧 196px 侧栏（banner + 四个竖排
// 入口）+ 右侧内容区独立滚动；L1/R1 切页（Steam 原生 tab 习惯）。

const PLUGIN_NAME = "Sff-DroidDeck Downloader";
// pack.ps1 打包时替换此标记（buildid，zip 文件名 == 侧栏显示）
const BUILD_ID = "20261223-204450-5096";
// 插件版本号：pack.ps1 每次打包自动 patch +1 并替换此常量
const VERSION = "0.1.55";

const PAGES: PageTab[] = ["downloader", "queue", "library", "cloud", "denuvo", "settings"];

const TITLES: Record<PageTab, string> = {
  downloader: "获取游戏",
  queue: "任务队列",
  library: "已装游戏",
  cloud: "存档同步",
  denuvo: "D加密授权",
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

// 0.1.42：安装完成后自动检测 SteamStub 壳，有壳弹窗确认是否一键脱壳。
// 模块级 Set：QAM 面板重挂载后不再重复提示同一任务。
const _stubPrompted = new Set<string>();

function SffDeckPage() {
  const [tab, setTab] = useState<PageTab>(getPendingTab() || "downloader");
  const [jobs] = useJobs();
  const activeCount = jobs.filter(
    (j) => j.status === "queued" || j.status === "running").length;

  // 0.1.42：安装完成时后端已检测 SteamStub 壳并写入 job.extra.steamstub
  // （与云存档自动拉取同一时机）；这里看到就弹窗确认是否一键脱壳，
  // 同一任务只提示一次，ack 后清后端标记（重开面板不再重复提示）
  useEffect(() => {
    for (const j of jobs) {
      if (j.kind !== "install" || j.status !== "done") continue;
      const st = j.extra?.steamstub as
        { packedCount?: number; exes?: string[] } | undefined;
      if (!st) continue;
      const key = j.id + ":" + j.finishedAt;
      if (_stubPrompted.has(key)) continue;
      _stubPrompted.add(key);
      void ackSteamstubPrompt(j.id).catch(() => undefined);
      const exes = st.exes ?? [];
      showModal(
        <ConfirmModal
          strTitle={"检测到 SteamStub 壳（" + (st.packedCount ?? exes.length) + " 个 exe）"}
          strDescription={[
            "「" + (j.name || j.appId) + "」带 SteamStub DRM（.bind 段），未拥有环境下启动会报 65432。是否一键脱壳？",
            ...exes.map((e) => "  " + e),
          ].join("\n")}
          strOKButtonText="一键脱壳"
          strCancelButtonText="暂不脱壳"
          bDestructiveWarning={false}
          onOK={() => {
            void startUnpack(j.appId, j.name || "").then((x) => {
              if (x.ok) {
                openTab("queue");
              } else {
                showModal(
                  <ConfirmModal
                    strTitle="脱壳启动失败"
                    strDescription={x.message ?? "未知原因"}
                    strOKButtonText="知道了"
                    onOK={() => undefined}
                  />
                );
              }
            }).catch(() => undefined);
          }}
          onCancel={() => undefined}
        />
      );
    }
  }, [jobs]);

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
        <NavItem icon={<FaCloud />} label={TITLES.cloud} active={tab === "cloud"}
          onClick={() => setTab("cloud")} buttonRef={navRef("cloud")} />
        <NavItem icon={<FaLock />} label={TITLES.denuvo} active={tab === "denuvo"}
          onClick={() => setTab("denuvo")} buttonRef={navRef("denuvo")} />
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
        {tab === "cloud" ? <CloudSyncPage /> : null}
        {tab === "denuvo" ? <DenuvoPage /> : null}
        {tab === "settings" ? <SettingsPage /> : null}
      </Focusable>
    </Focusable>
  );
}

// QAM 快捷面板：有正在查看的游戏（库详情页 / 内嵌商店页）时显示当前游戏卡片，
// 可直接下载 / 看进度 / 进管理；没有当前游戏时只保留「进入获取游戏」入口
// （队列有活跃任务时再给一个队列入口）。
function QuickAccessContent() {
  const appId = useCurrentAppId();
  const [jobs] = useJobs();
  const [games, setGames] = useState<AllGameItem[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const activeCount = jobs.filter(
    (j) => j.status === "queued" || j.status === "running").length;

  // 有当前游戏时拉一次全库列表判断是否已安装（SteamUI 内部接口拿不到安装状态）。
  useEffect(() => {
    if (!appId) {
      setGames(null);
      return;
    }
    let alive = true;
    listAllGames().then((resp) => {
      if (alive) setGames(resp.ok ? (resp.items ?? []) : []);
    }).catch(() => {
      if (alive) setGames([]);
    });
    return () => { alive = false; };
  }, [appId]);

  if (!appId) {
    return (
      <Focusable flow-children="column" style={{ display: "flex", flexDirection: "column", gap: 8, padding: 8 }}>
        <UiStyles />
        <ActionButton variant="primary" onClick={() => openTab("downloader")}>
          <FaGamepad /> <span style={{ flex: 1 }}>进入获取游戏</span>
        </ActionButton>
        {activeCount > 0 ? (
          <ActionButton onClick={() => openTab("queue")}>
            <FaListUl /> <span style={{ flex: 1 }}>任务队列</span>
            <span className="mdl-tag" style={{ color: "#fff", background: "#1a9fff" }}>{activeCount}</span>
          </ActionButton>
        ) : null}
      </Focusable>
    );
  }

  const job = jobs.find((j) => j.appId === appId
    && (j.status === "running" || j.status === "queued"));
  const installed = (games ?? []).some((g) => g.appid === appId);
  const gameName = getSteamAppName(appId)
    ?? (games ?? []).find((g) => g.appid === appId)?.name ?? "";
  const title = gameName || ("AppID " + appId);
  const pct = job && job.bytesTotal > 0
    ? Math.min(100, Math.round((job.bytesDone / job.bytesTotal) * 100)) : 0;

  const doInstall = async () => {
    if (busy) return;
    setBusy(true);
    setMessage("");
    try {
      const resp = await startInstall(appId, gameName);
      if (resp.ok) openTab("queue");
      else setMessage("无法开始：" + (resp.message ?? resp.code ?? "未知错误"));
    } catch (err) {
      setMessage("无法开始：" + String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Focusable flow-children="column" style={{ display: "flex", flexDirection: "column", gap: 8, padding: 8 }}>
      <UiStyles />
      <GameArt appId={appId} name={title} style={{ borderRadius: 10 }}>
        <div style={{
          position: "absolute", inset: 0, display: "flex", flexDirection: "column", justifyContent: "flex-end",
          padding: 8, gap: 4,
          background: "linear-gradient(to top, rgba(0,0,0,0.75) 0%, rgba(0,0,0,0.2) 45%, transparent 70%)",
        }}>
          <div style={{ fontSize: "13px", fontWeight: 600, color: "#fff", whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
            {title}
          </div>
          <Row style={{ flexWrap: "wrap", gap: 4 }}>
            <Tag>AppID {appId}</Tag>
            {job ? (<Tag color={job.status === "running" ? "#1a9fff" : "#f5a623"}>
              {job.status === "running" ? "下载中 " + pct + "%" : "队列中"}
            </Tag>)
              : games === null ? (<Tag>检查中…</Tag>)
              : installed ? (<Tag color="#5cba47">已安装</Tag>) : (<Tag color="#8b929a">未安装</Tag>)}
          </Row>
        </div>
      </GameArt>
      {job && job.status === "running" ? (
        <Muted>
          {formatBytes(job.bytesDone)} / {formatBytes(job.bytesTotal)}
          {job.speed ? " · " + formatBytes(job.speed) + "/s" : ""}
        </Muted>
      ) : null}
      {message ? <Muted style={{ color: "#f5a623" }}>{message}</Muted> : null}
      {job ? (
        <ActionButton variant="primary" onClick={() => openTab("queue")}>
          <FaListUl /> <span style={{ flex: 1 }}>查看进度</span>
        </ActionButton>
      ) : installed ? (
        <ActionButton onClick={() => openTab("library")}>
          <FaDownload /> <span style={{ flex: 1 }}>已安装（管理）</span>
        </ActionButton>
      ) : (
        <ActionButton variant="primary" onClick={() => void doInstall()} disabled={busy || games === null}>
          <FaDownload /> <span style={{ flex: 1 }}>{busy ? "提交中…" : "下载"}</span>
        </ActionButton>
      )}
      <ActionButton onClick={() => openTab("downloader", appId)}>
        <FaGamepad /> <span style={{ flex: 1 }}>打开 SFF</span>
      </ActionButton>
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
