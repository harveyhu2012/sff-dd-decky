import { useState } from "react";
import { FaSyncAlt, FaWifi } from "react-icons/fa";
import { probeCdn, setCdnHost, setWorkers } from "../../backend";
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

// SFF: 内置节点短名（设置页按钮用；未识别的直接显示 host）
const CDN_LABELS: Record<string, string> = {
  "alibaba.cdn.steampipe.steamcontent.com": "阿里云",
  "steampipe.akamaized.net": "Akamai",
  "cache11-tyo3.steamcontent.com": "东京 TYO3",
  "fastly.cdn.steampipe.steamcontent.com": "Fastly",
};

function cdnLabel(host: string): string {
  return CDN_LABELS[host] ?? host;
}

export function SettingsPage() {
  const [env, refreshEnv, loading, rpcError] = useEnvironment();
  const [probing, setProbing] = useState(false);
  const [savingHost, setSavingHost] = useState(false);
  const [cdnResult, setCdnResult] = useState("");
  const [savingWorkers, setSavingWorkers] = useState(false);
  const [workersResult, setWorkersResult] = useState("");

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

  const doSetHost = async (host: string) => {
    if (savingHost) return;
    setSavingHost(true);
    setCdnResult("");
    try {
      const r = await setCdnHost(host);
      setCdnResult(r.ok
        ? (host ? "已固定节点：" + cdnLabel(host) : "已恢复自动测速")
        : ("设置失败：" + (r.message ?? "")));
      refreshEnv();
    } catch (err) {
      setCdnResult("设置失败：" + String(err));
    } finally {
      setSavingHost(false);
    }
  };

  const doSetWorkers = async (value: number) => {
    if (savingWorkers) return;
    setSavingWorkers(true);
    setWorkersResult("");
    try {
      const r = await setWorkers(value);
      setWorkersResult(r.ok
        ? (value
          ? ("已设为 " + value + " 线程")
          : ("已设为自动（当前 " + (r.effective ?? 0) + " 线程）"))
        : ("设置失败：" + (r.message ?? "")));
      refreshEnv();
    } catch (err) {
      setWorkersResult("设置失败：" + String(err));
    } finally {
      setSavingWorkers(false);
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
        <ActionButton
          variant="primary"
          onClick={() => void doProbe()}
          disabled={probing || !!env.cdnHost}
        >
          {probing ? <FaSyncAlt className="mdl-spin" /> : <FaWifi />} 测速并选择最快节点
        </ActionButton>
        {cdnResult ? <Muted>{cdnResult}</Muted> : null}
      </Row>
      <Column style={{ gap: 6, marginTop: 8 }}>
        <Muted>
          当前：{env.cdnHost
            ? ("固定节点 " + cdnLabel(env.cdnHost) + "（失败会自动切到其它节点兜底）")
            : "自动（测速选择最快节点）"}
        </Muted>
        <Muted>默认固定 Fastly（实测最快）；点「自动」改为每次测速选择。</Muted>
        <Row style={{ flexWrap: "wrap", gap: 6 }}>
          <ActionButton
            variant={env.cdnHost ? undefined : "primary"}
            disabled={savingHost}
            onClick={() => void doSetHost("")}
          >
            自动
          </ActionButton>
          {(env.cdnHosts ?? []).map((h) => (
            <ActionButton
              key={h}
              variant={env.cdnHost === h ? "primary" : undefined}
              disabled={savingHost}
              onClick={() => void doSetHost(h)}
            >
              {cdnLabel(h)}
            </ActionButton>
          ))}
        </Row>
      </Column>

      <SectionTitle>下载并发</SectionTitle>
      <Column style={{ gap: 6 }}>
        <Muted>
          当前：{env.workersSetting
            ? ("手动 " + env.workersSetting + " 线程")
            : ("自动（" + (env.workers ?? 0) + " 线程）")}
        </Muted>
        <Row style={{ flexWrap: "wrap", gap: 6 }}>
          <ActionButton
            variant={env.workersSetting ? undefined : "primary"}
            disabled={savingWorkers}
            onClick={() => void doSetWorkers(0)}
          >
            自动
          </ActionButton>
          {(env.workersChoices ?? [4, 8, 12, 16]).map((w) => (
            <ActionButton
              key={w}
              variant={env.workersSetting === w ? "primary" : undefined}
              disabled={savingWorkers}
              onClick={() => void doSetWorkers(w)}
            >
              {w} 线程
            </ActionButton>
          ))}
        </Row>
        <Muted>自动：内部存储 12 线程、SD 卡/跨盘 4 线程（手机实测 12 线程最稳；上限 16）。</Muted>
        {workersResult ? <Muted>{workersResult}</Muted> : null}
      </Column>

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
