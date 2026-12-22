# -*- coding: utf-8 -*-
"""job_manager 离线单测（纯标准库，不需要 decky 环境）。

线程同步全部用 threading.Event，不用真实时间轮询——
慢机/CI 上时间窗口不确定，Event 是确定性等待。
"""

import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from job_manager import Job, JobManager  # noqa: E402


class TestJob(unittest.TestCase):
    def test_snapshot_fields(self):
        job = Job("install-1", "install", "620", "Portal 2")
        snap = job.snapshot()
        self.assertEqual(snap["id"], "install-1")
        self.assertEqual(snap["kind"], "install")
        self.assertEqual(snap["appId"], "620")
        self.assertEqual(snap["name"], "Portal 2")
        self.assertEqual(snap["status"], "queued")
        self.assertFalse(snap["cancelled"])
        self.assertEqual(snap["extra"], {})

    def test_progress_coercion(self):
        job = Job("j", "install", "1")
        job.set_progress(None, "abc")
        self.assertEqual(job.bytes_done, 0)
        self.assertEqual(job.bytes_total, 0)
        job.set_progress(123, 456)
        self.assertEqual((job.bytes_done, job.bytes_total), (123, 456))

    def test_log_ring_buffer(self):
        job = Job("j", "install", "1")
        for i in range(500):
            job.log("line {}".format(i))
        snap = job.snapshot()
        self.assertEqual(len(snap["logs"]), 50)
        self.assertTrue(snap["logs"][-1].endswith("499"))

    def test_cancel_and_finish(self):
        job = Job("j", "install", "1")
        job.cancel()
        self.assertTrue(job.cancelled)
        job.finish_cancelled()
        self.assertEqual(job.status, "cancelled")

        job2 = Job("j2", "install", "2")
        job2.finish_error("boom")
        self.assertEqual(job2.status, "failed")
        self.assertEqual(job2.error, "boom")

        job3 = Job("j3", "install", "3")
        job3.finish_ok("ok")
        self.assertEqual(job3.status, "done")
        self.assertTrue(job3.finished_at > 0)

    def test_speed_from_recent_progress_samples(self):
        """2 秒内进度从 0 到 4MB → speed = 2MB/s（running 时才有值）。"""
        job = Job("j", "install", "1")
        job.status = "running"
        t = [1000.0]
        with mock.patch("job_manager.time.time", side_effect=lambda: t[0]):
            job.set_progress(0, 10 * 1048576)
            t[0] += 1.0
            job.set_progress(2 * 1048576, 10 * 1048576)
            t[0] += 1.0
            job.set_progress(4 * 1048576, 10 * 1048576)
            snap = job.snapshot()
        self.assertEqual(snap["speed"], 2 * 1048576)

    def test_speed_zero_when_not_running_or_stale(self):
        job = Job("j", "install", "1")
        t = [1000.0]
        with mock.patch("job_manager.time.time", side_effect=lambda: t[0]):
            job.set_progress(0, 1000)
            t[0] += 1.0
            job.set_progress(500, 1000)
            # queued（非 running）→ 不上报速度
            self.assertEqual(job.snapshot()["speed"], 0)
            job.status = "running"
            self.assertGreater(job.snapshot()["speed"], 0)
            # 窗口内没有新样本（3 秒）→ 归 0
            t[0] += 5.0
            self.assertEqual(job.snapshot()["speed"], 0)


