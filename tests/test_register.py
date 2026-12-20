# -*- coding: utf-8 -*-
"""register 模块离线单测：临时目录模拟 Steam 库 + SLS 配置。

覆盖：全库扫描版本固定状态、登记（以 ACF gid 写 ManifestIds）、解除固定、
残留 manifest 清理（<depot>_<gid>.manifest 后缀过滤）、SLS 缺失降级。

注（2026-12-18）：授权已由 slssteam 的 ``auto-apps.lua`` 自动处理，登记不再
写 ``AdditionalApps``；原来基于 ``AdditionalApps`` 的授权/撤销用例已删除。
"""

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sff_dd import register, sls_config  # noqa: E402

APPID = "646570"
DEPOT = "646571"
GID = "111222333444555666"
STALE_GID = "999888777666555444"


def _write_acf(steamapps: Path, appid: str, depot: str, gid: str):
    acf = steamapps / ("appmanifest_{}.acf".format(appid))
    lines = [
        '"AppState"',
        '{',
        '\t"appid"\t\t"%s"' % appid,
        '\t"Universe"\t\t"1"',
        '\t"name"\t\t"Test Game"',
        '\t"StateFlags"\t\t"4"',
        '\t"installdir"\t\t"TestGame"',
        '\t"SizeOnDisk"\t\t"1000000"',
        '\t"buildid"\t\t"1234567"',
        '\t"InstalledDepots"',
        '\t{',
        '\t\t"%s"' % depot,
        '\t\t{',
        '\t\t\t"manifest"\t\t"%s"' % gid,
        '\t\t\t"size"\t\t"1000000"',
        '\t\t}',
        '\t}',
        '}',
    ]
    acf.write_text("\n".join(lines) + "\n", encoding="utf-8")
    (steamapps / "common" / "TestGame").mkdir(parents=True, exist_ok=True)
    (steamapps / "common" / "TestGame" / "game.exe").write_bytes(b"MZ")
    return acf


class RegisterTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sff-reg-"))
        self.steam_root = self.tmp / "Steam"
        self.steamapps = self.steam_root / "steamapps"
        self.steamapps.mkdir(parents=True)
        # libraryfolders.vdf 最小结构（VDF 含花括号，用 % 格式化避开 format 冲突）
        vdf_text = (
            '"libraryfolders"\n{\n\t"0"\n\t{\n'
            '\t\t"path"\t\t"%s"\n'
            '\t\t"apps"\n\t\t{\n'
            '\t\t}\n'
            '\t}\n}\n' % str(self.steam_root).replace("\\", "\\\\"))
        (self.steamapps / "libraryfolders.vdf").write_text(vdf_text, encoding="utf-8")
        _write_acf(self.steamapps, APPID, DEPOT, GID)
        self.sls_dir = self.tmp / "sls"
        self.sls_dir.mkdir()
        (self.sls_dir / "config.yaml").write_text(
            "Plugins: yes\nAdditionalApps:\n", encoding="utf-8")
        # depotcache：当前版 + 残留版
        self.depotcache = self.steam_root / "depotcache"
        self.depotcache.mkdir()
        (self.depotcache / "{}_{}.manifest".format(DEPOT, GID)).write_bytes(b"a")
        (self.depotcache / "{}_{}.manifest".format(DEPOT, STALE_GID)).write_bytes(b"b")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestListAll(RegisterTestBase):
    def test_scan_marks_pinned(self):
        from sff_dd.library import list_all_installed
        items = list_all_installed(self.steam_root, self.sls_dir)
        # 只扫 ACF；AdditionalApps 不再产生孤儿登记条目
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["appid"], APPID)
        self.assertFalse(item["pinned"])
        self.assertEqual(item["buildid"], "1234567")

    def test_scan_pinned_after_manifest_lock(self):
        sls_config.add_manifest_ids(self.sls_dir, {DEPOT: GID})
        from sff_dd.library import list_all_installed
        items = list_all_installed(self.steam_root, self.sls_dir)
        self.assertTrue(items[0]["pinned"])


class TestAcfDepots(RegisterTestBase):
    def test_read_gids(self):
        from sff_dd.library import list_acf_depots
        self.assertEqual(list_acf_depots(self.steam_root, APPID), {DEPOT: GID})
        self.assertEqual(list_acf_depots(self.steam_root, "999999"), {})

    def test_accepts_legacy_gid_field(self):
        """旧 fixture/旧 ACF 若写 "gid" 而不是 "manifest" 也能读出来。"""
        from sff_dd.library import list_acf_depots
        acf = self.steamapps / ("appmanifest_{}.acf".format(APPID))
        acf.write_text(
            acf.read_text(encoding="utf-8").replace('"manifest"', '"gid"'),
            encoding="utf-8")
        self.assertEqual(list_acf_depots(self.steam_root, APPID), {DEPOT: GID})


class TestRegister(RegisterTestBase):
    def test_register_pins_acf_gid_and_cleans_stale(self):
        report = register.register_game(APPID, self.steam_root, self.sls_dir)
        self.assertTrue(report.applied)
        # 版本锁以 ACF gid 为准；不再写 AdditionalApps
        self.assertEqual(
            sls_config.list_manifest_ids(self.sls_dir).get(DEPOT), GID)
        self.assertEqual(report.locked_depots, {DEPOT: GID})
        text = (self.sls_dir / "config.yaml").read_text(encoding="utf-8")
        self.assertNotIn("- " + APPID, text)
        # 残留 manifest 已清
        self.assertEqual(len(report.removed_stale), 1)
        self.assertIn(str(STALE_GID), report.removed_stale[0])
        # 当前版 manifest 保留
        self.assertTrue((self.depotcache / "{}_{}.manifest".format(DEPOT, GID)).is_file())

    def test_register_without_sls_degrades(self):
        missing = self.tmp / "no-sls"
        report = register.register_game(APPID, self.steam_root, missing)
        # 降级：不抛错，有警告
        self.assertTrue(report.warnings)
        self.assertFalse(report.locked_depots)

    def test_register_missing_acf_raises(self):
        with self.assertRaises(register.RegisterError):
            register.register_game("424242", self.steam_root, self.sls_dir)


class TestPin(RegisterTestBase):
    def test_unpin_then_pin_roundtrip(self):
        register.register_game(APPID, self.steam_root, self.sls_dir)
        register.unpin_manifests(APPID, self.steam_root, self.sls_dir)
        self.assertNotIn(DEPOT, sls_config.list_manifest_ids(self.sls_dir))
        # 更新失败后重新固定：锁回来 + 清掉期间拉进来的新 manifest
        (self.depotcache / "{}_{}.manifest".format(DEPOT, STALE_GID)).write_bytes(b"c")
        report = register.pin_manifests(APPID, self.steam_root, self.sls_dir)
        self.assertEqual(
            sls_config.list_manifest_ids(self.sls_dir).get(DEPOT), GID)
        self.assertEqual(len(report.removed_stale), 1)


if __name__ == "__main__":
    unittest.main()
