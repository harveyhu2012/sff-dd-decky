# -*- coding: utf-8 -*-
"""插件 settings.json 读写单测（stub decky 模块，不需要 Decky 环境）。"""

import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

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
    _stub.DECKY_PLUGIN_RUNTIME_DIR = tempfile.mkdtemp(
        prefix="sff-decky-test-")
    sys.modules["decky"] = _stub

import main  # noqa: E402


class SettingsTest(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td) / "settings.json")
            self.assertEqual(main.load_settings(path), {})
            self.assertTrue(main.save_settings(
                {"cdnHost": "fastly.cdn.steampipe.steamcontent.com"}, path))
            self.assertEqual(
                main.load_settings(path),
                {"cdnHost": "fastly.cdn.steampipe.steamcontent.com"})

    def test_corrupt_json_returns_empty(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "settings.json"
            path.write_text("{not json", encoding="utf-8")
            self.assertEqual(main.load_settings(str(path)), {})

    def test_missing_file_returns_empty(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(
                main.load_settings(str(Path(td) / "nope.json")), {})

    def test_save_creates_dir_and_atomic(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "nested" / "settings.json"
            self.assertTrue(main.save_settings({"cdnHost": ""}, str(path)))
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")),
                {"cdnHost": ""})
            # tmp 文件不应残留
            self.assertFalse((Path(str(path) + ".tmp")).exists())

    def test_resolve_cdn_host_default_and_explicit_auto(self):
        """缺省（无 cdnHost 键）→ Fastly；显式空串 → 自动；有值 → 该值。"""
        self.assertEqual(main.resolve_cdn_host({}), main.DEFAULT_CDN_HOST)
        self.assertEqual(main.DEFAULT_CDN_HOST,
                         "fastly.cdn.steampipe.steamcontent.com")
        self.assertEqual(main.resolve_cdn_host({"cdnHost": ""}), "")
        self.assertEqual(
            main.resolve_cdn_host({"cdnHost": "example.com"}), "example.com")

    def test_resolve_workers_auto_and_manual(self):
        """workers：缺失/0/非法→自动；1..16→手动值。"""
        self.assertEqual(main.resolve_workers({}, 12), 12)
        self.assertEqual(main.resolve_workers({"workers": 0}, 12), 12)
        self.assertEqual(main.resolve_workers({"workers": 8}, 12), 8)
        self.assertEqual(main.resolve_workers({"workers": 16}, 12), 16)
        self.assertEqual(main.resolve_workers({"workers": 99}, 12), 12)
        self.assertEqual(main.resolve_workers({"workers": "abc"}, 12), 12)
        self.assertEqual(main.workers_setting({"workers": 4}), 4)
        self.assertEqual(main.workers_setting({"workers": 0}), 0)
        self.assertEqual(main.workers_setting({}), 0)
        self.assertEqual(main.WORKERS_CHOICES, (4, 8, 12, 16))
        self.assertEqual(main.AUTO_WORKERS_INTERNAL, 12)
        self.assertEqual(main.AUTO_WORKERS_EXTERNAL, 4)

    def test_install_work_dir_isolated_per_appid(self):
        """每个 appid 的 work 是独立子目录（stage/out 不跨游戏共享）。"""
        a = main.install_work_dir("1145360")
        b = main.install_work_dir("646570")
        self.assertNotEqual(a, b)
        self.assertTrue(a.endswith("1145360"))
        self.assertTrue(b.endswith("646570"))


class SteamCloudEnabledMapTest(unittest.TestCase):
    """0.1.29：localconfig.vdf 一次性解析（顶层 UserLocalConfigStore 要剥壳）。"""

    VDF = (
        '"UserLocalConfigStore"\n'
        "{\n"
        '\t"Software"\n'
        "\t{\n"
        '\t\t"Valve"\n'
        "\t\t{\n"
        '\t\t\t"Steam"\n'
        "\t\t\t{\n"
        '\t\t\t\t"apps"\n'
        "\t\t\t\t{\n"
        '\t\t\t\t\t"620"\n'
        "\t\t\t\t\t{\n"
        '\t\t\t\t\t\t"CloudEnabled"\t\t"1"\n'
        "\t\t\t\t\t}\n"
        '\t\t\t\t\t"813230"\n'
        "\t\t\t\t\t{\n"
        '\t\t\t\t\t\t"CloudEnabled"\t\t"0"\n'
        "\t\t\t\t\t}\n"
        "\t\t\t\t}\n"
        "\t\t\t}\n"
        "\t\t}\n"
        "\t}\n"
        "}\n"
    )

    def test_map_reads_wrapped_vdf(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "userdata" / "1741611280" / "config"
            cfg.mkdir(parents=True)
            (cfg / "localconfig.vdf").write_text(self.VDF, encoding="utf-8")
            main._LOCALCONFIG_CACHE.clear()
            cloud_map = main._steam_cloud_enabled_map(td)
            self.assertEqual(cloud_map, {"620": True})
            self.assertTrue(main._steam_cloud_enabled(td, "620"))
            self.assertFalse(main._steam_cloud_enabled(td, "813230"))

    def test_missing_vdf_returns_empty(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(main._steam_cloud_enabled_map(td), {})
            self.assertFalse(main._steam_cloud_enabled(td, "620"))


class CurrentAccountTest(unittest.TestCase):
    """0.1.31：当前登录账号识别（loginusers.vdf MostRecent；兜底看 localconfig mtime）。"""

    def test_loginusers_most_recent(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config").mkdir(parents=True)
            (root / "userdata" / "1741611280" / "config").mkdir(parents=True)
            (root / "userdata" / "999" / "config").mkdir(parents=True)
            (root / "config" / "loginusers.vdf").write_text(
                '"users"\n{\n'
                '\t"76561199701877008"\n\t{\n\t\t"MostRecent"\t\t"1"\n\t}\n'
                '\t"76561197960266727"\n\t{\n\t\t"MostRecent"\t\t"0"\n\t}\n'
                '}\n', encoding="utf-8")
            self.assertEqual(main._cloud_current_account(td), "1741611280")

    def test_fallback_newest_localconfig(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for acc, ts in (("111", 1000), ("222", 2000)):
                cfg = root / "userdata" / acc / "config"
                cfg.mkdir(parents=True)
                p = cfg / "localconfig.vdf"
                p.write_text('"x"\n{\n}\n', encoding="utf-8")
                os.utime(p, (ts, ts))
            self.assertEqual(main._cloud_current_account(td), "222")

    def test_no_userdata_returns_empty(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(main._cloud_current_account(td), "")


if __name__ == "__main__":
    unittest.main()
