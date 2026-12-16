import { DialogButton, ConfirmModal, Menu, MenuItem, showModal, showContextMenu } from "@decky/ui";
import { FaFolderOpen } from "react-icons/fa";
import { startUninstall } from "../../backend";
import type { InstalledGame } from "../../lib/types";
import { formatBytes, useInstalled } from "../../lib/store";
import { Column, EmptyState, Muted, Row, SectionTitle, Tag, ToneTag, UiStyles } from "../ui/primitives";
import { GameArt } from "../ui/GameArt";

// SFF: 方案 B——行卡片 A 键打开上下文菜单（Steam 原生组件，手柄焦点自动可用），
// 「卸载 / 彻底清理」作为菜单项；确认用 ConfirmModal（默认焦点在取消，
// 危险操作天然多一层距离）。上游 itemActions.tsx 同款模式。

function openConfirmModal(game: InstalledGame, deep: boolean) {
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

function openGameMenu(game: InstalledGame, target?: EventTarget) {
  showContextMenu(
    <Menu label={game.name || ("AppID " + game.appid)}>
      <MenuItem
        onSelected={() => openConfirmModal(game, false)}
      >
        卸载（保留游戏文件）
      </MenuItem>
      <MenuItem
        tone="destructive"
        onSelected={() => openConfirmModal(game, true)}
      >
        彻底清理（删除全部文件）
      </MenuItem>
    </Menu>,
    target
  );
}

function GameRow({ game }: { game: InstalledGame }) {
  const filesOk = game.files_present;

  return (
    <DialogButton
      className="mdl-btn mdl-row"
      noFocusRing
      onClick={(e) => openGameMenu(game, e.currentTarget ?? undefined)}
    >
      <GameArt appId={game.appid} name={game.name} style={{ width: 110, flex: "0 0 110px", borderRadius: 4 }} />
      <Column style={{ flex: 1, gap: 5, minWidth: 0 }}>
        <div style={{ fontSize: "14px", fontWeight: 600, color: "#e6eaee", whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
          {game.name || game.appid}
        </div>
        <Row style={{ flexWrap: "wrap", gap: 4 }}>
          <ToneTag tone={filesOk ? "files_ok" : "files_missing"} label={filesOk ? "文件完好" : "文件缺失"} />
          <Tag>{game.library_index !== null ? "库 " + game.library_index : "未登记库"}</Tag>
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
  const [games, , rpcError] = useInstalled();

  return (
    <div style={{ padding: "4px 20px" }}>
      <UiStyles />
      <SectionTitle aside={games.length ? <Muted>按 AdditionalApps 登记顺序</Muted> : undefined}>
        已装游戏
      </SectionTitle>
      {rpcError && games.length === 0 ? (
        <EmptyState icon={<FaFolderOpen />} title="后端通信失败" body={rpcError} />
      ) : games.length === 0 ? (
        <EmptyState
          icon={<FaFolderOpen />}
          title="没有已登记的游戏"
          body="SLS config.yaml 的 AdditionalApps 为空。装好的游戏会出现在这里，A 键打开管理菜单。"
        />
      ) : (
        <Column style={{ gap: 6 }}>
          {games.map((game) => (
            <GameRow key={game.appid} game={game} />
          ))}
        </Column>
      )}
    </div>
  );
}
