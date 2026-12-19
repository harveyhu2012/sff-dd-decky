# -*- coding: utf-8 -*-
"""论坛 lua 导入（用户 key 库 + preview/import RPC）单测。

stub decky 模块，不需要 Decky 环境；lua 解析直接用 sff-droiddeck 的引擎模块。
"""

import asyncio
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
_WORKSPACE = _PLUGIN_ROOT.parent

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

# 引擎从 sff-droiddeck 导入（避免命中包内旧副本）
if str(_WORKSPACE / "sff-droiddeck") not in sys.path:
    sys.path.insert(0, str(_WORKSPACE / "sff-droiddeck"))
from sff_dd import appinfo as engine_appinfo  # noqa: E402
from sff_dd import lua_parse  # noqa: E402

KEY_A = "a1" * 32
KEY_B = "b2" * 32
LUA_TEXT = (
    "-- Demo Game 1234560\n"
    "addappid(1234560)\n"
    'addappid(1234561, 1, "%s")\n'
    'setManifestid(1234561, "555666777")\n'
) % KEY_A

# DLC 样本（复刻 lua.tools 风格：主 AppID 带 key、DLC 分节、shared）
DLC_LUA = (
    'addappid(4150720, 1, "' + KEY_A + '")\n'
    'addappid(4150721, 1, "' + KEY_B + '")\n'
    'setManifestid(4150721, "9001")\n'
    'addappid(5614660)\n'
    'addappid(5614661, 1, "' + KEY_A + '")\n'
    'setManifestid(5614661, "9002")\n'
    'addappid(5614662, 1, "' + KEY_B + '")\n'
    'setManifestid(5614662, "9003")\n'
    'addappid(5614680)\n'
    'addappid(5614680, 1, "' + KEY_A + '")\n'
    'setManifestid(5614680, "9004")\n'
)

_FAKE_APPS = {
    "1234560": {
        "common": {"name": "Demo"},
        "config": {"installdir": "DemoDir"},
        "depots": {"1234561": {
            "config": {"oslist": "windows"},
            "manifests": {"public": {"gid": "111", "size": "1024"}}}},
    },
    "4150720": {
        "common": {"name": "PUKEY"},
        "config": {"installdir": "PUKEY_DIR"},
        "extended": {"listofdlc": "5614680"},
        "depots": {"4150721": {
            "config": {"oslist": "windows"},
            "manifests": {"public": {"gid": "111", "size": "1172701472"}}}},
    },
    "5614660": {
        "common": {"name": "PUKEY OST"},
        "config": {"installdir": "PUKEY Dir Soundtrack"},
        "depots": {
            "5614661": {"manifests": {"public": {"gid": "222"}}},
            "5614662": {"manifests": {"public": {"gid": "333"}}},
        },
    },
    "5614680": {
        "common": {"name": "PUKEY Artworks"},
        "config": {"installdir": ""},
        "depots": {"5614680": {"manifests": {"public": {"gid": "444"}}}},
    },
}


def fake_fetch_info(app_id, timeout=40):
    app_id = str(app_id)
    if app_id in _FAKE_APPS:
        return _FAKE_APPS[app_id]
    raise KeyError(app_id)


class _FakeJob(object):
    def __init__(self, appid="1234560"):
        self.appid = appid
        self.cancelled = False
        self.logs = []
        self.phases = []

    def set_phase(self, text):
        self.phases.append(text)

    def log(self, text):
        self.logs.append(text)

    def set_progress(self, done, total):
        pass

    def finish_ok(self, message=""):
        pass

    def snapshot(self):
        return {"logs": self.logs}


class UserKeysTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.path = str(Path(self._td.name) / "userkeys.json")

    def tearDown(self):
        self._td.cleanup()

    def test_missing_file_returns_empty(self):
        self.assertEqual(main.load_userkeys(self.path),
                         {"keys": {}, "pins": {}, "dlcs": {}})

    def test_merge_added_updated_and_pins(self):
        added, updated, saved = main.merge_user_keys(
            {"1234561": KEY_A.upper()}, "1234560", {"1234561": "555"}, self.path)
        self.assertEqual((added, updated), (1, 0))
        self.assertTrue(saved)
        data = main.load_userkeys(self.path)
        self.assertEqual(data["keys"], {"1234561": KEY_A})
        self.assertEqual(data["pins"], {"1234560": {"1234561": "555"}})
        # 同 key 再导入：不算新增也不算更新
        added2, updated2, _saved = main.merge_user_keys(
            {"1234561": KEY_A}, "1234560", {"1234561": "555"}, self.path)
        self.assertEqual((added2, updated2), (0, 0))
        # 换 key：算更新
        added3, updated3, _saved = main.merge_user_keys(
            {"1234561": "b2" * 32}, "1234560", None, self.path)
        self.assertEqual((added3, updated3), (0, 1))
        self.assertEqual(main.load_userkeys(self.path)["keys"]["1234561"],
                         "b2" * 32)

    def test_lua_overrides_for_reads_keys_and_app_pins(self):
        main.merge_user_keys({"1234561": KEY_A}, "1234560",
                             {"1234561": "555"}, self.path)
        with mock.patch.object(main, "_userkeys_path", return_value=self.path):
            ov = main.lua_overrides_for("1234560")
            self.assertEqual(ov["gids"], {"1234561": "555"})
            self.assertEqual(ov["keys"], {"1234561": KEY_A})
            other = main.lua_overrides_for("999999")
            self.assertEqual(other["gids"], {})

    def test_lua_overrides_for_none_when_empty(self):
        with mock.patch.object(main, "_userkeys_path", return_value=self.path):
            self.assertIsNone(main.lua_overrides_for("1234560"))

    def test_read_lua_source_text_and_path(self):
        text, name = main.read_lua_source("addappid(1)", "")
        self.assertEqual(text, "addappid(1)")
        self.assertEqual(name, "")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "1234560.lua"
            p.write_text("addappid(1234560)\n", encoding="utf-8")
            text2, name2 = main.read_lua_source("", str(p))
            self.assertIn("1234560", text2)
            self.assertEqual(name2, "1234560.lua")
        with self.assertRaises(ValueError):
            main.read_lua_source("", "")


class LuaScanTest(unittest.TestCase):
    """扫描下载目录里的 .lua 文件（列表/排序/深度/跳过不存在目录）。"""

    def test_scan_finds_lua_and_sorts_by_mtime(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "sub").mkdir()
            old = root / "sample.lua"
            old.write_text("addappid(1)\n", encoding="utf-8")
            new = root / "sub" / "4150720.lua"
            new.write_text("addappid(4150720)\n", encoding="utf-8")
            (root / "readme.txt").write_text("x", encoding="utf-8")
            os.utime(old, (1000000000, 1000000000))
            os.utime(new, (2000000000, 2000000000))
            result = main.find_lua_files(dirs=[td])
            self.assertEqual(result["dirs"], [td])
            names = [f["name"] for f in result["files"]]
            self.assertEqual(names, ["4150720.lua", "sample.lua"])
            self.assertEqual(result["files"][0]["appid"], "4150720")
            self.assertEqual(result["files"][1]["appid"], "")
            self.assertTrue(result["files"][0]["path"].endswith("4150720.lua"))
            self.assertGreater(result["files"][0]["size"], 0)

    def test_scan_skips_missing_dirs(self):
        result = main.find_lua_files(dirs=["/no/such/dir-xyz"])
        self.assertEqual(result["files"], [])
        self.assertEqual(result["dirs"], [])

    def test_scan_depth_limit(self):
        with tempfile.TemporaryDirectory() as td:
            deep = Path(td) / "a" / "b" / "c"
            deep.mkdir(parents=True)
            (deep / "deep.lua").write_text("addappid(1)\n", encoding="utf-8")
            (Path(td) / "top.lua").write_text("addappid(2)\n", encoding="utf-8")
            names = [f["name"] for f in main.find_lua_files(dirs=[td])["files"]]
            self.assertIn("top.lua", names)
            self.assertNotIn("deep.lua", names)

    def test_list_lua_files_rpc(self):
        fake = {"dirs": ["/d"], "files": [
            {"path": "/d/1.lua", "name": "1.lua", "size": 11, "mtime": 5,
             "appid": "1"}]}
        with mock.patch.object(main, "find_lua_files", return_value=fake):
            resp = asyncio.run(main.Plugin().list_lua_files())
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["files"][0]["name"], "1.lua")
        self.assertEqual(resp["dirs"], ["/d"])


class LuaRpcTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._orig_runtime = main.decky.DECKY_PLUGIN_RUNTIME_DIR
        main.decky.DECKY_PLUGIN_RUNTIME_DIR = self._td.name
        self.plugin = main.Plugin()
        self._patches = [
            mock.patch.object(main, "_ensure_engine", return_value=True),
            mock.patch.object(main, "lua_parse", lua_parse),
            mock.patch.object(
                main, "depotkeys",
                types.SimpleNamespace(get_key=lambda _d: "")),
            mock.patch.object(
                main, "appinfo",
                types.SimpleNamespace(
                    fetch_info=fake_fetch_info,
                    plan_depots=engine_appinfo.plan_depots)),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        main.decky.DECKY_PLUGIN_RUNTIME_DIR = self._orig_runtime
        self._td.cleanup()

    def test_preview_lua_reports_counts(self):
        result = asyncio.run(self.plugin.preview_lua(
            text=LUA_TEXT, path=""))
        self.assertTrue(result["ok"])
        self.assertEqual(result["appid"], "1234560")
        self.assertEqual(result["keysCount"], 1)
        self.assertEqual(result["newKeys"], 1)
        self.assertEqual(result["gidsCount"], 1)
        self.assertEqual(result["depots"][0]["depotId"], "1234561")
        self.assertEqual(result["depots"][0]["gid"], "555666777")

    def test_import_lua_saves_keys_and_pins(self):
        result = asyncio.run(self.plugin.import_lua(text=LUA_TEXT))
        self.assertTrue(result["ok"])
        self.assertEqual(result["appid"], "1234560")
        self.assertEqual(result["addedKeys"], 1)
        self.assertEqual(result["gidsCount"], 1)
        data = main.load_userkeys()
        self.assertEqual(data["keys"], {"1234561": KEY_A})
        self.assertEqual(data["pins"], {"1234560": {"1234561": "555666777"}})
        again = asyncio.run(self.plugin.import_lua(text=LUA_TEXT))
        self.assertEqual(again["addedKeys"], 0)

    def test_import_lua_groups_dlc_pins(self):
        """主 AppID 带 key 的 lua：父 pin 只留父 depot，DLC 的 gid 写到 DLC appid。"""
        result = asyncio.run(self.plugin.import_lua(text=DLC_LUA))
        self.assertTrue(result["ok"])
        self.assertEqual(result["appid"], "4150720")
        self.assertEqual(result["dlcs"], ["5614660", "5614680"])
        data = main.load_userkeys()
        self.assertEqual(data["pins"]["4150720"], {"4150721": "9001"})
        self.assertEqual(data["pins"]["5614660"],
                         {"5614661": "9002", "5614662": "9003"})
        self.assertEqual(data["pins"]["5614680"], {"5614680": "9004"})
        self.assertEqual(data["dlcs"], {"4150720": ["5614660", "5614680"]})
        preview = asyncio.run(self.plugin.preview_lua(text=DLC_LUA))
        self.assertTrue(preview["ok"])
        self.assertEqual(len(preview["dlcs"]), 2)
        self.assertEqual(preview["dlcs"][0]["installdir"], "PUKEY Dir Soundtrack")
        self.assertEqual(preview["dlcs"][1]["installdir"], "")

    def test_import_lua_rejects_noise(self):
        empty = asyncio.run(self.plugin.import_lua(text="-- nothing here\n"))
        self.assertFalse(empty["ok"])
        no_key = asyncio.run(self.plugin.import_lua(
            text="addappid(42)\n", app_id="42"))
        self.assertFalse(no_key["ok"])

    def test_run_install_job_passes_lua_overrides(self):
        main.merge_user_keys({"1234561": KEY_A}, "1234560",
                             {"1234561": "555"}, None)
        calls = {}

        class FakePipeline(object):
            @staticmethod
            def run(appid, work_dir, **kwargs):
                calls["kwargs"] = kwargs
                return {"install": None, "download": {}}

        job = _FakeJob("1234560")
        with mock.patch.object(main, "pipeline", FakePipeline), \
                mock.patch.object(main, "install_work_dir",
                                  return_value=self._td.name), \
                mock.patch.object(main, "load_settings", return_value={}), \
                mock.patch.object(main, "resolve_workers", return_value=12):
            main._run_install_job(job, "1234560")
        self.assertEqual(calls["kwargs"].get("lua_overrides"),
                         {"keys": {"1234561": KEY_A},
                          "gids": {"1234561": "555"}})

    def test_run_install_job_installs_dlcs_independently(self):
        """父子 DLC 分开装：dlcs[父] 里的每个 DLC 都各自调用一次 pipeline.run。"""
        main.merge_user_keys(
            {"4150721": KEY_A, "5614661": KEY_B}, "4150720",
            {"4150721": "9001"}, None,
            {"5614660": {"5614661": "9002"}}, ["5614660"])
        calls = []

        class FakePipeline(object):
            @staticmethod
            def run(appid, work_dir, **kwargs):
                calls.append((appid, kwargs.get("lua_overrides")))
                return {"install": None, "download": {}}

        job = _FakeJob("4150720")
        with mock.patch.object(main, "pipeline", FakePipeline), \
                mock.patch.object(main, "load_settings", return_value={}), \
                mock.patch.object(main, "resolve_workers", return_value=12):
            main._run_install_job(job, "4150720")
        self.assertEqual([c[0] for c in calls], ["4150720", "5614660"])
        self.assertEqual(calls[0][1]["gids"], {"4150721": "9001"})
        self.assertEqual(calls[1][1]["gids"], {"5614661": "9002"})
        self.assertTrue(any("[DLC]" in line for line in job.logs))


if __name__ == "__main__":
    unittest.main()
