import { ConfirmModal, Focusable, TextField, showModal } from "@decky/ui";
import { useCallback, useEffect, useState, type CSSProperties } from "react";
import { FaSave, FaSyncAlt, FaWifi } from "react-icons/fa";
import {
  disableCloudRedirect, enableCloudRedirect, getCloudSync,
  setCloudSyncConfig, testCloudSync,
} from "../../backend";
import type { CloudSyncResponse } from "../../backend";
import {
  ActionButton, Column, Muted, Row, SectionTitle, Tag, UiStyles,
} from "../ui/primitives";

// 云存档页：只管理方案 B（CloudRedirect 注入）。
// 启用后 Steam 自身的云存档走 WebDAV，同步状态以 Steam 客户端云图标为准。

const DEFAULT_WEBDAV_URL = "https://dav.jianguoyun.com/dav/";

function banner(color: string): CSSProperties {
  return {
    borderRadius: 8, padding: "8px 12px", marginBottom: 10, fontSize: "12px",
    lineHeight: 1.4, color, background: `${color}1f`, border: `1px solid ${color}55`,
  };
}

export function CloudSyncPage() {
  const [data, setData] = useState<CloudSyncResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [msg, setMsg] = useState("");
  const [url, setUrl] = useState(DEFAULT_WEBDAV_URL);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [keyPrefix, setKeyPrefix] = useState("sff-deck");

  const load = useCallback(async () => {
    setLoading(true);
    setErr("");
    try {
      const r = await getCloudSync();
      if (!r.ok) {
        setData(r);
        setErr(r.message || "读取配置失败");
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
  }, [load]);

  const doSave = async () => {
    if (busy) return;
    setBusy(true);
    setMsg("");
    try {
      const allowHttp = data?.config?.allow_insecure_http ?? true;
      const allowTls = data?.config?.allow_insecure_tls ?? true;
      const r = await setCloudSyncConfig(
        url.trim(), username, password, keyPrefix.trim(), allowHttp, allowTls);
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
      setMsg(r.message ?? (r.ok ? "连接正常" : "连接失败"));
    } catch (e) {
      setMsg("连接失败：" + String(e));
    } finally {
      setBusy(false);
    }
  };

  const doEnable = async () => {
    if (busy) return;
    setBusy(true);
    setMsg("");
    setErr("");
    try {
      const r = await enableCloudRedirect();
      if (!r.ok) {
        setErr("启用失败：" + (r.message ?? "未知错误"));
        return;
      }
      setMsg(r.message ?? "已启用，请重启 Steam 会话生效");
      await load();
    } catch (e) {
      setErr("启用失败：" + String(e));
    } finally {
      setBusy(false);
    }
  };

  const runDisable = async () => {
    if (busy) return;
    setBusy(true);
    setMsg("");
    setErr("");
    try {
      const r = await disableCloudRedirect();
      if (!r.ok) {
        setErr("停用失败：" + (r.message ?? "未知错误"));
        return;
      }
      setMsg(r.message ?? "已停用，请重启 Steam 会话生效");
      await load();
    } catch (e) {
      setErr("停用失败：" + String(e));
    } finally {
      setBusy(false);
    }
  };

  const doDisable = () => {
    if (busy) return;
    showModal(
      <ConfirmModal
        strTitle="停用 CloudRedirect？"
        strDescription="将移除 droiddeck-env 的 cloud_redirect.so 注入、恢复 SLSsteam 配置并删除 CloudRedirect 配置。需要完全退出并重启 Steam 会话后生效。"
        strOKButtonText="停用"
        strCancelButtonText="取消"
        onOK={() => { void runDisable(); }}
        onCancel={() => undefined}
      />
    );
  };

  const cr = data?.cloudredirect;
  const enabled = Boolean(cr?.enabled);
  const ready = Boolean(data?.configured || cr?.webdavReady);

  return (
    <div style={{ padding: "4px 20px" }}>
      <UiStyles />

      {enabled ? (
        <div style={banner("#1a9fff")}>
          CloudRedirect 已启用：Steam 云存档会写入 WebDAV（远端目录 CloudRedirect/）。
          同步状态以 Steam 客户端的云图标为准。
        </div>
      ) : null}
      {err ? <div style={banner("#e05a5a")}>{err}</div> : null}
      {msg ? <div style={banner("#1a9fff")}>{msg}</div> : null}

      <SectionTitle
        aside={(
          <ActionButton onClick={() => void load()} disabled={loading || busy}>
            {loading ? <FaSyncAlt className="mdl-spin" /> : <FaSyncAlt />} 刷新
          </ActionButton>
        )}
      >
        云存档同步（CloudRedirect）
      </SectionTitle>
      <Column style={{ gap: 8 }}>
        <Muted>
          通过注入 CloudRedirect 让 Steam 自身的云存档走 WebDAV。启用/停用后需完全退出并重启 Steam 会话生效；
          仅接管云存档，不同步时长/成就。
        </Muted>
        <Row style={{ flexWrap: "wrap", gap: 6 }}>
          <Tag color={enabled ? "#5cba47" : "#8b929a"}>{enabled ? "已启用" : "未启用"}</Tag>
          {cr?.provider ? <Tag>provider {cr.provider}</Tag> : null}
          <Tag color={cr?.envInjected ? "#5cba47" : "#8b929a"}>
            {cr?.envInjected ? "注入已写入" : "未注入"}
          </Tag>
          <Tag color={cr?.soInstalled ? "#5cba47" : "#8b929a"}>
            {cr?.soInstalled ? "cloud_redirect.so 已安装" : "cloud_redirect.so 未安装"}
          </Tag>
          <Tag>接管游戏 {cr?.namespaceCount ?? 0}</Tag>
          {cr?.slsDisableCloud ? (
            <Tag color={cr.slsDisableCloud === "no" ? "#5cba47" : "#f5a623"}>
              SLS DisableCloud: {cr.slsDisableCloud}
            </Tag>
          ) : null}
          {!ready && !enabled ? <Tag color="#f5a623">请先保存 WebDAV 配置</Tag> : null}
        </Row>
        <Row style={{ flexWrap: "wrap", gap: 8 }}>
          {enabled ? (
            <ActionButton variant="danger" disabled={busy} onClick={() => doDisable()}>
              停用 CloudRedirect
            </ActionButton>
          ) : (
            <ActionButton
              variant="primary"
              disabled={busy || !ready}
              onClick={() => void doEnable()}
            >
              启用 CloudRedirect
            </ActionButton>
          )}
          {enabled || cr?.envInjected ? <Muted>改动后请重启 Steam 会话生效。</Muted> : null}
        </Row>
      </Column>

      <SectionTitle>WebDAV 配置</SectionTitle>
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
      </Column>
    </div>
  );
}
