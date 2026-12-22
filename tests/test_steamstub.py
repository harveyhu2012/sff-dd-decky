# -*- coding: utf-8 -*-
"""0.1.42：SteamStub 壳（.bind 段）检测与脱壳单测。

覆盖：
  * sff_dd.steamstub：PE 节区解析 / is_steamstub / candidate_exes / probe_game_dir；
  * unpack_game_dir：mock mono+Steamless（产 .unpacked.exe）→ 备份 .bak_stub + 覆盖；
  * main.py RPC：probe_steamstub / start_unpack / _run_unpack_job。
"""

import asyncio
import os
import struct
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PLUGIN_ROOT))

from sff_dd import steamstub  # noqa: E402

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


def _pe_bytes(section_names, e_lfanew=0x80, pad=0):
    """构造一个最小 PE 头（只有 MZ / PE / COFF / 节表）；pad 用来凑文件大小。"""
    data = bytearray(0x400 + pad)
    data[0:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, e_lfanew)
    data[e_lfanew:e_lfanew + 4] = b"PE\x00\x00"
    coff = e_lfanew + 4
    struct.pack_into("<H", data, coff, 0x8664)                # Machine
    struct.pack_into("<H", data, coff + 2, len(section_names))  # NumberOfSections
    struct.pack_into("<H", data, coff + 16, 0xE0)             # SizeOfOptionalHeader
    sec_off = coff + 20 + 0xE0
    for i, name in enumerate(section_names):
        raw = name.encode("ascii")[:8].ljust(8, b"\x00")
        data[sec_off + i * 40:sec_off + i * 40 + 8] = raw
    return bytes(data)


def _write(path, data):
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def _big_exe(path, sections, size=200 * 1024):
    """写一个 >= MIN_EXE_SIZE 的假 exe（PE 头 + 填充）。"""
    return _write(path, _pe_bytes(sections, pad=size))


