# -*- coding: utf-8 -*-
"""长任务管理（安装 / 卸载 / 清理）。

设计来源：plans/sff-dd-decky-换壳计划.md §3.2，以及
sff-droiddeck/docs/FlSteamLua借鉴分析.md 第三节的 TaskCenter 模型。

职责：
  * 在工作线程中跑长任务（下载安装 GB 级内容），绝不阻塞 Decky 的 asyncio 事件循环；
  * Job 持有进度快照（阶段 / 字节 / 状态 / 日志环形限长），前端按 1s 轮询；
  * 取消用 threading.Event，任务循环内每步检查；
  * 进度来源是 sff_dd.pipeline 的 format_event 事件字典 / 文本行，
    本模块只做消费与汇聚，不改 sff_dd 任何逻辑。

约束：纯标准库；线程内不得直接触碰任何 UI。
"""

import threading
import time
import traceback
from collections import deque

__all__ = ["Job", "JobManager", "job_manager"]

# 日志环形缓冲上限：只保留最近 N 条，防止 GB 级任务撑爆内存；
# 完整日志由调用方落盘（pipeline 的事件流可以旁路写文件）。
MAX_LOG_LINES = 200


class Job(object):
    """一个长任务的运行时状态（只读字段供快照，方法线程安全）。"""

    def __init__(self, job_id, kind, appid, name=""):
        self.id = job_id
        # kind: install / uninstall / deep_clean
        self.kind = kind
        self.appid = str(appid)
        self.name = name or ""

        self.status = "queued"        # queued / running / done / failed / cancelled
        self.phase = ""               # 人读阶段文本（查询/下载/解密/落盘...）
        self.bytes_done = 0
        self.bytes_total = 0
        self.error = ""
        self.started_at = time.time()
        self.finished_at = 0.0

        self._logs = deque(maxlen=MAX_LOG_LINES)
        self._logs_lock = threading.Lock()
        self.cancel_event = threading.Event()

    # ---- 线程安全的写入（工作线程调用） ----
    def log(self, text):
        if not text:
            return
        with self._logs_lock:
            self._logs.append(str(text))

    def set_phase(self, text):
        if text:
            self.phase = str(text)
            self.log(self.phase)

    def set_progress(self, done, total):
        try:
            self.bytes_done = int(done or 0)
        except (TypeError, ValueError):
            self.bytes_done = 0
        try:
            self.bytes_total = int(total or 0)
        except (TypeError, ValueError):
            self.bytes_total = 0

    def finish_ok(self, message=""):
        self.status = "done"
        self.finished_at = time.time()
        if message:
            self.log(message)

    def finish_error(self, message):
        self.status = "failed"
        self.error = str(message or "未知错误")
        self.finished_at = time.time()
        self.log("[失败] " + self.error)

    def finish_cancelled(self):
        self.status = "cancelled"
        self.finished_at = time.time()
        self.log("[取消] 用户请求停止")

    def cancel(self):
        self.cancel_event.set()

    @property
    def cancelled(self):
        return self.cancel_event.is_set()

    # ---- 快照（前端轮询调用） ----
    def snapshot(self):
        with self._logs_lock:
            logs = list(self._logs)
        return {
            "id": self.id,
            "kind": self.kind,
            "appId": self.appid,
            "name": self.name,
            "status": self.status,
            "phase": self.phase,
            "bytesDone": self.bytes_done,
            "bytesTotal": self.bytes_total,
            "error": self.error,
            "startedAt": self.started_at,
            "finishedAt": self.finished_at,
            "cancelled": self.cancelled,
            "logs": logs[-50:],
        }


class JobManager(object):
    """Job 容器 + 工作线程调度。

    并发策略：GB 级安装任务同一时刻只跑一个（安装互斥），
    卸载/清理与安装互斥（都要动 Steam 目录）。串行队列即可满足。
    """

    def __init__(self):
        self._jobs = {}
        self._order = []          # job_id 时序
        self._seq = 0
        self._lock = threading.Lock()
        self._worker = None       # 当前工作线程
        self._current = None      # 当前 Job

    # ------------------------------------------------------------------
    def _busy(self):
        return self._current is not None and not self._current.finished_at

    def submit(self, kind, appid, name="", target=None, on_event=None):
        """提交任务。target = callable(job) 在工作线程执行。

        on_event(job, event_type) 可选，在状态变化时于工作线程回调，
        供 Decky 后端发 toast（不得阻塞）。
        返回 (job, error)。error 非 None 表示拒绝（互斥/参数）。

        注意：self._lock 是不可重入 Lock，持锁期间绝不能再调用
        任何会拿同一把锁的方法（曾经在这里调 _next_id 导致自死锁）。
        """
        if target is None:
            return None, "no_target"
        with self._lock:
            if self._busy():
                return None, "busy"
            self._seq += 1
            job = Job("{}-{}".format(kind, self._seq), kind, appid, name)
            self._jobs[job.id] = job
            self._order.append(job.id)
            self._current = job

        def _run():
            try:
                job.status = "running"
                if on_event:
                    try:
                        on_event(job, "started")
                    except Exception:
                        pass
                target(job)
                if job.cancelled:
                    job.finish_cancelled()
                elif job.status == "running":
                    # target 正常返回但没显式收尾：视为成功
                    job.finish_ok()
            except Exception as exc:  # 工作线程兜底，绝不让线程静默死亡
                if job.cancelled:
                    job.finish_cancelled()
                else:
                    job.log(traceback.format_exc(-3))
                    job.finish_error(str(exc))
            except BaseException as exc:
                # KeyboardInterrupt / SystemExit：sff_dd 的进度回调用
                # KeyboardInterrupt 请求取消，必须接住并归档，否则 Job 卡在 running
                job.finish_cancelled()
                if not isinstance(exc, KeyboardInterrupt):
                    job.log("异常退出：{!r}".format(exc))
            finally:
                if on_event:
                    try:
                        on_event(job, "finished")
                    except Exception:
                        pass
                with self._lock:
                    if self._current is job:
                        self._current = None

        self._worker = threading.Thread(target=_run, name="sff-dd-" + kind, daemon=True)
        self._worker.start()
        return job, None

    # ------------------------------------------------------------------
    def cancel(self, job_id):
        job = self._jobs.get(str(job_id))
        if job is None:
            return False
        job.cancel()
        return True

    def get(self, job_id):
        return self._jobs.get(str(job_id))

    def snapshot_all(self, limit=30):
        """返回最近任务快照（旧在前），最多 limit 条。"""
        with self._lock:
            ids = list(self._order[-limit:])
        out = []
        for jid in ids:
            job = self._jobs.get(jid)
            if job is not None:
                out.append(job.snapshot())
        return out

    def prune(self, keep=20):
        """清理已完成的老任务记录（快照历史太长时调用）。"""
        with self._lock:
            while len(self._order) > keep:
                jid = self._order.pop(0)
                job = self._jobs.get(jid)
                if job is not None and job.finished_at:
                    self._jobs.pop(jid, None)


# 模块级单例：Decky 后端 main.py 直接 import 使用
job_manager = JobManager()
