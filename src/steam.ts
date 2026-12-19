import { useEffect, useState } from "react";

// SFF: 当前正在查看的 Steam 应用（库详情页 /library/app/<id>，或内嵌商店页
// store.steampowered.com/app/<id>）。移植自上游 decky-manifest-downloader/src/steam.ts。
// 读取的 WindowStore / GetStoreBrowser / appStore 都是 SteamUI 未公开内部接口，
// 全部防御式访问：取不到就当没有当前游戏，不影响插件其余功能。

type StoreBrowser = {
  // 已提交的 URL（页面加载完成后才更新）。
  URL?: string;
  // 正在加载中的请求 URL（点开商店页瞬间就有值，早于 URL 提交）。
  m_URLRequested?: string;
};

type WindowInstance = {
  LocationPathName?: string;
  GetStoreBrowser?: () => StoreBrowser | undefined;
};

function getMainWindowInstance(): WindowInstance | undefined {
  try {
    const store = (globalThis as unknown as {
      SteamUIStore?: {
        WindowStore?: {
          GamepadUIMainWindowInstance?: WindowInstance;
          MainWindowInstance?: WindowInstance;
        };
        GetFocusedWindowInstance?: () => WindowInstance | undefined;
      };
    }).SteamUIStore;
    const ws = store?.WindowStore;
    return ws?.GamepadUIMainWindowInstance ?? ws?.MainWindowInstance
      ?? store?.GetFocusedWindowInstance?.();
  } catch {
    return undefined;
  }
}

// Steam 客户端已知的游戏显示名（不发网络请求）；拿不到返回 undefined。
export function getSteamAppName(appId: string): string | undefined {
  try {
    const overview = (globalThis as unknown as {
      appStore?: {
        GetAppOverviewByAppID?: (id: number) => { display_name?: string } | null;
      };
    }).appStore?.GetAppOverviewByAppID?.(Number(appId));
    const name = overview?.display_name;
    return typeof name === "string" && name ? name : undefined;
  } catch {
    return undefined;
  }
}

export function getAppIdFromLocationText(text: string): string | undefined {
  return (
    text.match(/(?:\/app\/|[?&#]appid=)(\d+)/i)?.[1] ??
    text.match(/\/store\/app\/(\d+)/i)?.[1]
  );
}

// 用户当前正在看的应用：先看库详情页路由，再看内嵌商店浏览器 URL。
export function getCurrentViewedAppId(): string | undefined {
  const instance = getMainWindowInstance();
  if (!instance) return undefined;
  const fromRoute = instance.LocationPathName
    ? getAppIdFromLocationText(instance.LocationPathName)
    : undefined;
  if (fromRoute) return fromRoute;
  const browser = instance.GetStoreBrowser?.();
  const url = browser?.m_URLRequested || browser?.URL;
  return url ? getAppIdFromLocationText(url) : undefined;
}

// 每秒轮询当前路由/商店 URL；变化（含变成 undefined）时回调。返回取消函数。
export function startCurrentAppWatcher(
  onAppId: (appId: string | undefined) => void,
): () => void {
  let last: string | undefined;
  let initialized = false;
  const tick = () => {
    const id = getCurrentViewedAppId();
    if (!initialized || id !== last) {
      initialized = true;
      last = id;
      onAppId(id);
    }
  };
  tick();
  const interval = window.setInterval(tick, 1000);
  return () => window.clearInterval(interval);
}

// Hook：返回当前正在看的 appid（没有则 undefined），组件卸载时停止轮询。
export function useCurrentAppId(): string | undefined {
  const [appId, setAppId] = useState<string | undefined>(
    () => getCurrentViewedAppId());
  useEffect(() => startCurrentAppWatcher(setAppId), []);
  return appId;
}
