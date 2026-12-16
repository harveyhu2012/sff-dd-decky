import { useEffect, useMemo, useState, type CSSProperties, type ReactNode } from "react";

// SFF: GameArt 整体移植自上游（GPL-3.0）。
// 封面取图顺序：客户端本地缓存 → 同名 CDN → 旧版无哈希 CDN → 商店 API → 首字母色块。

type AppOverviewLike = {
  header_filename?: string;
  rt_store_asset_mtime?: number;
  local_cache_version?: number;
};
type AppStoreLike = { GetAppOverviewByAppID?: (id: number) => AppOverviewLike | null };

function artCandidates(appId: string): string[] {
  const urls: string[] = [];
  try {
    const store = (globalThis as unknown as { appStore?: AppStoreLike }).appStore;
    const overview = store?.GetAppOverviewByAppID?.(Number(appId));
    const header = overview?.header_filename;
    if (header) {
      if (overview?.local_cache_version) {
        urls.push(`https://steamloopback.host/assets/${appId}/${header}?c=${overview.local_cache_version}`);
      }
      urls.push(`https://shared.steamstatic.com/store_item_assets/steam/apps/${appId}/${header}?t=${overview?.rt_store_asset_mtime ?? 0}`);
    }
  } catch {
    // 客户端 store 可用性未知，落回 CDN 直链
  }
  urls.push(`https://cdn.cloudflare.steamstatic.com/steam/apps/${appId}/header.jpg`);
  return [...new Set(urls)];
}

const storeHeaders = new Map<string, Promise<string | undefined>>();

function storeHeader(appId: string): Promise<string | undefined> {
  let lookup = storeHeaders.get(appId);
  if (!lookup) {
    lookup = fetch(`https://store.steampowered.com/api/appdetails?appids=${appId}&filters=basic`)
      .then((r) => (r.ok ? r.json() : undefined))
      .then((json) => {
        const url = json?.[appId]?.data?.header_image;
        return typeof url === "string" && url ? url : undefined;
      })
      .catch(() => undefined);
    storeHeaders.set(appId, lookup);
  }
  return lookup;
}

const firstWorking = new Map<string, number>();

function hueFor(appId: string): number {
  let hash = 0;
  for (const ch of appId) hash = (hash * 31 + ch.charCodeAt(0)) % 360;
  return hash;
}

function initials(name: string | undefined, appId: string): string {
  const words = (name ?? "").split(/\s+/).filter((w) => /[\p{L}\p{N}]/u.test(w));
  if (!words.length) return `#${appId.slice(-3)}`;
  if (words.length === 1) return [...words[0]].slice(0, 2).join("").toUpperCase();
  return (words[0][0] + words[1][0]).toUpperCase();
}

export function GameArt({ appId, name, style, children }: {
  appId: string; name?: string; style?: CSSProperties; children?: ReactNode;
}) {
  const base = useMemo(() => artCandidates(appId), [appId]);
  const [view, setView] = useState(() => ({ appId, index: firstWorking.get(appId) ?? 0, extra: undefined as string | undefined }));
  const current = view.appId === appId ? view : { appId, index: firstWorking.get(appId) ?? 0, extra: undefined };
  if (current !== view) setView(current);
  const { index, extra } = current;
  const [loadedSrc, setLoadedSrc] = useState<string | undefined>();

  const candidates = extra && !base.includes(extra) ? [...base, extra] : base;
  useEffect(() => {
    if (index < base.length || extra !== undefined) return;
    let alive = true;
    void storeHeader(appId).then((url) => { if (alive && url) setView((v) => (v.appId === appId ? { ...v, extra: url } : v)); });
    return () => { alive = false; };
  }, [appId, index, base.length, extra]);

  const src = candidates[index];
  const loaded = Boolean(src) && loadedSrc === src;
  const hue = hueFor(appId);
  return (
    <div
      style={{
        position: "relative", overflow: "hidden", aspectRatio: "460 / 215", width: "100%",
        background: `linear-gradient(135deg, hsl(${hue} 38% 30%), hsl(${(hue + 40) % 360} 32% 18%))`,
        ...style,
      }}
    >
      {!loaded ? (
        <div
          style={{
            position: "absolute", inset: 0, display: "flex", alignItems: "center", justifyContent: "center",
            color: `hsl(${hue} 60% 82%)`, fontSize: "26px", fontWeight: 700, letterSpacing: "1px",
          }}
        >
          {initials(name, appId)}
        </div>
      ) : null}
      {src ? (
        <img
          src={src}
          alt=""
          ref={(img) => { if (img && img.complete && img.naturalWidth > 0 && loadedSrc !== src) setLoadedSrc(src); }}
          onLoad={() => setLoadedSrc(src)}
          onError={() => setView((v) => (v.appId === appId ? { ...v, index: v.index + 1 } : v))}
          style={{ position: "absolute", inset: 0, width: "100%", height: "100%", objectFit: "cover", opacity: loaded ? 1 : 0 }}
        />
      ) : null}
      {children}
    </div>
  );
}