class TestJobManager(unittest.TestCase):
    @staticmethod
    def _wait_finished(mgr, job, timeout=5.0):
        """确定性等待：任务 finished_at 非零（事件循环式的轮询，
        但 finished_at 由工作线程 finally 前设置，最长 timeout 秒）。"""
        deadline = threading.Event()
        # 用 Event.wait 做小步轮询，避免 sleep 的精度问题
        waited = 0.0
        step = 0.01
        while job.finished_at == 0 and waited < timeout:
            deadline.wait(step)
            waited += step
        return job.finished_at != 0

    @staticmethod
    def _wait_status(job, want, timeout=5.0):
        """等待 job.status 变成 want（paused 的 finished_at 恒为 0，不能用 _wait_finished）。"""
        deadline = threading.Event()
        waited = 0.0
        while job.status != want and waited < timeout:
            deadline.wait(0.01)
            waited += 0.01
        return job.status == want

    def test_reject_when_busy(self):
        mgr = JobManager()
        started = threading.Event()     # target_a 已进入
        release = threading.Event()     # 允许 target_a 退出

        def target_a(job):
            started.set()
            release.wait(5.0)           # 阻塞直到测试放行（最多 5 秒兜底）
            job.finish_ok()

        job_a, err_a = mgr.submit("install", "1", target=target_a)
        self.assertIsNone(err_a)
        self.assertIsNotNone(job_a)
        self.assertTrue(started.wait(5.0), "工作线程未启动")
        self.assertTrue(mgr._busy(), "任务已开始但 _busy 为 False")

        # 排队语义（2026-12-17）：第二个任务不再被拒绝，进等待队列
        job_b, err_b = mgr.submit("install", "2", target=lambda j: j.finish_ok())
        self.assertIsNone(err_b)
        self.assertIsNotNone(job_b)
        self.assertEqual(job_b.status, "queued")

        job_a.cancel()
        release.set()
        self.assertTrue(self._wait_finished(mgr, job_a), "任务未在时限内结束")
        # 接力的 job_b 也应自动跑到完成
        self.assertTrue(self._wait_finished(mgr, job_b), "排队任务未被接力执行")
        self.assertEqual(job_b.status, "done")
        self.assertFalse(mgr._busy(), "任务已结束但 _busy 仍为 True")

    def test_target_exception_marks_failed(self):
        mgr = JobManager()

        def bad(job):
            raise RuntimeError("boom")

        job, err = mgr.submit("install", "1", target=bad)
        self.assertIsNone(err)
        self.assertTrue(self._wait_finished(mgr, job))
        self.assertEqual(job.status, "failed")
        self.assertIn("boom", job.error)

    def test_cancelled_target_marks_cancelled(self):
        mgr = JobManager()
        started = threading.Event()

        def target(job):
            started.set()
            raise KeyboardInterrupt("cancelled")

        job, err = mgr.submit("install", "1", target=target)
        self.assertIsNone(err)
        self.assertTrue(started.wait(5.0))
        self.assertTrue(self._wait_finished(mgr, job))
        self.assertEqual(job.status, "cancelled")

    def test_snapshot_order_and_prune(self):
        mgr = JobManager()
        for i in range(3):
            job, _ = mgr.submit("install", str(i), target=lambda j: j.finish_ok())
            self.assertTrue(self._wait_finished(mgr, job))
        snaps = mgr.snapshot_all()
        self.assertEqual([s["appId"] for s in snaps], ["0", "1", "2"])
        mgr.prune(keep=2)
        self.assertEqual(len(mgr.snapshot_all()), 2)

    def test_cancel_unknown_job(self):
        mgr = JobManager()
        self.assertFalse(mgr.cancel("nope"))

    def test_active_appids_excludes_finished(self):
        """active_appids 只含 running/queued，不含已结束任务。"""
        mgr = JobManager()
        started = threading.Event()
        release = threading.Event()

        def blocker(job):
            started.set()
            release.wait(5.0)
            job.finish_ok()

        job_a, _ = mgr.submit("install", "100", target=blocker)
        self.assertTrue(started.wait(5.0))
        # 排队中的第二任务
        job_b, _ = mgr.submit("install", "200", target=lambda j: j.finish_ok())
        act = mgr.active_appids()
        self.assertIn("100", act)   # running
        self.assertIn("200", act)   # queued
        job_a.cancel()
        release.set()
        self.assertTrue(self._wait_finished(mgr, job_a))
        self.assertTrue(self._wait_finished(mgr, job_b))
        # 都结束后不再活跃
        self.assertEqual(mgr.active_appids(), set())

    def test_duplicate_submit_same_appid_rejected(self):
        """同一 appid 已在 running/queued → 再次提交返回 duplicate。"""
        mgr = JobManager()
        started = threading.Event()
        release = threading.Event()

        def blocker(job):
            started.set()
            release.wait(5.0)
            job.finish_ok()

        job_a, err_a = mgr.submit("install", "100", target=blocker)
        self.assertIsNone(err_a)
        self.assertTrue(started.wait(5.0))
        dup, err_dup = mgr.submit(
            "install", "100", target=lambda j: j.finish_ok())
        self.assertIsNone(dup)
        self.assertEqual(err_dup, "duplicate")
        # 排队中的同 appid 也算重复
        job_b, err_b = mgr.submit(
            "install", "200", target=lambda j: j.finish_ok())
        self.assertIsNone(err_b)
        dup2, err_dup2 = mgr.submit(
            "install", "200", target=lambda j: j.finish_ok())
        self.assertIsNone(dup2)
        self.assertEqual(err_dup2, "duplicate")
        # 不同 appid 仍可排队
        job_c, err_c = mgr.submit(
            "install", "300", target=lambda j: j.finish_ok())
        self.assertIsNone(err_c)
        job_a.cancel()
        release.set()
        for j in (job_a, job_b, job_c):
            self.assertTrue(self._wait_finished(mgr, j))

    def test_remove_only_finished_job(self):
        """清理记录：已结束可移除；running 的不可直接移除。"""
        mgr = JobManager()
        job, _ = mgr.submit("install", "1", target=lambda j: j.finish_ok())
        self.assertTrue(self._wait_finished(mgr, job))
        self.assertTrue(mgr.remove(job.id))
        self.assertEqual(mgr.snapshot_all(), [])
        self.assertFalse(mgr.remove(job.id))

        started = threading.Event()
        release = threading.Event()

        def blocker(j):
            started.set()
            release.wait(5.0)
            j.finish_ok()

        job2, _ = mgr.submit("install", "2", target=blocker)
        self.assertTrue(started.wait(5.0))
        self.assertFalse(mgr.remove(job2.id))
        release.set()
        self.assertTrue(self._wait_finished(mgr, job2))

    def test_drop_finished_for_appid(self):
        """重试清旧：只清同 appid 的 failed/cancelled，不动其它游戏。"""
        mgr = JobManager()

        def bad(j):
            raise RuntimeError("boom")

        failed, _ = mgr.submit("install", "5", target=bad)
        self.assertTrue(self._wait_finished(mgr, failed))
        self.assertEqual(failed.status, "failed")
        ok, _ = mgr.submit("install", "6", target=lambda j: j.finish_ok())
        self.assertTrue(self._wait_finished(mgr, ok))
        self.assertEqual(mgr.drop_finished("5", ("failed", "cancelled")), 1)
        self.assertEqual([s["appId"] for s in mgr.snapshot_all()], ["6"])
        self.assertEqual(mgr.drop_finished("99"), 0)


    # ---- 暂停 / 取消清理 / 重启恢复（Steam 式语义，2026-12-21） ----

    def test_pause_keeps_files_and_status_paused(self):
        """暂停：停线程但状态为 paused，且**不**调用 on_cancel（保留已下载）。"""
        mgr = JobManager()
        started = threading.Event()
        release = threading.Event()
        cleaned = []

        def blocker(job):
            started.set()
            release.wait(5.0)
            raise KeyboardInterrupt("pause")

        job, err = mgr.submit("install", "7", target=blocker,
                              on_cancel=lambda j: cleaned.append(j.appid))
        self.assertIsNone(err)
        self.assertTrue(started.wait(5.0))
        self.assertTrue(mgr.cancel(job.id, "pause"))
        release.set()
        self.assertTrue(self._wait_status(job, "paused"))
        self.assertEqual(cleaned, [])            # 暂停不删下载缓存
        self.assertEqual(job.finished_at, 0.0)   # paused 不算「已结束」

    def test_cancel_cleans_via_on_cancel(self):
        """取消（Steam 式）：状态 cancelled，并且调用 on_cancel 删已下载。"""
        mgr = JobManager()
        started = threading.Event()
        release = threading.Event()
        cleaned = []

        def blocker(job):
            started.set()
            release.wait(5.0)
            raise KeyboardInterrupt("cancel")

        job, err = mgr.submit("install", "8", target=blocker,
                              on_cancel=lambda j: cleaned.append(j.appid))
        self.assertIsNone(err)
        self.assertTrue(started.wait(5.0))
        self.assertTrue(mgr.cancel(job.id))       # 默认 mode=cancel
        release.set()
        self.assertTrue(self._wait_finished(mgr, job))
        self.assertEqual(job.status, "cancelled")
        self.assertEqual(cleaned, ["8"])

    def test_queued_cancel_and_pause(self):
        """排队中的任务：暂停→paused；取消→cancelled + on_cancel。"""
        mgr = JobManager()
        started = threading.Event()
        release = threading.Event()
        cleaned = []

        def blocker(job):
            started.set()
            release.wait(5.0)
            job.finish_ok()

        job_a, _ = mgr.submit("install", "1", target=blocker)
        self.assertTrue(started.wait(5.0))
        job_b, _ = mgr.submit("install", "2", target=lambda j: j.finish_ok())
        job_c, _ = mgr.submit("install", "3", target=lambda j: j.finish_ok(),
                              on_cancel=lambda j: cleaned.append(j.appid))
        self.assertEqual(job_b.status, "queued")
        mgr.cancel(job_b.id, "pause")
        mgr.cancel(job_c.id, "cancel")
        self.assertEqual(job_b.status, "paused")
        self.assertEqual(job_c.status, "cancelled")
        self.assertEqual(cleaned, ["3"])
        release.set()
        self.assertTrue(self._wait_finished(mgr, job_a))

    def test_paused_cancel_cleans_and_marks_cancelled(self):
        """0.1.37：暂停中的任务也能取消 —— 状态 cancelled + 调 on_cancel 删缓存。"""
        mgr = JobManager()
        started = threading.Event()
        release = threading.Event()
        cleaned = []

        def blocker(job):
            started.set()
            release.wait(5.0)
            raise KeyboardInterrupt("pause")

        job, err = mgr.submit("install", "11", target=blocker,
                              on_cancel=lambda j: cleaned.append(j.appid))
        self.assertIsNone(err)
        self.assertTrue(started.wait(5.0))
        self.assertTrue(mgr.cancel(job.id, "pause"))
        release.set()
        self.assertTrue(self._wait_status(job, "paused"))
        self.assertEqual(cleaned, [])            # 暂停本身不删下载缓存

        # 队列里的 paused 任务没有工作线程在监听 cancel_event，
        # 点「取消」必须由 cancel() 直接归档（否则点了没反应）
        self.assertTrue(mgr.cancel(job.id, "cancel"))
        self.assertTrue(self._wait_finished(mgr, job))
        self.assertEqual(job.status, "cancelled")
        self.assertEqual(cleaned, ["11"])

    def test_paused_pause_again_is_noop(self):
        """0.1.37：已暂停的任务再点「暂停」保持原样（不误删缓存、不改状态）。"""
        mgr = JobManager()
        entries = [{"id": "install-6", "kind": "install", "appid": "95",
                    "name": "X", "bytesDone": 1, "bytesTotal": 2,
                    "startedAt": 1.0}]
        cleaned = []
        mgr.restore_paused(entries, on_cancel=lambda j: cleaned.append(j.appid))
        job = mgr.get("install-6")
        self.assertTrue(mgr.cancel(job.id, "pause"))
        self.assertEqual(job.status, "paused")
        self.assertEqual(cleaned, [])
        self.assertEqual(job.finished_at, 0.0)

    def test_restore_paused_cancel_uses_on_cancel(self):
        """0.1.37：重启恢复的 paused 任务取消时走 on_cancel，并从 jobs.json 消失。"""
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            mgr = JobManager()
            mgr.set_persist_dir(td)
            cleaned = []
            entries = [{"id": "install-5", "kind": "install", "appid": "1145360",
                        "name": "Hades", "bytesDone": 10, "bytesTotal": 20,
                        "startedAt": 1.0}]
            self.assertEqual(
                mgr.restore_paused(
                    entries, on_cancel=lambda j: cleaned.append(j.appid)), 1)
            job = mgr.get("install-5")
            self.assertEqual(job.status, "paused")
            self.assertTrue(mgr.cancel(job.id, "cancel"))
            self.assertEqual(job.status, "cancelled")
            self.assertTrue(job.finished_at > 0)
            self.assertEqual(cleaned, ["1145360"])
            # 取消后不再落盘：重启不会再恢复出这条已取消的任务
            self.assertEqual(mgr.load_interrupted(), [])

    def test_restore_paused_without_on_cancel_still_archives(self):
        """0.1.37：未传 on_cancel 时取消也要改状态（只是不删文件）。"""
        mgr = JobManager()
        entries = [{"id": "install-7", "kind": "install", "appid": "77",
                    "name": "Y", "bytesDone": 0, "bytesTotal": 0,
                    "startedAt": 1.0}]
        mgr.restore_paused(entries)
        job = mgr.get("install-7")
        self.assertTrue(mgr.cancel(job.id, "cancel"))
        self.assertEqual(job.status, "cancelled")
        self.assertTrue(job.finished_at > 0)

    def test_restore_paused_and_persist_roundtrip(self):
        """重启恢复：jobs.json → restore_paused → paused 记录；paused 也会被落盘。"""
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            mgr = JobManager()
            mgr.set_persist_dir(td)
            entries = [{"id": "install-4", "kind": "install", "appid": "1145360",
                        "name": "Hades", "bytesDone": 123, "bytesTotal": 456,
                        "startedAt": 1.5}]
            self.assertEqual(mgr.restore_paused(entries), 1)
            job = mgr.get("install-4")
            self.assertIsNotNone(job)
            self.assertEqual(job.status, "paused")
            self.assertEqual((job.bytes_done, job.bytes_total), (123, 456))

            # 再「重启」一次：paused 必须还在 jobs.json 里
            mgr2 = JobManager()
            mgr2.set_persist_dir(td)
            again = mgr2.load_interrupted()
            self.assertEqual([e["appid"] for e in again], ["1145360"])
            mgr2.restore_paused(again)
            # 恢复后新 submit 的 jobId 不能和恢复出来的撞
            new_job, err = mgr2.submit("install", "99",
                                       target=lambda j: j.finish_ok())
            self.assertIsNone(err)
            self.assertNotEqual(new_job.id, "install-4")
            self.assertTrue(self._wait_finished(mgr2, new_job))
            # 等收尾（finally 里的 _persist_write）落完，避免 Windows 上删临时目录撞文件锁
            if mgr2._worker is not None:
                mgr2._worker.join(2.0)


if __name__ == "__main__":
    unittest.main()
