import { DialogButton, ConfirmModal, Menu, MenuItem, showModal, showContextMenu } from "@decky/ui";
import { FaFolderOpen } from "react-icons/fa";
import {
  listAllGames, pinManifests, probeSteamstub, startUnpack, startUninstall,
  startVerify,
} from "../../backend";
import type { AllGameItem, SteamstubProbeResponse } from "../../backend";
import type { ReactNode } from "react";
import { openTab } from "../../nav";
import { formatBytes, usePollingAny } from "../../lib/store";
import { Column, EmptyState, Muted, Row, SectionTitle, Tag, ToneTag, UiStyles } from "../ui/primitives";
import { GameArt } from "../ui/GameArt";

// SFF: 已装页——全库扫描单列表（不做分页筛选，状态用标签内联说明）。
// 授权由 slssteam 的 auto-apps.lua 自动完成，这里只展示版本固定状态；
// A 键菜单：固定/取消固定（按当前状态二选一）+ 卸载游戏（彻底清理，
// 不再管理 config.yaml 的 AdditionalApps，所以没有「保留文件」的普通卸载）。
// 危险操作走 ConfirmModal（默认焦点取消）。

function confirmUninstall(game: AllGameItem) {
  showModal(
    <ConfirmModal
      strTitle={"卸载游戏「" + (game.name || game.appid) + "」？"}
      strDescription={"将删除：游戏文件、ACF、三处 depotcache、ManifestIds 版本锁、库登记、下载缓存。Proton 前缀（存档）默认保留。此操作不可撤销。"}
      strOKButtonText="卸载游戏"
      strCancelButtonText="取消"
      bDestructiveWarning={true}
      onOK={() => { void startUninstall(game.appid, true); }}
      onCancel={() => undefined}
    />
  );
}

function showReport(title: string, lines: string[], warnings?: string[]) {
  showModal(
    <ConfirmModal
      strTitle={title}
      strDescription={[...lines, ...(warnings ?? []).map((w) => "[警告] " + w)].join("\n")}
      strOKButtonText="知道了"
      bDestructiveWarning={false}
      onOK={() => undefined}
    />
  );
}

// 0.1.43：A 键菜单不再固定显示「检查 SteamStub 壳」——打开菜单时探测一次：
//   有壳 → 「脱 SteamStub 壳」；已脱壳（exe 无 .bind 但留着 .bak_stub）→「已脱壳」；
//   其他（无壳）→ 不显示这一项。探测结果缓存 60 秒（脱壳启动时清缓存）。
const _stubCache = new Map<string, { at: number; res: SteamstubProbeResponse }>();
const _STUB_CACHE_MS = 60 * 1000;

function openGameMenu(game: AllGameItem, refresh: () => void, target?: EventTarget) {
  const pinItem = game.pinned ? (
    <MenuItem key="unpin" onSelected={() => {
      void pinManifests(game.appid, false).then((r) => {
        refresh();
        if (r.ok && r.report) showReport("已取消固定版本", r.report);
        else if (!r.ok) showReport("取消固定失败", [r.message ?? ""]);
      });
    }}>
      取消固定版本
    </MenuItem>
  ) : (
    <MenuItem key="pin" onSelected={() => {
      void pinManifests(game.appid, true).then((r) => {
        refresh();
        if (r.ok && r.report) showReport("已固定版本", r.report, r.warnings);
        else if (!r.ok) showReport("固定失败", [r.message ?? ""]);
      });
    }}>
      固定版本
    </MenuItem>
  );
  const verifyItem = (
    <MenuItem key="verify" onSelected={() => {
      // 校验是后台任务：成功后切到队列页，那里有进度条；失败要弹窗说原因
      // （之前 void 掉返回值，点了「一点反应都没」）。
      void startVerify(game.appid, game.name).then((r) => {
        if (r.ok) openTab("queue");
        else showReport("校验启动失败", [r.message ?? "未知原因"]);
      }).catch((e) => showReport("校验启动失败", [String(e)]));
    }}>
      校验文件（自动修复）
    </MenuItem>
  );
  const uninstallItem = (
    <MenuItem key="uninstall" tone="destructive" onSelected={() => confirmUninstall(game)}>
      卸载游戏
    </MenuItem>
  );

  const showMenu = (probe: SteamstubProbeResponse | null) => {
    const stubItems: ReactNode[] = [];
    if (probe && probe.ok) {
      if (probe.hasSteamstub) {
        const st = probe;
        const packed = (st.exes ?? []).filter((e) => e.packed).map((e) => "  " + e.rel);
        stubItems.push(
          <MenuItem key="stub" onSelected={() => {
            showModal(
              <ConfirmModal
                strTitle={"发现 SteamStub 壳（" + (st.packedCount ?? packed.length) + " 个 exe）"}
                strDescription={[
                  "检测到 .bind 段（SteamStub DRM）：未拥有环境下启动会报 65432。是否脱壳？",
                  ...packed,
                ].join("\n")}
                strOKButtonText="脱 SteamStub 壳"
                strCancelButtonText="取消"
                bDestructiveWarning={false}
                onOK={() => {
                  _stubCache.delete(game.appid);
                  void startUnpack(game.appid, game.name).then((x) => {
                    if (x.ok) openTab("queue");
                    else showReport("脱壳启动失败", [x.message ?? "未知原因"]);
                  }).catch((e) => showReport("脱壳启动失败", [String(e)]));
                }}
                onCancel={() => undefined}
              />
            );
          }}>
            脱 SteamStub 壳
          </MenuItem>
        );
      } else if ((probe.unpackedCount ?? 0) > 0) {
        stubItems.push(
          <MenuItem key="stub-done" disabled>
            已脱壳
          </MenuItem>
        );
      }
    }
    showContextMenu(
      <Menu label={game.name || ("AppID " + game.appid)}>
        {pinItem}
        {verifyItem}
        {stubItems}
        {uninstallItem}
      </Menu>,
      target
    );
  };

  const cached = _stubCache.get(game.appid);
  if (cached && Date.now() - cached.at < _STUB_CACHE_MS) {
    showMenu(cached.res);
    return;
  }
  void probeSteamstub(game.appid)
    .then((r) => {
      _stubCache.set(game.appid, { at: Date.now(), res: r });
      showMenu(r);
    })
    .catch(() => showMenu(null));
}

