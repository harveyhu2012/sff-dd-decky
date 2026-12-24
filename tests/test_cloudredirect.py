# -*- coding: utf-8 -*-
"""方案 B（CloudRedirect 注入）后端单测：启用/停用、配置/凭据、环境与 SLS 联动。"""

import asyncio
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(_PLUGIN_ROOT) not in sys.path:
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
    _stub.DECKY_PLUGIN_RUNTIME_DIR = tempfile.mkdtemp(prefix="sff-cloud-test-")
    sys.modules["decky"] = _stub

import main  # noqa: E402

FAKE_HOST_SO = "/host/linuxfs/root/.local/share/CloudRedirect/cloud_redirect.so"


class CloudRedirectBackendTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        root = Path(self._td.name)
        self.root = root
        self.home = root / "home"
        self.home.mkdir()
        self.runtime = root / "runtime"
        self.runtime.mkdir()
        self.sls = root / "SLSsteam"
        self.sls.mkdir()
        self.env_file = root / "droiddeck-env"
        self.orig_env = (
            "LD_AUDIT=/host/linuxfs/root/libsls-shim.so\n"
            "SLSSTEAM_CONFIG_DIR=/host/linuxfs/root/.config/SLSsteam\n"
            "LD_PRELOAD=/host/linuxfs/usr/lib/libddnatv-hook.so\n"
        )
        self.env_file.write_text(self.orig_env, encoding="utf-8")
        self.sls_cfg = self.sls / "config.yaml"
        self.sls_cfg.write_text(
            "AppIds:\n"
            "DisableCloud: yes  # default\n"
            "Plugins: yes\n", encoding="utf-8")
        self.fake_so = root / "source-cloud_redirect.so"
        self.fake_so.write_bytes(b"\x7fELFfake-cloudredirect")
        self.fake_library = types.SimpleNamespace(
            list_installed=lambda root_dir, sls_dir: [
                {"appid": "813230"}, {"appid": "367520"}])

        self.patches = [
            mock.patch.object(main, "HOME", str(self.home)),
            mock.patch.object(main, "detect_sls_dir", return_value=str(self.sls)),
            mock.patch.object(main, "detect_steam_root", return_value=str(root / "Steam")),
            mock.patch.object(main, "_cr_host_prefix", return_value="/host/linuxfs"),
            mock.patch.object(main, "_cr_host_so", return_value=FAKE_HOST_SO),
            mock.patch.object(main, "_cr_plugin_so", return_value=str(self.fake_so)),
            mock.patch.object(main, "sff_library", self.fake_library),
            mock.patch.object(main, "_cloud_owned_map",
                              return_value={"813230": False, "367520": False}),
            mock.patch.object(main.decky, "DECKY_PLUGIN_RUNTIME_DIR",
                              str(self.runtime)),
            mock.patch.object(main, "_cloud_conf", return_value={
                "url": "https://dav.example.com/dav/",
                "username": "alice",
                "password": "app-password",
                "key_prefix": "sff-deck",
                "allow_insecure_http": True,
                "allow_insecure_tls": True,
            }),
            mock.patch.dict(os.environ, {
                "SFF_CR_HOST_PREFIX": "/host/linuxfs",
                "SFF_CR_DROIDDECK_ENV": str(self.env_file),
                "XDG_CONFIG_HOME": str(self.home / ".config"),
            }),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self._td.cleanup()

    def _config_dir(self):
        return self.home / ".config" / "CloudRedirect"

    def test_enable_writes_files_env_and_sls_config(self):
        info = main._cr_enable()
        # .so installed
        dst = self.home / ".local/share/CloudRedirect/cloud_redirect.so"
        self.assertTrue(dst.is_file())
        self.assertEqual(dst.read_bytes(), self.fake_so.read_bytes())
        # CloudRedirect config.json
        cfg = json.loads((self._config_dir() / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["provider"], "webdav")
        self.assertFalse(cfg["stats_sync_enabled"])
        creds_path = self._config_dir() / "webdav_credentials.json"
        self.assertEqual(cfg["token_paths"]["webdav"], str(creds_path))
        creds = json.loads(creds_path.read_text(encoding="utf-8"))
        self.assertEqual(creds["url"], "https://dav.example.com/dav/")
        self.assertEqual(creds["username"], "alice")
        self.assertEqual(creds["password"], "app-password")
        self.assertEqual(creds["key_prefix"], "sff-deck")
        self.assertEqual(creds["auth"], "basic")
        ns = (self._config_dir() / "namespace_apps.txt").read_text(encoding="utf-8")
        self.assertIn("813230", ns)
        self.assertIn("367520", ns)
        # env LD_PRELOAD: cloud_redirect first, existing hooks preserved after it
        env_text = self.env_file.read_text(encoding="utf-8")
        preload = [ln for ln in env_text.splitlines()
                   if ln.startswith("LD_PRELOAD=")][0].split("=", 1)[1]
        vals = preload.split(":")
        self.assertEqual(vals, [FAKE_HOST_SO, "/host/linuxfs/usr/lib/libddnatv-hook.so"])
        self.assertIn("LD_AUDIT=/host/linuxfs/root/libsls-shim.so", env_text)
        # SLS config DisableCloud no
        self.assertIn("DisableCloud: no", self.sls_cfg.read_text(encoding="utf-8"))
        self.assertTrue((self.runtime / "cloudredirect_sls_config.bak").is_file())
        # status sees B enabled
        self.assertTrue(main._cloudredirect_status().get("enabled"))
        st = main._cr_status_extra()
        self.assertTrue(st["enabled"])
        self.assertTrue(st["envInjected"])
        self.assertTrue(st["soInstalled"])
        self.assertEqual(st["namespaceCount"], 2)
        self.assertEqual(st["slsDisableCloud"], "no")
        self.assertEqual(st["provider"], "webdav")
        self.assertTrue(info["so"]["soSize"] > 0)

    def test_disable_restores_env_sls_and_removes_config(self):
        main._cr_enable()
        # re-enable must not clobber the originally recorded DisableCloud line
        main._cr_enable()
        res = main._cr_disable()
        self.assertEqual(self.env_file.read_text(encoding="utf-8"), self.orig_env)
        sls_text = self.sls_cfg.read_text(encoding="utf-8")
        self.assertIn("DisableCloud: yes  # default", sls_text)
        self.assertFalse((self._config_dir() / "config.json").exists())
        self.assertFalse((self._config_dir() / "webdav_credentials.json").exists())
        self.assertFalse((self._config_dir() / "namespace_apps.txt").exists())
        self.assertFalse(main._cloudredirect_status().get("enabled"))
        st = main._cr_status_extra()
        self.assertFalse(st["enabled"])
        self.assertFalse(st["envInjected"])
        self.assertEqual(st["slsDisableCloud"], "yes")
        self.assertEqual(res["slsConfigPath"], str(self.sls_cfg))

    def test_upgrade_syncs_installed_so_and_refreshes_namespace(self):
        main._cr_enable()
        dst = self.home / ".local/share/CloudRedirect/cloud_redirect.so"
        dst.write_bytes(b"old-so")
        info = main._cr_sync_installed_so_if_enabled()
        self.assertTrue(info["updated"])
        self.assertEqual(dst.read_bytes(), self.fake_so.read_bytes())
        info2 = main._cr_sync_installed_so_if_enabled()
        self.assertFalse(info2["updated"])
        # 刷新名单会写入当前非拥有列表
        (self._config_dir() / "namespace_apps.txt").write_text("# stale\n", encoding="utf-8")
        ns = main._cr_refresh_namespace_after_change()
        self.assertEqual(ns["namespaceCount"], 2)
        self.assertIn("813230", (self._config_dir() / "namespace_apps.txt")
                      .read_text(encoding="utf-8"))
        main._cr_disable()
        self.assertIsNone(main._cr_sync_installed_so_if_enabled())

    def test_steam_owned_state_any_depot_overlap(self):
        self.assertFalse(main._steam_owned_state(
            {"100"}, {"100": "1", "200": "2"}, cloud_enabled=False))
        self.assertFalse(main._steam_owned_state(
            {"100"}, {"100": "1", "200": "2"}, cloud_enabled=True))
        self.assertTrue(main._steam_owned_state(
            {"100"}, {"300": "3"}, cloud_enabled=False))
        self.assertTrue(main._steam_owned_state(
            set(), {"300": "3"}, cloud_enabled=False))
        self.assertTrue(main._steam_owned_state(
            set(), {}, cloud_enabled=True))
        self.assertFalse(main._steam_owned_state(
            set(), {}, cloud_enabled=False))

    def test_enable_validates_sls_before_writing_files(self):
        missing = self.root / "missing-sls" / "config.yaml"
        with mock.patch.object(main, "_cr_sls_config_path",
                               return_value=str(missing)):
            with self.assertRaises(ValueError) as ctx:
                main._cr_enable()
        self.assertIn("config.yaml", str(ctx.exception))
        self.assertFalse((self._config_dir() / "config.json").exists())
        self.assertFalse((self._config_dir() / "webdav_credentials.json").exists())
        self.assertFalse((self._config_dir() / "namespace_apps.txt").exists())
        self.assertEqual(self.env_file.read_text(encoding="utf-8"), self.orig_env)

    def test_enable_without_webdav_url_fails_cleanly(self):
        with mock.patch.object(main, "_cloud_conf", return_value={}):
            with self.assertRaises(ValueError) as ctx:
                main._cr_enable()
        self.assertIn("WebDAV", str(ctx.exception))
        self.assertEqual(self.env_file.read_text(encoding="utf-8"), self.orig_env)
        self.assertIn("DisableCloud: yes", self.sls_cfg.read_text(encoding="utf-8"))
        self.assertFalse((self._config_dir() / "config.json").exists())

    def test_namespace_appids_filters_owned(self):
        lib = types.SimpleNamespace(
            list_installed=lambda root_dir, sls_dir: [
                {"appid": "100"}, {"appid": "200"}, {"appid": "300"}])
        with mock.patch.object(main, "sff_library", lib), \
                mock.patch.object(main, "_cloud_owned_map",
                                  return_value={"100": True, "200": False, "300": True}):
            self.assertEqual(main._cr_namespace_appids(), ["200"])

    def test_namespace_appids_requires_engine(self):
        """引擎未加载时必须报错而不是把接管名单写成空（0.1.59 启动顺序坑）。"""
        with mock.patch.object(main, "sff_library", None), \
                mock.patch.object(main, "_ensure_engine", return_value=False):
            with self.assertRaises(RuntimeError):
                main._cr_namespace_appids()

    def test_main_loads_engine_before_refreshing_namespace(self):
        calls = []
        fake_lib = types.SimpleNamespace(
            list_installed=lambda root_dir, sls_dir: [{"appid": "2786680"}])

        def fake_ensure():
            calls.append("ensure_engine")
            main.sff_library = fake_lib
            return True

        def fake_refresh():
            calls.append("refresh_namespace")
            self.assertIsNotNone(main.sff_library)
            return {"namespaceCount": 1}

        old_lib = main.sff_library
        try:
            with mock.patch.object(main, "_ensure_engine", side_effect=fake_ensure), \
                    mock.patch.object(main, "_cr_refresh_namespace_if_enabled",
                                      side_effect=fake_refresh), \
                    mock.patch.object(main, "_cr_sync_installed_so_if_enabled",
                                      return_value=None), \
                    mock.patch.object(main, "_work_dir",
                                      return_value=str(self.runtime / "work")), \
                    mock.patch.object(main.job_manager.job_manager,
                                      "set_persist_dir"), \
                    mock.patch.object(main.job_manager.job_manager,
                                      "load_interrupted", return_value=[]), \
                    mock.patch.object(main.job_manager.job_manager,
                                      "restore_paused", return_value=0), \
                    mock.patch.object(main, "ticket_store", None):
                asyncio.run(main.Plugin()._main())
        finally:
            main.sff_library = old_lib
        self.assertEqual(calls[:2], ["ensure_engine", "refresh_namespace"])

    def test_refresh_namespace_only_when_b_config_exists(self):
        self.assertIsNone(main._cr_refresh_namespace_if_enabled())
        main._cr_enable()
        with mock.patch.object(main, "_cr_namespace_appids",
                               return_value=["999"]):
            info = main._cr_refresh_namespace_if_enabled()
        self.assertEqual(info["namespaceCount"], 1)
        ns = (self._config_dir() / "namespace_apps.txt").read_text(encoding="utf-8")
        self.assertIn("999", ns)
        self.assertNotIn("813230", ns)
        main._cr_disable()
        self.assertIsNone(main._cr_refresh_namespace_if_enabled())

    def test_sync_webdav_if_enabled_updates_credentials(self):
        main._cr_enable()
        new_conf = {"url": "https://dav2.example.com/dav/", "username": "bob",
                    "password": "pw2", "key_prefix": "k2",
                    "allow_insecure_http": False, "allow_insecure_tls": False}
        with mock.patch.object(main, "_cloud_conf", return_value=new_conf):
            main._cr_sync_webdav_if_enabled()
        creds = json.loads(
            (self._config_dir() / "webdav_credentials.json").read_text(encoding="utf-8"))
        self.assertEqual(creds["url"], "https://dav2.example.com/dav/")
        self.assertEqual(creds["username"], "bob")
        self.assertFalse(creds["allow_insecure_http"])
        # after disable config.json gone -> no-op
        main._cr_disable()
        with mock.patch.object(main, "_cloud_conf", return_value=new_conf):
            self.assertIsNone(main._cr_sync_webdav_if_enabled())

    def test_rpc_enable_and_disable(self):
        plugin = main.Plugin()
        with mock.patch.object(main, "_ensure_engine", return_value=True):
            res = asyncio.run(plugin.enable_cloudredirect())
            self.assertTrue(res["ok"], res)
            self.assertIn("重启 Steam", res["message"])
            self.assertTrue(res["cloudredirect"]["enabled"])
            res2 = asyncio.run(plugin.disable_cloudredirect())
            self.assertTrue(res2["ok"], res2)
            self.assertIn("已停用", res2["message"])
            self.assertFalse(res2["cloudredirect"]["enabled"])
        self.assertEqual(self.env_file.read_text(encoding="utf-8"), self.orig_env)


if __name__ == "__main__":
    unittest.main()
