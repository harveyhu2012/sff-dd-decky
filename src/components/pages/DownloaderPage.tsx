import { DialogButton, Focusable, TextField } from "@decky/ui";
import { useEffect, useState } from "react";
import { FaDownload, FaFileCode, FaGamepad, FaSearch, FaSyncAlt } from "react-icons/fa";
import { importLua, listLuaFiles, previewLua, searchGames, startInstall } from "../../backend";
import type { LuaFileItem, LuaPreviewResponse } from "../../backend";
import { NAV_EVENT, openTab, takePendingAppId } from "../../nav";
import { getSteamAppName } from "../../steam";
import type { GameSearchResult } from "../../lib/types";
import { ActionButton, Chip, EmptyState, Muted, Row, SectionTitle, Tag, UiStyles } from "../ui/primitives";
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
  // 论坛 lua 导入（补 depot key / 固定版本）
  const [luaOpen, setLuaOpen] = useState(false);
  const [luaPath, setLuaPath] = useState("");
  const [luaText, setLuaText] = useState("");
  const [luaBusy, setLuaBusy] = useState(false);
  const [luaMessage, setLuaMessage] = useState("");
  const [luaPreview, setLuaPreview] = useState<LuaPreviewResponse | null>(null);
  const [luaFiles, setLuaFiles] = useState<LuaFileItem[]>([]);
  const [luaScanBusy, setLuaScanBusy] = useState(false);
  const [luaScanMsg, setLuaScanMsg] = useState("");
  const [luaSelected, setLuaSelected] = useState("");
  // lua 解析 / 导入时的状态提示（zip 解析可能要几十秒，必须有反馈）
  const [luaHint, setLuaHint] = useState("");

  // 纯数字按 AppID 直接给卡片：不发商店搜索请求（按名搜索接口对数字命中率低还限速）。
  const appIdCard = (id: string): GameSearchResult => ({
    appId: id,
    name: getSteamAppName(id) || ("AppID " + id),
    image: "",
    price: "",
  });

  const doSearch = async (qOverride?: string) => {
    const q = (qOverride ?? query).trim();
    if (!q || searching) return;
    if (/^\d+$/.test(q)) {
      setMessage("");
      setResults([appIdCard(q)]);
      return;
    }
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

  const doScanLua = async () => {
    if (luaScanBusy) return;
    setLuaScanBusy(true);
    setLuaScanMsg("");
    try {
      const resp = await listLuaFiles();
      if (!resp.ok) {
        setLuaFiles([]);
        setLuaScanMsg("扫描失败：" + (resp.message ?? "未知错误"));
        return;
      }
      const files = resp.files ?? [];
      setLuaFiles(files);
      if (!files.length) {
        setLuaScanMsg("下载目录里没找到 .lua 文件（已查：" + ((resp.dirs ?? []).join("、") || "无可用目录") + "）");
      }
    } catch (err) {
      setLuaFiles([]);
      setLuaScanMsg("扫描失败：" + String(err));
    } finally {
      setLuaScanBusy(false);
    }
  };

  useEffect(() => {
    if (luaOpen) void doScanLua();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [luaOpen]);

  // 从 QAM / 其他页面带 AppID 进来：预填搜索框并直接给出一张可安装卡片。
  // 已挂载时走 NAV_EVENT，未挂载时走首次挂载；takePendingAppId 一次性取走。
  useEffect(() => {
    const applyPending = () => {
      const pending = takePendingAppId();
      if (!pending) return;
      setQuery(pending);
      setResults([{
        appId: pending,
        name: getSteamAppName(pending) || ("AppID " + pending),
        image: "",
        price: "",
      }]);
      setMessage("");
    };
    applyPending();
    window.addEventListener(NAV_EVENT, applyPending);
    return () => window.removeEventListener(NAV_EVENT, applyPending);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const doPreviewLua = async (pathOverride?: string) => {
    if (luaBusy) return;
    // 点选文件时用文件、忽略文本框里可能残留的粘贴内容
    const useText = pathOverride !== undefined ? "" : luaText;
    const usePath = (pathOverride !== undefined ? pathOverride : luaPath).trim();
    if (pathOverride !== undefined) {
      setLuaText("");
      setLuaPath(pathOverride);
      setLuaSelected(pathOverride);
    }
    setLuaBusy(true);
    setLuaMessage("");
    setLuaPreview(null);
    setLuaHint(/\.zip$/i.test(usePath)
      ? "正在解析 zip：读取 lua、校验本地 manifest（首次可能要十几秒）…"
      : "正在解析 lua 并检查本地 manifest（可能需要十几秒）…");
    try {
      const resp = await previewLua(useText, usePath);
      if (!resp.ok) {
        setLuaMessage("解析失败：" + (resp.message ?? "未知错误"));
        return;
      }
      setLuaPreview(resp);
      if (!resp.appid) setLuaMessage("未识别出 AppID：请用 <appid>.lua 命名，或其内容里包含 addappid(游戏AppID)。");
    } catch (err) {
      setLuaMessage("解析失败：" + String(err));
    } finally {
      setLuaBusy(false);
      setLuaHint("");
    }
  };

  const doImportLua = async () => {
    if (luaBusy) return;
    setLuaBusy(true);
    setLuaMessage("");
    setLuaHint("正在保存 lua（key / 固定版本 / 本地 manifest 登记）…");
    try {
      const resp = await importLua("", luaText, luaPath.trim());
      if (!resp.ok) {
        setLuaMessage("导入失败：" + (resp.message ?? "未知错误"));
        return;
      }
      const appId = resp.appid ?? luaPreview?.appid ?? "";
      if (!appId) {
        setLuaMessage("已保存 key，但没识别出 AppID，无法自动开始下载。");
        return;
      }
      const dlcNote = (resp.dlcs ?? []).length ? "，DLC " + (resp.dlcs ?? []).length + " 个将跟随独立安装" : "";
      const lm = resp.localManifests;
      const lmNote = lm && (((lm.matched ?? []).length) || ((lm.wouldPin ?? []).length))
        ? "，本地 manifest 命中 " + (lm.matched ?? []).length + " 个"
          + ((lm.wouldPin ?? []).length ? "（另固定 " + (lm.wouldPin ?? []).length + " 个）" : "")
        : "";
      setLuaMessage("已保存 lua：新增 key " + (resp.addedKeys ?? 0) + " 个，固定 gid " + (resp.gidsCount ?? 0) + " 个" + dlcNote + lmNote + "。开始下载…");
      setLuaHint("正在建立下载任务（后端要查 AppInfo，可能需要十几秒）…");
      const started = await startInstall(appId, "");
      if (started.ok) {
        setLuaHint("已提交，正在跳转到任务队列…");
        openTab("queue");
      } else {
        setLuaMessage("已保存 lua，但下载没能开始：" + (started.message ?? started.code ?? "未知错误"));
      }
    } catch (err) {
      setLuaMessage("导入失败：" + String(err));
    } finally {
      setLuaBusy(false);
      setLuaHint("");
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

      <Row style={{ width: "100%", marginBottom: 8 }}>
        <ActionButton onClick={() => setLuaOpen((v) => !v)} disabled={luaBusy}>
          <FaFileCode /> {luaOpen ? "收起 Lua 导入" : "从 Lua 导入（补 key / 固定版本）"}
        </ActionButton>
      </Row>

      {luaOpen ? (
        <div style={{
          border: "1px solid rgba(255,255,255,0.10)", borderRadius: 10,
          padding: 12, marginBottom: 10, display: "flex", flexDirection: "column", gap: 8,
          background: "rgba(255,255,255,0.03)",
        }}>
          <Muted>
            论坛 lua（addappid / setManifestid 语法）不能直接交给 SLSsteam 加载；
            这里只提取 depot key 存进用户库、把 setManifestid 当作版本固定，然后照常下载。
          </Muted>
          {luaBusy && luaHint ? (
            <Row>
              <FaSyncAlt className="mdl-spin" />
              <Muted style={{ color: "#1a9fff" }}>{luaHint}</Muted>
            </Row>
          ) : null}
          <Row style={{ width: "100%" }}>
            <ActionButton onClick={() => void doScanLua()} disabled={luaScanBusy}>
              {luaScanBusy ? <FaSyncAlt className="mdl-spin" /> : <FaSearch />} 扫描下载目录
            </ActionButton>
            {luaFiles.length > 0 ? <Muted>找到 {luaFiles.length} 个候选（lua / 含 lua 的 zip，点名字直接解析）</Muted> : null}
          </Row>
          {luaScanMsg ? <Muted style={{ color: "#f5a623" }}>{luaScanMsg}</Muted> : null}
          {luaFiles.length > 0 ? (
            <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
              {luaFiles.map((f) => (
                <Chip
                  key={f.path}
                  label={f.name + (f.appid ? " · " + f.appid : "")
                    + (f.kind === "zip"
                      ? "（zip" + (f.manifestCount ? " · " + f.manifestCount + " manifest" : "") + "）"
                      : "")}
                  selected={luaSelected === f.path}
                  onClick={() => void doPreviewLua(f.path)}
                />
              ))}
            </div>
          ) : null}
          <Row style={{ width: "100%" }}>
            <Focusable style={{ flex: 1 }}>
              <TextField
                placeholder="或手动填路径，如 /sdcard/Download/1234560.lua（也支持含 lua 的 zip）"
                value={luaPath}
                onChange={(e) => { setLuaPath(e.target.value); setLuaSelected(""); }}
              />
            </Focusable>
            <ActionButton onClick={() => void doPreviewLua()} disabled={luaBusy}>
              {luaBusy ? <FaSyncAlt className="mdl-spin" /> : <FaSearch />} 解析预览
            </ActionButton>
          </Row>
          <textarea
            placeholder="或直接粘贴 lua 内容（addappid / setManifestid 行）"
            value={luaText}
            onChange={(e) => setLuaText(e.target.value)}
            rows={5}
            spellCheck={false}
            style={{
              width: "100%", boxSizing: "border-box", resize: "vertical",
              borderRadius: 6, padding: 8, fontSize: "12px", lineHeight: 1.4,
              color: "#dfe3e6", background: "rgba(0,0,0,0.35)",
              border: "1px solid rgba(255,255,255,0.12)", fontFamily: "monospace",
            }}
          />
          {luaPreview ? (
            <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
              <Row style={{ flexWrap: "wrap", gap: 6 }}>
                {luaPreview.appid ? <Tag color="#1a9fff">AppID {luaPreview.appid}</Tag> : null}
                <Tag>depot {luaPreview.depots?.length ?? 0}</Tag>
                <Tag color={(luaPreview.newKeys ?? 0) > 0 ? "#5cba47" : undefined}>
                  带 key {luaPreview.keysCount ?? 0}（新增 {luaPreview.newKeys ?? 0}）
                </Tag>
                {(luaPreview.gidsCount ?? 0) > 0 ? <Tag color="#f5a623">固定 gid {luaPreview.gidsCount}</Tag> : null}
                {(luaPreview.tokensCount ?? 0) > 0 ? <Tag>token {luaPreview.tokensCount}</Tag> : null}
                {(luaPreview.dlcs ?? []).map((d) => (
                  <Tag key={d.appid} color="#a78bfa">
                    DLC {d.appid}{d.name ? " · " + d.name : ""}（独立安装）
                  </Tag>
                ))}
              </Row>
              {(luaPreview.depots ?? []).slice(0, 8).map((d) => (
                <Muted key={d.depotId}>
                  depot {d.depotId}：{d.hasKey ? (d.keyKnown ? "key 已有" : "key 新增") : "无 key"}
                  {d.gid ? "，gid " + d.gid : ""}
                </Muted>
              ))}
              {(luaPreview.localManifests?.matched ?? []).length > 0
                || (luaPreview.localManifests?.wouldPin ?? []).length > 0
                || (luaPreview.localManifests?.conflicts ?? []).length > 0 ? (
                <Row style={{ flexWrap: "wrap", gap: 6 }}>
                  <Tag color={(luaPreview.localManifests?.matched ?? []).length > 0 ? "#5cba47" : undefined}>
                    本地 manifest 命中 {(luaPreview.localManifests?.matched ?? []).length}/{(luaPreview.localManifests?.found ?? 0)}
                  </Tag>
                  {(luaPreview.localManifests?.wouldPin ?? []).map((wp) => (
                    <Tag key={"pin-" + wp.depotId} color="#f5a623">
                      将固定 {wp.depotId} → gid {wp.gid}
                    </Tag>
                  ))}
                  {(luaPreview.localManifests?.conflicts ?? []).map((cf) => (
                    <Tag key={"cf-" + cf.depotId} color="#e05a5a">
                      冲突 {cf.depotId}（{cf.gids.length} 个 gid）
                    </Tag>
                  ))}
                </Row>
              ) : null}
              {(luaPreview.localManifests?.matched ?? []).slice(0, 8).map((m) => (
                <Muted key={"lm-" + m.depotId + "-" + m.gid}>
                  本地 manifest：depot {m.depotId} gid {m.gid}（{m.from === "zip" ? "zip 内" : "同目录"}）
                  {m.file ? " · " + m.file : ""}
                </Muted>
              ))}
              {(luaPreview.localManifests?.invalid ?? []).slice(0, 4).map((inv) => (
                <Muted key={"inv-" + inv.file} style={{ color: "#f5a623" }}>
                  本地 manifest 无效：{inv.file}（{inv.reason}）
                </Muted>
              ))}
              {(luaPreview.warnings ?? []).map((w, i) => (
                <Muted key={i} style={{ color: "#f5a623" }}>警告：{w}</Muted>
              ))}
            </div>
          ) : null}
          {luaMessage ? <Muted style={{ color: "#f5a623" }}>{luaMessage}</Muted> : null}
          <Row>
            <ActionButton
              onClick={() => void doImportLua()}
              variant="primary"
              disabled={luaBusy || (!luaText.trim() && !luaPath.trim())}
            >
              <FaDownload /> 导入并下载
            </ActionButton>
            <ActionButton
              onClick={() => { setLuaText(""); setLuaPath(""); setLuaPreview(null); setLuaMessage(""); setLuaSelected(""); }}
              disabled={luaBusy}
            >
              清空
            </ActionButton>
          </Row>
        </div>
      ) : null}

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
          <FaSyncAlt className="mdl-spin" /> <Muted>正在建立下载任务（后端查 AppInfo，可能十几秒）…</Muted>
        </Row>
      ) : null}
    </div>
  );
}
