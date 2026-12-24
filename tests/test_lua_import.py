# -*- coding: utf-8 -*-
"""论坛 lua 导入（用户 key 库 + preview/import RPC）单测。

stub decky 模块，不需要 Decky 环境；lua 解析直接用本仓库的 sff_dd 引擎模块。
"""

import asyncio
import io
import json
import os
import struct
import sys
import tempfile
import types
import unittest
import zipfile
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

# 引擎就在本仓库（2026-12-20 起 sff_dd 并入本插件目录；上面已把 _PLUGIN_ROOT 插入 sys.path）
from sff_dd import appinfo as engine_appinfo  # noqa: E402
from sff_dd import lua_parse  # noqa: E402
from sff_dd import manifest as engine_manifest  # noqa: E402
from sff_dd import manifest_sources as engine_manifest_sources  # noqa: E402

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


def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _f_varint(num, val):
    return _varint((num << 3) | 0) + _varint(val)


def _f_bytes(num, data):
    return _varint((num << 3) | 2) + _varint(len(data)) + data


def make_manifest(depot_id, gid, cb_disk_original=1024):
    """构造一个校验能过的最小 manifest（zip 包裹，同引擎测试夹具）。"""
    m = engine_manifest
    metadata = (_f_varint(m.META_DEPOT_ID, int(depot_id))
                + _f_varint(m.META_GID, int(gid))
                + _f_varint(m.META_FILE_NAMES_ENCRYPTED, 0)
                + _f_varint(m.META_CB_DISK_ORIGINAL, int(cb_disk_original)))
    sha = bytes(range(20))
    chunk = _f_bytes(1, sha) + _f_varint(3, 0) + _f_varint(4, 1024)
    mapping = (_f_bytes(1, b"Game.exe")
               + _f_varint(2, 1024)
               + _f_varint(3, 0)
               + _f_bytes(5, sha)
               + _f_bytes(6, chunk))
    payload = _f_bytes(1, mapping)
    blob = struct.pack("<II", m.PAYLOAD_MAGIC, len(payload)) + payload
    blob += struct.pack("<II", m.METADATA_MAGIC, len(metadata)) + metadata
    sig = b"SIGNATURE"
    blob += struct.pack("<II", m.SIGNATURE_MAGIC, len(sig)) + sig
    blob += struct.pack("<I", m.END_MAGIC)
    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w") as zf:
        zf.writestr("z", blob)
    return bio.getvalue()