class _Base(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self._orig_runtime = main.decky.DECKY_PLUGIN_RUNTIME_DIR
        main.decky.DECKY_PLUGIN_RUNTIME_DIR = self._td.name

    def tearDown(self):
        main.decky.DECKY_PLUGIN_RUNTIME_DIR = self._orig_runtime
        self._td.cleanup()


class ReadSectionsTest(_Base):
    def test_bind_detected(self):
        p = self.root / "game.exe"
        _big_exe(p, [".text", ".rdata", ".bind"])
        self.assertEqual(steamstub.read_sections(str(p))[-1], ".bind")
        self.assertTrue(steamstub.is_steamstub(str(p)))

    def test_no_bind(self):
        p = self.root / "game.exe"
        _big_exe(p, [".text", ".rdata", ".data"])
        self.assertFalse(steamstub.is_steamstub(str(p)))

    def test_not_pe_returns_empty(self):
        p = self.root / "readme.exe"
        _write(p, b"hello world")
        self.assertEqual(steamstub.read_sections(str(p)), [])
        self.assertFalse(steamstub.is_steamstub(str(p)))

    def test_missing_file_returns_empty(self):
        self.assertEqual(steamstub.read_sections(str(self.root / "nope.exe")), [])


class CandidateExesTest(_Base):
    def test_filters_crashhandler_uninstall_and_tiny(self):
        game = self.root / "game"
        game.mkdir()
        _big_exe(game / "MainGame.exe", [".text", ".bind"])
        _big_exe(game / "UnityCrashHandler64.exe", [".text"])
        _big_exe(game / "unins000.exe", [".text"])
        _big_exe(game / "vcredist_x64.exe", [".text"])
        _write(game / "tiny.exe", _pe_bytes([".text"]))    # < 100 KB
        got = [os.path.basename(p) for p in steamstub.candidate_exes(str(game))]
        self.assertEqual(got, ["MainGame.exe"])

    def test_probe_reports_packed_rel(self):
        game = self.root / "game"
        (game / "Bin").mkdir(parents=True)
        _big_exe(game / "Bin" / "Game.exe", [".text", ".bind"])
        _big_exe(game / "ExtraTool.exe", [".text"])   # 非 launch*/crash* 名字
        res = steamstub.probe_game_dir(str(game))
        self.assertTrue(res["has_steamstub"])
        self.assertEqual([e["rel"] for e in res["packed"]], ["Bin/Game.exe"])
        self.assertEqual(len(res["exes"]), 2)

    def test_probe_no_shell(self):
        game = self.root / "game"
        game.mkdir()
        _big_exe(game / "Game.exe", [".text", ".rdata"])
        res = steamstub.probe_game_dir(str(game))
        self.assertFalse(res["has_steamstub"])
        self.assertEqual(res["packed"], [])
        self.assertEqual(res["unpacked"], [])

    def test_probe_reports_unpacked_when_backup_and_no_bind(self):
        """0.1.43：exe 无 .bind 但留着 .bak_stub → unpacked（A 键菜单显示「已脱壳」）。"""
        game = self.root / "game"
        game.mkdir()
        exe = game / "Game.exe"
        _big_exe(exe, [".text", ".rdata"])
        _write(game / "Game.exe.bak_stub",
               _pe_bytes([".text", ".bind"], pad=200 * 1024))
        res = steamstub.probe_game_dir(str(game))
        self.assertFalse(res["has_steamstub"])
        self.assertEqual([e["rel"] for e in res["unpacked"]], ["Game.exe"])
        self.assertTrue(res["exes"][0]["has_backup"])
        self.assertTrue(res["exes"][0]["unpacked"])

    def test_packed_takes_priority_over_backup(self):
        """Steam「验证完整性」把 exe 写回带壳版本：仍算 packed，不算已脱壳。"""
        game = self.root / "game"
        game.mkdir()
        exe = game / "Game.exe"
        _big_exe(exe, [".text", ".bind"])
        _write(game / "Game.exe.bak_stub",
               _pe_bytes([".text"], pad=200 * 1024))
        res = steamstub.probe_game_dir(str(game))
        self.assertTrue(res["has_steamstub"])
        self.assertEqual(res["unpacked"], [])
        self.assertTrue(res["exes"][0]["has_backup"])
        self.assertFalse(res["exes"][0]["unpacked"])

    def test_same_name_unpacked_copy_suppresses_packed_sibling(self):
        """0.1.44：Ship/Hades2.exe 已脱壳（有 .bak_stub），同名的旧副本
        Release/Hades2.exe 仍带 .bind → 不算「待脱壳」。"""
        game = self.root / "game"
        (game / "Ship").mkdir(parents=True)
        (game / "Release").mkdir(parents=True)
        _big_exe(game / "Ship" / "Hades2.exe", [".text", ".rdata"])
        _write(game / "Ship" / "Hades2.exe.bak_stub",
               _pe_bytes([".text", ".bind"], pad=200 * 1024))
        _big_exe(game / "Release" / "Hades2.exe", [".text", ".bind"])
        res = steamstub.probe_game_dir(str(game))
        self.assertFalse(res["has_steamstub"])
        self.assertEqual(res["packed"], [])
        self.assertEqual([e["rel"] for e in res["unpacked"]], ["Ship/Hades2.exe"])

    def test_different_name_packed_still_detected(self):
        """不同名的带壳 exe 仍然报 packed（只有同名副本才被已脱壳那份压掉）。"""
        game = self.root / "game"
        (game / "Ship").mkdir(parents=True)
        (game / "Release").mkdir(parents=True)
        _big_exe(game / "Ship" / "Hades2.exe", [".text", ".rdata"])
        _write(game / "Ship" / "Hades2.exe.bak_stub",
               _pe_bytes([".text", ".bind"], pad=200 * 1024))
        _big_exe(game / "Release" / "OtherGame.exe", [".text", ".bind"])
        res = steamstub.probe_game_dir(str(game))
        self.assertTrue(res["has_steamstub"])
        self.assertEqual([e["rel"] for e in res["packed"]],
                         ["Release/OtherGame.exe"])


class UnpackGameDirTest(_Base):
    def _steamless_dir(self):
        sl = self.root / "steamless"
        (sl / "Plugins").mkdir(parents=True)
        (sl / "Steamless.CLI.exe").write_bytes(b"MZ fake cli")
        (sl / "Plugins" / "Steamless.API.dll").write_bytes(b"dll")
        return sl

    def test_unpack_ok_backup_and_replace(self):
        game = self.root / "game"
        game.mkdir()
        exe = game / "Game.exe"
        _big_exe(exe, [".text", ".bind"])
        sl = self._steamless_dir()

        def fake_run(cmd, **kw):
            target = cmd[cmd.index("-f") + 1]
            _write(target + ".unpacked.exe",
                   _pe_bytes([".text", ".data"], pad=200 * 1024))
            return types.SimpleNamespace(returncode=0, stdout="ok", stderr="")

        with mock.patch.object(steamstub, "ensure_mono",
                               return_value="/usr/bin/mono"), \
                mock.patch.object(steamstub.subprocess, "run",
                                  side_effect=fake_run):
            report = steamstub.unpack_game_dir(str(game), steamless_root=str(sl))

        self.assertTrue(report["ok"], report)
        self.assertEqual(report["unpacked"], ["Game.exe"])
        self.assertFalse(steamstub.is_steamstub(str(exe)))         # 已替换
        self.assertTrue((game / "Game.exe.bak_stub").is_file())
        self.assertTrue(steamstub.is_steamstub(str(game / "Game.exe.bak_stub")))
        self.assertFalse((game / "Game.exe.unpacked.exe").exists())  # 临时文件清理
        # Plugins/*.dll 复制到 CLI 同级（Mono 绑定需要）
        self.assertTrue((sl / "Steamless.API.dll").is_file())

    def test_unpack_no_shell_returns_early(self):
        game = self.root / "game"
        game.mkdir()
        _big_exe(game / "Game.exe", [".text"])
        with mock.patch.object(steamstub, "ensure_mono",
                               side_effect=AssertionError("不应调用")):
            report = steamstub.unpack_game_dir(str(game),
                                              steamless_root=str(self.root))
        self.assertTrue(report["ok"])
        self.assertEqual(report["unpacked"], [])
        self.assertIn("未发现 SteamStub 壳", report["message"])

    def test_unpack_failure_when_no_output(self):
        game = self.root / "game"
        game.mkdir()
        exe = game / "Game.exe"
        _big_exe(exe, [".text", ".bind"])
        sl = self._steamless_dir()

        def fake_run(cmd, **kw):
            return types.SimpleNamespace(returncode=1, stdout="",
                                         stderr="All unpackers failed")

        with mock.patch.object(steamstub, "ensure_mono",
                               return_value="/usr/bin/mono"), \
                mock.patch.object(steamstub.subprocess, "run",
                                  side_effect=fake_run):
            report = steamstub.unpack_game_dir(str(game), steamless_root=str(sl))

        self.assertFalse(report["ok"])
        self.assertEqual(report["unpacked"], [])
        self.assertEqual(len(report["failed"]), 1)
        self.assertTrue(steamstub.is_steamstub(str(exe)))   # 原文件未动
        self.assertFalse((game / "Game.exe.bak_stub").exists())


class _FakeJob(object):
    def __init__(self, appid="4348910"):
        self.appid = appid
        self.cancelled = False
        self.logs = []
        self.extra = {}
        self.phases = []
        self.status = "running"

    def set_phase(self, text, log=True):
        self.phases.append(text)

    def log(self, text):
        self.logs.append(text)

    def finish_ok(self, message=""):
        self.status = "done"

    def snapshot(self):
        return {"logs": self.logs}


class UnpackRpcTest(_Base):
    def test_probe_steamstub_rpc(self):
        game = self.root / "game"
        game.mkdir()
        _big_exe(game / "Game.exe", [".text", ".bind"])
        plugin = main.Plugin()
        with mock.patch.object(main, "_ensure_engine", return_value=True), \
                mock.patch.object(main, "steamstub", steamstub), \
                mock.patch.object(main, "_installed_game_info",
                                  return_value={"game_dir": str(game)}):
            res = asyncio.run(plugin.probe_steamstub("4348910"))
        self.assertTrue(res["ok"])
        self.assertTrue(res["hasSteamstub"])
        self.assertEqual(res["packedCount"], 1)
        self.assertEqual(res["exeCount"], 1)
        self.assertEqual(res["unpackedCount"], 0)
        self.assertEqual(res["exes"][0]["rel"], "Game.exe")
        self.assertTrue(res["exes"][0]["packed"])

    def test_probe_steamstub_rpc_reports_unpacked(self):
        """0.1.43：probe_steamstub 返回 unpackedCount / unpackedExes。"""
        game = self.root / "game"
        game.mkdir()
        exe = game / "Game.exe"
        _big_exe(exe, [".text", ".rdata"])
        _write(game / "Game.exe.bak_stub",
               _pe_bytes([".text", ".bind"], pad=200 * 1024))
        plugin = main.Plugin()
        with mock.patch.object(main, "_ensure_engine", return_value=True), \
                mock.patch.object(main, "steamstub", steamstub), \
                mock.patch.object(main, "_installed_game_info",
                                  return_value={"game_dir": str(game)}):
            res = asyncio.run(plugin.probe_steamstub("4348910"))
        self.assertTrue(res["ok"])
        self.assertFalse(res["hasSteamstub"])
        self.assertEqual(res["unpackedCount"], 1)
        self.assertEqual(res["unpackedExes"], ["Game.exe"])
        self.assertTrue(res["exes"][0]["unpacked"])

    def test_probe_steamstub_not_installed(self):
        plugin = main.Plugin()
        with mock.patch.object(main, "_ensure_engine", return_value=True), \
                mock.patch.object(main, "steamstub", steamstub), \
                mock.patch.object(main, "_installed_game_info",
                                  return_value=None):
            res = asyncio.run(plugin.probe_steamstub("4348910"))
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "not_installed")

    def test_start_unpack_submits_job(self):
        plugin = main.Plugin()
        fake_mgr = types.SimpleNamespace(
            submit=lambda kind, appid, name, target=None: (
                types.SimpleNamespace(id="unpack-1"), None))
        with mock.patch.object(main, "_ensure_engine", return_value=True), \
                mock.patch.object(main.job_manager, "job_manager", fake_mgr):
            res = asyncio.run(plugin.start_unpack("4348910", "Probably Stolen"))
        self.assertTrue(res["ok"])
        self.assertEqual(res["jobId"], "unpack-1")

    def test_install_job_sets_extra_steamstub(self):
        """安装完成后自动检测：带 .bind 的 exe 写进 job.extra['steamstub']。"""
        game = self.root / "game"
        game.mkdir()
        _big_exe(game / "Game.exe", [".text", ".bind"])
        work = self.root / "wk"

        class FakePipeline(object):
            @staticmethod
            def run(appid, work_dir, **kwargs):
                return {"install": None, "download": {}}

        job = _FakeJob()
        with mock.patch.object(main, "pipeline", FakePipeline), \
                mock.patch.object(main, "lua_overrides_for", return_value=None), \
                mock.patch.object(main, "_appinfo_lua_gap", return_value=""), \
                mock.patch.object(main, "_prepare_local_manifests",
                                  return_value=([], [])), \
                mock.patch.object(main, "load_settings", return_value={}), \
                mock.patch.object(main, "resolve_workers", return_value=1), \
                mock.patch.object(main, "_cloud_pull_after_install",
                                  return_value=False), \
                mock.patch.object(main, "install_work_dir",
                                  side_effect=lambda a: str(work / str(a))), \
                mock.patch.object(main, "steamstub", steamstub), \
                mock.patch.object(main, "_installed_game_info",
                                  return_value={"game_dir": str(game)}):
            main._run_install_job(job, "4348910")
        st = job.extra.get("steamstub")
        self.assertIsNotNone(st)
        self.assertEqual(st["packedCount"], 1)
        self.assertEqual(st["exes"], ["Game.exe"])
        self.assertTrue(any("SteamStub" in ln for ln in job.logs))

    def test_ack_steamstub_prompt_clears_extra(self):
        job = types.SimpleNamespace(extra={"steamstub": {"packedCount": 1}})
        fake_mgr = types.SimpleNamespace(
            get=lambda jid: job if jid == "install-9" else None)
        plugin = main.Plugin()
        with mock.patch.object(main.job_manager, "job_manager", fake_mgr):
            res = asyncio.run(plugin.ack_steamstub_prompt("install-9"))
        self.assertTrue(res["ok"])
        self.assertNotIn("steamstub", job.extra)

    def test_run_unpack_job_unpacks(self):
        game = self.root / "game"
        game.mkdir()
        exe = game / "Game.exe"
        _big_exe(exe, [".text", ".bind"])
        job = types.SimpleNamespace(
            cancelled=False,
            logs=[],
            phases=[])

        def set_phase(text, log=True):
            job.phases.append(text)

        def log(text):
            job.logs.append(text)

        job.set_phase = set_phase
        job.log = log
        job.finish_ok = lambda msg="": job.logs.append("OK:" + msg)

        def fake_run(cmd, **kw):
            target = cmd[cmd.index("-f") + 1]
            _write(target + ".unpacked.exe", _pe_bytes([".text"], pad=200 * 1024))
            return types.SimpleNamespace(returncode=0, stdout="ok", stderr="")

        with mock.patch.object(main, "steamstub", steamstub), \
                mock.patch.object(main, "_installed_game_info",
                                  return_value={"game_dir": str(game)}), \
                mock.patch.object(steamstub, "ensure_mono",
                                  return_value="/usr/bin/mono"), \
                mock.patch.object(steamstub, "steamless_dir",
                                  return_value=str(self.root / "sl")), \
                mock.patch.object(steamstub.subprocess, "run",
                                  side_effect=fake_run):
            sl = self.root / "sl"
            (sl / "Plugins").mkdir(parents=True)
            (sl / "Steamless.CLI.exe").write_bytes(b"MZ")
            main._run_unpack_job(job, "4348910")
        self.assertTrue(any("已脱壳" in ln for ln in job.logs))
        self.assertTrue(any(ln.startswith("OK:") for ln in job.logs))
        self.assertFalse(steamstub.is_steamstub(str(exe)))


if __name__ == "__main__":
    unittest.main()
