# -*- coding: utf-8 -*-
"""长任务管理（安装 / 卸载 / 清理）+ 中断持久化。

设计来源：plans/sff-dd-decky-换壳计划.md §3.2（本地工作区文档），以及
docs/FlSteamLua借鉴分析.md 第三节的 TaskCenter 模型。

职责：
  * 在工作线程中跑长任务（下载安装 GB 级内容），绝不阻塞 Decky 的 asyncio 事件循环；
  * **串行队列**：submit 时若有任务在跑，新任务排队（queued），
    当前任务结束后自动接力（实机需求：点多个游戏自动排队）；
  * Job 持有进度快照（阶段 / 字节 / 状态 / 日志环形限长），前端按 1s 轮询；
  * 取消用 threading.Event，任务循环内每步检查；
  * **中断持久化**：任务提交与状态变化写 JSON；进程重启后 main.py 读取，
    把未完成任务标记为 interrupted 供前端显示「继续」（断点续传兜底）。

约束：纯标准库；线程内不得直接触碰任何 UI。
"""

import json
import os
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
        # kind: install / uninstall / deep_clean / verify
        self.kind = kind
        self.appid = str(appid)
        self.name = name or ""

        self.status = "queued"        # queued / running / done / failed / cancelled / paused
        self.phase = ""               # 人读阶段文本（查询/下载/解密/落盘...）
        # 本次「停止」的语义：cancel = 取消（清掉已下载）；pause = 暂停（保留，可续传）
        self.cancel_mode = "cancel"
        # 可选回调：真正被「取消」时调用（用于删 <work>/<appid> 下载缓存）
        self.on_cancel = None
        self.bytes_done = 0
        self.bytes_total = 0
        self.error = ""
        # 可选扩展字段（字典，JSON 安全）：如安装完成后检测到的 SteamStub 壳
        # 信息 → 前端据 job 快照弹「一键脱壳」确认（0.1.42）
        self.extra = {}
        self.started_at = time.time()
        self.finished_at = 0.0

        self._logs = deque(maxlen=MAX_LOG_LINES)
        self._logs_lock = threading.Lock()
        # 进度样本（time, bytes_done），用于 snapshot 的 speed（字节/秒）
        self._speed_lock = threading.Lock()
        self._speed_samples = deque(maxlen=1024)
        self.cancel_event = threading.Event()

    # ---- 线程安全的写入（工作线程调用） ----
    def log(self, text):
        if not text:
            return
        with self._logs_lock:
            self._logs.append(str(text))

    def set_phase(self, text, log=True):
        """更新阶段文本；``log=False`` 时只改 phase 不写日志（高频进度用）。"""
        if text:
            self.phase = str(text)
            if log:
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
        # 记录进度样本（速度 = 最近窗口内的字节增量 / 时间差）
        with self._speed_lock:
            self._speed_samples.append((time.time(), self.bytes_done))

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

    def finish_paused(self):
        """暂停：保留已下载的文件，等用户手动「继续」。"""
        self.status = "paused"
        self.finished_at = 0.0
        self.log("[暂停] 已暂停（已下载的进度已保留，可随时继续）")

    def cancel(self):
        """取消：结束后会删掉已下载的缓存（与 Steam 的 Cancel 一致）。"""
        self.cancel_mode = "cancel"
        self.cancel_event.set()

    def pause(self):
        """暂停：停线程但保留文件（与 Steam 的 Pause 一致）。"""
        self.cancel_mode = "pause"
        self.cancel_event.set()

    @property
    def cancelled(self):
        return self.cancel_event.is_set()

    def speed(self, window=3.0):
        """最近 window 秒的平均进度速率（字节/秒）；样本不足返回 0。

        窗口内没有新样本（阶段切换/卡住/已结束）时自然归 0。
        """
        now = time.time()
        with self._speed_lock:
            samples = list(self._speed_samples)
        samples = [s for s in samples if now - s[0] <= window]
        if len(samples) < 2:
            return 0
        (t0, b0), (t1, b1) = samples[0], samples[-1]
        dt = t1 - t0
        if dt <= 0:
            return 0
        return max(0, int((b1 - b0) / dt))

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
            "speed": self.speed() if self.status == "running" else 0,
            "extra": dict(self.extra),
            "logs": logs[-50:],
        }


