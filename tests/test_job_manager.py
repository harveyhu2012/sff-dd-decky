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


if __name__ == "__main__":
    unittest.main()
