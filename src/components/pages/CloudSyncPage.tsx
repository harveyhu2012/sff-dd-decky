import { Focusable, TextField } from "@decky/ui";
import { useCallback, useEffect, useState, type CSSProperties } from "react";
import {
  FaCloudDownloadAlt, FaCloudUploadAlt, FaHistory, FaSave, FaSyncAlt, FaWifi,
} from "react-icons/fa";
import {
  getCloudSync, listAllGames, restoreCloudBackup, setCloudSyncAuto,
  setCloudSyncConfig, setCloudSyncForce, startCloudSync, testCloudSync,
} from "../../backend";
import type { CloudBackupItem, CloudSyncResponse, CloudSyncRow } from "../../backend";
import { formatBytes } from "../../lib/store";
import { openTab } from "../../nav";
import {
  ActionButton, Column, EmptyState, Muted, Row, SectionTitle, Tag, UiStyles,
} from "../ui/primitives";

// SFF: 方案 A —— 存档手动云同步（WebDAV）。
// 只搬 userdata/<账号>/<appid>/remote 与 WebDAV 之间的文件，全程不动 Steam 进程；
// 与方案 B（CloudRedirect 注入）互斥，检测到 B 已启用时后端会拒绝任务。

// 0.1.20：地址缺省填坚果云（用户懒得手输）；真正生效仍要点「保存」
const DEFAULT_WEBDAV_URL = "https://dav.jianguoyun.com/dav/";

const STATE_META: Record<string, { label: string; color: string }> = {
  in_sync: { label: "已同步", color: "#5cba47" },
  local_only: { label: "仅本地", color: "#f5a623" },
  remote_only: { label: "仅远端", color: "#1a9fff" },
  local_newer: { label: "本地较新", color: "#f5a623" },
  remote_newer: { label: "远端较新", color: "#1a9fff" },
  conflict: { label: "两边都改了", color: "#e05a5a" },
  empty: { label: "空", color: "#8b929a" },
};

function fmtTime(ts: number): string {
  if (!ts) return "-";
  try {
    return new Date(ts * 1000).toLocaleString();
  } catch {
    return "-";
  }
}

function banner(color: string): CSSProperties {
  return {
    borderRadius: 8, padding: "8px 12px", marginBottom: 10, fontSize: "12px",
    lineHeight: 1.4, color, background: `${color}1f`, border: `1px solid ${color}55`,
  };
}

