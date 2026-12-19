import { DialogButton, ConfirmModal, Menu, MenuItem, showModal, showContextMenu } from "@decky/ui";
import { FaFolderOpen } from "react-icons/fa";
import {
  listAllGames, pinManifests, startUninstall,
} from "../../backend";
import type { AllGameItem } from "../../backend";
import { formatBytes, usePollingAny } from "../../lib/store";
import { Column, EmptyState, Muted, Row, SectionTitle, Tag, ToneTag, UiStyles } from "../ui/primitives";
import { GameArt } from "../ui/GameArt";

// SFF: 已装页——全库扫描单列表（不做分页筛选，状态用标签内联说明）。
// 授权由 slssteam 的 auto-apps.lua 自动完成，这里只展示版本固定状态；
// A 键菜单提供固定/解除固定、卸载与彻底清理；危险操作走 ConfirmModal（默认焦点取消）。

function confirm(game: AllGameItem, deep: boolean) {
  showModal(
    <ConfirmModal
      strTitle={(deep ? "彻底清理" : "卸载") + "「" + (game.name || game.appid) + "」？"}
      strDescription={deep
        ? "将删除：游戏文件、ACF、三处 depotcache、ManifestIds 版本锁、库登记、下载缓存。Proton 前缀（存档）默认保留。此操作不可撤销。"
        : "将删除 ACF、库登记与 ManifestIds 版本锁，游戏文件保留在磁盘上；重启 Steam 后该游戏会从库中消失。"}
      strOKButtonText={deep ? "彻底清理" : "卸载"}
      strCancelButtonText="取消"
      bDestructiveWarning={true}
      onOK={() => { void startUninstall(game.appid, deep); }}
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

function openGameMenu(game: AllGameItem, refresh: () => void, target?: EventTarget) {
  const items = [
    <MenuItem key="unpin" onSelected={() => {
      void pinManifests(game.appid, false).then((r) => {
        refresh();
        if (r.ok && r.report) showReport("已解除版本固定", r.report);
        else if (!r.ok) showReport("解除失败", [r.message ?? ""]);
      });
    }}>
      解除版本固定
    </MenuItem>,
    <MenuItem key="pin" onSelected={() => {
      void pinManifests(game.appid, true).then((r) => {
        refresh();
        if (r.ok && r.report) showReport("已固定版本", r.report, r.warnings);
        else if (!r.ok) showReport("固定失败", [r.message ?? ""]);
      });
    }}>
      固定版本（写入版本锁 + 清残留）
    </MenuItem>,
    <MenuItem key="un" onSelected={() => confirm(game, false)}>卸载（保留游戏文件）</MenuItem>,
    <MenuItem key="deep" tone="destructive" onSelected={() => confirm(game, true)}>
      彻底清理（删除全部文件）
    </MenuItem>,
  ];
  showContextMenu(<Menu label={game.name || ("AppID " + game.appid)}>{items}</Menu>, target);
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
