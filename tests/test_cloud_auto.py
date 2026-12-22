# -*- coding: utf-8 -*-
"""0.1.40 云同步自动逻辑单测（main.py 层；stub decky）。

覆盖：
  * _cloud_pull_after_install：装完立刻拉取（条件判定）；
  * _cloud_auto_pull_scan：running 只跳过该 appid；local_newer 不入队。

运行：
    cd sff-dd-decky
    python -m unittest discover -s tests -v
"""

import sys
import tempfile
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


if __name__ == "__main__":
    unittest.main()
