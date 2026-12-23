// SFF: 类型全部重定义。原上游 provider/queue/lua 管理类型已删除。
// 数据契约见 src/backend.ts 与后端 main.py。

export type PageTab = "downloader" | "queue" | "library" | "cloud" | "denuvo" | "settings";

export type JobStatus = "queued" | "running" | "done" | "failed" | "cancelled" | "paused";

export interface JobSnapshot {
  id: string;
  kind: "install" | "uninstall" | "deep_clean" | "verify" | string;
  appId: string;
  name: string;
  status: JobStatus;
  phase: string;
  bytesDone: number;
  bytesTotal: number;
  speed?: number;
  error: string;
  startedAt: number;
  finishedAt: number;
  cancelled: boolean;
  extra?: Record<string, any>;
  logs: string[];
}

export interface GameSearchResult {
  appId: string;
  name: string;
  image: string;
  price: string;
}

export interface InstalledGame {
  appid: string;
  name: string;
  installdir: string;
  library_index: number | null;
  library_path: string | null;
  acf_path: string | null;
  size_on_disk: number;
  size_from_depots: number;
  depots: string[];
  game_dir: string | null;
  files_present: boolean;
}

export interface Environment {
  ok: boolean;
  engine: boolean;
  steamRoot: string;
  slsDir: string;
  cdnHost: string;
  cdnHosts?: string[];
  workDir: string;
  workers?: number;
  workersSetting?: number;
  workersAuto?: number;
  workersChoices?: number[];
  userKeys?: number;
  pythonVersion?: string;
  engineError?: string;
  probing?: boolean;
}
