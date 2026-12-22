# -*- coding: utf-8 -*-
"""0.1.40 云同步自动逻辑单测（main.py 层；stub decky）。

覆盖：
  * _cloud_pull_after_install：装完立刻拉取（条件判定）；
  * _cloud_auto_pull_scan：running 只跳过该 appid；local_newer 不入队。

运行：
    cd sff-dd-decky
    python -m unittest discover -s tests -v
"""

import asyncio
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PLUGIN_ROOT))

if "decky" not in sys.modules:
    _stub = types.ModuleType("decky")
    _stub.logger = types.SimpleNamespace(
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        error=lambda *a, **k: None,
        exception=lambda *a, **k: None,
        debug=lambda *a, **k: None,
    )
    _stub.DECKY_PLUGIN_RUNTIME_DIR = tempfile.mkdtemp(prefix="sff-decky-test-")
    sys.modules["decky"] = _stub

import main  # noqa: E402

CONF = {"url": "https://dav.example.com", "username": "u", "auto_sync": True}

MANIFEST = {
    "uploaded_at": 1700000000,
    "files": {"save.dat": {"size": 10, "mtime": 1700000000.0,
                           "sha256": "a" * 64}},
}


class _Base(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._orig_runtime = main.decky.DECKY_PLUGIN_RUNTIME_DIR
        main.decky.DECKY_PLUGIN_RUNTIME_DIR = self._td.name

    def tearDown(self):
        main.decky.DECKY_PLUGIN_RUNTIME_DIR = self._orig_runtime
        self._td.cleanup()


class PullAfterInstallTest(_Base):
    """0.1.40：安装完成后立刻尝试拉一次云存档。"""

    def _run(self, *, auto=True, owned=False, manifest=MANIFEST,
             compare_state="remote_only"):
        conf = dict(CONF)
        if not auto:
            conf["auto_sync"] = False
        submitted = []

        fake_cs = types.SimpleNamespace(
            cloudredirect_status=lambda: {"enabled": False},
            refresh_ufs_root_addpaths=lambda a: {},
            read_remote_manifest=lambda c, a, p: (
                (manifest or {}).get("uploaded_at", 0), manifest),
            scan_local_saves=lambda *a, **k: {
                "acc": {"646570": {"files": []}}},
            compare_save=lambda lf, rf, m: {"state": compare_state},
        )

        def fake_submit(account, appid, op, auto=True):
            submitted.append((account, appid, op))
            return True

        with mock.patch.object(main, "cloud_sync", fake_cs), \
                mock.patch.object(main, "_cloud_conf", return_value=conf), \
                mock.patch.object(main, "detect_steam_root", return_value="/steam"), \
                mock.patch.object(main, "detect_sls_dir", return_value="/sls"), \
                mock.patch.object(main, "_cloud_current_account",
                                  return_value="acc"), \
                mock.patch.object(main, "_cloud_owned_map",
                                  return_value={"646570": owned}), \
                mock.patch.object(main, "_cloud_client", return_value=object()), \
                mock.patch.object(main, "_cloud_submit", side_effect=fake_submit):
            got = main._cloud_pull_after_install("646570")
        return got, submitted

    def test_remote_only_enqueues_download(self):
        got, submitted = self._run(compare_state="remote_only")
        self.assertTrue(got)
        self.assertEqual(submitted, [("acc", "646570", "download")])

    def test_auto_sync_off_does_nothing(self):
        got, submitted = self._run(auto=False)
        self.assertFalse(got)
        self.assertEqual(submitted, [])

    def test_owned_game_skipped(self):
        got, submitted = self._run(owned=True)
        self.assertFalse(got)
        self.assertEqual(submitted, [])

    def test_no_remote_manifest_skipped(self):
        got, submitted = self._run(manifest=None)
        self.assertFalse(got)
        self.assertEqual(submitted, [])

    def test_local_newer_skipped(self):
        got, submitted = self._run(compare_state="local_newer")
        self.assertFalse(got)
        self.assertEqual(submitted, [])


class AutoPullScanTest(_Base):
    """0.1.40：running 只跳过正在跑的那个 appid，其它照常扫描。"""

    def _run(self, running, compare_state="remote_newer"):
        submitted = []
        manifests = {
            "111": (1700000000, {"files": {"a.dat": {"size": 1, "mtime": 1.0}}}),
            "222": (1700000000, {"files": {"b.dat": {"size": 1, "mtime": 1.0}}}),
        }
        fake_cs = types.SimpleNamespace(
            list_local_save_dirs=lambda root: {"acc": []},
            account_ids=lambda root: ["acc"],
            installed_appids=lambda root: {"111", "222"},
            list_remote_appids=lambda client, account: {"111", "222"},
            read_remote_manifest=lambda client, account, appid: manifests[appid],
            scan_local_saves=lambda *a, **k: {},
            compare_save=lambda lf, rf, m: {"state": compare_state},
            missing_override_appids=lambda root: [],
            refresh_ufs_root_addpaths=lambda a: {},
        )

        def fake_submit(account, appid, op, auto=True):
            submitted.append((account, appid, op))
            return True

        with mock.patch.object(main, "cloud_sync", fake_cs), \
                mock.patch.object(main, "_cloud_owned_map",
                                  return_value={"111": False, "222": False}), \
                mock.patch.object(main, "_cloud_force_appids",
                                  return_value=set()), \
                mock.patch.object(main, "_cloud_submit",
                                  side_effect=fake_submit):
            main._cloud_auto_pull_scan(
                "/steam", "/sls", object(), {"last": {}}, set(running))
        return submitted

    def test_running_skips_only_that_appid(self):
        submitted = self._run({"111"})
        self.assertEqual(submitted, [("acc", "222", "download")])

    def test_local_newer_not_enqueued(self):
        submitted = self._run(set(), compare_state="local_newer")
        self.assertEqual(submitted, [])

    def test_uninstalled_appid_not_pulled(self):
        """0.1.46：候选只取已安装 —— 没装/卸载的（即使本地有存档）不再自动拉。"""
        submitted = []
        manifests = {
            "111": (1700000000, {"files": {"a.dat": {"size": 1, "mtime": 1.0}}}),
            "222": (1700000000, {"files": {"b.dat": {"size": 1, "mtime": 1.0}}}),
        }
        fake_cs = types.SimpleNamespace(
            list_local_save_dirs=lambda root: {"acc": ["222"]},
            account_ids=lambda root: ["acc"],
            installed_appids=lambda root: {"111"},
            list_remote_appids=lambda client, account: {"111", "222"},
            read_remote_manifest=lambda client, account, appid: manifests[appid],
            scan_local_saves=lambda *a, **k: {},
            compare_save=lambda lf, rf, m: {"state": "remote_newer"},
            missing_override_appids=lambda root: [],
        )

        def fake_submit(account, appid, op, auto=True):
            submitted.append((account, appid, op))
            return True

        with mock.patch.object(main, "cloud_sync", fake_cs), \
                mock.patch.object(main, "_cloud_owned_map",
                                  return_value={"111": False, "222": False}), \
                mock.patch.object(main, "_cloud_force_appids",
                                  return_value=set()), \
                mock.patch.object(main, "_cloud_submit",
                                  side_effect=fake_submit):
            main._cloud_auto_pull_scan(
                "/steam", "/sls", object(), {"last": {}}, set())
        self.assertEqual(submitted, [("acc", "111", "download")])


class UploadAfterExitInstalledTest(_Base):
    """0.1.46：游戏退出后自动上传只对本机已安装的游戏生效。"""

    def _run(self, installed, state="local_newer"):
        submitted = []
        fake_cs = types.SimpleNamespace(
            installed_appids=lambda root: set(installed),
            refresh_ufs_root_addpaths=lambda a: {},
            scan_local_saves=lambda *a, **k: {"acc": {"620": {"files": []}}},
            read_remote_manifest=lambda c, a, p: (0, None),
            compare_save=lambda lf, rf, m: {"state": state},
        )

        def fake_submit(account, appid, op, auto=True):
            submitted.append((account, appid, op))
            return True

        with mock.patch.object(main, "cloud_sync", fake_cs), \
                mock.patch.object(main, "_cloud_submit",
                                  side_effect=fake_submit):
            got = main._cloud_auto_upload_after_exit(
                "/steam", object(), "acc", "620")
        return got, submitted

    def test_uninstalled_not_uploaded(self):
        got, submitted = self._run(installed={"646570"})
        self.assertFalse(got)
        self.assertEqual(submitted, [])

    def test_installed_local_newer_uploads(self):
        got, submitted = self._run(installed={"620"})
        self.assertTrue(got)
        self.assertEqual(submitted, [("acc", "620", "upload")])


class RunningGamesCacheTest(_Base):
    """0.1.48：console_log 的 (size, mtime) 没变 → 复用上次结果（不重读 / 不扫 /proc）。"""

    def setUp(self):
        super().setUp()
        main._CLOUD_RUNNING_STATE.clear()

    def tearDown(self):
        main._CLOUD_RUNNING_STATE.clear()
        super().tearDown()

    def test_same_stat_reuses_cached_result(self):
        calls = []

        def fake_running(console_log=None):
            calls.append(console_log)
            return {"3110760"}

        fake_cs = types.SimpleNamespace(running_game_appids=fake_running)
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "logs" / "console_log.txt"
            log.parent.mkdir(parents=True)
            log.write_text("Game process added : AppID 3110760\n")
            with mock.patch.object(main, "cloud_sync", fake_cs):
                first = main._cloud_running_games(td)
                second = main._cloud_running_games(td)
        self.assertEqual(first, {"3110760"})
        self.assertEqual(second, {"3110760"})
        self.assertEqual(len(calls), 1)

    def test_stat_change_triggers_rescan(self):
        calls = []

        def fake_running(console_log=None):
            calls.append(console_log)
            return set()

        fake_cs = types.SimpleNamespace(running_game_appids=fake_running)
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "logs" / "console_log.txt"
            log.parent.mkdir(parents=True)
            log.write_text("a\n")
            with mock.patch.object(main, "cloud_sync", fake_cs):
                main._cloud_running_games(td)
                log.write_text("a\nGame process removed : AppID 3110760\n")
                main._cloud_running_games(td)
        self.assertEqual(len(calls), 2)


class WatchdogPendingUploadTest(_Base):
    """0.1.48：退出那一拍扫不到存档 → 记 state.pending_upload，下一跳继续重试。"""

    CONF = {"url": "https://dav.example.com", "username": "u",
            "auto_sync": True}

    def _tick(self, *, running, uploaded, local_saves):
        calls = []

        def fake_upload(steam_root, client, account, appid):
            calls.append((account, appid))
            return uploaded

        fake_cs = types.SimpleNamespace(
            cloudredirect_status=lambda: {"enabled": False},
            account_ids=lambda root: ["acc"],
            scan_local_saves=lambda *a, **k: local_saves,
            installed_appids=lambda root: {"3110760"},
            missing_override_appids=lambda root: [],
            refresh_ufs_root_addpaths=lambda a: {},
        )
        with mock.patch.object(main, "_ensure_engine", return_value=True), \
                mock.patch.object(main, "cloud_sync", fake_cs), \
                mock.patch.object(main, "_cloud_conf", return_value=self.CONF), \
                mock.patch.object(main, "detect_steam_root", return_value="/steam"), \
                mock.patch.object(main, "detect_sls_dir", return_value="/sls"), \
                mock.patch.object(main, "_cloud_running_games",
                                  return_value=set(running)), \
                mock.patch.object(main, "_cloud_client", return_value=object()), \
                mock.patch.object(main, "_cloud_owned_map",
                                  return_value={"3110760": False}), \
                mock.patch.object(main, "_cloud_force_appids",
                                  return_value=set()), \
                mock.patch.object(main, "_cloud_auto_upload_after_exit",
                                  side_effect=fake_upload):
            main._cloud_watchdog_tick()
        return calls

    def test_pending_retry_until_uploaded(self):
        main._save_cloud_state({"running": ["3110760"],
                                "last_pull_scan": time.time()})
        calls = self._tick(running=set(), uploaded=False, local_saves={})
        self.assertEqual(calls, [("acc", "3110760")])
        st = main._load_cloud_state()
        self.assertEqual(st["pending_upload"]["3110760"]["tries"], 1)
        # 下一跳（没有新的退出事件）→ 从 pending 重试，这次成功
        calls = self._tick(running=set(), uploaded=True, local_saves={})
        self.assertEqual(calls, [("acc", "3110760")])
        st = main._load_cloud_state()
        self.assertNotIn("pending_upload", st)

    def test_local_files_present_but_not_uploaded_clears_pending(self):
        """本地有存档但状态判定不上传（如 remote_newer）→ 不保留 pending。"""
        main._save_cloud_state({"running": ["3110760"],
                                "last_pull_scan": time.time()})
        calls = self._tick(running=set(), uploaded=False,
                           local_saves={"acc": {"3110760": {"files": []}}})
        self.assertEqual(calls, [("acc", "3110760")])
        st = main._load_cloud_state()
        self.assertNotIn("pending_upload", st)


class CloudOverviewCacheTest(_Base):
    """0.1.49：get_cloud_sync 总览缓存 60 秒（反复打开页面不重复打 WebDAV）。"""

    CONF = {"url": "https://dav.example.com", "username": "u",
            "auto_sync": True}

    def setUp(self):
        super().setUp()
        main._CLOUD_OVERVIEW_CACHE.clear()

    def tearDown(self):
        main._CLOUD_OVERVIEW_CACHE.clear()
        super().tearDown()

    def _run_once(self, overview, calls):
        def fake_build(*a, **k):
            calls.append("build")
            return overview

        fake_cs = types.SimpleNamespace(
            build_overview=fake_build,
            list_backups=lambda *a, **k: [],
            missing_override_appids=lambda root: [],
            refresh_ufs_root_addpaths=lambda a: {},
            steam_running=lambda: False,
            cloudredirect_status=lambda: {"enabled": False},
        )
        with mock.patch.object(main, "_ensure_engine", return_value=True), \
                mock.patch.object(main, "cloud_sync", fake_cs), \
                mock.patch.object(main, "_cloud_conf", return_value=self.CONF), \
                mock.patch.object(main, "detect_steam_root", return_value="/steam"), \
                mock.patch.object(main, "detect_sls_dir", return_value="/sls"), \
                mock.patch.object(main, "_cloud_current_account",
                                  return_value="1741611280"), \
                mock.patch.object(main, "_cloud_client", return_value=object()), \
                mock.patch.object(main, "_cloud_owned_map", return_value={}), \
                mock.patch.object(main, "_cloud_force_appids",
                                  return_value=set()), \
                mock.patch.object(main, "_cloud_running_games",
                                  return_value=set()), \
                mock.patch.object(main, "_load_cloud_state", return_value={}):
            return asyncio.run(main.Plugin().get_cloud_sync())

    def test_second_call_reuses_cache(self):
        calls = []
        ov = {"rows": [], "local_accounts": [], "remote_accounts": [],
              "remote_error": ""}
        r1 = self._run_once(ov, calls)
        r2 = self._run_once(ov, calls)
        self.assertTrue(r1.get("ok"))
        self.assertTrue(r2.get("ok"))
        self.assertEqual(len(calls), 1)

    def test_remote_error_not_cached(self):
        """有 remote_error（如 503）不缓存 → 下次打开会重试，红框不会卡 60 秒。"""
        calls = []
        ov = {"rows": [], "local_accounts": [], "remote_accounts": [],
              "remote_error": "WebDAV GET x 失败：HTTP 503"}
        self._run_once(ov, calls)
        self._run_once(ov, calls)
        self.assertEqual(len(calls), 2)

    def test_cache_cleared_after_note_last(self):
        calls = []
        ov = {"rows": [], "local_accounts": [], "remote_accounts": [],
              "remote_error": ""}
        self._run_once(ov, calls)
        main._cloud_note_last("1741611280", "620", "upload")
        self._run_once(ov, calls)
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
