import { Navigation } from "@decky/ui";

// SFF: 路由改名 /sff-deck，页面集合精简为四页。
export const ROUTE = "/sff-deck";
export const NAV_EVENT = "sff-deck:navigate";
export type PageTab = "downloader" | "queue" | "library" | "settings";

let pendingTab: PageTab = "downloader";
let pendingAppId = "";

export function getPendingTab(): PageTab {
  return pendingTab;
}

export function getPendingAppId(): string {
  return pendingAppId;
}

export function openTab(tab: PageTab, appId = ""): void {
  pendingTab = tab;
  pendingAppId = appId;
  window.dispatchEvent(new CustomEvent(NAV_EVENT, { detail: { tab, appId } }));
  Navigation.Navigate(ROUTE);
  Navigation.CloseSideMenus();
}
