import { useState } from "react";
import { FaSyncAlt, FaWifi } from "react-icons/fa";
import { probeCdn } from "../../backend";
import { useEnvironment } from "../../lib/store";
import { ActionButton, Column, EmptyState, Muted, Row, SectionTitle, StatTile, Tag, UiStyles } from "../ui/primitives";

// SFF: 设置页——环境自检 + 显式 CDN 测速按钮。
// 测速已从 get_environment 拆出（原 bug：自动测速把环境页拖死 30 秒+）。

function EnvRow({ label, value, ok }: { label: string; value: string; ok?: boolean }) {
  return (
    <Row style={{ gap: 10 }}>
      <div style={{ width: 150, flex: "0 0 150px", color: "#8b929a", fontSize: "13px" }}>{label}</div>
      {ok === undefined ? (
        <Muted style={{ flex: 1 }}>{value || "未知"}</Muted>
      ) : ok ? (
        <Tag color="#5cba47" style={{ flex: 1 }}>{value || "正常"}</Tag>
      ) : (
        <Tag color="#e05a5a" style={{ flex: 1 }}>{value || "异常"}</Tag>
      )}
    </Row>
  );
}

export function SettingsPage() {
  const [env, , loading, rpcError] = useEnvironment();
  const [probing, setProbing] = useState(false);
  const [cdnResult, setCdnResult] = useState("");

  const doProbe = async () => {
    if (probing) return;
    setProbing(true);
    setCdnResult("");
    try {
      const r = await probeCdn();
      setCdnResult(r.ok
        ? (r.host ? "最快节点：" + r.host : "全部节点不可达")
        : ("测速失败：" + (r.message ?? "")));
    } catch (err) {
      setCdnResult("测速失败：" + String(err));
    } finally {
      setProbing(false);
    }
  };

  if (!env) {
    return (
      <div style={{ padding: "4px 20px" }}>
        <UiStyles />
        {loading ? (
          <EmptyState icon={<FaSyncAlt className="mdl-spin" />} title="正在读取环境…" />
        ) : (
          <EmptyState
            icon={<FaSyncAlt />}
            title="后端通信失败"
            body={rpcError || "后端 RPC 无响应。插件后端可能加载失败——请查看 Decky 日志或重启 Steam 后重试。"}
          />
        )}
      </div>
    );
  }

  return (
    <div style={{ padding: "4px 20px" }}>
      <UiStyles />
      <SectionTitle>环境自检</SectionTitle>
      <Column style={{ gap: 6 }}>
        <EnvRow label="后端 Python" value={env.pythonVersion || "未知"} />
        <EnvRow label="下载引擎 sff_dd" value={env.engine ? "已加载" : "加载失败（详情见下方）"} ok={env.engine} />
        <EnvRow label="Steam 根目录" value={env.probing && !env.steamRoot ? "探测中（首次较慢）…" : (env.steamRoot || "未找到")} ok={env.probing && !env.steamRoot ? undefined : !!env.steamRoot} />
        <EnvRow label="SLS 配置目录" value={env.probing && !env.slsDir ? "探测中…" : (env.slsDir || "未找到")} ok={env.probing && !env.slsDir ? undefined : !!env.slsDir} />
        <EnvRow label="下载工作目录" value={env.workDir} />
      </Column>
      {env.engineError ? (
        <Column style={{ marginTop: 4 }}>
          <SectionTitle>引擎加载错误详情</SectionTitle>
          <div style={{
            fontFamily: "monospace", fontSize: "11px", color: "#ff8f8f",
            background: "rgba(224,90,90,0.1)", borderRadius: 6, padding: 10,
            whiteSpace: "pre-wrap", overflowWrap: "anywhere", maxHeight: 160, overflowY: "auto",
          }}>
            {env.engineError}
          </div>
        </Column>
      ) : null}

      <SectionTitle>CDN 节点</SectionTitle>
      <Row style={{ gap: 8 }}>
        <ActionButton variant="primary" onClick={() => void doProbe()} disabled={probing}>
          {probing ? <FaSyncAlt className="mdl-spin" /> : <FaWifi />} 测速并选择最快节点
        </ActionButton>
        {cdnResult ? <Muted>{cdnResult}</Muted> : null}
      </Row>

      <SectionTitle>说明</SectionTitle>
      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(160px, 1fr))", gap: 8, marginBottom: 8 }}>
        <StatTile label="安装流程" value="5 步落盘" />
        <StatTile label="下载" value="CDN 免授权" />
        <StatTile label="生效条件" value="重启 Steam" />
      </div>
      <Muted>
        本插件把游戏文件直接写入 Steam 库（ACF + SLS 授权 + 库登记 + depotcache），
        安装完成后需要重启 Steam 才能在库里看到游戏。
        下载缓存位于上方工作目录，安装成功后自动清理。
        彻底清理前会先出 dry_run 预检清单。
      </Muted>
    </div>
  );
}