class JobManager(object):
    """Job 容器 + 串行队列调度。

    并发策略：GB 级任务同一时刻只跑一个；submit 时若有任务在跑，
    新任务进 **等待队列**（status=queued），当前任务结束的 finally
    里自动出队下一个——点多个游戏即自动排队（实机需求 2026-12-17）。
    """

    def __init__(self):
        self._jobs = {}
        self._order = []          # job_id 时序
        self._seq = 0
        self._lock = threading.Lock()
        self._worker = None       # 当前工作线程
        self._current = None      # 当前 Job
        self._queue = []          # 等待队列（Job 对象，FIFO）
        self._targets = {}        # job_id -> target（排队任务的目标函数）
        self._on_events = {}      # job_id -> on_event 回调

    # ------------------------------------------------------------------
    def _busy(self):
        return self._current is not None and not self._current.finished_at

    def submit(self, kind, appid, name="", target=None, on_event=None,
               on_cancel=None):
        """提交任务。target = callable(job) 在工作线程执行。

        on_event(job, event_type) 可选，在状态变化时于工作线程回调，
        供 Decky 后端发 toast（不得阻塞）。
        on_cancel(job) 可选，任务被**取消**（不是暂停）时调用（删下载缓存）。
        返回 (job, error)。error 非 None 表示拒绝（互斥/参数）。

        注意：self._lock 是不可重入 Lock，持锁期间绝不能再调用
        任何会拿同一把锁的方法（曾经在这里调 _next_id 导致自死锁）。
        """
        if target is None:
            return None, "no_target"
        appid = str(appid)
        with self._lock:
            # 同一游戏已在队列（running/queued）→ 不重复入队
            for other in self._jobs.values():
                if (other.appid == appid
                        and other.status in ("running", "queued")):
                    return None, "duplicate"
            self._seq += 1
            job = Job("{}-{}".format(kind, self._seq), kind, appid, name)
            job.on_cancel = on_cancel
            self._jobs[job.id] = job
            self._order.append(job.id)
            self._targets[job.id] = target
            self._on_events[job.id] = on_event
            if self._busy():
                # 有任务在跑：进等待队列（queued），结束后自动接力
                self._queue.append(job)
                job.log("[排队] 前面还有任务，等待执行")
                self._persist_write()
                return job, None
            self._current = job
            self._persist_write()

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
                    self._finish_interrupted(job)
                elif job.status == "running":
                    # target 正常返回但没显式收尾：视为成功
                    job.finish_ok()
            except Exception as exc:  # 工作线程兜底，绝不让线程静默死亡
                if job.cancelled:
                    self._finish_interrupted(job)
                else:
                    job.log(traceback.format_exc(-3))
                    job.finish_error(str(exc))
            except BaseException as exc:
                # KeyboardInterrupt / SystemExit：sff_dd 的进度回调用
                # KeyboardInterrupt 请求停止，必须接住并归档，否则 Job 卡在 running
                self._finish_interrupted(job)
                if not isinstance(exc, KeyboardInterrupt):
                    job.log("异常退出：{!r}".format(exc))
            finally:
                if on_event:
                    try:
                        on_event(job, "finished")
                    except Exception:
                        pass
                with self._lock:
                    self._persist_write()
                self._finish_and_relay(job)

        self._worker = threading.Thread(target=_run, name="sff-dd-" + kind, daemon=True)
        self._worker.start()
        return job, None

    def _finish_and_relay(self, job):
        """任务收尾：清 current，出队下一个排队任务接力启动。"""
        next_job = None
        next_target = None
        next_on_event = None
        with self._lock:
            if self._current is job:
                self._current = None
            while self._queue:
                cand = self._queue.pop(0)
                if cand.cancelled:
                    # 排队期间被取消的：归档并继续出队
                    cand.finish_cancelled()
                    continue
                next_job = cand
                next_target = self._targets.pop(next_job.id, None)
                next_on_event = self._on_events.pop(next_job.id, None)
                self._current = next_job
                break
        if next_job is None or next_target is None:
            return

        def _run_queued():
            try:
                next_job.status = "running"
                if next_on_event:
                    try:
                        next_on_event(next_job, "started")
                    except Exception:
                        pass
                next_target(next_job)
                if next_job.cancelled:
                    self._finish_interrupted(next_job)
                elif next_job.status == "running":
                    next_job.finish_ok()
            except Exception as exc:
                if next_job.cancelled:
                    self._finish_interrupted(next_job)
                else:
                    next_job.log(traceback.format_exc(-3))
                    next_job.finish_error(str(exc))
            except BaseException as exc:
                self._finish_interrupted(next_job)
                if not isinstance(exc, KeyboardInterrupt):
                    next_job.log("异常退出：{!r}".format(exc))
            finally:
                if next_on_event:
                    try:
                        next_on_event(next_job, "finished")
                    except Exception:
                        pass
                with self._lock:
                    self._persist_write()
                self._finish_and_relay(next_job)

        threading.Thread(target=_run_queued,
                         name="sff-dd-relay-" + next_job.kind,
                         daemon=True).start()

    # ------------------------------------------------------------------
    def _finish_interrupted(self, job):
        """任务被停止时的收尾：按 cancel_mode 区分「暂停」与「取消」。

        * pause：状态标 paused，**保留** <work>/<appid>（下次继续即断点续传）；
        * cancel：状态标 cancelled，并调用 on_cancel（删下载缓存，与 Steam 一致）。
        """
        if job.cancel_mode == "pause":
            job.finish_paused()
            return
        job.finish_cancelled()
        cb = getattr(job, "on_cancel", None)
        if cb is not None:
            try:
                cb(job)
            except Exception as exc:  # noqa: BLE001 - 清理失败不能影响归档
                job.log("[清理] 删除下载缓存失败：{}".format(exc))

    def cancel(self, job_id, mode="cancel"):
        """取消 / 暂停任务。

        :param mode: ``"cancel"``（默认，取消并删已下载）或 ``"pause"``（暂停，保留）。

        0.1.37：``paused`` 的任务没有工作线程在监听 cancel_event，必须在这里
        直接归档（否则「取消」点了没反应）：
        - ``paused`` + ``cancel`` → 状态 cancelled，调 on_cancel 删下载缓存；
        - ``paused`` + ``pause``  → 已在暂停，保持原样；
        - ``running``/``queued`` → 走原来的停止路径（工作线程或排队分支收尾）。
        """
        job = self._jobs.get(str(job_id))
        if job is None:
            return False
        if mode == "pause":
            job.pause()
        else:
            job.cancel()
        # 排队中的任务立即归档（不占队列位）
        queued_hit = False
        paused_hit = False
        with self._lock:
            if job in self._queue and job.status == "queued":
                self._queue.remove(job)
                self._targets.pop(job.id, None)
                self._on_events.pop(job.id, None)
                queued_hit = True
            elif job.status == "paused":
                paused_hit = True
        if queued_hit:
            self._finish_interrupted(job)
        elif paused_hit and mode != "pause":
            # paused 没有工作线程做收尾（走不到 _finish_and_relay 的持久化），
            # 这里补一次归档 + 落盘，让 jobs.json 不再保留这条已取消记录
            self._finish_interrupted(job)
            with self._lock:
                self._persist_write()
        return True

    def get(self, job_id):
        return self._jobs.get(str(job_id))

    def active_appids(self):
        """当前内存中活跃（running/queued/paused）任务的 appid 集合。

        供 get_interrupted 过滤持久化文件用：jobs.json 里既有上次进程
        遗留的中断条目，也有本进程正在跑/已暂停的任务——后者不算「中断」。
        （paused 也算：它已经在队列里可见、可继续，不需要再弹提示条。）
        """
        with self._lock:
            out = set()
            for job in self._jobs.values():
                if job.status in ("running", "queued", "paused"):
                    out.add(str(job.appid))
            for job in self._queue:
                out.add(str(job.appid))
            return out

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

    def remove(self, job_id):
        """移除一条**已结束**的任务记录（队列页「清理」用）。

        running/queued 不允许直接移除（请先取消）；返回是否成功。
        """
        job_id = str(job_id)
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status in ("running", "queued"):
                return False
            self._jobs.pop(job_id, None)
            try:
                self._order.remove(job_id)
            except ValueError:
                pass
            self._targets.pop(job_id, None)
            self._on_events.pop(job_id, None)
            self._persist_write()
        return True

    def drop_finished(self, appid, statuses=("failed", "cancelled")):
        """清理同 appid 的已结束（默认 failed/cancelled）记录，返回移除数量。

        用于「重试」：新任务入队后把旧的失败/取消记录自动清掉，避免队列
        里同一游戏挂着多条历史失败条目。
        """
        appid = str(appid)
        statuses = tuple(statuses)
        removed = 0
        with self._lock:
            for jid in list(self._order):
                job = self._jobs.get(jid)
                if (job is not None and job.appid == appid
                        and job.status in statuses):
                    self._jobs.pop(jid, None)
                    try:
                        self._order.remove(jid)
                    except ValueError:
                        pass
                    self._targets.pop(jid, None)
                    self._on_events.pop(jid, None)
                    removed += 1
            if removed:
                self._persist_write()
        return removed

    # ------------------------------------------------------------------
    # 中断持久化
    # ------------------------------------------------------------------
    def set_persist_dir(self, path):
        """设置持久化目录（main.py _main 时调用一次）。"""
        self._persist_dir = path
        if path:
            os.makedirs(path, exist_ok=True)

    def _persist_write(self):
        """把未完成任务列表原子落盘（调用方需持有 self._lock）。"""
        persist_dir = getattr(self, "_persist_dir", "")
        if not persist_dir:
            return
        entries = []
        for jid in self._order:
            job = self._jobs.get(jid)
            # paused 也要落盘：重启后要能把它恢复成「已暂停」的队列项
            if job is not None and job.status in ("running", "queued", "paused"):
                entries.append({
                    "id": job.id, "kind": job.kind, "appid": job.appid,
                    "name": job.name, "bytesDone": job.bytes_done,
                    "bytesTotal": job.bytes_total, "startedAt": job.started_at,
                })
        path = os.path.join(persist_dir, "jobs.json")
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"jobs": entries}, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        except OSError:
            pass

    def load_interrupted(self):
        """读取上次未完成的任务列表（main.py 启动时调用一次）。"""
        persist_dir = getattr(self, "_persist_dir", "")
        if not persist_dir:
            return []
        path = os.path.join(persist_dir, "jobs.json")
        if not os.path.isfile(path):
            return []
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            out = []
            for e in data.get("jobs") or []:
                if isinstance(e, dict) and str(e.get("appid", "")).isdigit():
                    out.append(e)
            return out
        except Exception:
            return []

    def clear_interrupted(self):
        """清空持久化文件（用户重新提交/忽略后调用）。"""
        persist_dir = getattr(self, "_persist_dir", "")
        if not persist_dir:
            return
        path = os.path.join(persist_dir, "jobs.json")
        if os.path.isfile(path):
            try:
                os.remove(path)
            except OSError:
                pass

    def restore_paused(self, entries, on_cancel=None):
        """把上次未完成的条目（jobs.json）恢复成队列里的 ``paused`` 记录。

        Steam 式语义：启动后自动把队列恢复出来，但全部停在「已暂停」，
        由用户手工点「继续」（不再弹「是否恢复队列」的提示条）。
        :param on_cancel: 可选回调（job）；恢复出来的任务被「取消」时调用
            （删 <work>/<appid> 下载缓存）。0.1.37：恢复的任务没有 submit
            时注册的 on_cancel，不传的话「取消」只改状态、不删已下载文件。
        返回恢复的条数。
        """
        count = 0
        with self._lock:
            for e in entries or []:
                try:
                    appid = str(e.get("appid", ""))
                    if not appid.isdigit():
                        continue
                    jid = str(e.get("id") or "install-{}".format(appid))
                    if jid in self._jobs:
                        continue
                    job = Job(jid, str(e.get("kind") or "install"),
                              appid, e.get("name") or "")
                    job.on_cancel = on_cancel
                    job.status = "paused"
                    job.bytes_done = int(e.get("bytesDone") or 0)
                    job.bytes_total = int(e.get("bytesTotal") or 0)
                    job.started_at = float(e.get("startedAt") or time.time())
                    job.log("[恢复] 上次未完成，已暂停；点「继续」接着下")
                    self._jobs[job.id] = job
                    self._order.append(job.id)
                    # 保持 jobId 序号单调，避免后续 submit 撞 id
                    try:
                        suffix = int(jid.rsplit("-", 1)[-1])
                        self._seq = max(self._seq, suffix)
                    except (ValueError, IndexError):
                        pass
                    count += 1
                except Exception:
                    continue
            if count:
                self._persist_write()
        return count


# 模块级单例：Decky 后端 main.py 直接 import 使用
job_manager = JobManager()
