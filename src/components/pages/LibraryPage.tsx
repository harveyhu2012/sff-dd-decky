import { DialogButton, ConfirmModal, Menu, MenuItem, showModal, showContextMenu } from "@decky/ui";
import { FaFolderOpen } from "react-icons/fa";
import { useState } from "react";
import {
  listAllGames, registerGame, startUninstall, unregisterGame, pinManifests,
} from "../../backend";
import type { AllGameItem } from "../../backend";
import { formatBytes, usePollingAny } from "../../lib/store";
import { ActionButton, Chip, Column, EmptyState, Muted, Row, SectionTitle, Tag, ToneTag, UiStyles } from "../ui/primitives";
import { GameArt } from "../ui/GameArt";

// SFF: 已装页——全库扫描（含 Steam 自装 / 仅快速卸载的），授权状态标注，
// A 键菜单按状态提供：登记（无授权）/ 卸载、彻底清理、固定/解除版本固定。
// 危险操作走 ConfirmModal（默认焦点取消）。

type Filter = "all" | "authorized" | "unauthorized";

function confirm(game: AllGameItem, deep: boolean) {
  showModal(
    <ConfirmModal
      strTitle={(deep ? "彻底清理" : "卸载") + "「" + (game.name || game.appid) + "」？"}
      strDescription={deep
        ? "将删除：游戏文件、ACF、三处 depotcache、授权与库登记、下载缓存。Proton 前缀（存档）默认保留。此操作不可撤销。"
        : "仅摘除授权与库登记，游戏文件保留在磁盘上。"}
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
  const items = [];
  if (!game.authorized) {
    items.push(
      <MenuItem key="reg" onSelected={() => {
        void registerGame(game.appid, true).then((r) => {
          refresh();
          if (r.ok && r.report) showReport("登记完成", r.report, r.warnings);
          else if (!r.ok) showReport("登记失败", [r.message ?? ""]);
        });
      }}>
        登记（安装授权 + 固定当前版本）
      </MenuItem>,
    );
  } else {
    items.push(
      <MenuItem key="unreg" onSelected={() => {
        void unregisterGame(game.appid).then((r) => {
          refresh();
          if (r.ok && r.report) showReport("已撤销登记", r.report);
          else if (!r.ok) showReport("撤销失败", [r.message ?? ""]);
        });
      }}>
        撤销登记（移除授权，保留文件）
      </MenuItem>,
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
        固定版本（恢复版本锁 + 清残留）
      </MenuItem>,
    );
  }
  items.push(
    <MenuItem key="un" onSelected={() => confirm(game, false)}>卸载（保留游戏文件）</MenuItem>,
    <MenuItem key="deep" tone="destructive" onSelected={() => confirm(game, true)}>
      彻底清理（删除全部文件）
    </MenuItem>,
  );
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
          <ToneTag tone={game.authorized ? "files_ok" : "cancelled"}
            label={game.authorized ? "已授权" : "无授权"} />
          <ToneTag tone={game.files_present ? "files_ok" : "files_missing"}
            label={game.files_present ? "文件完好" : "文件缺失"} />
          <Tag>{game.library_index !== null ? "库 " + game.library_index : ""}</Tag>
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
  const [data, refresh, loading, rpcError] = usePollingAny<{ items?: AllGameItem[] }>(
    () => listAllGames(), 15000);
  const [filter, setFilter] = useState<Filter>("all");
  const games = data?.items ?? [];
  const shown = games.filter((g) => {
    if (filter === "authorized") return g.authorized;
    if (filter === "unauthorized") return !g.authorized;
    return true;
  });
  const authCount = games.filter((g) => g.authorized).length;
  const unauthCount = games.length - authCount;

  return (
    <div style={{ padding: "4px 20px" }}>
      <UiStyles />
      <SectionTitle aside={games.length ? <Muted>{games.length} 个游戏</Muted> : undefined}>
        已装游戏（全库）
      </SectionTitle>
      <Row style={{ gap: 6, marginBottom: 8, flexWrap: "wrap" }}>
        <Chip label="全部" count={games.length} selected={filter === "all"} onClick={() => setFilter("all")} />
        <Chip label="已授权" count={authCount} selected={filter === "authorized"} onClick={() => setFilter("authorized")} />
        <Chip label="无授权" count={unauthCount} selected={filter === "unauthorized"} onClick={() => setFilter("unauthorized")} />
        <ActionButton onClick={refresh}>刷新</ActionButton>
      </Row>
      {loading && games.length === 0 ? (
        <EmptyState title="正在扫描库…" />
      ) : rpcError && games.length === 0 ? (
        <EmptyState icon={<FaFolderOpen />} title="后端通信失败" body={rpcError} />
      ) : shown.length === 0 ? (
        <EmptyState
          icon={<FaFolderOpen />}
          title={filter === "all" ? "库里没有游戏" : "该筛选下没有游戏"}
          body="扫描所有 Steam 库的 appmanifest_*.acf。无授权的游戏（Steam 自装或已快速卸载）可通过 A 菜单「登记」纳入管理。"
        />
      ) : (
        <Column style={{ gap: 6 }}>
          {shown.map((game) => (
            <GameRow key={game.appid} game={game} refresh={refresh} />
          ))}
        </Column>
      )}
    </div>
  );
}