function GameRow({ game, refresh }: { game: AllGameItem; refresh: () => void }) {
  return (
    <DialogButton
      className="mdl-btn mdl-row"
      noFocusRing
      onClick={(e) => openGameMenu(game, refresh, e.currentTarget ?? undefined)}
    >
      <GameArt appId={game.appid} name={game.name} style={{ width: 110, flex: "0 0 110px", borderRadius: 4 }} />
      <Column style={{ flex: 1, gap: 5, minWidth: 0 }}>
        <div style={{ fontSize: "14px", fontWeight: 600, color: "#e6eaee", whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
          {game.name || game.appid}
        </div>
        <Row style={{ flexWrap: "wrap", gap: 4 }}>
          <ToneTag tone={game.pinned ? "files_ok" : "cancelled"}
            label={game.pinned ? "已固定版本" : "未固定版本"} />
          <ToneTag tone={game.files_present ? "files_ok" : "files_missing"}
            label={game.files_present ? "文件完好" : "文件缺失"} />
          {game.size_on_disk > 0 ? <Tag>{formatBytes(game.size_on_disk)}</Tag> : null}
        </Row>
        <Muted style={{ whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
          AppID {game.appid} · {game.installdir || "(无 installdir)"}
        </Muted>
      </Column>
      <Muted style={{ padding: "0 6px" }}>A 管理</Muted>
    </DialogButton>
  );
}

export function LibraryPage() {
  const [data, refresh, loading, rpcError] = usePollingAny<{ items?: AllGameItem[]; steamRoot?: string }>(
    () => listAllGames(), 15000);
  const games = (data?.items ?? [])
    .slice()
    .sort((a, b) => Number(b.pinned) - Number(a.pinned)); // 已固定版本的排前

  return (
    <div style={{ padding: "4px 20px" }}>
      <UiStyles />
      <SectionTitle aside={games.length ? <Muted>{games.length} 个游戏</Muted> : undefined}>
        已装游戏
      </SectionTitle>
      {loading && games.length === 0 ? (
        <EmptyState title="正在扫描库…" />
      ) : rpcError && games.length === 0 ? (
        <EmptyState icon={<FaFolderOpen />} title="后端通信失败" body={rpcError} />
      ) : games.length === 0 ? (
        <EmptyState
          icon={<FaFolderOpen />}
          title="库里没有游戏"
          body={"扫描所有 Steam 库的 appmanifest_*.acf。" +
            (data?.steamRoot ? "Steam 根目录：" + data.steamRoot : "")}
        />
      ) : (
        <Column style={{ gap: 6 }}>
          {games.map((game) => (
            <GameRow key={game.appid} game={game} refresh={refresh} />
          ))}
        </Column>
      )}
    </div>
  );
}