export function CloudSyncPage() {
  const [data, setData] = useState<CloudSyncResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const [url, setUrl] = useState(DEFAULT_WEBDAV_URL);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [keyPrefix, setKeyPrefix] = useState("sff-deck");
  const [names, setNames] = useState<Record<string, string>>({});

  const load = useCallback(async () => {
    setLoading(true);
    setErr("");
    try {
      const r = await getCloudSync();
      if (!r.ok) {
        setData(r);
        setErr(r.message || "读取存档列表失败");
        return;
      }
      setData(r);
      const c = r.config;
      if (c) {
        setUrl(c.url || DEFAULT_WEBDAV_URL);
        setUsername(c.username || "");
        setPassword(c.password || "");
        setKeyPrefix(c.key_prefix || "sff-deck");
      }
    } catch (e) {
      setErr("读取失败：" + String(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
    // 游戏名只是拿来显示（拿不到不影响功能）
    void (async () => {
      try {
        const r = await listAllGames();
        const map: Record<string, string> = {};
        (r.items ?? []).forEach((g) => {
          if (g.appid && g.name) map[g.appid] = g.name;
        });
        setNames(map);
      } catch {
        /* ignore */
      }
    })();
  }, [load]);

  const doSave = async () => {
    if (busy) return;
    setBusy(true);
    setMsg("");
    try {
      const allowHttp = data?.config?.allow_insecure_http ?? true;
      const allowTls = data?.config?.allow_insecure_tls ?? true;
      const r = await setCloudSyncConfig(url.trim(), username, password, keyPrefix.trim(), allowHttp, allowTls);
      setMsg(r.ok ? "已保存" : ("保存失败：" + (r.message ?? "未知错误")));
      if (r.ok) await load();
    } catch (e) {
      setMsg("保存失败：" + String(e));
    } finally {
      setBusy(false);
    }
  };

  const doTest = async () => {
    if (busy) return;
    setBusy(true);
    setMsg("正在测试连接…");
    try {
      const r = await testCloudSync();
      setMsg(r.ok
        ? `连接正常（远端目录 ${r.prefix || ""}，${r.prefix_created ? "已创建" : "已存在"}）`
        : ("连接失败：" + (r.message ?? "未知错误")));
    } catch (e) {
      setMsg("连接失败：" + String(e));
    } finally {
      setBusy(false);
    }
  };

  const doToggleAuto = async () => {
    if (busy) return;
    setBusy(true);
    setMsg("");
    try {
      const next = !(data?.autoSync ?? true);
      const r = await setCloudSyncAuto(next);
      setMsg(r.ok ? ("自动同步已" + (next ? "打开" : "关闭"))
        : ("设置失败：" + (r.message ?? "未知错误")));
      if (r.ok) await load();
    } catch (e) {
      setMsg("设置失败：" + String(e));
    } finally {
      setBusy(false);
    }
  };

  const doForce = async (row: CloudSyncRow) => {
    if (busy) return;
    setBusy(true);
    setMsg("");
    try {
      const next = !row.forced;
      const r = await setCloudSyncForce(row.appid, next);
      setMsg(r.ok
        ? (next ? ("已强制启用 " + row.appid + "（忽略 Steam 官方云）") : "已恢复自动禁用")
        : ("设置失败：" + (r.message ?? "未知错误")));
      if (r.ok) await load();
    } catch (e) {
      setMsg("设置失败：" + String(e));
    } finally {
      setBusy(false);
    }
  };

  const doSync = async (row: CloudSyncRow, op: "upload" | "download") => {
    if (busy) return;
    setBusy(true);
    setMsg("");
    try {
      const r = await startCloudSync(row.account, row.appid, op, names[row.appid] || "", false);
      if (r.ok) openTab("queue");
      else setMsg((op === "upload" ? "上传" : "拉取") + "无法开始：" + (r.message ?? "未知错误"));
    } catch (e) {
      setMsg("操作失败：" + String(e));
    } finally {
      setBusy(false);
    }
  };

  const doRestore = async (b: CloudBackupItem) => {
    if (busy) return;
    setBusy(true);
    setMsg("");
    try {
      const r = await restoreCloudBackup(b.account, b.appid, b.name);
      setMsg(r.ok
        ? ("已恢复备份：" + b.name + (r.warning ? "（" + r.warning + "）" : ""))
        : ("恢复失败：" + (r.message ?? "未知错误")));
      if (r.ok) await load();
    } catch (e) {
      setMsg("恢复失败：" + String(e));
    } finally {
      setBusy(false);
    }
  };

  const rows = data?.rows ?? [];
  const backups = data?.backups ?? [];
  const gameTitle = (appid: string): string =>
    names[appid] ? `${names[appid]}（${appid}）` : `AppID ${appid}`;

  return (
    <div style={{ padding: "4px 20px" }}>
      <UiStyles />

      {data?.steamRunning ? (
        <div style={banner("#f5a623")}>
          Steam 正在运行：上传/拉取都可以直接做（本页面就在 Steam 的 QAM 里，退不出去）。
          若该游戏正在跑或 Steam 自己往存档目录写，刚拉取的文件可能被覆盖 ——
          每次拉取前都会自动备份本地，可在下方「本地备份」里恢复。
        </div>
      ) : null}
      {data?.cloudredirect?.enabled ? (
        <div style={banner("#e05a5a")}>
          检测到 CloudRedirect（方案 B）已启用：{(data.cloudredirect.reasons || []).join("；")}。
          方案 A 与方案 B 不能同时使用 —— 请先停用 CloudRedirect。
        </div>
      ) : null}
      {err ? <div style={banner("#e05a5a")}>{err}</div> : null}
      {data?.remoteError ? <div style={banner("#e05a5a")}>远端：{data.remoteError}</div> : null}
      {msg ? <div style={banner("#1a9fff")}>{msg}</div> : null}

      <SectionTitle>自动同步</SectionTitle>
      <Column style={{ gap: 6 }}>
        <Row style={{ gap: 8, flexWrap: "wrap" }}>
          <ActionButton
            variant={(data?.autoSync ?? true) ? "primary" : undefined}
            disabled={busy}
            onClick={() => void doToggleAuto()}
          >
            <FaSyncAlt /> 自动同步：{(data?.autoSync ?? true) ? "开" : "关"}
          </ActionButton>
        </Row>
        <Muted>
          开：游戏退出后自动上传（只在本地比远端新时传）；每 15 分钟扫一次远端清单，
          有更新的就自动拉取（该游戏正在运行、或本地有未上传的新进度时不会拉）。
          只处理「本机有的游戏」：本机已安装的每轮都比较，本地没存档的从云端拉回来；
          本机没安装的游戏不会拉取。
          换机玩法：这台打完自动传 → 另一台把游戏装好后开 Steam 会自动拉。
        </Muted>
      </Column>

      <SectionTitle
        aside={(
          <ActionButton onClick={() => void load()} disabled={loading || busy}>
            {loading ? <FaSyncAlt className="mdl-spin" /> : <FaSyncAlt />} 刷新
          </ActionButton>
        )}
      >
        WebDAV 配置
      </SectionTitle>
      <Column style={{ gap: 6 }}>
        <Row style={{ width: "100%" }}>
          <Focusable style={{ flex: 1 }}>
            <TextField
              placeholder="地址，如 https://dav.jianguoyun.com/dav/"
              value={url}
              onChange={(e) => setUrl(e.target.value)}
            />
          </Focusable>
        </Row>
        <Row style={{ width: "100%" }}>
          <Focusable style={{ flex: 1 }}>
            <TextField
              placeholder="用户名（邮箱）"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
            />
          </Focusable>
        </Row>
        <Row style={{ width: "100%" }}>
          <Focusable style={{ flex: 1 }}>
            <TextField
              placeholder="应用密码"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          </Focusable>
        </Row>
        <Row style={{ width: "100%" }}>
          <Focusable style={{ flex: 1 }}>
            <TextField
              placeholder="远端目录（默认 sff-deck）"
              value={keyPrefix}
              onChange={(e) => setKeyPrefix(e.target.value)}
            />
          </Focusable>
        </Row>
        <Row style={{ gap: 8, flexWrap: "wrap" }}>
          <ActionButton variant="primary" onClick={() => void doSave()} disabled={busy}>
            <FaSave /> 保存
          </ActionButton>
          <ActionButton onClick={() => void doTest()} disabled={busy}>
            <FaWifi /> 测试连接
          </ActionButton>
        </Row>
        <Muted>
          坚果云：地址 <code>https://dav.jianguoyun.com/dav/</code>，密码需用「应用密码」；
          也可以在局域网自建（AList / OpenList / Nextcloud）后用 <code>http://</code> 地址。
        </Muted>
        <Muted>
          远端目录结构：{"<目录>/<账号>/<AppID>/存档文件"}，
          另加一份 <code>_sff_manifest.json</code> 记录 sha256 用于判断谁更新。
        </Muted>
      </Column>

      <SectionTitle>本机存档（{rows.length}）</SectionTitle>
      {!data ? (
        <EmptyState title={loading ? "正在读取…" : "尚未读取"} />
      ) : !data.configured ? (
        <EmptyState
          title="还没有配置 WebDAV"
          body="填好上面的地址、用户名与应用密码并保存，然后点「刷新」对比本地与远端。"
        />
      ) : rows.length === 0 ? (
        <EmptyState
          title="本机没有发现存档"
          body="这里只列「本机有存档」的游戏：先运行一次游戏（Steam 会在 userdata/<账号>/<AppID>/remote 或 Proton 前缀里生成存档）后再刷新。"
        />
      ) : (
        <Column style={{ gap: 8 }}>
          {rows.map((row) => {
            const meta = STATE_META[row.state] ?? { label: row.state, color: "#8b929a" };
            const localOnly = row.compare.local_only.length + row.compare.changed_local.length;
            const remoteOnly = row.compare.remote_only.length + row.compare.changed_remote.length;
            const last = (data?.lastSync ?? {})[row.account + "/" + row.appid] ?? null;
            return (
              <div key={row.account + "/" + row.appid} style={{
                border: "1px solid rgba(255,255,255,0.10)", borderRadius: 10,
                padding: 10, background: "rgba(255,255,255,0.03)",
                display: "flex", flexDirection: "column", gap: 6,
              }}>
                <Row style={{ gap: 8, flexWrap: "wrap" }}>
                  <span style={{ fontWeight: 600 }}>{gameTitle(row.appid)}</span>
                  <Tag color={meta.color}>{meta.label}</Tag>
                  <Tag>账号 {row.account}</Tag>
                  {row.ownedBySteam ? <Tag color="#8b929a">Steam 官方云接管</Tag> : null}
                  {row.forced ? <Tag color="#f5a623">已强制启用</Tag> : null}
                  {row.running ? <Tag color="#f5a623">运行中</Tag> : null}
                </Row>
                <Muted>
                  本地：{row.local
                    ? `${row.local.file_count} 个文件 / ${formatBytes(row.local.total_size)}`
                    : "无"}
                  {"　｜　"}
                  远端：{row.remote
                    ? `${row.remote.file_count} 个文件 / ${formatBytes(row.remote.total_size)}`
                    : "无"}
                </Muted>
                {last ? (
                  <Muted>
                    上次同步：上传 {last.upload ? fmtTime(last.upload) : "—"}
                    {"　｜　"}
                    拉取 {last.download ? fmtTime(last.download) : "—"}
                  </Muted>
                ) : null}
                {row.ownedBySteam ? (
                  <Muted style={{ color: "#f5a623" }}>
                    这个游戏是 Steam 真拥有（官方云已接管）→ 本插件自动禁用，避免两边打架；
                    确实要用本插件同步就点「强制启用」。
                  </Muted>
                ) : null}
                {row.running ? (
                  <Muted style={{ color: "#f5a623" }}>
                    该游戏正在运行：拉取已禁用（退出时游戏会写回存档覆盖掉刚拉的）；上传仍可用。
                  </Muted>
                ) : null}
                {row.compare.conflict.length > 0 ? (
                  <Muted style={{ color: "#e05a5a" }}>
                    需要留意：{row.compare.conflict.slice(0, 3).join("、")}
                    {row.compare.conflict.length > 3 ? " …" : ""}
                    （两边都有改动，选一边覆盖；拉取前会自动备份本地）
                  </Muted>
                ) : null}
                <Row style={{ gap: 8, flexWrap: "wrap" }}>
                  <ActionButton
                    disabled={busy || !row.local || !!row.ownedBySteam}
                    variant={row.local && (!row.remote || localOnly > 0) ? "primary" : undefined}
                    onClick={() => void doSync(row, "upload")}
                  >
                    <FaCloudUploadAlt /> 上传到云端
                  </ActionButton>
                  <ActionButton
                    disabled={busy || !row.remote || !!row.ownedBySteam || !!row.running}
                    variant={row.remote && (!row.local || remoteOnly > 0) ? "primary" : undefined}
                    onClick={() => void doSync(row, "download")}
                  >
                    <FaCloudDownloadAlt /> 拉取到本机
                  </ActionButton>
                  {row.ownedBySteam !== undefined || row.forced ? (
                    <ActionButton disabled={busy} onClick={() => void doForce(row)}>
                      {row.forced ? "取消强制" : "强制启用"}
                    </ActionButton>
                  ) : null}
                </Row>
              </div>
            );
          })}
        </Column>
      )}

      <SectionTitle>本地备份（拉取前自动生成）</SectionTitle>
      {backups.length === 0 ? (
        <Muted>暂无备份。每次「拉取到本机」前都会把本地存档整份备份到插件工作目录。</Muted>
      ) : (
        <Column style={{ gap: 6 }}>
          {backups.slice(0, 10).map((b) => (
            <Row key={b.account + "/" + b.appid + "/" + b.name}
              style={{ gap: 8, flexWrap: "wrap" }}>
              <FaHistory />
              <span>{gameTitle(b.appid)}</span>
              <Muted>{fmtTime(b.mtime)} · {b.file_count} 个文件 / {formatBytes(b.total_size)}</Muted>
              <ActionButton disabled={busy} onClick={() => void doRestore(b)}>恢复</ActionButton>
            </Row>
          ))}
          {data?.backupDir ? <Muted>备份目录：{data.backupDir}</Muted> : null}
        </Column>
      )}

      <SectionTitle>说明</SectionTitle>
      <Muted>
        列表只显示「本机有存档」的游戏（不再遍历远端独有的 AppID），所以打开更快；
        自动同步也只处理「本机有的游戏」（本地有存档 ∪ 本机已安装），本机没装的游戏不会拉取。
        这是「方案 A」：纯文件搬运，不需要动 Steam 进程，Steam 开着也能用。
        上传只传内容有变化的文件（按 sha256 跳过）；拉取是两阶段提交 ——
        先把要更新的文件全下载到 .sff_staging 并校验，全部通过才一次性替换，
        中途失败/取消时本地原样不动（另有一份拉取前的整份备份）。
        Steam 真拥有的游戏默认自动禁用（官方云接管），可逐行「强制启用」。
        以后若启用「方案 B」（CloudRedirect 注入 Steam），两者互斥，只能选一个。
      </Muted>
    </div>
  );
}
