import { useCallback, useEffect, useRef, useState } from "react";
import {
  cancelJob, getEnvironment, getJobs, pauseJob, resumeJob,
} from "../backend";
import type {
  Environment, JobSnapshot,
} from "./types";

// SFF: 轻量轮询 store。原上游的 localStorage + CustomEvent 队列模型换掉：
// 任务状态的唯一真源在后端 job_manager，前端按需轮询快照。
// （queue 持久化不再需要：安装中 Steam 重启后，后端 Job 丢了，
//  「继续」= 用户重新发起安装，sff_dd 断点续传自动接上。）

const JOBS_POLL_MS = 1000;
const IDLE_POLL_MS = 4000;

function usePolling<T>(fn: () => Promise<T>, intervalMs = 1000): [T | null, () => void, boolean, string] {
  const [value, setValue] = useState<T | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const fnRef = useRef(fn);
  fnRef.current = fn;

  useEffect(() => {
    let alive = true;
    // SFF: RPC pending 超时兜底——后端进程未启动时 promise 永不 settle，
    // 若无此超时，页面永远停在「正在读取…」（实机 BUG1/4 第三轮根因）。
    const timeout = window.setTimeout(() => {
      if (alive && !doneRef.current) {
        setLoading(false);
        setError("后端 8 秒无响应——插件后端未启动或已崩溃。请到 Decky 设置查看本插件日志。");
      }
    }, 8000);
    const run = () => {
      fnRef.current().then((v) => {
        if (alive) {
          doneRef.current = true;
          setValue(v);
          setLoading(false);
          setError("");
        }
      }).catch((e) => {
        if (alive) {
          doneRef.current = true;
          setLoading(false);
          setError(String((e && (e as Error).message) || e || "后端无响应"));
        }
      });
    };
    run();
    const timer = window.setInterval(run, intervalMs);
    return () => {
      alive = false;
      window.clearTimeout(timeout);
      window.clearInterval(timer);
    };
  }, [intervalMs]);

  const doneRef = useRef(false);
  const refresh = useCallback(() => {
    fnRef.current().then(setValue).catch(() => undefined);
  }, []);
  return [value, refresh, loading, error];
}

export function useEnvironment(): [Environment | null, () => void, boolean, string] {
  const [value, refresh, loading, error] = usePolling<Environment>(() => getEnvironment(), 30000);
  return [value, refresh, loading, error];
}

export function useJobs(): [JobSnapshot[], () => void, string] {
  const [raw, refresh, loading, error] = usePolling<{ jobs: JobSnapshot[] }>(
    () => getJobs());
  const jobs = raw?.jobs ?? [];
  const busy = jobs.some((j) => j.status === "queued" || j.status === "running");

  // 空闲降频：busy 状态翻转时切换轮询间隔（interval 变化会重建 effect）
  const [, refreshIdle] = usePolling<{ jobs: JobSnapshot[] }>(
    () => getJobs(), busy ? JOBS_POLL_MS : IDLE_POLL_MS);
  void loading;

  return [jobs, busy ? refreshIdle : refresh, error];
}

// 通用轮询（列表页用：数据 + 刷新 + loading + 错误文本）
export function usePollingAny<T>(fn: () => Promise<T>, intervalMs = 15000):
  [T | null, () => void, boolean, string] {
  const [value, refresh, loading, error] = usePolling<T>(fn, intervalMs);
  return [value, refresh, loading, error];
}

export async function cancelJobById(jobId: string): Promise<boolean> {
  try {
    const r = await cancelJob(jobId);
    return r.ok;
  } catch {
    return false;
  }
}

export async function pauseJobById(jobId: string): Promise<boolean> {
  try {
    const r = await pauseJob(jobId);
    return r.ok;
  } catch {
    return false;
  }
}

export async function resumeJobById(jobId: string): Promise<boolean> {
  try {
    const r = await resumeJob(jobId);
    return r.ok;
  } catch {
    return false;
  }
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0";
  const mb = bytes / 1048576;
  if (mb >= 1024) return (mb / 1024).toFixed(2) + " GB";
  if (mb >= 1) return mb.toFixed(1) + " MB";
  return Math.round(bytes) + " B";
}
