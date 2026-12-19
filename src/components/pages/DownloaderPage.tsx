import { DialogButton, Focusable, TextField } from "@decky/ui";
import { useState } from "react";
import { FaDownload, FaGamepad, FaSearch, FaSyncAlt } from "react-icons/fa";
import { searchGames, startInstall } from "../../backend";
import { openTab } from "../../nav";
import type { GameSearchResult } from "../../lib/types";
import { ActionButton, EmptyState, Muted, Row, SectionTitle, Tag, UiStyles } from "../ui/primitives";
import { GameArt } from "../ui/GameArt";

// SFF: 获取游戏页——原版卡片网格观感（封面 + 标题 scrim + 悬停放大）。

function GameCard({ game, onInstall }: { game: GameSearchResult; onInstall: (g: GameSearchResult) => void }) {
  return (
    <DialogButton className="mdl-btn mdl-card" noFocusRing onClick={() => onInstall(game)}>
      <GameArt appId={game.appId} name={game.name}>
        <div style={{
          position: "absolute", inset: 0, display: "flex", flexDirection: "column", justifyContent: "flex-end",
          padding: 8, gap: 2,
          background: "linear-gradient(to top, rgba(0,0,0,0.75) 0%, rgba(0,0,0,0.2) 45%, transparent 70%)",
        }}>
          <div style={{ fontSize: "13px", fontWeight: 600, color: "#fff", whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
            {game.name}
          </div>
          <div style={{ display: "flex", gap: 4, alignItems: "center" }}>
            <Tag>AppID {game.appId}</Tag>
            {game.price ? <Tag>{game.price}</Tag> : null}
          </div>
        </div>
      </GameArt>
    </DialogButton>
  );
}

export function DownloaderPage() {
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<GameSearchResult[]>([]);
  const [busy, setBusy] = useState(false);
  const [searching, setSearching] = useState(false);
  const [message, setMessage] = useState("");

  const doSearch = async () => {
    const q = query.trim();
    if (!q || searching) return;
    setSearching(true);
    setBusy(false);
    setMessage("");
    setResults([]);
    try {
      const resp = await searchGames(q, "schinese");
      if (!resp.ok) {
        setMessage("搜索失败：" + (resp.message ?? "未知错误"));
        return;
      }
      setResults(resp.results);
      if (!resp.results.length) setMessage("没有找到结果。在线搜索有限速，稍后再试或直接输入 AppID。");
    } catch (err) {
      setMessage("搜索失败：" + String(err));
    } finally {
      setSearching(false);
    }
  };

  const doInstall = async (game: GameSearchResult) => {
    setBusy(true);
    setMessage("");
    try {
      const resp = await startInstall(game.appId, game.name);
      if (resp.ok) {
        setMessage("已开始安装「" + game.name + "」，到「任务队列」查看进度。装完重启 Steam 生效。");
        // 自动切到任务队列页查看进度
        openTab("queue");
      } else {
        setMessage("无法开始：" + (resp.message ?? resp.code ?? "未知错误"));
      }
    } catch (err) {
      setMessage("无法开始：" + String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div style={{ padding: "4px 20px" }}>
      <UiStyles />
      <SectionTitle>获取游戏</SectionTitle>
      <Row style={{ width: "100%", marginBottom: 8 }}>
        <Focusable style={{ flex: 1 }}>
          <TextField
            placeholder="游戏名或 AppID（中文名可搜）"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
        </Focusable>
        <ActionButton onClick={() => void doSearch()} variant="primary" disabled={searching}>
          {searching ? <FaSyncAlt className="mdl-spin" /> : <FaSearch />} 搜索
        </ActionButton>
      </Row>

      {message ? <Muted style={{ margin: "6px 0" }}>{message}</Muted> : null}

      {results.length > 0 ? (
        <>
          <SectionTitle aside={<Muted>点封面即安装</Muted>}>
            搜索结果（{results.length}）
          </SectionTitle>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(230px, 1fr))", gap: 10 }}>
            {results.map((game) => (
              <GameCard key={game.appId} game={game} onInstall={(g) => void doInstall(g)} />
            ))}
          </div>
        </>
      ) : searching ? (
        <EmptyState icon={<FaSyncAlt className="mdl-spin" />} title="搜索中…" body="在线接口有限速，响应可能需要数秒" />
      ) : !message ? (
        <EmptyState icon={<FaGamepad />} title="输入游戏名开始" body="支持中文游戏名与 AppID。点击封面卡片直接安装，安装完成需要重启 Steam。" />
      ) : null}

      {busy ? (
        <Row style={{ marginTop: 8 }}>
          <FaDownload /> <Muted>提交安装任务…</Muted>
        </Row>
      ) : null}
    </div>
  );
}