def make_zip(path, entries):
    """写一个 zip；entries = {zip 内路径: bytes / str}。返回路径字符串。"""
    with zipfile.ZipFile(str(path), "w") as zf:
        for name, data in entries.items():
            if isinstance(data, str):
                data = data.encode("utf-8")
            zf.writestr(name, data)
    return str(path)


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
                         {"keys": {}, "pins": {}, "dlcs": {}, "sources": {},
                          "tokens": {}})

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

    def test_merge_tokens_and_overrides_by_appid(self):
        main.merge_user_keys({"1234561": KEY_A}, "1234560",
                             {"1234561": "555"}, self.path,
                             tokens={"1234560": "16612582771884404058",
                                     "9999999": "42"})
        data = main.load_userkeys(self.path)
        self.assertEqual(data["tokens"], {
            "1234560": "16612582771884404058", "9999999": "42"})
        with mock.patch.object(main, "_userkeys_path", return_value=self.path):
            ov = main.lua_overrides_for("1234560")
            self.assertEqual(ov["tokens"],
                             {"1234560": "16612582771884404058"})
            other = main.lua_overrides_for("1239999")
            self.assertNotIn("tokens", other)

    def test_tokens_survive_missing_tokens_field(self):
        """旧版 userkeys.json 没有 tokens 字段：读取时补空 dict，不报错。"""
        Path(self.path).write_text(json.dumps({
            "keys": {}, "pins": {}, "dlcs": {}, "sources": {}}),
            encoding="utf-8")
        self.assertEqual(main.load_userkeys(self.path)["tokens"], {})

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

    def test_scan_lists_zip_with_lua_only(self):
        """zip 只读中央目录：含 lua 的列出（带 luaName / manifestCount），纯 manifest zip 不列。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            make_zip(root / "4150720.zip", {
                "4150720.lua": DLC_LUA,
                "4150721_9001.manifest": make_manifest(4150721, 9001),
            })
            make_zip(root / "only_manifests.zip", {
                "4150721_9001.manifest": make_manifest(4150721, 9001),
            })
            result = main.find_lua_files(dirs=[td])
            names = [f["name"] for f in result["files"]]
            self.assertEqual(names, ["4150720.zip"])
            item = result["files"][0]
            self.assertEqual(item["kind"], "zip")
            self.assertEqual(item["luaName"], "4150720.lua")
            self.assertEqual(item["manifestCount"], 1)
            self.assertEqual(item["appid"], "4150720")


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
            mock.patch.object(main, "manifest_sources",
                              engine_manifest_sources),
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

    def test_import_lua_persists_token_and_writes_app_tokens(self):
        """addtoken 要存进 userkeys，并在导入时直接写入 SLS config.yaml。"""
        lua = (LUA_TEXT + 'addtoken(1234560, "16612582771884404058")\n')
        sls_dir = Path(self._td.name) / "SLSsteam"
        sls_dir.mkdir()
        cfg = sls_dir / "config.yaml"
        cfg.write_text(
            "Plugins: yes\n\nAppTokens:\n\nCDKeys:\n", encoding="utf-8")
        with mock.patch.object(main, "detect_sls_dir",
                               return_value=str(sls_dir)):
            result = asyncio.run(self.plugin.import_lua(text=lua))
        self.assertTrue(result["ok"])
        self.assertEqual(result["tokensCount"], 1)
        self.assertEqual(result["appTokensWritten"], ["1234560"])
        self.assertEqual(main.load_userkeys()["tokens"],
                         {"1234560": "16612582771884404058"})
        self.assertIn("1234560: 16612582771884404058",
                      cfg.read_text(encoding="utf-8"))
        # 再次导入幂等：不再写文件
        with mock.patch.object(main, "detect_sls_dir",
                               return_value=str(sls_dir)):
            again = asyncio.run(self.plugin.import_lua(text=lua))
        self.assertEqual(again["appTokensWritten"], [])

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


class AutoLuaFillTest(unittest.TestCase):
    """0.1.36：AppInfo 只有 public_only 且无 lua gid 时，自动去 lua 源补全。"""

    APPID = "2786680"
    DEPOT = "2786681"
    GID = "6432693176925973402"

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._orig_runtime = main.decky.DECKY_PLUGIN_RUNTIME_DIR
        main.decky.DECKY_PLUGIN_RUNTIME_DIR = self._td.name

    def tearDown(self):
        main.decky.DECKY_PLUGIN_RUNTIME_DIR = self._orig_runtime
        self._td.cleanup()

    def _run(self, got, app=None):
        calls = {}

        class FakePipeline(object):
            @staticmethod
            def run(appid, work_dir, **kwargs):
                calls["kwargs"] = kwargs
                return {"install": None, "download": {}}

        empty_app = app if app is not None else {
            "common": {"name": "Diag"}, "config": None, "depots": None}
        fake_appinfo = types.SimpleNamespace(
            fetch_info=lambda _a: empty_app,
            plan_depots=engine_appinfo.plan_depots)
        with mock.patch.object(main, "pipeline", FakePipeline), \
                mock.patch.object(main, "appinfo", fake_appinfo), \
                mock.patch.object(main, "lua_sources",
                                  types.SimpleNamespace(
                                      fetch_lua=lambda _a, progress=None,
                                      require_gid=True: got)), \
                mock.patch.object(main, "install_work_dir",
                                  return_value=self._td.name), \
                mock.patch.object(main, "load_settings", return_value={}), \
                mock.patch.object(main, "resolve_workers", return_value=12):
            job = _FakeJob(self.APPID)
            main._run_install_job(job, self.APPID)
        return calls, job

    def test_auto_fill_from_source(self):
        got = {
            "source": "maniluahub", "appid": self.APPID, "text": "...",
            "tokens": {self.APPID: "16612582771884404058"},
            "keys": {self.DEPOT: KEY_A},
            "gids": {self.DEPOT: self.GID},
        }
        calls, job = self._run(got)
        self.assertEqual(calls["kwargs"]["lua_overrides"]["gids"],
                         {self.DEPOT: self.GID})
        self.assertEqual(calls["kwargs"]["lua_overrides"]["keys"][self.DEPOT],
                         KEY_A)
        self.assertEqual(calls["kwargs"]["lua_overrides"]["tokens"],
                         {self.APPID: "16612582771884404058"})
        data = main.load_userkeys()
        self.assertEqual(data["pins"][self.APPID], {self.DEPOT: self.GID})
        self.assertEqual(data["tokens"],
                         {self.APPID: "16612582771884404058"})
        self.assertTrue(any("自动获取 lua" in ln for ln in job.logs))
        self.assertTrue(any("AppTokens" in ln for ln in job.logs))

    def test_auto_fill_backfills_token_when_gid_exists(self):
        """旧版只存了 gid、没存 token：重装 public_only 游戏时要补取 lua。"""
        main.merge_user_keys({self.DEPOT: KEY_A}, self.APPID,
                             {self.DEPOT: self.GID}, None)
        got = {
            "source": "maniluahub", "appid": self.APPID, "text": "...",
            "keys": {self.DEPOT: KEY_A}, "gids": {self.DEPOT: self.GID},
            "tokens": {self.APPID: "16612582771884404058"},
        }
        calls, job = self._run(got)
        self.assertEqual(calls["kwargs"]["lua_overrides"]["tokens"],
                         {self.APPID: "16612582771884404058"})
        self.assertEqual(main.load_userkeys()["tokens"][self.APPID],
                         "16612582771884404058")

    def test_auto_fill_none_still_installs_and_logs(self):
        calls, job = self._run(None)
        self.assertIsNone(calls["kwargs"].get("lua_overrides"))
        self.assertTrue(any("没有可用 lua" in ln for ln in job.logs))

    def test_without_public_only_appinfo_no_autofill(self):
        """AppInfo 有 depots 且 key 池 key 齐全 → 不做自动 lua（普通游戏不增加网络请求）。"""
        called = {"n": 0}

        def fake_fetch(_a, progress=None, **kw):
            called["n"] += 1
            return None

        calls = {}

        class FakePipeline(object):
            @staticmethod
            def run(appid, work_dir, **kwargs):
                calls["kwargs"] = kwargs
                return {"install": None, "download": {}}

        fake_appinfo = types.SimpleNamespace(
            fetch_info=lambda _a: _FAKE_APPS["1234560"],
            plan_depots=engine_appinfo.plan_depots)
        fake_depotkeys = types.SimpleNamespace(
            get_keys=lambda ids: {str(i): "aa" * 32 for i in ids})
        with mock.patch.object(main, "pipeline", FakePipeline), \
                mock.patch.object(main, "appinfo", fake_appinfo), \
                mock.patch.object(main, "depotkeys", fake_depotkeys), \
                mock.patch.object(main, "lua_sources",
                                  types.SimpleNamespace(fetch_lua=fake_fetch)), \
                mock.patch.object(main, "install_work_dir",
                                  return_value=self._td.name), \
                mock.patch.object(main, "load_settings", return_value={}), \
                mock.patch.object(main, "resolve_workers", return_value=12):
            main._run_install_job(_FakeJob("1234560"), "1234560")
        self.assertEqual(called["n"], 0)

    def test_auto_fill_when_depots_lack_key(self):
        """0.1.39：AppInfo 有 depots 但 key 池查不到 key → 也自动去 lua 源补（不要求 gid）。"""
        calls = {}
        called = {"n": 0, "require_gid": None}
        got = {
            "source": "maniluahub", "appid": "1234560", "text": "...",
            "tokens": {}, "keys": {"1234561": KEY_A}, "gids": {},
        }

        def fake_fetch(_a, progress=None, require_gid=True):
            called["n"] += 1
            called["require_gid"] = require_gid
            return got

        class FakePipeline(object):
            @staticmethod
            def run(appid, work_dir, **kwargs):
                calls["kwargs"] = kwargs
                return {"install": None, "download": {}}

        fake_appinfo = types.SimpleNamespace(
            fetch_info=lambda _a: _FAKE_APPS["1234560"],
            plan_depots=engine_appinfo.plan_depots)
        fake_depotkeys = types.SimpleNamespace(get_keys=lambda ids: {})
        job = _FakeJob("1234560")
        with mock.patch.object(main, "pipeline", FakePipeline), \
                mock.patch.object(main, "appinfo", fake_appinfo), \
                mock.patch.object(main, "depotkeys", fake_depotkeys), \
                mock.patch.object(main, "lua_sources",
                                  types.SimpleNamespace(fetch_lua=fake_fetch)), \
                mock.patch.object(main, "install_work_dir",
                                  return_value=self._td.name), \
                mock.patch.object(main, "load_settings", return_value={}), \
                mock.patch.object(main, "resolve_workers", return_value=12):
            main._run_install_job(job, "1234560")
        self.assertEqual(called["n"], 1)
        self.assertFalse(called["require_gid"])
        self.assertEqual(
            calls["kwargs"]["lua_overrides"]["keys"]["1234561"], KEY_A)
        self.assertTrue(any("补 key" in ln for ln in job.logs))


class LuaLocalManifestTest(unittest.TestCase):
    """lua 配套本地 manifest：①散放 ②同包 zip ③lua 散放 + 同目录 manifest zip。"""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._orig_runtime = main.decky.DECKY_PLUGIN_RUNTIME_DIR
        main.decky.DECKY_PLUGIN_RUNTIME_DIR = self._td.name
        self.dir = Path(self._td.name) / "dl"
        self.dir.mkdir()
        self.plugin = main.Plugin()
        self._patches = [
            mock.patch.object(main, "_ensure_engine", return_value=True),
            mock.patch.object(main, "lua_parse", lua_parse),
            mock.patch.object(main, "depotkeys",
                              types.SimpleNamespace(get_key=lambda _d: "")),
            mock.patch.object(
                main, "appinfo",
                types.SimpleNamespace(
                    fetch_info=fake_fetch_info,
                    plan_depots=engine_appinfo.plan_depots)),
            mock.patch.object(main, "manifest_sources",
                              engine_manifest_sources),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        main.decky.DECKY_PLUGIN_RUNTIME_DIR = self._orig_runtime
        self._td.cleanup()

    def test_scattered_lua_and_manifest_dir(self):
        lua = self.dir / "4150720.lua"
        lua.write_text(DLC_LUA, encoding="utf-8")
        (self.dir / "4150721_9001.manifest").write_bytes(
            make_manifest(4150721, 9001))
        preview = asyncio.run(self.plugin.preview_lua(path=str(lua)))
        self.assertTrue(preview["ok"])
        self.assertEqual(preview["appid"], "4150720")
        lm = preview["localManifests"]
        self.assertEqual(lm["found"], 1)
        self.assertEqual(len(lm["matched"]), 1)
        self.assertEqual(lm["matched"][0]["depotId"], "4150721")
        self.assertEqual(lm["matched"][0]["gid"], "9001")
        self.assertEqual(lm["matched"][0]["from"], "dir")
        self.assertIn("dir:" + str(self.dir), lm["sources"])
        result = asyncio.run(self.plugin.import_lua(path=str(lua)))
        self.assertTrue(result["ok"])
        data = main.load_userkeys()
        self.assertEqual(data["sources"]["4150720"]["dir"], str(self.dir))
        self.assertEqual(data["sources"]["5614660"]["dir"], str(self.dir))

    def test_lua_plus_manifest_zip(self):
        lua = self.dir / "4150720.lua"
        lua.write_text(DLC_LUA, encoding="utf-8")
        make_zip(self.dir / "4150720_manifests.zip", {
            "4150721_9001.manifest": make_manifest(4150721, 9001),
            "5614661_9002.manifest": make_manifest(5614661, 9002),
        })
        preview = asyncio.run(self.plugin.preview_lua(path=str(lua)))
        lm = preview["localManifests"]
        self.assertEqual(lm["found"], 2)
        by_depot = {m["depotId"]: m for m in lm["matched"]}
        self.assertEqual(by_depot["4150721"]["from"], "zip")
        self.assertEqual(by_depot["5614661"]["from"], "zip")
        self.assertTrue(any(s.startswith("zip:") for s in lm["sources"]))

    def test_zip_contains_lua_and_manifest(self):
        zp = make_zip(self.dir / "4150720.zip", {
            "Game/4150720.lua": DLC_LUA,
            "Game/4150721_9001.manifest": make_manifest(4150721, 9001),
        })
        preview = asyncio.run(self.plugin.preview_lua(path=zp))
        self.assertTrue(preview["ok"])
        self.assertEqual(preview["appid"], "4150720")
        self.assertEqual(preview["filename"], "4150720.lua")
        lm = preview["localManifests"]
        self.assertEqual(lm["matched"][0]["from"], "zip")
        self.assertIn("zip:" + zp, lm["sources"])
        result = asyncio.run(self.plugin.import_lua(path=zp))
        self.assertTrue(result["ok"])
        data = main.load_userkeys()
        self.assertEqual(data["sources"]["4150720"]["zip"], zp)

    def test_auto_pin_from_single_local_manifest(self):
        """lua 没写 setManifestid，但同 depot 只有一个 gid 的 manifest → 自动固定。"""
        lua_text = ('addappid(1234560)\n'
                    'addappid(1234561, 1, "%s")\n') % KEY_A
        lua = self.dir / "1234560.lua"
        lua.write_text(lua_text, encoding="utf-8")
        (self.dir / "1234561_777.manifest").write_bytes(
            make_manifest(1234561, 777))
        preview = asyncio.run(self.plugin.preview_lua(path=str(lua)))
        lm = preview["localManifests"]
        self.assertEqual(lm["matched"], [])
        self.assertEqual(len(lm["wouldPin"]), 1)
        self.assertEqual(lm["wouldPin"][0]["gid"], "777")
        result = asyncio.run(self.plugin.import_lua(path=str(lua)))
        self.assertTrue(result["ok"])
        data = main.load_userkeys()
        self.assertEqual(data["pins"]["1234560"], {"1234561": "777"})

    def test_run_install_job_passes_extra_manifest_dirs(self):
        lua = self.dir / "4150720.lua"
        lua.write_text(DLC_LUA, encoding="utf-8")
        asyncio.run(self.plugin.import_lua(path=str(lua)))
        calls = {}

        class FakePipeline(object):
            @staticmethod
            def run(appid, work_dir, **kwargs):
                calls[appid] = kwargs
                return {"install": None, "download": {}}

        job = _FakeJob("4150720")
        with mock.patch.object(main, "pipeline", FakePipeline), \
                mock.patch.object(main, "load_settings", return_value={}), \
                mock.patch.object(main, "resolve_workers", return_value=12):
            main._run_install_job(job, "4150720")
        self.assertIn(str(self.dir), calls["4150720"]["extra_manifest_dirs"])

    def test_prepare_local_manifests_materializes_zip(self):
        zp = make_zip(self.dir / "4150720.zip", {
            "4150720.lua": DLC_LUA,
            "4150721_9001.manifest": make_manifest(4150721, 9001),
        })
        asyncio.run(self.plugin.import_lua(path=zp))
        work = Path(self._td.name) / "work" / "4150720"
        work.mkdir(parents=True)
        extra, notes = main._prepare_local_manifests("4150720", str(work))
        self.assertIn(str(work / "local-manifests"), extra)
        self.assertTrue(
            (work / "local-manifests" / "4150721_9001.manifest").is_file())
        self.assertTrue(any("解出" in n for n in notes))

    def test_prepare_local_manifests_empty_without_import(self):
        extra, notes = main._prepare_local_manifests("999999", self._td.name)
        self.assertEqual(extra, [])


class PausedCancelRpcTest(unittest.TestCase):
    """0.1.37：队列页对「已暂停」的任务点取消 —— RPC 层要真的归档并清缓存。"""

    def test_cancel_job_archives_paused_install(self):
        mgr = main.job_manager.JobManager()
        entries = [{"id": "install-5", "kind": "install", "appid": "1145360",
                    "name": "Hades", "bytesDone": 1, "bytesTotal": 2,
                    "startedAt": 1.0}]
        cleaned = []
        mgr.restore_paused(entries, on_cancel=lambda j: cleaned.append(j.appid))
        with mock.patch.object(main.job_manager, "job_manager", mgr):
            resp = asyncio.run(main.Plugin().cancel_job("install-5"))
        self.assertTrue(resp["ok"])
        self.assertEqual(mgr.get("install-5").status, "cancelled")
        self.assertEqual(cleaned, ["1145360"])

    def test_restored_cancel_cleanup_only_for_install(self):
        with mock.patch.object(main, "_cleanup_install_work") as spy:
            job = types.SimpleNamespace(kind="uninstall", appid="1")
            self.assertIsNone(main._cancel_cleanup_for_restored(job))
            spy.assert_not_called()
        with mock.patch.object(main, "_cleanup_install_work",
                               return_value=True) as spy:
            job = types.SimpleNamespace(kind="install", appid="1145360")
            self.assertTrue(main._cancel_cleanup_for_restored(job))
            spy.assert_called_once_with("1145360")


class WorkDirPruneTest(unittest.TestCase):
    """0.1.38：安装失败只清「纯空壳」的 work 目录，有下载数据的保留（可续传）。"""

    def test_prune_removes_empty_tree(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "work" / "2786681"
            (p / "stage").mkdir(parents=True)
            (p / "out").mkdir()
            self.assertTrue(main._prune_empty_work_dir(str(p)))
            self.assertFalse(p.exists())

    def test_prune_keeps_non_empty(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "work" / "123"
            (p / "out").mkdir(parents=True)
            (p / "out" / "a.bin").write_bytes(b"x")
            self.assertFalse(main._prune_empty_work_dir(str(p)))
            self.assertTrue((p / "out" / "a.bin").is_file())

    def test_prune_missing_dir_returns_false(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertFalse(
                main._prune_empty_work_dir(str(Path(td) / "nope")))

    def test_install_failure_prunes_empty_work(self):
        """pipeline 报错且 work 里啥都没下 → 空壳目录被删。"""
        class BoomPipeline(object):
            @staticmethod
            def run(appid, work_dir, **kwargs):
                raise RuntimeError("no depot")

        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "work"
            job = _FakeJob("2786681")
            with mock.patch.object(main, "pipeline", BoomPipeline), \
                    mock.patch.object(main, "load_settings", return_value={}), \
                    mock.patch.object(main, "resolve_workers", return_value=4), \
                    mock.patch.object(main, "_appinfo_lua_gap",
                                      return_value=""), \
                    mock.patch.object(main, "install_work_dir",
                                      side_effect=lambda a: str(work / str(a))):
                with self.assertRaises(RuntimeError):
                    main._run_install_job(job, "2786681")
            self.assertFalse((work / "2786681").exists())

    def test_install_failure_keeps_partial_work(self):
        """失败前已下载了部分文件 → 目录保留（下次 verify 续传）。"""
        class HalfPipeline(object):
            @staticmethod
            def run(appid, work_dir, **kwargs):
                out = Path(work_dir) / "out"
                out.mkdir(parents=True, exist_ok=True)
                (out / "part.bin").write_bytes(b"y")
                raise RuntimeError("network")

        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "work"
            job = _FakeJob("2786682")
            with mock.patch.object(main, "pipeline", HalfPipeline), \
                    mock.patch.object(main, "load_settings", return_value={}), \
                    mock.patch.object(main, "resolve_workers", return_value=4), \
                    mock.patch.object(main, "_appinfo_lua_gap",
                                      return_value=""), \
                    mock.patch.object(main, "install_work_dir",
                                      side_effect=lambda a: str(work / str(a))):
                with self.assertRaises(RuntimeError):
                    main._run_install_job(job, "2786682")
            self.assertTrue((work / "2786682" / "out" / "part.bin").is_file())


if __name__ == "__main__":
    unittest.main()
