# -*- coding: utf-8 -*-
"""离线单元测试（仅标准库 unittest）。

覆盖 Phase 4 的两个基础模块：
  * ``sff_dd.vdf``      —— 解析/序列化往返、注释与平台标记、写失败恢复
  * ``sff_dd.acf_gen``  —— ACF 生成字段、SharedDepots 格式、回读校验

运行：
    cd sff-dd-decky
    python -m unittest discover -s tests -v
"""

import contextlib
import hashlib
import io
import json
import os
import struct
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

# 让测试直接从仓库根导入 sff_dd
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sff_dd import (acf_gen, appinfo, cdn, chunk_dl, deep_clean,  # noqa: E402
                    depotkeys, installer, libraries, library, lua_parse,
                    manifest, manifest_ids, manifest_sources, pipeline,
                    sls_config, stats_schema, storesearch, uninstaller,
                    verify, vdf, vdf_keys, workcache)

# UI 主题是纯函数部分（fit_scale）才会被测到；没有 tkinter 时跳过
try:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
    import ui_theme  # noqa: E402
    HAVE_UI_THEME = True
except Exception:  # noqa: BLE001
    HAVE_UI_THEME = False

# 本地常用游戏表（离线中文搜索）
try:
    import presets  # noqa: E402
    HAVE_PRESETS = True
except Exception:  # noqa: BLE001
    HAVE_PRESETS = False

# 手柄 evdev 解析（纯逻辑，不需要真实设备）
try:
    import gamepad  # noqa: E402
    HAVE_GAMEPAD = True
except Exception:  # noqa: BLE001
    HAVE_GAMEPAD = False

# 自绘软键盘（需要 tkinter）
try:
    import softkeyboard  # noqa: E402
    HAVE_SOFTKBD = True
except Exception:  # noqa: BLE001
    HAVE_SOFTKBD = False

# 自绘确认框（需要 tkinter）
try:
    import dialogs  # noqa: E402
    HAVE_DIALOGS = True
except Exception:  # noqa: BLE001
    HAVE_DIALOGS = False


LIBRARYFOLDERS = '''"libraryfolders"
{
	"0"
	{
		"path"		"/root/.local/share/Steam"
		"label"		""
		"apps"
		{
			"228980"		"1"
			"1794680"		"1"
		}
	}
	"1"
	{
		"path"		"/root/Storage/SD卡库"
		"apps"
		{
			"504230"		"1"
		}
	}
	"contentstatsid"		"1234567890"
}
'''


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


def _make_manifest_blob(depot_id, gid, cb_disk_original, wrap_zip=True):
    """构造一个最小 manifest 容器（payload + metadata 两段）。"""
    metadata = (_f_varint(manifest.META_DEPOT_ID, depot_id)
                + _f_varint(manifest.META_GID, gid)
                + _f_varint(manifest.META_FILE_NAMES_ENCRYPTED, 0)
                + _f_varint(manifest.META_CB_DISK_ORIGINAL, cb_disk_original))
    sha = bytes(range(20))
    chunk = _f_bytes(1, sha) + _f_varint(3, 0) + _f_varint(4, 1024)
    mapping = (_f_bytes(1, b"Game.exe")
               + _f_varint(2, 1024)
               + _f_varint(3, 0)
               + _f_bytes(5, sha)
               + _f_bytes(6, chunk))
    payload = _f_bytes(1, mapping)

    blob = struct.pack("<II", manifest.PAYLOAD_MAGIC, len(payload)) + payload
    blob += struct.pack("<II", manifest.METADATA_MAGIC, len(metadata)) + metadata

    if not wrap_zip:
        return blob
    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w") as zf:
        zf.writestr("z", blob)
    return bio.getvalue()


def _make_manifest_one_chunk(depot_id, gid, filename, plain):
    """构造一个只含单个明文 chunk 的 manifest 容器。"""
    sha = hashlib.sha1(plain).hexdigest()
    metadata = (_f_varint(manifest.META_DEPOT_ID, depot_id)
                + _f_varint(manifest.META_GID, gid)
                + _f_varint(manifest.META_FILE_NAMES_ENCRYPTED, 0)
                + _f_varint(manifest.META_CB_DISK_ORIGINAL, len(plain)))
    chunk = (_f_bytes(1, bytes.fromhex(sha))
             + _f_varint(3, 0) + _f_varint(4, len(plain)))
    mapping = (_f_bytes(1, filename.encode())
               + _f_varint(2, len(plain))
               + _f_varint(3, 0)
               + _f_bytes(5, bytes.fromhex(sha))
               + _f_bytes(6, chunk))
    payload = _f_bytes(1, mapping)
    blob = struct.pack("<II", manifest.PAYLOAD_MAGIC, len(payload)) + payload
    blob += struct.pack("<II", manifest.METADATA_MAGIC, len(metadata)) + metadata
    return blob


def _make_manifest_shared_chunk(depot_id, gid, names, plain):
    """多个文件共享同一个 chunk sha 的 manifest。

    回归用：Hades 的 5 份 ja.xnb、15 个 .shader 在 manifest 里就是多文件
    共用同一个 chunk sha。
    """
    sha = hashlib.sha1(plain).hexdigest()
    metadata = (_f_varint(manifest.META_DEPOT_ID, depot_id)
                + _f_varint(manifest.META_GID, gid)
                + _f_varint(manifest.META_FILE_NAMES_ENCRYPTED, 0)
                + _f_varint(manifest.META_CB_DISK_ORIGINAL,
                            len(plain) * max(1, len(names))))
    chunk = (_f_bytes(1, bytes.fromhex(sha))
             + _f_varint(3, 0) + _f_varint(4, len(plain)))
    payload = b""
    for n in names:
        mapping = (_f_bytes(1, n.encode())
                   + _f_varint(2, len(plain))
                   + _f_varint(3, 0)
                   + _f_bytes(5, bytes.fromhex(sha))
                   + _f_bytes(6, chunk))
        payload += _f_bytes(1, mapping)
    blob = struct.pack("<II", manifest.PAYLOAD_MAGIC, len(payload)) + payload
    blob += struct.pack("<II", manifest.METADATA_MAGIC, len(metadata)) + metadata
    return blob


def _make_manifest_full(depot_id, gid, cb_disk_original):
    """构造完整四段容器：payload / metadata / signature / end。"""
    metadata = (_f_varint(manifest.META_DEPOT_ID, depot_id)
                + _f_varint(manifest.META_GID, gid)
                + _f_varint(manifest.META_FILE_NAMES_ENCRYPTED, 0)
                + _f_varint(manifest.META_CB_DISK_ORIGINAL, cb_disk_original))
    sha = bytes(range(20))
    chunk = _f_bytes(1, sha) + _f_varint(3, 0) + _f_varint(4, 1024)
    mapping = (_f_bytes(1, b"Game.exe")
               + _f_varint(2, 1024)
               + _f_varint(3, 0)
               + _f_bytes(5, sha)
               + _f_bytes(6, chunk))
    payload = _f_bytes(1, mapping)

    blob = struct.pack("<II", manifest.PAYLOAD_MAGIC, len(payload)) + payload
    blob += struct.pack("<II", manifest.METADATA_MAGIC, len(metadata)) + metadata
    sig = b"SIGNATURE"
    blob += struct.pack("<II", manifest.SIGNATURE_MAGIC, len(sig)) + sig
    blob += struct.pack("<I", manifest.END_MAGIC)

    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w") as zf:
        zf.writestr("z", blob)
    return bio.getvalue()


class VdfTest(unittest.TestCase):
    def test_roundtrip(self):
        data = vdf.parse(LIBRARYFOLDERS)
        self.assertEqual(data["libraryfolders"]["0"]["apps"]["1794680"], "1")
        self.assertEqual(data["libraryfolders"]["1"]["apps"]["504230"], "1")
        self.assertEqual(data["libraryfolders"]["contentstatsid"], "1234567890")

        again = vdf.parse(vdf.dumps(data))
        self.assertEqual(data, again)

    def test_comment_and_platform_marker(self):
        text = (
            '"Steam"\n'
            "{\n"
            "\t// 这是一行注释\n"
            '\t"apps"\n'
            "\t{\n"
            '\t\t"480"\t\t"1"\n'
            "\t}\n"
            '\t"SteamCloud"\t\t"1"\t\t[$WIN32]\n'
            "}\n"
        )
        data = vdf.parse(text)
        self.assertEqual(data["Steam"]["apps"]["480"], "1")
        self.assertEqual(data["Steam"]["SteamCloud"], "1")

    def test_unclosed_quote_raises(self):
        with self.assertRaises(vdf.VdfError):
            vdf.parse('"a"\n{\n"b"\t\t"c\n}\n')

    def test_save_verify_failure_restores_backup(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "libraryfolders.vdf"
            path.write_text(LIBRARYFOLDERS, encoding="utf-8")
            original = path.read_text(encoding="utf-8")

            with self.assertRaises(vdf.VdfError):
                vdf.save(path, {"libraryfolders": {"0": {"apps": {}}}},
                         verify=lambda _data: False)

            # 校验失败必须从 .bak 恢复原内容
            self.assertEqual(path.read_text(encoding="utf-8"), original)
            self.assertTrue(path.with_name(path.name + ".bak").is_file())

    def test_save_verify_success(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "libraryfolders.vdf"
            path.write_text(LIBRARYFOLDERS, encoding="utf-8")
            data = vdf.parse(LIBRARYFOLDERS)
            data["libraryfolders"]["1"]["apps"]["646570"] = "1"

            vdf.save(path, data, verify=lambda d: (
                d["libraryfolders"]["1"]["apps"].get("646570") == "1"))

            self.assertEqual(
                vdf.load(path)["libraryfolders"]["1"]["apps"]["646570"], "1")


class AcfTest(unittest.TestCase):
    def test_vampire_survivors(self):
        depots = [{"depot_id": "1794681",
                   "gid": "4460541452647837941",
                   "size": 1185884845}]
        text = acf_gen.build_acf(
            "1794680", "Vampire Survivors", "Vampire Survivors", depots,
            size_on_disk=1185884845)

        self.assertIn('"StateFlags"\t\t"4"', text)
        self.assertIn('"buildid"\t\t"0"', text)
        self.assertIn('"TargetBuildID"\t\t"0"', text)
        self.assertIn('"manifest"\t\t"4460541452647837941"', text)
        self.assertNotIn("SharedDepots", text)

        with tempfile.TemporaryDirectory() as td:
            path = acf_gen.write_acf(
                Path(td), "1794680", "Vampire Survivors", "Vampire Survivors",
                depots, size_on_disk=1185884845)
            ok, errors = acf_gen.validate_acf(path, "1794680", depots)
            self.assertTrue(ok, errors)

    def test_celeste_with_shared_depot(self):
        depots = [{"depot_id": "504231",
                   "gid": "708531128774243067",
                   "size": 1164449173}]
        shared = {"228983": "228980"}
        text = acf_gen.build_acf("504230", "Celeste", "Celeste", depots,
                                 shared=shared)

        # SharedDepots 的 value 必须是纯字符串父 appid
        self.assertIn('"SharedDepots"', text)
        self.assertIn('"228983"\t\t"228980"', text)

        with tempfile.TemporaryDirectory() as td:
            path = acf_gen.write_acf(Path(td), "504230", "Celeste", "Celeste",
                                     depots, shared=shared)
            ok, errors = acf_gen.validate_acf(path, "504230", depots, shared)
            self.assertTrue(ok, errors)

    def test_reject_empty_depots(self):
        with self.assertRaises(acf_gen.AcfError):
            acf_gen.build_acf("1", "x", "x", [])

    def test_reject_multilevel_installdir(self):
        depots = [{"depot_id": "1", "gid": "2", "size": 3}]
        with self.assertRaises(acf_gen.AcfError):
            acf_gen.build_acf("1", "x", "../etc", depots)

    def test_validate_detects_gid_mismatch(self):
        depots = [{"depot_id": "1", "gid": "2", "size": 3}]
        with tempfile.TemporaryDirectory() as td:
            path = acf_gen.write_acf(Path(td), "1", "x", "x", depots)
            ok, errors = acf_gen.validate_acf(
                path, "1", [{"depot_id": "1", "gid": "999", "size": 3}])
            self.assertFalse(ok)
            self.assertTrue(any("manifest" in e for e in errors))

    def test_custom_buildid(self):
        depots = [{"depot_id": "1", "gid": "2", "size": 3}]
        text = acf_gen.build_acf("1", "x", "x", depots, buildid="10180494")
        self.assertIn('"buildid"\t\t"10180494"', text)
        self.assertIn('"TargetBuildID"\t\t"10180494"', text)

    def test_validate_accepts_real_buildid(self):
        depots = [{"depot_id": "1", "gid": "2", "size": 3}]
        with tempfile.TemporaryDirectory() as td:
            path = acf_gen.write_acf(Path(td), "1", "x", "x", depots,
                                     buildid="1954704")
            ok, errors = acf_gen.validate_acf(path, "1", depots)
            self.assertTrue(ok, errors)


class ManifestTest(unittest.TestCase):
    def _write(self, td, blob, name="504231_708531128774243067.manifest"):
        path = Path(td) / name
        path.write_bytes(blob)
        return path

    def test_read_meta_zip_wrapped(self):
        blob = _make_manifest_blob(504231, 708531128774243067, 1164449173)
        with tempfile.TemporaryDirectory() as td:
            path = self._write(td, blob)
            meta = manifest.read_meta(path)
            self.assertEqual(meta[manifest.META_DEPOT_ID], 504231)
            self.assertEqual(meta[manifest.META_GID], 708531128774243067)
            self.assertEqual(meta[manifest.META_CB_DISK_ORIGINAL], 1164449173)

    def test_read_meta_raw_container(self):
        blob = _make_manifest_blob(1794681, 4460541452647837941,
                                   1185884845, wrap_zip=False)
        with tempfile.TemporaryDirectory() as td:
            path = self._write(td, blob, "1794681_4460541452647837941.manifest")
            meta, mappings = manifest.load(path)
            self.assertEqual(meta[manifest.META_CB_DISK_ORIGINAL], 1185884845)
            self.assertEqual(len(mappings), 1)
            self.assertEqual(mappings[0]["filename"], "Game.exe")
            self.assertEqual(mappings[0]["size"], 1024)
            self.assertEqual(mappings[0]["chunks"][0]["sha"],
                             bytes(range(20)).hex())

    def test_bad_magic_raises(self):
        with tempfile.TemporaryDirectory() as td:
            path = self._write(td, b"not a manifest")
            with self.assertRaises(ValueError):
                manifest.read_meta(path)

    def test_validate_full_container(self):
        blob = _make_manifest_full(504231, 708531128774243067, 1164449173)
        with tempfile.TemporaryDirectory() as td:
            path = self._write(td, blob)
            meta, mappings = manifest.validate(path)
            self.assertEqual(meta[manifest.META_CB_DISK_ORIGINAL], 1164449173)
            self.assertEqual(
                manifest.verify_identity(meta, 504231, 708531128774243067), [])
            self.assertEqual(len(mappings), 1)

    def test_validate_rejects_missing_signature(self):
        # 只含 payload+metadata、缺 signature/end 的容器必须被拒绝
        blob = _make_manifest_blob(504231, 708531128774243067, 1164449173)
        with tempfile.TemporaryDirectory() as td:
            path = self._write(td, blob)
            with self.assertRaises(ValueError):
                manifest.validate(path)

    def test_verify_identity_mismatch(self):
        meta = {manifest.META_DEPOT_ID: 1, manifest.META_GID: 2}
        self.assertTrue(manifest.verify_identity(meta, 1, 999))
        self.assertEqual(manifest.verify_identity(meta, 1, 2), [])


class LibrariesTest(unittest.TestCase):
    def _setup(self, td, second_exists=True):
        steam = Path(td) / "steam"
        steam.mkdir()
        sd = Path(td) / "sd"
        if second_exists:
            sd.mkdir()
        (steam / "config").mkdir()
        data = {"libraryfolders": {
            "0": {"path": str(steam), "apps": {"228980": "1"}},
            "1": {"path": str(sd), "apps": {"504230": "1"}},
            "contentstatsid": "123",
        }}
        vdf.save(steam / "config" / "libraryfolders.vdf", data,
                 verify=lambda _d: True)
        return steam, sd

    def test_list_skips_special_key(self):
        with tempfile.TemporaryDirectory() as td:
            steam, sd = self._setup(td)
            libs = libraries.list_libraries(steam)
            self.assertEqual([lib.index for lib in libs], ["0", "1"])
            self.assertTrue(all(lib.exists for lib in libs))
            self.assertEqual(libs[1].apps, {"504230": "1"})

    def test_missing_library_marked_not_exists(self):
        with tempfile.TemporaryDirectory() as td:
            steam, _sd = self._setup(td, second_exists=False)
            libs = libraries.list_libraries(steam)
            by_index = {lib.index: lib for lib in libs}
            self.assertFalse(by_index["1"].exists)

    def test_find_app_libraries_accepts_size_value(self):
        """Steam 会把 apps 的值改写为大小字符串，此时仍应判定为已登记。"""
        with tempfile.TemporaryDirectory() as td:
            steam, _sd = self._setup(td)
            lf = steam / "config" / "libraryfolders.vdf"
            data = vdf.load(lf)
            data["libraryfolders"]["0"]["apps"]["1145360"] = "11899644249"
            vdf.save(lf, data, verify=lambda _d: True)
            libs = libraries.list_libraries(steam)
            self.assertEqual(
                libraries.find_app_libraries(libs, "1145360"), ["0"])
            # 已登记（即使值是大小字符串）时 ensure 不应改写文件
            changed, key = libraries.ensure_app_in_library(
                steam, "1145360", lib_index="0")
            self.assertFalse(changed)
            self.assertEqual(key, "0")

    def test_steamapps_copy_written_and_removed_too(self):
        """steamapps/ 与 config/ 两处都有文件时，写入与删除都要同步两份。"""
        with tempfile.TemporaryDirectory() as td:
            steam, sd = self._setup(td)
            cfg_lf = steam / "config" / "libraryfolders.vdf"
            app_lf = steam / "steamapps" / "libraryfolders.vdf"
            app_lf.parent.mkdir(parents=True, exist_ok=True)
            data = vdf.load(cfg_lf)
            # 模拟 Steam 写的大小字符串
            data["libraryfolders"]["0"]["apps"] = {"1145360": "11899644249"}
            vdf.save(app_lf, data, verify=lambda _d: True)

            hits = libraries.find_app_libraries_in_files(steam, "1145360")
            self.assertTrue(any(p == app_lf for _idx, p in hits), hits)

            changed, _key = libraries.ensure_app_in_library(
                steam, "1794680", lib_index="0", lib_path=steam)
            self.assertTrue(changed)
            for path in (cfg_lf, app_lf):
                parsed = vdf.load(path)
                apps = parsed["libraryfolders"]["0"]["apps"]
                self.assertIn("1794680", apps, path)

            self.assertTrue(libraries.remove_app_from_library(steam, "1794680"))
            for path in (cfg_lf, app_lf):
                parsed = vdf.load(path)
                apps = parsed["libraryfolders"]["0"]["apps"]
                self.assertNotIn("1794680", apps, path)
            # steamapps 那份里 Steam 写的大小字符串条目不受影响
            self.assertIn(
                "1145360",
                vdf.load(app_lf)["libraryfolders"]["0"]["apps"])

    def test_ensure_then_remove_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            steam, sd = self._setup(td)
            lf = steam / "config" / "libraryfolders.vdf"

            changed, key = libraries.ensure_app_in_library(
                steam, "1794680", lib_index="1", lib_path=sd)
            self.assertTrue(changed)
            self.assertEqual(key, "1")
            self.assertTrue((lf.with_name(lf.name + ".bak")).is_file())

            libs = libraries.list_libraries(steam)
            self.assertEqual(libs[1].apps.get("1794680"), "1")

            # 幂等
            changed2, _key = libraries.ensure_app_in_library(
                steam, "1794680", lib_index="1", lib_path=sd)
            self.assertFalse(changed2)

            removed = libraries.remove_app_from_library(
                steam, "1794680", lib_index="1", lib_path=sd)
            self.assertTrue(removed)
            libs2 = libraries.list_libraries(steam)
            self.assertNotIn("1794680", libs2[1].apps)
            # 其他 appid 未受影响
            self.assertEqual(libs2[1].apps.get("504230"), "1")

            # 幂等
            self.assertFalse(libraries.remove_app_from_library(
                steam, "1794680", lib_index="1", lib_path=sd))

    def test_old_format_upgraded(self):
        with tempfile.TemporaryDirectory() as td:
            steam = Path(td) / "steam"
            steam.mkdir()
            sd = Path(td) / "sd"
            sd.mkdir()
            (steam / "config").mkdir()
            lf = steam / "config" / "libraryfolders.vdf"
            vdf.save(lf, {"libraryfolders": {
                "TimeNextStatsReport": "1",
                "1": str(sd),
            }}, verify=lambda _d: True)

            libs = libraries.list_libraries(steam)
            self.assertEqual(len(libs), 1)
            self.assertEqual(libs[0].index, "1")
            self.assertEqual(libs[0].path, sd)

            changed, key = libraries.ensure_app_in_library(
                steam, "1794680", lib_index="1")
            self.assertTrue(changed)
            self.assertEqual(key, "1")

            parsed = vdf.load(lf)
            self.assertIsInstance(parsed["libraryfolders"]["1"], dict)
            self.assertEqual(
                parsed["libraryfolders"]["1"]["apps"]["1794680"], "1")

    def test_pick_library_rules(self):
        with tempfile.TemporaryDirectory() as td:
            steam, _sd = self._setup(td)
            libs = libraries.list_libraries(steam)

            chosen, warns = libraries.pick_library(libs)
            self.assertEqual(chosen.index, "0")
            self.assertEqual(warns, [])

            chosen, _w = libraries.pick_library(libs, wanted_index="1")
            self.assertEqual(chosen.index, "1")

            chosen, warns = libraries.pick_library(libs, wanted_index="9")
            self.assertEqual(chosen.index, "0")
            self.assertTrue(warns)

    def test_no_usable_library_raises(self):
        with tempfile.TemporaryDirectory() as td:
            steam = Path(td) / "steam"
            steam.mkdir()
            (steam / "config").mkdir()
            lf = steam / "config" / "libraryfolders.vdf"
            vdf.save(lf, {"libraryfolders": {
                "0": {"path": str(Path(td) / "gone"), "apps": {}},
            }}, verify=lambda _d: True)
            libs = libraries.list_libraries(steam)
            with self.assertRaises(libraries.LibrariesError):
                libraries.pick_library(libs)


class SlsConfigTest(unittest.TestCase):
    def _setup(self, td, text):
        sls = Path(td) / "SLSsteam"
        sls.mkdir()
        path = sls / "config.yaml"
        path.write_text(text, encoding="utf-8")
        return sls, path

    # AdditionalApps 已由 slssteam 的 auto-apps.lua 接管，本工具不再读写该块

    def test_add_manifest_ids_and_idempotent(self):
        text = "AppIds:\n- 228980\n\nManifestIds:\n"
        with tempfile.TemporaryDirectory() as td:
            sls, _path = self._setup(td, text)
            changed, written = sls_config.add_manifest_ids(
                sls, {"646571": "9072802409324604124"})
            self.assertTrue(changed)
            self.assertEqual(written, ["646571"])
            self.assertEqual(
                sls_config.list_manifest_ids(sls),
                {"646571": "9072802409324604124"})

            changed2, written2 = sls_config.add_manifest_ids(
                sls, {"646571": "9072802409324604124"})
            self.assertFalse(changed2)
            self.assertEqual(written2, [])

    def test_manifest_ids_updates_value(self):
        text = "ManifestIds:\n  646571: 111\n"
        with tempfile.TemporaryDirectory() as td:
            sls, _path = self._setup(td, text)
            changed, written = sls_config.add_manifest_ids(
                sls, {"646571": "222", "646574": "333"})
            self.assertTrue(changed)
            self.assertIn("646571", written)
            self.assertIn("646574", written)
            ids = sls_config.list_manifest_ids(sls)
            self.assertEqual(ids["646571"], "222")
            self.assertEqual(ids["646574"], "333")

    def test_remove_manifest_ids(self):
        text = "ManifestIds:\n  646571: 111\n  646574: 222\n"
        with tempfile.TemporaryDirectory() as td:
            sls, path = self._setup(td, text)
            self.assertTrue(sls_config.remove_manifest_ids(sls, ["646571"]))
            self.assertEqual(sls_config.list_manifest_ids(sls),
                             {"646574": "222"})
            self.assertTrue(sls_config.remove_manifest_ids(sls, ["646574"]))
            self.assertNotIn("ManifestIds", path.read_text(encoding="utf-8"))

    def test_add_app_tokens_and_idempotent(self):
        """默认模板里 AppTokens: 是空块；写入后回读校验且幂等。"""
        text = (
            "Plugins: yes\n\nAppTokens:\n\n#Legacy CD keys\nCDKeys:\n\n"
            "ManifestIds:\n  646571: 111\n"
        )
        with tempfile.TemporaryDirectory() as td:
            sls, path = self._setup(td, text)
            changed, written = sls_config.add_app_tokens(
                sls, {"2786680": "16612582771884404058"})
            self.assertTrue(changed)
            self.assertEqual(written, ["2786680"])
            self.assertEqual(
                sls_config.list_app_tokens(sls),
                {"2786680": "16612582771884404058"})
            # 不破坏其他块
            self.assertEqual(sls_config.list_manifest_ids(sls),
                             {"646571": "111"})
            self.assertIn("#Legacy CD keys", path.read_text(encoding="utf-8"))
            changed2, written2 = sls_config.add_app_tokens(
                sls, {"2786680": "16612582771884404058"})
            self.assertFalse(changed2)
            self.assertEqual(written2, [])

    def test_app_tokens_update_and_remove(self):
        text = "AppTokens:\n  2786680: 111\n  2786681: 222\n"
        with tempfile.TemporaryDirectory() as td:
            sls, path = self._setup(td, text)
            changed, written = sls_config.add_app_tokens(
                sls, {"2786680": "333", "2786682": "444"})
            self.assertTrue(changed)
            self.assertEqual(set(written), {"2786680", "2786682"})
            self.assertEqual(sls_config.list_app_tokens(sls), {
                "2786680": "333", "2786681": "222", "2786682": "444"})
            self.assertTrue(sls_config.remove_app_tokens(sls, ["2786680"]))
            self.assertEqual(sls_config.list_app_tokens(sls), {
                "2786681": "222", "2786682": "444"})
            self.assertTrue(sls_config.remove_app_tokens(
                sls, ["2786681", "2786682"]))
            self.assertEqual(sls_config.list_app_tokens(sls), {})
            self.assertNotIn("AppTokens", path.read_text(encoding="utf-8"))

    def test_add_app_tokens_when_header_missing(self):
        text = "Plugins: yes\n"
        with tempfile.TemporaryDirectory() as td:
            sls, _path = self._setup(td, text)
            changed, written = sls_config.add_app_tokens(
                sls, {"2786680": "16612582771884404058"})
            self.assertTrue(changed)
            self.assertEqual(written, ["2786680"])
            self.assertEqual(sls_config.list_app_tokens(sls),
                             {"2786680": "16612582771884404058"})


class StatsSchemaTest(unittest.TestCase):
    def test_build_minimal_schema_bytes(self):
        """与设备上实测可用的二进制 KV schema 逐字节一致。"""
        got = stats_schema.build_minimal_schema(
            "2786680", "Ladies School Prince")
        self.assertEqual(
            got.hex(),
            "00323738363638300000737461747300080276657273696f6e0005000000"
            "0167616d656e616d65004c6164696573205363686f6f6c205072696e6365"
            "000808")

    def test_ensure_minimal_schema_creates_and_keeps_existing(self):
        with tempfile.TemporaryDirectory() as td:
            steam = Path(td) / "Steam"
            info = stats_schema.ensure_minimal_schema(steam, "2786680", "Game")
            path = steam / "appcache" / "stats" / \
                "UserGameStatsSchema_2786680.bin"
            self.assertTrue(info["created"])
            self.assertEqual(info["path"], str(path))
            self.assertTrue(path.is_file())
            # 已存在（真实 schema）时绝不覆盖
            path.write_bytes(b"REAL-SCHEMA")
            info2 = stats_schema.ensure_minimal_schema(steam, "2786680", "Game")
            self.assertFalse(info2["created"])
            self.assertEqual(path.read_bytes(), b"REAL-SCHEMA")


class InstallerTest(unittest.TestCase):
    GID = "4460541452647837941"

    def _build(self, td, shared=None):
        root = Path(td)
        steam = root / "steam"
        (steam / "config").mkdir(parents=True)
        (steam / "steamapps" / "common").mkdir(parents=True)
        (steam / "depotcache").mkdir()

        sls = root / "sls"
        sls.mkdir()
        (sls / "config.yaml").write_text(
            "AppIds:\n- 228980\n\nPlugins: yes\nAdditionalApps:\n",
            encoding="utf-8")

        vdf.save(steam / "config" / "libraryfolders.vdf",
                 {"libraryfolders": {"0": {"path": str(steam), "apps": {}}}},
                 verify=lambda _d: True)
        (steam / "config" / "config.vdf").write_text(
            '"InstallConfigStore"\n{\n\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n'
            '\t\t\t"Steam"\n\t\t\t{\n\t\t\t\t"depots"\n\t\t\t\t{\n\t\t\t\t}\n'
            "\t\t\t}\n\t\t}\n\t}\n}\n", encoding="utf-8")

        stage = root / "stage"
        stage.mkdir()
        (stage / ("1794681_%s.manifest" % self.GID)).write_bytes(b"MF")

        out = root / "out"
        (out / "VampireSurvivors_Data").mkdir(parents=True)
        (out / "VampireSurvivors.exe").write_bytes(b"x" * 1024)
        (out / "VampireSurvivors_Data" / "data.bin").write_bytes(b"y" * 2048)

        depots = {"1794681": {
            "gid": self.GID, "os": "windows,linux", "key": "00" * 32,
            "size": 123, "size_on_disk": 3072,
            "manifest": "1794681_%s.manifest" % self.GID,
        }}
        meta = {"appid": "1794680", "name": "Vampire Survivors",
                "installdir": "Vampire Survivors", "buildid": "",
                "depots": depots, "shared": shared or {}}
        (stage / "depots.json").write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        return root, steam, sls, stage, out

    def _install(self, root, stage, out, dry_run, force=False):
        return installer.install(
            stage / "depots.json", out, steam_root=root / "steam",
            sls_dir=root / "sls", dry_run=dry_run, force=force)

    def test_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            root, steam, _sls, stage, out = self._build(td)
            report = self._install(root, stage, out, dry_run=True)
            self.assertFalse(report.applied)
            self.assertEqual(report.plan.size_on_disk, 3072)
            self.assertFalse((steam / "steamapps" / "common"
                              / "Vampire Survivors").exists())
            self.assertFalse(
                (steam / "steamapps" / "appmanifest_1794680.acf").exists())

    def test_apply_full_flow(self):
        with tempfile.TemporaryDirectory() as td:
            root, steam, sls, stage, out = self._build(td)
            report = self._install(root, stage, out, dry_run=False)

            target = steam / "steamapps" / "common" / "Vampire Survivors"
            self.assertTrue((target / "VampireSurvivors.exe").is_file())
            self.assertTrue(
                (target / "VampireSurvivors_Data" / "data.bin").is_file())

            acf = steam / "steamapps" / "appmanifest_1794680.acf"
            ok, errors = acf_gen.validate_acf(
                acf, "1794680", report.plan.depots, {})
            self.assertTrue(ok, errors)

            # AdditionalApps 由 auto-apps.lua 自动注入，installer 不应再写它
            libs = libraries.list_libraries(steam)
            self.assertEqual(libs[0].apps.get("1794680"), "1")
            self.assertTrue(
                (steam / "depotcache" / ("1794681_%s.manifest" % self.GID))
                .is_file())
            self.assertEqual(report.final_bytes, 3072)
            self.assertEqual(report.warnings, [])

            # ManifestIds 应已写入（锁定 gid，阻止 Steam 更新）
            self.assertEqual(
                sls_config.list_manifest_ids(sls).get("1794681"),
                self.GID)

            # depot key 应已写入 config.vdf
            config_text = (steam / "config" / "config.vdf").read_text(
                encoding="utf-8")
            self.assertIn('"1794681"', config_text)
            self.assertIn('"DecryptionKey"', config_text)
            self.assertIn("00" * 32, config_text)

    def test_stray_out_files_are_skipped_and_ignored(self):
        """out 里有不属于本 manifest 的残留（上次失败安装）：不复制、不放大 ACF。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            steam = root / "steam"
            (steam / "config").mkdir(parents=True)
            (steam / "steamapps" / "common").mkdir(parents=True)
            (steam / "depotcache").mkdir()
            vdf.save(steam / "config" / "libraryfolders.vdf",
                     {"libraryfolders": {"0": {"path": str(steam), "apps": {}}}},
                     verify=lambda _d: True)
            sls = root / "sls"
            sls.mkdir()
            (sls / "config.yaml").write_text(
                "AppIds:\n- 228980\n\nManifestIds:\n", encoding="utf-8")
            stage = root / "work" / "stage"
            stage.mkdir(parents=True)
            out = root / "work" / "out"
            out.mkdir()
            gid = "123456789012345678"
            plain = b"G" * 1024
            mf = stage / ("504231_%s.manifest" % gid)
            mf.write_bytes(_make_manifest_one_chunk(
                504231, int(gid), "Game.exe", plain))
            (stage / "depots.json").write_text(json.dumps({
                "appid": "999999", "name": "Diag", "installdir": "DiagGame",
                "buildid": "1",
                "depots": {"504231": {"gid": gid, "manifest": mf.name,
                                      "size_on_disk": len(plain), "key": ""}},
                "shared": {},
            }, ensure_ascii=False), encoding="utf-8")
            (out / "Game.exe").write_bytes(plain)
            (out / "StrayHades").mkdir()
            (out / "StrayHades" / "big.bin").write_bytes(b"H" * 5000)

            report = installer.install(
                stage / "depots.json", out, steam_root=steam, sls_dir=sls,
                manifests_dir=stage, force=True, dry_run=False)
            target = steam / "steamapps" / "common" / "DiagGame"
            self.assertTrue((target / "Game.exe").is_file())
            self.assertFalse((target / "StrayHades").exists())
            acf = steam / "steamapps" / "appmanifest_999999.acf"
            state = vdf.load(acf)["AppState"]
            self.assertEqual(state["SizeOnDisk"], str(len(plain)))
            self.assertEqual(report.final_bytes, len(plain))
            self.assertTrue(
                any("远大于" in w for w in report.plan.warnings),
                report.plan.warnings)
            self.assertTrue(
                any("不属于本安装清单" in w for w in report.warnings),
                report.warnings)

    def test_apply_with_shared_depots(self):
        with tempfile.TemporaryDirectory() as td:
            root, steam, _sls, stage, out = self._build(
                td, shared={"228983": "228980"})
            report = self._install(root, stage, out, dry_run=False)
            acf = steam / "steamapps" / "appmanifest_1794680.acf"
            ok, errors = acf_gen.validate_acf(
                acf, "1794680", report.plan.depots, {"228983": "228980"})
            self.assertTrue(ok, errors)

    def test_apply_writes_app_tokens_and_minimal_stats_schema(self):
        """public_only 安装：tokens 写 SLS AppTokens，缺 schema 时补最小 schema。"""
        with tempfile.TemporaryDirectory() as td:
            root, steam, sls, stage, out = self._build(td)
            meta = json.loads((stage / "depots.json").read_text(encoding="utf-8"))
            meta["tokens"] = {"1794680": "16612582771884404058"}
            meta["needs_stats_schema"] = True
            (stage / "depots.json").write_text(
                json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            # 默认模板里的空 AppTokens 块
            cfg = sls / "config.yaml"
            cfg.write_text(cfg.read_text(encoding="utf-8") + "\nAppTokens:\n",
                           encoding="utf-8")
            report = self._install(root, stage, out, dry_run=False)
            self.assertEqual(report.app_tokens_written, ["1794680"])
            self.assertEqual(sls_config.list_app_tokens(sls),
                             {"1794680": "16612582771884404058"})
            schema = (steam / "appcache" / "stats"
                      / "UserGameStatsSchema_1794680.bin")
            self.assertTrue(schema.is_file())
            self.assertEqual(report.stats_schema_path, str(schema))
            self.assertIn(b"stats", schema.read_bytes())

    def test_normal_game_does_not_create_stats_schema(self):
        """普通游戏（needs_stats_schema=False）不写空 schema，避免影响成就。"""
        with tempfile.TemporaryDirectory() as td:
            root, steam, sls, stage, out = self._build(td)
            report = self._install(root, stage, out, dry_run=False)
            self.assertIsNone(report.stats_schema_path)
            self.assertFalse((steam / "appcache" / "stats").exists())
            self.assertEqual(sls_config.list_app_tokens(sls), {})
            self.assertNotIn("AppTokens", (sls / "config.yaml").read_text(
                encoding="utf-8"))

    def test_non_empty_target_requires_force(self):
        with tempfile.TemporaryDirectory() as td:
            root, steam, _sls, stage, out = self._build(td)
            target = steam / "steamapps" / "common" / "Vampire Survivors"
            target.mkdir(parents=True)
            (target / "old.txt").write_text("x", encoding="utf-8")
            with self.assertRaises(installer.InstallerError):
                self._install(root, stage, out, dry_run=True, force=False)
            # force=True 时规划可通过
            report = self._install(root, stage, out, dry_run=True, force=True)
            self.assertTrue(any("非空" in w for w in report.plan.warnings))

    def test_missing_installdir_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root, _steam, _sls, stage, out = self._build(td)
            meta = json.loads((stage / "depots.json").read_text(encoding="utf-8"))
            meta["installdir"] = ""
            (stage / "depots.json").write_text(
                json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(installer.InstallerError):
                self._install(root, stage, out, dry_run=True)


class UninstallTest(unittest.TestCase):
    GID = "4460541452647837941"

    def _build(self, td):
        root = Path(td)
        steam = root / "steam"
        (steam / "config").mkdir(parents=True)
        (steam / "steamapps" / "common").mkdir(parents=True)
        (steam / "depotcache").mkdir()

        sls = root / "sls"
        sls.mkdir()
        (sls / "config.yaml").write_text(
            "AppIds:\n- 228980\n\nPlugins: yes\nAdditionalApps:\n",
            encoding="utf-8")

        vdf.save(steam / "config" / "libraryfolders.vdf",
                 {"libraryfolders": {"0": {"path": str(steam), "apps": {}}}},
                 verify=lambda _d: True)

        stage = root / "stage"
        stage.mkdir()
        (stage / ("1794681_%s.manifest" % self.GID)).write_bytes(b"MF")

        out = root / "out"
        (out / "Data").mkdir(parents=True)
        (out / "Game.exe").write_bytes(b"x" * 1024)
        (out / "Data" / "a.bin").write_bytes(b"y" * 2048)

        depots = {"1794681": {
            "gid": self.GID, "size": 123, "size_on_disk": 3072,
            "manifest": "1794681_%s.manifest" % self.GID,
        }}
        meta = {"appid": "1794680", "name": "Vampire Survivors",
                "installdir": "Vampire Survivors", "buildid": "",
                "depots": depots, "shared": {}}
        (stage / "depots.json").write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        return root, steam, sls, stage, out

    def _install(self, root, stage, out):
        return installer.install(
            stage / "depots.json", out, steam_root=root / "steam",
            sls_dir=root / "sls", dry_run=False)

    def test_list_installed_after_install(self):
        with tempfile.TemporaryDirectory() as td:
            root, steam, sls, stage, out = self._build(td)
            self._install(root, stage, out)
            items = library.list_installed(steam, sls)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["appid"], "1794680")
            self.assertEqual(items[0]["name"], "Vampire Survivors")
            self.assertEqual(items[0]["library_index"], "0")
            self.assertTrue(items[0]["files_present"])
            self.assertIn("1794681", items[0]["depots"])

    def test_size_on_disk_falls_back_to_depot_sum(self):
        """Steam 把 SizeOnDisk 清零时，用 InstalledDepots 的 size 之和兜底。"""
        with tempfile.TemporaryDirectory() as td:
            root, steam, sls, stage, out = self._build(td)
            self._install(root, stage, out)
            acf = steam / "steamapps" / "appmanifest_1794680.acf"
            lines = []
            for line in acf.read_text(encoding="utf-8").split("\n"):
                if '"SizeOnDisk"' in line:
                    line = '\t"SizeOnDisk"\t\t"0"'
                lines.append(line)
            acf.write_text("\n".join(lines), encoding="utf-8")

            info = library.describe("1794680", steam)
            self.assertEqual(info["size_from_depots"], 3072)
            self.assertEqual(info["size_on_disk"], 3072)

    def test_describe_missing_acf(self):
        with tempfile.TemporaryDirectory() as td:
            root, steam, sls, _stage, _out = self._build(td)
            info = library.describe("999999", steam)
            self.assertIsNone(info["acf_path"])
            self.assertEqual(info["appid"], "999999")

    def test_uninstall_dry_run_no_change(self):
        with tempfile.TemporaryDirectory() as td:
            root, steam, sls, stage, out = self._build(td)
            self._install(root, stage, out)
            report = uninstaller.uninstall(
                "1794680", steam_root=steam, sls_dir=sls, dry_run=True)
            self.assertTrue(report.removed_acfs)
            self.assertTrue(
                (steam / "steamapps" / "appmanifest_1794680.acf").is_file())
            self.assertEqual(
                libraries.find_app_libraries(
                    libraries.list_libraries(steam), "1794680"), ["0"])

    def test_uninstall_removes_acf_and_keeps_files(self):
        with tempfile.TemporaryDirectory() as td:
            root, steam, sls, stage, out = self._build(td)
            self._install(root, stage, out)
            target = steam / "steamapps" / "common" / "Vampire Survivors"
            acf = steam / "steamapps" / "appmanifest_1794680.acf"

            report = uninstaller.uninstall(
                "1794680", steam_root=steam, sls_dir=sls, dry_run=False)
            self.assertTrue(report.removed_acfs)
            self.assertEqual(report.removed_from_libs, ["0"])
            self.assertNotIn("1794681", sls_config.list_manifest_ids(sls))
            self.assertEqual(
                libraries.find_app_libraries(
                    libraries.list_libraries(steam), "1794680"), [])

            # 游戏文件必须保留；ACF 必须删除（否则 auto-apps 重启后重新解锁）
            self.assertTrue((target / "Game.exe").is_file())
            self.assertFalse(acf.exists())
            # 非空目录 -> 只记录残留
            self.assertIn(str(target), report.residual_paths)
            self.assertIsNone(report.removed_dir)

    def test_uninstall_removes_empty_dir(self):
        with tempfile.TemporaryDirectory() as td:
            root, steam, sls, stage, out = self._build(td)
            self._install(root, stage, out)
            target = steam / "steamapps" / "common" / "Vampire Survivors"
            # 清空目录（模拟用户已在 Steam 中卸载文件）
            for p in sorted(target.rglob("*"), reverse=True):
                if p.is_file():
                    p.unlink()
                else:
                    p.rmdir()

            report = uninstaller.uninstall(
                "1794680", steam_root=steam, sls_dir=sls, dry_run=False)
            self.assertEqual(report.removed_dir, str(target))
            self.assertFalse(target.exists())
            # ACF 也必须删除（否则 auto-apps 重启后会重新解锁）
            self.assertFalse(
                (steam / "steamapps" / "appmanifest_1794680.acf").exists())


class DeepCleanTest(unittest.TestCase):
    """彻底清理：三处 depotcache / 游戏文件 / ACF* / 前缀 / SLS / 库登记。"""

    APPID = "646570"
    OTHER = "1794680"
    DEPOT64 = "646571"
    DEPOT32 = "646574"
    GID64 = "9072802409324604124"
    GID32 = "6089130681980710352"

    def _build(self, td):
        root = Path(td)
        steam = root / "steam"
        game = steam / "steamapps" / "common" / "SlayTheSpire"
        game.mkdir(parents=True)
        (game / "desktop-1.0.jar").write_bytes(b"jar")

        # 三处 depotcache：实测互相独立，必须全清
        self.depot_dirs = [
            steam / "depotcache",
            steam / "config" / "depotcache",
            steam / "steamapps" / "depotcache",
        ]
        for folder in self.depot_dirs:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / ("%s_%s.manifest" % (self.DEPOT64, self.GID64))
             ).write_bytes(b"m64")
            (folder / ("%s_%s.manifest" % (self.DEPOT32, self.GID32))
             ).write_bytes(b"m32")
            # 另一个游戏的 manifest，清理时必须保留
            (folder / "1794681_4460541452647837941.manifest"
             ).write_bytes(b"other")

        (steam / "appcache" / "librarycache" / self.APPID).mkdir(parents=True)
        (steam / "steamapps" / "compatdata" / self.APPID).mkdir(parents=True)
        (steam / "steamapps" / "shadercache" / self.APPID).mkdir(parents=True)
        (steam / "steamapps" / "downloading" / self.APPID).mkdir(parents=True)
        other_game = steam / "steamapps" / "common" / "Vampire Survivors"
        other_game.mkdir(parents=True)
        (other_game / "VampireSurvivors.exe").write_bytes(b"exe")

        acf_gen.write_acf(
            steam / "steamapps", self.APPID, "Slay the Spire",
            "SlayTheSpire",
            [{"depot_id": self.DEPOT64, "gid": self.GID64, "size": 123}])
        acf = steam / "steamapps" / ("appmanifest_%s.acf" % self.APPID)
        (Path(str(acf) + ".bak")).write_bytes(b"bak")
        (Path(str(acf) + ".bak2")).write_bytes(b"bak2")

        sls = root / "sls"
        sls.mkdir()
        (sls / "config.yaml").write_text(
            "AppIds:\n- 228980\n\nPlugins: yes\nAdditionalApps:\n\n"
            "AppTokens:\n  {}: 111\n  {}: 222\n\n"
            "ManifestIds:\n  {}: {}\n".format(
                self.APPID, self.OTHER, self.DEPOT64, self.GID64),
            encoding="utf-8")

        vdf.save(
            steam / "config" / "libraryfolders.vdf",
            {"libraryfolders": {"0": {
                "path": str(steam),
                "apps": {self.APPID: "1", self.OTHER: "1"}}}},
            verify=lambda _d: True)

        work = root / "work"
        stage = work / self.APPID / "stage"
        stage.mkdir(parents=True)
        (stage / "depots.json").write_text(json.dumps({
            "appid": self.APPID, "name": "Slay the Spire",
            "installdir": "SlayTheSpire",
            "depots": {self.DEPOT64: {"gid": self.GID64},
                       self.DEPOT32: {"gid": self.GID32}},
            "shared": {}}, ensure_ascii=False), encoding="utf-8")
        (work / self.APPID / "out").mkdir()
        (work / self.APPID / "out" / "x.bin").write_bytes(b"out")
        return root, steam, sls, work

    def _clean(self, steam, sls, work, dry_run, **kwargs):
        return deep_clean.clean_one(
            self.APPID, steam_root=steam, sls_dir=sls, work_dir=work,
            dry_run=dry_run, **kwargs)

    def test_dry_run_changes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            _root, steam, sls, work = self._build(td)
            report = self._clean(steam, sls, work, dry_run=True)
            self.assertFalse(report.applied)
            self.assertTrue(report.changed)
            self.assertIn(self.DEPOT64, report.depots)
            self.assertIn(self.DEPOT32, report.depots)  # work 回补了 32 位
            self.assertTrue(
                (steam / "steamapps" / "common" / "SlayTheSpire").is_dir())
            self.assertTrue(
                (steam / "steamapps"
                 / ("appmanifest_%s.acf" % self.APPID)).is_file())
            self.assertIn(self.DEPOT64, sls_config.list_manifest_ids(sls))

    def test_clean_removes_all_traces(self):
        with tempfile.TemporaryDirectory() as td:
            _root, steam, sls, work = self._build(td)
            report = self._clean(steam, sls, work, dry_run=False)
            self.assertTrue(report.ok, report.failed)

            steamapps = steam / "steamapps"
            self.assertFalse((steamapps / "common" / "SlayTheSpire").exists())
            self.assertFalse(
                (steamapps / ("appmanifest_%s.acf" % self.APPID)).exists())
            self.assertFalse(
                (steamapps / ("appmanifest_%s.acf.bak" % self.APPID)).exists())
            self.assertFalse(
                (steamapps
                 / ("appmanifest_%s.acf.bak2" % self.APPID)).exists())
            self.assertFalse((steamapps / "downloading" / self.APPID).exists())
            # Proton 前缀默认保留（含存档），见 test_compatdata_kept_by_default
            self.assertTrue((steamapps / "compatdata" / self.APPID).is_dir())
            self.assertFalse((steamapps / "shadercache" / self.APPID).exists())
            self.assertFalse(
                (steam / "appcache" / "librarycache" / self.APPID).exists())
            self.assertFalse((work / self.APPID).exists())

            self.assertNotIn(self.DEPOT64, sls_config.list_manifest_ids(sls))
            # AppTokens 只移除本 appid，其他游戏保留
            self.assertEqual(sls_config.list_app_tokens(sls),
                             {self.OTHER: "222"})
            self.assertEqual(libraries.find_app_libraries(
                libraries.list_libraries(steam), self.APPID), [])

    def test_libraryfolders_size_value_entry_removed(self):
        """apps 的值被 Steam 改成大小字符串时，也要能从 libraryfolders.vdf 移除。"""
        with tempfile.TemporaryDirectory() as td:
            _root, steam, sls, work = self._build(td)
            lf = steam / "config" / "libraryfolders.vdf"
            data = vdf.load(lf)
            data["libraryfolders"]["0"]["apps"][self.APPID] = "11899644249"
            vdf.save(lf, data, verify=lambda _d: True)

            plan = self._clean(steam, sls, work, dry_run=True)
            self.assertTrue(plan.vdf_changes, plan.describe())

            self._clean(steam, sls, work, dry_run=False)
            libs = libraries.list_libraries(steam)
            self.assertEqual(
                libraries.find_app_libraries(libs, self.APPID), [])
            # 其他游戏的登记不动
            self.assertEqual(
                libraries.find_app_libraries(libs, self.OTHER), ["0"])

    def test_steamapps_libraryfolders_also_cleaned(self):
        """Steam 实际维护的 steamapps/libraryfolders.vdf 里的幽灵条目也要清掉。"""
        with tempfile.TemporaryDirectory() as td:
            _root, steam, sls, work = self._build(td)
            cfg_lf = steam / "config" / "libraryfolders.vdf"
            app_lf = steam / "steamapps" / "libraryfolders.vdf"
            data = vdf.load(cfg_lf)
            data["libraryfolders"]["0"]["apps"][self.APPID] = "11899644249"
            vdf.save(app_lf, data, verify=lambda _d: True)

            plan = self._clean(steam, sls, work, dry_run=True)
            self.assertTrue(plan.vdf_changes, plan.describe())

            self._clean(steam, sls, work, dry_run=False)
            for path in (cfg_lf, app_lf):
                apps = vdf.load(path)["libraryfolders"]["0"]["apps"]
                self.assertNotIn(self.APPID, apps, path)
                self.assertIn(self.OTHER, apps, path)

    def test_three_depotcache_all_cleared_others_kept(self):
        with tempfile.TemporaryDirectory() as td:
            _root, steam, sls, work = self._build(td)
            self._clean(steam, sls, work, dry_run=False)
            for folder in self.depot_dirs:
                names = sorted(p.name for p in folder.glob("*.manifest"))
                # 本 appid 的两个 depot 都没了，其他游戏的原样保留
                self.assertEqual(
                    names, ["1794681_4460541452647837941.manifest"],
                    "{} 未清理干净".format(folder))

    def test_other_game_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            _root, steam, sls, work = self._build(td)
            self._clean(steam, sls, work, dry_run=False)
            self.assertEqual(libraries.find_app_libraries(
                libraries.list_libraries(steam), self.OTHER), ["0"])
            self.assertTrue(
                (steam / "steamapps" / "common" / "Vampire Survivors"
                 / "VampireSurvivors.exe").is_file())

    def test_collect_depots_falls_back_to_work(self):
        with tempfile.TemporaryDirectory() as td:
            _root, steam, sls, work = self._build(td)
            acf = steam / "steamapps" / ("appmanifest_%s.acf" % self.APPID)
            acf.unlink()
            depots = deep_clean.collect_depots(self.APPID, steam, work)
            self.assertEqual(sorted(depots),
                             sorted([self.DEPOT64, self.DEPOT32]))

    def test_unknown_appid_warns_and_spares_depotcache(self):
        with tempfile.TemporaryDirectory() as td:
            _root, steam, sls, work = self._build(td)
            report = deep_clean.clean_one(
                "999999", steam_root=steam, sls_dir=sls, work_dir=work,
                dry_run=False)
            self.assertEqual(report.depots, [])
            self.assertTrue(report.warnings)
            for folder in self.depot_dirs:
                self.assertEqual(len(list(folder.glob("*.manifest"))), 3)

    def test_compatdata_kept_by_default_and_noted(self):
        """默认保留 Proton 前缀（存档），并在报告里注明保留了什么。"""
        with tempfile.TemporaryDirectory() as td:
            _root, steam, sls, work = self._build(td)
            compat = steam / "steamapps" / "compatdata" / self.APPID

            report = self._clean(steam, sls, work, dry_run=False)
            self.assertTrue(compat.is_dir())
            self.assertTrue(
                any("前缀" in note for note in report.notes), report.notes)

            # 显式要求时才连前缀一起删
            self._clean(steam, sls, work, dry_run=False,
                        remove_compatdata=True)
            self.assertFalse(compat.exists())

    def test_steam_running_warns(self):
        """Steam 在运行时必须提示「先退出再清理」。"""
        with tempfile.TemporaryDirectory() as td:
            _root, steam, sls, work = self._build(td)
            with mock.patch.object(deep_clean, "_steam_pid",
                                   return_value=4321):
                report = self._clean(steam, sls, work, dry_run=True)
            self.assertTrue(
                any("Steam 正在运行" in w for w in report.warnings),
                report.warnings)

    def test_clean_many_isolates_failure(self):
        with tempfile.TemporaryDirectory() as td:
            _root, steam, sls, work = self._build(td)
            reports = deep_clean.clean_many(
                ["abc", self.APPID], steam_root=steam, sls_dir=sls,
                work_dir=work, dry_run=True)
            self.assertEqual(len(reports), 2)
            self.assertTrue(reports[0].failed)
            self.assertFalse(reports[1].failed)
            self.assertEqual(deep_clean.list_targets(steam), [self.APPID])


class AppInfoTest(unittest.TestCase):
    def _fixture(self):
        path = (Path(__file__).resolve().parent.parent
                / "m0" / "m0-646570" / "info.json")
        return json.loads(path.read_text(encoding="utf-8"))["data"]["646570"]

    def test_plan_depots_from_real_fixture(self):
        app = self._fixture()
        plan = appinfo.plan_depots("646570", app)

        # Slay the Spire：只保留 64 位 Windows depot（646571）
        self.assertEqual(set(plan["depots"]), {"646571"})
        self.assertEqual(plan["shared"],
                         {"228983": "228980", "877621": "877620"})
        self.assertNotIn("646572", plan["depots"])
        self.assertNotIn("646573", plan["depots"])
        self.assertNotIn("646574", plan["depots"])  # osarch=32，Steam 不安装
        self.assertEqual(plan["installdir"], app["config"]["installdir"])
        self.assertTrue(plan["installdir"])
        self.assertEqual(plan["buildid"],
                         str(app["depots"]["branches"]["public"]["buildid"]))
        for depot in plan["depots"].values():
            self.assertTrue(depot["gid"].isdigit())
        self.assertEqual(plan["warnings"], [])

    def test_branch_fallback_and_platform_filter(self):
        app = {
            "common": {"name": "X"},
            "config": {"installdir": "X"},
            "depots": {
                "branches": {"public": {"buildid": "1"}},
                "100": {"config": {"oslist": "linux"},
                        "manifests": {"public": {"gid": "11"}}},
                "200": {"config": {"oslist": "windows"},
                        "manifests": {"beta": {"gid": "22"}}},
                "300": {"config": {"oslist": ""},
                        "manifests": {"public": {"gid": "33"}}},
                "400": {"depotfromapp": "9", "config": {"oslist": "windows"},
                        "manifests": {"public": {"gid": "44"}}},
                "notdigit": {"anything": 1},
            },
        }
        plan = appinfo.plan_depots("1", app)
        self.assertEqual(set(plan["depots"]), {"200", "300"})
        self.assertEqual(plan["depots"]["200"]["branch"], "beta")
        self.assertTrue(any("回退" in w for w in plan["warnings"]))
        self.assertEqual(plan["shared"], {"400": "9"})
        self.assertNotIn("notdigit", plan["depots"])

    def test_multi_language_depots_prefer_schinese(self):
        """0.1.51：多语言 depot 只保留偏好语言（简体中文优先，其次英文）。"""
        app = {
            "common": {"name": "X"},
            "config": {"installdir": "X"},
            "depots": {
                "branches": {"public": {"buildid": "1"}},
                "100": {"config": {"oslist": "windows", "language": "english"},
                        "manifests": {"public": {"gid": "11"}}},
                "101": {"config": {"oslist": "windows", "language": "schinese"},
                        "manifests": {"public": {"gid": "12"}}},
                "102": {"config": {"oslist": "windows", "language": "french"},
                        "manifests": {"public": {"gid": "13"}}},
                "103": {"config": {"oslist": "windows"},
                        "manifests": {"public": {"gid": "14"}}},
            },
        }
        plan = appinfo.plan_depots("1", app)
        self.assertEqual(set(plan["depots"]), {"101", "103"})
        self.assertTrue(any("多语言" in w for w in plan["warnings"]))

    def test_multi_language_prefers_tchinese_over_english(self):
        """0.1.51：没有简体时，繁体优先于英文。"""
        app = {
            "common": {"name": "X"},
            "config": {"installdir": "X"},
            "depots": {
                "branches": {"public": {"buildid": "1"}},
                "100": {"config": {"oslist": "windows", "language": "english"},
                        "manifests": {"public": {"gid": "11"}}},
                "101": {"config": {"oslist": "windows", "language": "tchinese"},
                        "manifests": {"public": {"gid": "12"}}},
            },
        }
        plan = appinfo.plan_depots("1", app)
        self.assertEqual(set(plan["depots"]), {"101"})

    def test_multi_language_without_preference_keeps_all(self):
        """有 language 但既非 schinese 也非 english → 不过滤（避免误杀）。"""
        app = {
            "common": {"name": "X"},
            "config": {"installdir": "X"},
            "depots": {
                "branches": {"public": {"buildid": "1"}},
                "100": {"config": {"oslist": "windows", "language": "french"},
                        "manifests": {"public": {"gid": "11"}}},
                "101": {"config": {"oslist": "windows", "language": "german"},
                        "manifests": {"public": {"gid": "12"}}},
            },
        }
        plan = appinfo.plan_depots("1", app)
        self.assertEqual(set(plan["depots"]), {"100", "101"})

    def test_single_language_depot_not_filtered(self):
        app = {
            "common": {"name": "X"},
            "config": {"installdir": "X"},
            "depots": {
                "branches": {"public": {"buildid": "1"}},
                "100": {"config": {"oslist": "windows", "language": "english"},
                        "manifests": {"public": {"gid": "11"}}},
            },
        }
        plan = appinfo.plan_depots("1", app)
        self.assertEqual(set(plan["depots"]), {"100"})

    def test_fetch_info_cached_within_ttl(self):
        """同一 appid 在 TTL 内只请求一次（lua 预览→导入→安装会反复查）。"""
        appinfo.clear_info_cache()
        calls = []
        payload = json.dumps(
            {"data": {"646570": {"common": {"name": "X"}}}}).encode("utf-8")

        def fake_get(url, timeout=None, headers=None):
            calls.append(url)
            return payload

        with mock.patch.object(appinfo.cdn, "get", side_effect=fake_get):
            a1 = appinfo.fetch_info("646570")
            a2 = appinfo.fetch_info("646570")
        self.assertEqual(len(calls), 1)
        self.assertEqual(a1["common"]["name"], "X")
        self.assertIs(a1, a2)
        appinfo.clear_info_cache()


class DepotKeysTest(unittest.TestCase):
    def test_build_and_query(self):
        with tempfile.TemporaryDirectory() as td:
            json_path = Path(td) / "keys.json"
            json_path.write_text(json.dumps({
                "100": {"key": "aa" * 32, "name": "n1", "kind": "depot",
                        "parent_appid": ""},
                "200": {"key": "bb" * 32},
            }), encoding="utf-8")
            db = Path(td) / "keys.db"
            depotkeys.build_db(json_path=json_path, db_path=db)
            self.assertTrue(db.is_file())

            self.assertEqual(depotkeys.get_key("100", db_path=db), "aa" * 32)
            self.assertEqual(depotkeys.get_key("999", db_path=db), "")
            self.assertEqual(
                depotkeys.get_keys(["100", "200", "999"], db_path=db),
                {"100": "aa" * 32, "200": "bb" * 32})

    def test_ensure_db_missing_json_raises(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(FileNotFoundError):
                depotkeys.ensure_db(
                    db_path=Path(td) / "x.db",
                    json_path=Path(td) / "nope.json")

    # ---- 命令行入口（python -m sff_dd.depotkeys）与下载校验 ----

    @staticmethod
    def _sample_json(n=1200):
        data = {}
        for i in range(n):
            data[str(1000 + i)] = {
                "key": "%064x" % (i + 1),
                "name": "depot-%d" % i,
                "kind": "depot",
                "parent_appid": "",
            }
        return data

    def test_validate_provider_data_ok_and_bad(self):
        data = self._sample_json()
        self.assertEqual(depotkeys._validate_provider_data(data), 1200)
        # 顶层不是 dict
        with self.assertRaises(ValueError):
            depotkeys._validate_provider_data([1, 2, 3])
        # 条目过少
        with self.assertRaises(ValueError):
            depotkeys._validate_provider_data({"1": {"key": "aa" * 32}})
        # 样 key 非法（不是 64 位 hex）
        bad = {str(1000 + i): {"key": "zz" * 32} for i in range(1200)}
        with self.assertRaises(ValueError):
            depotkeys._validate_provider_data(bad)

    def test_download_provider_atomic_write(self):
        raw = json.dumps(self._sample_json()).encode("utf-8")

        class _Resp(object):
            def __init__(self, body, headers=None):
                self._body = body
                self._pos = 0
                self.headers = headers if headers is not None else {
                    "Content-Length": str(len(body))}

            def read(self, n=-1):
                if self._pos >= len(self._body):
                    return b""
                if n is None or n < 0:
                    out = self._body[self._pos:]
                    self._pos = len(self._body)
                    return out
                out = self._body[self._pos:self._pos + n]
                self._pos += len(out)
                return out

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with tempfile.TemporaryDirectory() as td:
            jpath = Path(td) / "fallback_depotkeys.json"
            with mock.patch.object(depotkeys, "default_json", return_value=jpath), \
                 mock.patch.object(depotkeys.urllib.request, "urlopen",
                                   return_value=_Resp(raw)):
                res = depotkeys.download_provider(
                    urls=["https://example.invalid/keys.json"], timeout=1)
            self.assertTrue(res["ok"])
            self.assertEqual(res["count"], 1200)
            self.assertEqual(res["url"], "https://example.invalid/keys.json")
            self.assertTrue(jpath.is_file())
            self.assertEqual(jpath.read_bytes(), raw)
            # 原子写：不应残留 .tmp
            self.assertFalse((Path(td) / "fallback_depotkeys.json.tmp").exists())

    def test_download_provider_bad_payload_keeps_old(self):
        class _Resp(object):
            def __init__(self, body):
                self._body = body
                self._pos = 0
                self.headers = {}

            def read(self, n=-1):
                out = self._body[self._pos:]
                self._pos = len(self._body)
                return out

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with tempfile.TemporaryDirectory() as td:
            jpath = Path(td) / "fallback_depotkeys.json"
            jpath.write_text('{"1": {"key": "' + ("aa" * 32) + '"}}', encoding="utf-8")
            before = jpath.read_bytes()
            with mock.patch.object(depotkeys, "default_json", return_value=jpath), \
                 mock.patch.object(depotkeys.urllib.request, "urlopen",
                                   return_value=_Resp(b"[1, 2, 3]")):
                with self.assertRaises(RuntimeError):
                    depotkeys.download_provider(
                        urls=["https://example.invalid/bad.json"], timeout=1)
            self.assertEqual(jpath.read_bytes(), before)

    def test_cli_info_and_build_missing_json(self):
        import io as _io
        with tempfile.TemporaryDirectory() as td:
            jpath = Path(td) / "fallback_depotkeys.json"
            dpath = Path(td) / "depotkeys.db"
            buf = _io.StringIO()
            with mock.patch.object(depotkeys, "default_json", return_value=jpath), \
                 mock.patch.object(depotkeys, "default_db", return_value=dpath), \
                 mock.patch.object(sys, "stdout", buf):
                self.assertEqual(depotkeys.main(["info"]), 0)
            text = buf.getvalue()
            self.assertIn("key 池状态", text)
            self.assertIn("不存在", text)
            # JSON 缺失时 build 返回 2（并提示先 download）
            err = _io.StringIO()
            with mock.patch.object(depotkeys, "default_json", return_value=jpath), \
                 mock.patch.object(depotkeys, "default_db", return_value=dpath), \
                 mock.patch.object(sys, "stderr", err):
                self.assertEqual(depotkeys.main(["build"]), 2)
            self.assertIn("download", err.getvalue())
            # 未知子命令返回 2
            with mock.patch.object(sys, "stderr", _io.StringIO()):
                self.assertEqual(depotkeys.main(["nope"]), 2)

    def test_refresh_pool_progress_and_build(self):
        raw = json.dumps(self._sample_json()).encode("utf-8")

        class _Resp(object):
            def __init__(self, body):
                self._body = body
                self._pos = 0
                self.headers = {"Content-Length": str(len(body))}

            def read(self, n=-1):
                if self._pos >= len(self._body):
                    return b""
                if n is None or n < 0:
                    out = self._body[self._pos:]
                    self._pos = len(self._body)
                    return out
                out = self._body[self._pos:self._pos + n]
                self._pos += len(out)
                return out

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        phases = []

        def _cb(phase, got=0, total=0, extra=None):
            phases.append((phase, got, total))

        with tempfile.TemporaryDirectory() as td:
            jpath = Path(td) / "fallback_depotkeys.json"
            dpath = Path(td) / "depotkeys.db"
            with mock.patch.object(depotkeys, "default_json", return_value=jpath), \
                 mock.patch.object(depotkeys, "default_db", return_value=dpath), \
                 mock.patch.object(depotkeys.urllib.request, "urlopen",
                                   return_value=_Resp(raw)):
                res = depotkeys.refresh_pool(progress=_cb)

        self.assertEqual(res["db_count"], 1200)
        self.assertEqual(res["json_count"], 1200)
        self.assertEqual(res["bytes"], len(raw))
        names = [p[0] for p in phases]
        self.assertIn("download", names)
        self.assertIn("build", names)
        self.assertEqual(names[-1], "done")
        # 下载阶段累计字节数应等于 JSON 大小（分块读时回调递增）
        dl = [p for p in phases if p[0] == "download"]
        self.assertEqual(dl[-1][1], len(raw))
        self.assertEqual(dl[-1][2], len(raw))


class LuaParseTest(unittest.TestCase):
    """论坛 lua（SteamTools 语法）静态解析。"""

    KEY_A = "a1" * 32
    KEY_B = "b2" * 32

    def test_parse_keys_gids_tokens(self):
        text = (
            "-- Game 1234560\n"
            "addappid(1234560)\n"
            'addappid(1234561, 1, "%s")\n'
            'setManifestid(1234561, "555666777", 1024)\n'
            "addtoken(1234560, '18446744073709551615')\n"
        ) % self.KEY_A
        parsed = lua_parse.parse_lua(text, filename="1234560.lua")
        self.assertEqual(parsed["appid"], "1234560")
        self.assertEqual(parsed["appids"], ["1234560"])
        self.assertEqual(parsed["keys"], {"1234561": self.KEY_A})
        self.assertEqual(parsed["gids"], {"1234561": "555666777"})
        self.assertEqual(parsed["sizes"], {"1234561": "1024"})
        self.assertEqual(parsed["tokens"], {"1234560": "18446744073709551615"})
        self.assertEqual(parsed["warnings"], [])

    def test_comments_and_strings_are_ignored(self):
        text = (
            '-- addappid(100, 1, "' + self.KEY_A + '")\n'
            '--[[\naddappid(101, 1, "' + self.KEY_B + '")\n]]\n'
            '--[==[\nsetManifestid(102, "999")\n]==]\n'
            'local s = \'addappid(103, 1, "' + self.KEY_B + '")\'\n'
            'local t = [==[ addappid(104, 1, "' + self.KEY_B + '") ]==]\n'
            'addappid(105, 1, "' + self.KEY_A + '")\n'
        )
        parsed = lua_parse.parse_lua(text)
        self.assertEqual(parsed["keys"], {"105": self.KEY_A})
        self.assertEqual(parsed["gids"], {})
        self.assertEqual(parsed["appids"], [])

    def test_case_insensitive_and_member_call_ignored(self):
        text = (
            'AddAppId(200, 1, "' + self.KEY_A + '")\n'
            'SETMANIFESTID(200, "123")\n'
            'object.addappid(201, 1, "' + self.KEY_B + '")\n'
            'obj:addToken(200, "123")\n'
        )
        parsed = lua_parse.parse_lua(text)
        self.assertEqual(parsed["keys"], {"200": self.KEY_A})
        self.assertEqual(parsed["gids"], {"200": "123"})
        self.assertEqual(parsed["tokens"], {})

    def test_filename_appid_wins_and_guess_fallback(self):
        parsed = lua_parse.parse_lua("addappid(300)\n", filename="999888.lua")
        self.assertEqual(parsed["appid"], "999888")
        parsed2 = lua_parse.parse_lua(
            'addappid(300)\naddappid(301, 1, "' + self.KEY_A + '")\n')
        self.assertEqual(parsed2["appid"], "300")

    def test_bad_key_ignored_with_warning(self):
        parsed = lua_parse.parse_lua('addappid(400, 1, "zzzz")\n')
        self.assertEqual(parsed["keys"], {})
        self.assertEqual(parsed["appids"], ["400"])
        self.assertTrue(any("64 位十六进制" in w for w in parsed["warnings"]))

    def test_lua_tools_sample_main_appid_with_key(self):
        """lua.tools 风格：主 AppID 也带 key，且 DLC 在它之后出现。"""
        text = (
            "-- Main AppID\n"
            'addappid(4150720, 1, "' + self.KEY_A + '")\n'
            "-- Main Depots\n"
            'addappid(4150721, 1, "' + self.KEY_B + '")\n'
            'setManifestid(4150721, "440480933104798857", 1172701472)\n'
            "-- DLC\n"
            "addappid(5614660)\n"
            'addappid(5614661, 1, "' + self.KEY_A + '")\n'
            'setManifestid(5614661, "4421922097125397259", 93357888)\n'
            "-- Shared\n"
            'addappid(228989, 1, "' + self.KEY_B + '") -- (windows)\n'
            'addappid(228990, 1, "' + self.KEY_A + '") -- (windows)\n'
        )
        parsed = lua_parse.parse_lua(text, filename="sample.lua")
        # 主 AppID 是首个 addappid（带 key 也算），不能被后面的 DLC 抢走
        self.assertEqual(parsed["appid"], "4150720")
        self.assertEqual(parsed["addappid_order"][0], "4150720")
        self.assertEqual(parsed["keys"], {
            "4150720": self.KEY_A, "4150721": self.KEY_B,
            "5614661": self.KEY_A, "228989": self.KEY_B,
            "228990": self.KEY_A,
        })
        self.assertEqual(parsed["gids"], {
            "4150721": "440480933104798857",
            "5614661": "4421922097125397259",
        })
        self.assertEqual(parsed["appids"], ["5614660"])


class ManifestSourcesTest(unittest.TestCase):
    """manifest 多源回退：本地 → GitHub raw → gmrc → 其它镜像。"""

    DEPOT = "504231"
    GID = "123456789012345678"

    def _valid(self, depot=None, gid=None):
        return _make_manifest_full(
            int(depot or self.DEPOT), int(gid or self.GID), 1024)

    def test_local_file_is_used_first(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "{}_{}.manifest".format(self.DEPOT, self.GID)
            path.write_bytes(self._valid())
            seen = []

            def fake_get(url, timeout=60, headers=None):
                seen.append(url)
                raise AssertionError("本地命中时不应联网：%s" % url)

            with mock.patch.object(manifest_sources.cdn, "get", side_effect=fake_get):
                data, source = manifest_sources.fetch_manifest_bytes(
                    self.DEPOT, self.GID, local_dirs=[td])
            self.assertTrue(source.startswith("local:"))
            self.assertEqual(seen, [])
            self.assertTrue(data)

    def test_github_mirror_used_when_no_local(self):
        seen = []

        def fake_get(url, timeout=60, headers=None):
            seen.append(url)
            if "qwe213312/" in url:
                return self._valid()
            raise AssertionError("不应访问其它地址：%s" % url)

        with mock.patch.object(manifest_sources.cdn, "get", side_effect=fake_get):
            data, source = manifest_sources.fetch_manifest_bytes(self.DEPOT, self.GID)
        self.assertEqual(source, "github:qwe213312/k25FCdfEOoEJ42S6")
        self.assertTrue(data)
        self.assertEqual(len(seen), 1)
        self.assertIn("/main/504231_123456789012345678.manifest", seen[0])

    def test_gmrc_fallback_when_github_fails(self):
        with mock.patch.object(manifest_sources.cdn, "get",
                               side_effect=OSError("github 不通")), \
                mock.patch.object(manifest_sources.manifest_ids, "request_code",
                                  return_value="777888") as rc, \
                mock.patch.object(manifest_sources.cdn, "fetch_manifest",
                                  return_value=self._valid()) as fm:
            data, source = manifest_sources.fetch_manifest_bytes(self.DEPOT, self.GID)
        self.assertEqual(source, "gmrc")
        rc.assert_called_once_with(self.GID)
        fm.assert_called_once()
        self.assertTrue(data)

    def test_invalid_github_body_is_skipped(self):
        def fake_get(url, timeout=60, headers=None):
            if "qwe213312/" in url:
                return b"<html>not a manifest</html>"
            raise OSError("404")

        with mock.patch.object(manifest_sources.cdn, "get", side_effect=fake_get), \
                mock.patch.object(manifest_sources.manifest_ids, "request_code",
                                  return_value="777888"), \
                mock.patch.object(manifest_sources.cdn, "fetch_manifest",
                                  return_value=self._valid()):
            data, source = manifest_sources.fetch_manifest_bytes(self.DEPOT, self.GID)
        self.assertEqual(source, "gmrc")
        self.assertTrue(data)

    def test_mirror_template_with_depot_placeholder(self):
        """0.1.36：20770407 模板带 {depot}/{gid}，能拼出正确 URL 并命中。"""
        seen = []

        def fake_get(url, timeout=60, headers=None):
            seen.append(url)
            if "raw.githubusercontent.com" in url:
                raise OSError("github 404")
            if "20770407.xyz" in url:
                return b"12345\n"
            raise OSError("其它镜像挂")

        with mock.patch.object(manifest_sources.cdn, "get", side_effect=fake_get), \
                mock.patch.object(manifest_sources.manifest_ids, "request_code",
                                  side_effect=ValueError("gmrc 挂")), \
                mock.patch.object(manifest_sources.cdn, "fetch_manifest",
                                  return_value=self._valid()) as fm:
            data, source = manifest_sources.fetch_manifest_bytes(
                self.DEPOT, self.GID)
        self.assertEqual(source, "20770407")
        self.assertTrue(any(
            "20770407.xyz/manifest/%s/%s" % (self.DEPOT, self.GID) in u
            for u in seen))
        fm.assert_called_once()

    def test_all_sources_fail_raises_with_reasons(self):
        with mock.patch.object(manifest_sources.cdn, "get",
                               side_effect=OSError("net down")), \
                mock.patch.object(manifest_sources.manifest_ids, "request_code",
                                  side_effect=ValueError("gmrc 挂了")), \
                mock.patch.object(manifest_sources.cdn, "fetch_manifest",
                                  side_effect=AssertionError("不应调用")):
            with self.assertRaises(RuntimeError) as ctx:
                manifest_sources.fetch_manifest_bytes(self.DEPOT, self.GID)
        msg = str(ctx.exception)
        self.assertIn("gmrc", msg)
        self.assertIn("github", msg)


class PrepareStageOverrideTest(unittest.TestCase):
    """prepare_stage 的 lua 覆盖：key 覆盖、gid 覆盖、不并入 AppInfo 之外的 depot。"""

    APPID = "999999"
    DEPOT = "504231"
    KEY = "aa" * 32
    SHARED = "228990"

    def _app(self, installdir="DiagGame"):
        return {
            "common": {"name": "Diag"},
            "config": {"installdir": installdir},
            "depots": {
                "branches": {"public": {"buildid": "1"}},
                self.DEPOT: {
                    "config": {"oslist": "windows"},
                    "manifests": {"public": {"gid": "111", "size": "1024"}},
                },
                self.SHARED: {
                    "depotfromapp": "228980",
                    "manifests": {"public": {"gid": "222"}},
                },
            },
        }

    def _prepare(self, overrides, fetch, tmpdir, app=None,
                 installdir_fallback=None):
        stage = Path(tmpdir) / "stage"
        with mock.patch.object(pipeline.appinfo, "fetch_info",
                               return_value=app or self._app()), \
                mock.patch.object(pipeline.depotkeys, "get_keys", return_value={}), \
                mock.patch.object(pipeline.manifest_sources, "fetch_manifest_bytes",
                                  side_effect=fetch), \
                mock.patch.object(pipeline, "_dedup_contained_depots"):
            plan = pipeline.prepare_stage(
                self.APPID, stage, lua_overrides=overrides,
                installdir_fallback=installdir_fallback)
        return plan, stage

    def test_lua_key_and_gid_override(self):
        fetched = []

        def fake_fetch(depot_id, gid, local_dirs=None, progress=None):
            fetched.append((depot_id, gid))
            return _make_manifest_full(int(depot_id), int(gid), 1024), "test"

        with tempfile.TemporaryDirectory() as td:
            plan, stage = self._prepare(
                {"keys": {self.DEPOT: self.KEY}, "gids": {self.DEPOT: "333"}},
                fake_fetch, td)
            info = plan["depots"][self.DEPOT]
            self.assertEqual(info["gid"], "333")
            self.assertEqual(info["key"], self.KEY)
            self.assertEqual(info["manifest"], "504231_333.manifest")
            self.assertTrue((stage / "504231_333.manifest").is_file())
            self.assertIn((self.DEPOT, "333"), fetched)

    def test_extra_depot_from_lua_is_not_added(self):
        """不在本 app AppInfo 里的 depot（DLC 等）不再并入，避免 Steam 判非法。"""
        def fake_fetch(depot_id, gid, local_dirs=None, progress=None):
            return _make_manifest_full(int(depot_id), int(gid), 1024), "test"

        overrides = {
            "keys": {"600009": "bb" * 32, self.SHARED: "cc" * 32},
            "gids": {"600009": "444", self.SHARED: "555"},
        }
        with tempfile.TemporaryDirectory() as td:
            plan, stage = self._prepare(overrides, fake_fetch, td)
            self.assertNotIn("600009", plan["depots"])
            self.assertNotIn(self.SHARED, plan["depots"])
            self.assertIn(self.SHARED, plan["shared"])
            self.assertEqual(list(plan["depots"].keys()), [self.DEPOT])

    def test_extra_depot_without_key_is_skipped(self):
        def fake_fetch(depot_id, gid, local_dirs=None, progress=None):
            return _make_manifest_full(int(depot_id), int(gid), 1024), "test"

        with tempfile.TemporaryDirectory() as td:
            plan, _stage = self._prepare(
                {"keys": {}, "gids": {"600010": "666"}}, fake_fetch, td)
            self.assertNotIn("600010", plan["depots"])

    def test_installdir_fallback_when_appinfo_missing_installdir(self):
        """DLC 常见 installdir 为空：净化 name 或使用传入的回退目录名。"""

        def fake_fetch(depot_id, gid, local_dirs=None, progress=None):
            return _make_manifest_full(int(depot_id), int(gid), 1024), "test"

        with tempfile.TemporaryDirectory() as td:
            plan, _stage = self._prepare(
                {}, fake_fetch, td, app=self._app(installdir=""))
            self.assertEqual(plan["installdir"], "Diag")
        with tempfile.TemporaryDirectory() as td:
            plan2, _stage2 = self._prepare(
                {}, fake_fetch, td, app=self._app(installdir=""),
                installdir_fallback="DLC Custom Dir")
            self.assertEqual(plan2["installdir"], "DLC Custom Dir")

    def test_extra_manifest_dirs_local_hit(self):
        """lua 同目录（extra_manifest_dirs）里的 manifest 直接本地命中，不访问网络。"""
        real_fetch = manifest_sources.fetch_manifest_bytes
        seen = {}

        def spy(depot_id, gid, local_dirs=None, progress=None):
            seen["local_dirs"] = [str(d) for d in (local_dirs or [])]
            return real_fetch(depot_id, gid, local_dirs=local_dirs,
                              progress=progress)

        with tempfile.TemporaryDirectory() as td:
            extra = Path(td) / "lua_dir"
            extra.mkdir()
            (extra / "504231_111.manifest").write_bytes(
                _make_manifest_full(504231, 111, 1024))
            stage = Path(td) / "stage"
            with mock.patch.object(pipeline.appinfo, "fetch_info",
                                   return_value=self._app()), \
                    mock.patch.object(pipeline.depotkeys, "get_keys",
                                      return_value={}), \
                    mock.patch.object(pipeline.manifest_sources,
                                      "fetch_manifest_bytes", side_effect=spy), \
                    mock.patch.object(pipeline.manifest_sources.cdn, "get",
                                      side_effect=AssertionError("不应访问网络")), \
                    mock.patch.object(pipeline, "_dedup_contained_depots"):
                plan = pipeline.prepare_stage(
                    self.APPID, stage, extra_manifest_dirs=[extra])
            dirs = seen["local_dirs"]
            self.assertIn(str(extra), dirs)
            # stage 缓存优先，额外目录紧随其后
            self.assertLess(dirs.index(str(stage)), dirs.index(str(extra)))
            self.assertEqual(plan["depots"][self.DEPOT]["gid"], "111")
            self.assertTrue((stage / "504231_111.manifest").is_file())


class LuaOnlyDepotPlanTest(unittest.TestCase):
    """0.1.35：AppInfo 只有 public_only（depots 为空）时，用 lua 的 gid 构造 depot 计划。"""

    APPID = "2786680"
    DEPOT = "2786681"
    GID = "6432693176925973402"
    KEY = "aa" * 32

    def _empty_app(self):
        """模拟 Valve 只给 public_only：common 有名字，config/depots 都是 None。"""
        return {"common": {"name": "Diag"}, "config": None, "depots": None}

    def _prepare(self, overrides, tmpdir):
        stage = Path(tmpdir) / "stage"

        def fake_fetch(depot_id, gid, local_dirs=None, progress=None):
            return _make_manifest_full(int(depot_id), int(gid), 1024), "test"

        with mock.patch.object(pipeline.appinfo, "fetch_info",
                               return_value=self._empty_app()), \
                mock.patch.object(pipeline.depotkeys, "get_keys", return_value={}), \
                mock.patch.object(pipeline.manifest_sources, "fetch_manifest_bytes",
                                  side_effect=fake_fetch), \
                mock.patch.object(pipeline, "_dedup_contained_depots"):
            plan = pipeline.prepare_stage(
                self.APPID, stage, lua_overrides=overrides)
        return plan, stage

    def test_public_only_appinfo_uses_lua_gid(self):
        """AppInfo depots=null + lua 的 depot+gid -> 能生成计划并写 manifest。"""
        with tempfile.TemporaryDirectory() as td:
            plan, stage = self._prepare(
                {"keys": {self.DEPOT: self.KEY}, "gids": {self.DEPOT: self.GID},
                 "tokens": {self.APPID: "16612582771884404058"}}, td)
            self.assertEqual(set(plan["depots"]), {self.DEPOT})
            info = plan["depots"][self.DEPOT]
            self.assertEqual(info["gid"], self.GID)
            self.assertEqual(info["key"], self.KEY)
            fname = "{}_{}.manifest".format(self.DEPOT, self.GID)
            self.assertEqual(info["manifest"], fname)
            self.assertTrue((stage / fname).is_file())
            # config=null -> installdir 回退到净化的 common.name
            self.assertEqual(plan["installdir"], "Diag")
            # tokens / needs_stats_schema 透传到 depots.json（installer 读）
            self.assertEqual(plan["tokens"],
                             {self.APPID: "16612582771884404058"})
            self.assertTrue(plan["needs_stats_schema"])
            meta = json.loads((stage / "depots.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["tokens"],
                             {self.APPID: "16612582771884404058"})
            self.assertTrue(meta["needs_stats_schema"])

    def test_public_only_appinfo_without_lua_still_raises(self):
        """没有 lua 兜底时保持原报错。"""
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(RuntimeError) as ctx:
                self._prepare(None, td)
            self.assertIn("没有可下载的 windows depot", str(ctx.exception))

    def test_public_only_appinfo_key_only_raises_hint(self):
        """lua 只有 key 没有 setManifestid(gid) 时，报错要能指导用户。"""
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(RuntimeError) as ctx:
                self._prepare({"keys": {self.DEPOT: self.KEY}, "gids": {}}, td)
            self.assertIn("setManifestid", str(ctx.exception))


class ManifestIdsTest(unittest.TestCase):
    def test_request_code_ok(self):
        with mock.patch.object(manifest_ids.cdn, "get",
                               return_value=b"12345\n"):
            self.assertEqual(manifest_ids.request_code("999"), "12345")

    def test_request_code_invalid(self):
        with mock.patch.object(manifest_ids.cdn, "get",
                               return_value=b"<html>err</html>"):
            with self.assertRaises(ValueError):
                manifest_ids.request_code("999")


class CdnTest(unittest.TestCase):
    def setUp(self):
        # cdn 的测速结果/节点冷却表是模块级状态：每个用例先清干净，
        # 否则前一个用例（例如 failover）把首节点打入冷却会影响下一个。
        cdn.reset_fast_host()
        cdn.set_pinned_host(None)

    def tearDown(self):
        cdn.reset_fast_host()
        cdn.set_pinned_host(None)

    def test_fetch_chunk_first_host_http(self):
        calls = []

        def fake_ka(scheme, host, path, timeout=60, headers=None):
            calls.append((scheme, host, path))
            return b"DATA"

        with mock.patch.object(cdn, "_keepalive_get", side_effect=fake_ka):
            self.assertEqual(cdn.fetch_chunk("123", "abc"), b"DATA")
        self.assertEqual(
            calls[0],
            ("http", "alibaba.cdn.steampipe.steamcontent.com",
             "/depot/123/chunk/abc"))

    def test_fetch_chunk_failover(self):
        calls = []

        def fake_ka(scheme, host, path, timeout=60, headers=None):
            calls.append((scheme, host, path))
            if len(calls) < 3:
                raise OSError("nope")
            return b"OK"

        with mock.patch.object(cdn, "_keepalive_get", side_effect=fake_ka):
            self.assertEqual(cdn.fetch_chunk("1", "s"), b"OK")
        self.assertEqual(len(calls), 3)

    def test_fetch_chunk_keepalive_reuses_connection(self):
        """同一线程连续取多块只建一条连接（连接复用）。"""
        created = []

        class FakeResp:
            status = 200
            will_close = False

            def read(self):
                return b"DATA"

        class FakeConn:
            def __init__(self, host, timeout=60):
                self.host = host
                self.paths = []
                created.append(self)

            def request(self, method, path, headers=None):
                self.paths.append((method, path))

            def getresponse(self):
                return FakeResp()

            def close(self):
                pass

        with mock.patch.object(cdn.http.client, "HTTPConnection", FakeConn):
            for i in range(3):
                self.assertEqual(
                    cdn.fetch_chunk("1", "sha{}".format(i)), b"DATA")
        self.assertEqual(len(created), 1)
        self.assertEqual(len(created[0].paths), 3)

    def test_keepalive_recreates_connection_after_error(self):
        """连接出错后要关闭并重建，不能卡死在坏连接上。"""
        state = {"calls": 0, "conns": 0}

        class FakeConn:
            def __init__(self, host, timeout=60):
                state["conns"] += 1
                self.closed = 0

            def request(self, method, path, headers=None):
                pass

            def getresponse(self):
                state["calls"] += 1
                if state["calls"] == 1:
                    raise OSError("boom")

                class FakeResp:
                    status = 200
                    will_close = False

                    def read(self):
                        return b"OK"

                return FakeResp()

            def close(self):
                self.closed += 1

        with mock.patch.object(cdn.http.client, "HTTPConnection", FakeConn):
            with self.assertRaises(OSError):
                cdn._keepalive_get("http", "h.example", "/p")
            self.assertEqual(
                cdn._keepalive_get("http", "h.example", "/p"), b"OK")
        self.assertEqual(state["conns"], 2)

    def test_preferred_hosts_and_single_fastest(self):
        try:
            cdn.set_preferred_hosts(["example.com", "a.example"])
            self.assertEqual(cdn.preferred_hosts(), ["example.com", "a.example"])
            # 只指定一个时不再测速，直接返回该节点（不发网络）
            cdn.set_preferred_hosts(["example.com"])
            self.assertEqual(cdn.pick_fastest_host(), "example.com")
        finally:
            cdn.set_preferred_hosts([])
            cdn.reset_fast_host()

    def test_failed_host_gets_cooldown_and_moves_last(self):
        """首选节点两种 scheme 都失败后进冷却，并被排到尝试顺序末尾。"""
        bad = cdn.HOSTS[0]

        def fake_ka(scheme, host, path, timeout=60, headers=None):
            if host == bad:
                raise OSError("nope")
            return b"OK"

        with mock.patch.object(cdn, "_keepalive_get", side_effect=fake_ka):
            self.assertEqual(cdn.fetch_chunk("1", "s", retries=0), b"OK")
        self.assertIn(bad, cdn._HOST_DOWN)
        order = cdn._host_order()
        self.assertEqual(order[-1], bad)
        self.assertEqual(order[0], cdn.HOSTS[1])
        cdn.reset_fast_host()
        self.assertEqual(cdn._HOST_DOWN, {})

    def test_pinned_host_wins_without_probe(self):
        """固定节点：pick_fastest_host 不测速直接返回它，_host_order 首位也是它。"""
        pinned = "fastly.cdn.steampipe.steamcontent.com"
        cdn.set_pinned_host(pinned)
        with mock.patch.object(cdn.urllib.request, "urlopen",
                               side_effect=AssertionError("固定节点不应测速")):
            self.assertEqual(cdn.pick_fastest_host(), pinned)
        self.assertEqual(cdn.pinned_host(), pinned)
        order = cdn._host_order()
        self.assertEqual(order[0], pinned)
        self.assertEqual(len(order), len(cdn.HOSTS))  # 其余节点保留兜底
        self.assertIn("alibaba.cdn.steampipe.steamcontent.com", order)

    def test_pinned_host_cooling_lets_others_go_first(self):
        """固定节点失败进冷却后让位（健康节点在前、它排最后）；解绑后恢复原序。"""
        pinned = "fastly.cdn.steampipe.steamcontent.com"
        cdn.set_pinned_host(pinned)
        cdn._mark_host_down(pinned)   # 模拟两种 scheme 都失败
        order = cdn._host_order()
        self.assertNotEqual(order[0], pinned)
        self.assertEqual(order[-1], pinned)
        cdn.reset_fast_host()
        cdn.set_pinned_host(None)
        self.assertEqual(cdn._host_order()[0], cdn.HOSTS[0])

    def test_pinned_host_empty_restores_auto(self):
        cdn.set_pinned_host(cdn.HOSTS[2])
        self.assertEqual(cdn.pinned_host(), cdn.HOSTS[2])
        cdn.set_pinned_host("")
        self.assertIsNone(cdn.pinned_host())


class CopyTreeTest(unittest.TestCase):
    """落盘复制：同盘用硬链接（省 GB 级复制），跨盘/不支持时回退 copy2。"""

    def _src(self, td):
        src = Path(td) / "src"
        (src / "sub").mkdir(parents=True)
        (src / "a.bin").write_bytes(b"A" * 32)
        (src / "sub" / "b.bin").write_bytes(b"B" * 16)
        return src

    def test_same_device_links_and_skips_existing(self):
        with tempfile.TemporaryDirectory() as td:
            src = self._src(td)
            dst = Path(td) / "dst"
            with mock.patch.object(installer, "_same_device", return_value=True):
                written, skipped, linked, ignored = installer._copy_tree(src, dst)
            if linked != 2:
                self.skipTest("当前文件系统不支持硬链接")
            self.assertEqual((written, skipped, linked, ignored), (2, 0, 2, 0))
            self.assertTrue(os.path.samefile(str(src / "a.bin"),
                                             str(dst / "a.bin")))

            # 再跑一次：目标已存在且大小相同 → 跳过，不再 link/copy
            with mock.patch.object(installer, "_link_file",
                                   side_effect=AssertionError("不应再 link")):
                written2, skipped2, linked2, ignored2 = installer._copy_tree(src, dst)
            self.assertEqual((written2, skipped2, linked2, ignored2), (0, 2, 0, 0))

    def test_link_failure_falls_back_to_copy(self):
        """os.link 失败（如 SD 卡 exFAT 的 EXDEV）→ 回退 copy2，内容完整。"""
        with tempfile.TemporaryDirectory() as td:
            src = self._src(td)
            dst = Path(td) / "dst"
            with mock.patch.object(installer, "_same_device",
                                   return_value=True), \
                    mock.patch.object(
                        installer.os, "link",
                        side_effect=OSError(18,
                                            "Invalid cross-device link")):
                written, skipped, linked, ignored = installer._copy_tree(src, dst)
            self.assertEqual((written, skipped, linked, ignored), (2, 0, 0, 0))
            self.assertEqual((dst / "a.bin").read_bytes(), b"A" * 32)
            self.assertEqual((dst / "sub" / "b.bin").read_bytes(), b"B" * 16)
            self.assertFalse(os.path.samefile(str(src / "a.bin"),
                                              str(dst / "a.bin")))

    def test_cross_device_never_tries_link(self):
        with tempfile.TemporaryDirectory() as td:
            src = self._src(td)
            dst = Path(td) / "dst"
            with mock.patch.object(installer, "_same_device",
                                   return_value=False), \
                    mock.patch.object(installer, "_link_file") as mocked:
                written, skipped, linked, ignored = installer._copy_tree(src, dst)
            mocked.assert_not_called()
            self.assertEqual((written, skipped, linked, ignored), (2, 0, 0, 0))

    def test_allowed_filter_skips_extra_files(self):
        """allowed 清单外的文件不复制（防上次安装残留混入目标目录）。"""
        with tempfile.TemporaryDirectory() as td:
            src = self._src(td)
            dst = Path(td) / "dst"
            with mock.patch.object(installer, "_same_device", return_value=False):
                written, skipped, linked, ignored = installer._copy_tree(
                    src, dst, allowed=["a.bin"])
            self.assertEqual((written, skipped, linked, ignored), (1, 0, 0, 1))
            self.assertTrue((dst / "a.bin").is_file())
            self.assertFalse((dst / "sub" / "b.bin").exists())


class ChunkDlTest(unittest.TestCase):
    def test_safe_relpath(self):
        self.assertEqual(chunk_dl.safe_relpath("a\\b/c.txt"), "a/b/c.txt")
        self.assertIsNone(chunk_dl.safe_relpath("../evil"))
        self.assertIsNone(chunk_dl.safe_relpath(""))

    def test_ensure_size_shrinks_and_grows(self):
        """0.1.50：_ensure_size 精确设大小（旧实现只扩不缩 → 残留前版尾字节）。"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "a.bin"
            p.write_bytes(b"x" * 100)
            chunk_dl._ensure_size(p, 10)
            self.assertEqual(p.stat().st_size, 10)
            chunk_dl._ensure_size(p, 50)
            self.assertEqual(p.stat().st_size, 50)
            chunk_dl._ensure_size(p, 50)
            self.assertEqual(p.stat().st_size, 50)

    def test_download_depot_truncates_oversize_tail(self):
        """0.1.50：同名文件已存在且比本 depot 大（前一个 depot 写的）→ 尾字节截掉。"""
        plain = b"p" * 256
        blob = _make_manifest_one_chunk(1, 2, "a.bin", plain)
        with tempfile.TemporaryDirectory() as td:
            mp = Path(td) / "1_2.manifest"
            mp.write_bytes(blob)
            out = Path(td) / "out"
            out.mkdir()
            (out / "a.bin").write_bytes(plain + b"T" * 100)
            result = chunk_dl.download_depot(mp, "00" * 32, out)
            self.assertEqual(result["present"], 1)
            self.assertEqual((out / "a.bin").stat().st_size, 256)
            self.assertEqual((out / "a.bin").read_bytes(), plain)

    def test_download_depot_only_rels(self):
        """0.1.50：only_rels 只处理指定文件（合并映射跳过被覆盖的同名文件）。"""
        plain = b"z" * 128
        blob = _make_manifest_shared_chunk(1, 2, ["a.bin", "b.bin"], plain)
        with tempfile.TemporaryDirectory() as td:
            mp = Path(td) / "1_2.manifest"
            mp.write_bytes(blob)
            out = Path(td) / "out"
            with mock.patch.object(chunk_dl.cdn, "fetch_chunk",
                                   return_value=plain):
                result = chunk_dl.download_depot(mp, "00" * 32, out,
                                                 only_rels={"a.bin"})
            self.assertEqual(result["ok"], 1)
            self.assertTrue((out / "a.bin").is_file())
            self.assertFalse((out / "b.bin").exists())

    def test_download_depot_plain_chunk(self):
        plain = b"x" * 1024
        blob = _make_manifest_one_chunk(1, 2, "Game.exe", plain)
        with tempfile.TemporaryDirectory() as td:
            mp = Path(td) / "1_2.manifest"
            mp.write_bytes(blob)
            out = Path(td) / "out"
            events = []
            with mock.patch.object(chunk_dl.cdn, "fetch_chunk",
                                   return_value=plain):
                result = chunk_dl.download_depot(
                    mp, "00" * 32, out, progress=events.append)
            self.assertEqual((out / "Game.exe").read_bytes(), plain)
            self.assertEqual(result["ok"], 1)
            self.assertEqual(result["fail"], 0)
            self.assertEqual(result["bytes"], 1024)
            types = [e["type"] for e in events]
            self.assertIn("start", types)
            self.assertIn("done", types)

    def test_download_skips_present_chunk(self):
        plain = b"y" * 512
        blob = _make_manifest_one_chunk(1, 2, "a.bin", plain)
        with tempfile.TemporaryDirectory() as td:
            mp = Path(td) / "1_2.manifest"
            mp.write_bytes(blob)
            out = Path(td) / "out"
            out.mkdir()
            (out / "a.bin").write_bytes(plain)
            with mock.patch.object(chunk_dl.cdn, "fetch_chunk",
                                   side_effect=AssertionError("不应下载")):
                result = chunk_dl.download_depot(mp, "00" * 32, out)
            self.assertEqual(result["present"], 1)
            self.assertEqual(result["total"], 0)
            self.assertEqual((out / "a.bin").read_bytes(), plain)

    def test_shared_chunk_writes_every_file(self):
        """共享同一 chunk sha 的两个文件都要写（回归：旧逻辑只写其中一个）。"""
        plain = b"z" * 256
        blob = _make_manifest_shared_chunk(1, 2, ["a.bin", "b.bin"], plain)
        with tempfile.TemporaryDirectory() as td:
            mp = Path(td) / "1_2.manifest"
            mp.write_bytes(blob)
            out = Path(td) / "out"
            with mock.patch.object(chunk_dl.cdn, "fetch_chunk",
                                   return_value=plain):
                result = chunk_dl.download_depot(mp, "00" * 32, out)
            self.assertEqual((out / "a.bin").read_bytes(), plain)
            self.assertEqual((out / "b.bin").read_bytes(), plain)
            self.assertEqual(result["ok"], 2)

    def test_shared_chunk_not_skipped_when_sibling_present(self):
        """a.bin 已就绪时，共享同一 sha 的 b.bin 仍要下载写入（不能留全零占位）。"""
        plain = b"y" * 256
        blob = _make_manifest_shared_chunk(1, 2, ["a.bin", "b.bin"], plain)
        with tempfile.TemporaryDirectory() as td:
            mp = Path(td) / "1_2.manifest"
            mp.write_bytes(blob)
            out = Path(td) / "out"
            out.mkdir()
            (out / "a.bin").write_bytes(plain)
            with mock.patch.object(chunk_dl.cdn, "fetch_chunk",
                                   return_value=plain):
                result = chunk_dl.download_depot(mp, "00" * 32, out)
            self.assertEqual((out / "b.bin").read_bytes(), plain)
            self.assertEqual(result["present"], 1)
            self.assertEqual(result["ok"], 1)

    def test_fresh_install_verify_before_ensure(self):
        """预分配后置：全新安装时 verify 阶段文件还不存在（不先造全零再读）。"""
        plain = b"q" * 256
        blob = _make_manifest_one_chunk(1, 2, "a.bin", plain)
        seen = []
        real = chunk_dl.chunk_present

        def spy(path, offset, cb, sha):
            seen.append(Path(str(path)).exists())
            return real(path, offset, cb, sha)

        with tempfile.TemporaryDirectory() as td:
            mp = Path(td) / "1_2.manifest"
            mp.write_bytes(blob)
            out = Path(td) / "out"
            with mock.patch.object(chunk_dl, "chunk_present", side_effect=spy), \
                    mock.patch.object(chunk_dl.cdn, "fetch_chunk",
                                       return_value=plain):
                result = chunk_dl.download_depot(mp, "00" * 32, out)
            self.assertEqual(len(seen), 1)
            self.assertFalse(seen[0], "verify 时文件不应已存在（预分配应在 verify 之后）")
            self.assertEqual((out / "a.bin").read_bytes(), plain)
            self.assertEqual(result["ok"], 1)

    def test_verified_cache_roundtrip(self):
        """缓存走 JSON 三元组；0.1.13 的 "sha|rel|offset" 字符串仍可读。"""
        items = {("aa" * 20, "x/y.bin", 123), ("bb" * 20, "z.bin", 0)}
        with tempfile.TemporaryDirectory() as td:
            mp = Path(td) / "1_2.manifest"
            out = Path(td) / "out"
            chunk_dl._save_verified(mp, out, "1", "2", items)
            self.assertEqual(chunk_dl._load_verified(mp, out, "1", "2"), items)

            import json as _json
            chunk_dl._verified_cache_path(mp).write_text(_json.dumps({
                "gid": "2", "depot": "1", "out": str(out),
                "items": ["cc|d/e.bin|7"]}), encoding="utf-8")
            self.assertEqual(chunk_dl._load_verified(mp, out, "1", "2"),
                             {("cc", "d/e.bin", 7)})

    def test_verified_periodic_save(self):
        """下载中途会周期落盘（间隔设 0 时每个 chunk 之后都存一次）。"""
        plain = b"p" * 256
        blob = _make_manifest_shared_chunk(1, 2, ["a.bin", "b.bin"], plain)
        saved = []

        def spy(*a, **kw):
            saved.append(a)

        with tempfile.TemporaryDirectory() as td:
            mp = Path(td) / "1_2.manifest"
            mp.write_bytes(blob)
            out = Path(td) / "out"
            with mock.patch.object(chunk_dl, "_VERIFIED_SAVE_INTERVAL", 0.0), \
                    mock.patch.object(chunk_dl, "_save_verified", side_effect=spy), \
                    mock.patch.object(chunk_dl.cdn, "fetch_chunk",
                                       return_value=plain):
                chunk_dl.download_depot(mp, "00" * 32, out)
            self.assertGreaterEqual(len(saved), 2)

    def test_encrypted_chunk_gets_32byte_aes_key(self):
        """回归（0.1.13~0.1.15）：verify 循环里的 `key = _chunk_key(...)`
        覆盖了外层 AES key → 加密 chunk 全部报「key 必须是 32 字节」。"""
        plain = b"e" * 256
        blob = _make_manifest_one_chunk(1, 2, "enc.bin", plain)
        seen = []

        def fake_dec(ct, key):
            seen.append(key)
            return plain

        with tempfile.TemporaryDirectory() as td:
            mp = Path(td) / "1_2.manifest"
            mp.write_bytes(blob)
            out = Path(td) / "out"
            with mock.patch.object(chunk_dl.cdn, "fetch_chunk",
                                   return_value=b"X" * 512), \
                    mock.patch.object(chunk_dl, "aes_symmetric_decrypt",
                                      side_effect=fake_dec):
                result = chunk_dl.download_depot(mp, "11" * 32, out)
            self.assertEqual(result["fail"], 0)
            self.assertTrue(seen, "应当走 AES 解密分支")
            self.assertEqual(seen[0], bytes.fromhex("11" * 32))
            self.assertEqual((out / "enc.bin").read_bytes(), plain)

    def test_interrupt_returns_without_waiting_futures(self):
        """回归（0.1.15「暂停停不下来」）：sink 抛 KeyboardInterrupt 时必须
        立刻返回，不能等已提交的 future（with 块 __exit__ = wait=True）。"""
        plain = b"q" * 256
        blob = _make_manifest_shared_chunk(1, 2, ["a.bin", "b.bin"], plain)
        calls = {"n": 0}
        lock = threading.Lock()

        def fetch(*a, **kw):
            with lock:
                calls["n"] += 1
                n = calls["n"]
            if n == 1:
                return plain
            time.sleep(2.0)          # 模拟慢网络：第 2 个 chunk 卡住
            raise RuntimeError("slow")

        def sink(ev):
            if isinstance(ev, dict) and ev.get("type") == "chunk_ok":
                raise KeyboardInterrupt("cancelled")

        with tempfile.TemporaryDirectory() as td:
            mp = Path(td) / "1_2.manifest"
            mp.write_bytes(blob)
            out = Path(td) / "out"
            with mock.patch.object(chunk_dl.cdn, "fetch_chunk",
                                   side_effect=fetch):
                t0 = time.time()
                with self.assertRaises(KeyboardInterrupt):
                    chunk_dl.download_depot(mp, "00" * 32, out, workers=1,
                                            progress=sink)
                dt = time.time() - t0
        self.assertLess(dt, 1.0, "暂停/取消不该等已经排队/在跑的 future")

    def test_verify_stage_emits_progress(self):
        """verify 阶段要按步长回报 verify_progress（否则几十秒内暂停没反应）。"""
        plain = b"v" * 256
        blob = _make_manifest_shared_chunk(1, 2, ["a.bin", "b.bin"], plain)
        events = []
        with tempfile.TemporaryDirectory() as td:
            mp = Path(td) / "1_2.manifest"
            mp.write_bytes(blob)
            out = Path(td) / "out"
            with mock.patch.object(chunk_dl, "_VERIFY_PROGRESS_EVERY", 1), \
                    mock.patch.object(chunk_dl.cdn, "fetch_chunk",
                                      return_value=plain):
                chunk_dl.download_depot(mp, "00" * 32, out,
                                        progress=events.append)
        kinds = [e.get("type") for e in events if isinstance(e, dict)]
        self.assertIn("verify_progress", kinds)

    @unittest.skipUnless(chunk_dl.HAVE_PYCRYPTODOME, "需要 pycryptodome")
    def test_decrypt_filename(self):
        import base64
        from Crypto.Cipher import AES
        from Crypto.Util.Padding import pad

        key = bytes(range(32))
        name = b"Data/file.bin"
        iv = os.urandom(16)
        iv_enc = AES.new(key, AES.MODE_ECB).encrypt(iv)
        body = AES.new(key, AES.MODE_CBC, iv=iv).encrypt(pad(name, 16))
        encoded = base64.b64encode(iv_enc + body).decode()
        self.assertEqual(chunk_dl.decrypt_filename(encoded, key),
                         "Data/file.bin")

    def test_decrypt_names_cache_and_key_invalidate(self):
        """decrypt_names 走磁盘缓存；换 key 会失效重算（省掉 2 次/名的 openssl）。"""
        meta = {manifest.META_GID: 2, manifest.META_FILE_NAMES_ENCRYPTED: 1}
        mappings = [{"filename": "enc1"}, {"filename": "enc2"},
                    {"filename": ""}]
        calls = []

        def fake_dec(encoded, key):
            calls.append(encoded)
            return "plain_" + encoded

        with tempfile.TemporaryDirectory() as td:
            mp = Path(td) / "1_2.manifest"
            with mock.patch.object(chunk_dl, "decrypt_filename",
                                   side_effect=fake_dec):
                first = chunk_dl.decrypt_names(mp, "aa" * 32,
                                               meta=meta, mappings=mappings)
                second = chunk_dl.decrypt_names(mp, "aa" * 32,
                                                meta=meta, mappings=mappings)
                self.assertEqual(first, ["plain_enc1", "plain_enc2", ""])
                self.assertEqual(second, first)
                self.assertEqual(len(calls), 2)       # 第二次命中缓存
                third = chunk_dl.decrypt_names(mp, "bb" * 32,
                                               meta=meta, mappings=mappings)
            self.assertEqual(third, first)
            self.assertEqual(len(calls), 4)           # 换 key 后重算
            self.assertTrue((Path(td) / "1_2.manifest.names.json").is_file())

    # 已知向量：key=0..31，iv=00112233445566778899aabbccddeeff，明文 "Data/file.bin"
    _AES_KEY = bytes(range(32))
    _AES_CT = bytes.fromhex(
        "8ea2b7ca516745bfeafc49904b496089"      # AES-ECB(key)[iv]
        "f7c1d45e6ac5a1d83517e70296b41349")      # AES-CBC(key, iv)[pad("Data/file.bin")]
    _AES_PLAIN = b"Data/file.bin"

    def test_aes_backend_name(self):
        """后端名按优先级：pycryptodome → ctypes-libcrypto → openssl 子进程。"""
        with mock.patch.object(chunk_dl, "HAVE_PYCRYPTODOME", True):
            self.assertEqual(chunk_dl.aes_backend(), "pycryptodome")
        with mock.patch.object(chunk_dl, "HAVE_PYCRYPTODOME", False), \
                mock.patch.object(chunk_dl, "HAVE_AES_NATIVE", True):
            self.assertEqual(chunk_dl.aes_backend(), "ctypes-libcrypto")
        with mock.patch.object(chunk_dl, "HAVE_PYCRYPTODOME", False), \
                mock.patch.object(chunk_dl, "HAVE_AES_NATIVE", False):
            self.assertEqual(chunk_dl.aes_backend(), "openssl-subprocess")

    @unittest.skipUnless(chunk_dl.HAVE_AES_NATIVE, "需要 libcrypto（ctypes）")
    def test_aes_native_known_vector(self):
        """B 后端（ctypes libcrypto）能解已知向量（PC 上通常 skip，设备上必须过）。"""
        self.assertEqual(chunk_dl._aes_native.decrypt(self._AES_CT, self._AES_KEY),
                         self._AES_PLAIN)

    @unittest.skipUnless(chunk_dl.HAVE_AES_NATIVE, "需要 libcrypto（ctypes）")
    def test_aes_symmetric_decrypt_uses_native_when_no_pycryptodome(self):
        """pycryptodome 不可用时 aes_symmetric_decrypt 应落到 B 后端并解对。"""
        with mock.patch.object(chunk_dl, "HAVE_PYCRYPTODOME", False):
            self.assertEqual(
                chunk_dl.aes_symmetric_decrypt(self._AES_CT, self._AES_KEY),
                self._AES_PLAIN)


class PipelineTest(unittest.TestCase):
    def test_missing_key_depot_is_skipped_not_failed(self):
        """缺 key 的 depot 记 skipped（不再 error），其余 depot 照常下载。"""
        plan = {"depots": {"1": {"key": "", "manifest": "1_1.manifest"},
                           "2": {"key": "aa" * 32, "manifest": "2_2.manifest"}}}
        called = []

        def fake_dl(manifest_path, key, out_dir, **kw):
            called.append(str(manifest_path))
            return {"ok": 1, "fail": 0, "bytes": 1, "present": 0, "total": 1}

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(pipeline.chunk_dl, "download_depot",
                                   side_effect=fake_dl):
                results = pipeline.download_all(plan, td, td)
        self.assertIn("skipped", results["1"])
        self.assertNotIn("error", results["1"])
        self.assertEqual(results["2"]["ok"], 1)
        self.assertEqual(len(called), 1)
        self.assertTrue(called[0].endswith("2_2.manifest"))

    def test_download_all_merged_mapping_passes_only_rels(self):
        """0.1.50：按 depot 顺序合并映射 → 前面 depot 被同名覆盖的文件不再下。"""
        p1, p2 = b"a" * 64, b"b" * 128
        with tempfile.TemporaryDirectory() as td:
            stage = Path(td) / "stage"
            stage.mkdir()
            (stage / "1_1.manifest").write_bytes(
                _make_manifest_one_chunk(1, 1, "same.bin", p1))
            (stage / "2_2.manifest").write_bytes(
                _make_manifest_one_chunk(2, 2, "same.bin", p2))
            plan = {"depots": {
                "1": {"key": "00" * 32, "manifest": "1_1.manifest"},
                "2": {"key": "11" * 32, "manifest": "2_2.manifest"}}}
            seen = {}

            def fake_dl(manifest_path, key, out_dir, **kw):
                seen[Path(str(manifest_path)).name] = kw.get("only_rels")
                return {"ok": 1, "fail": 0, "bytes": 1, "present": 0,
                        "total": 1}

            with mock.patch.object(pipeline.chunk_dl, "download_depot",
                                   side_effect=fake_dl):
                pipeline.download_all(plan, stage, Path(td) / "out")
        self.assertEqual(seen["1_1.manifest"], set())
        self.assertEqual(seen["2_2.manifest"], {"same.bin"})

    def test_choose_owners_prefers_cn_over_us(self):
        """0.1.51：同名冲突时 CN 优先，其次 I18N/US/EN。"""
        cn = {"GSDK_CN/Steam/gsdk.dll", "same.bin"}
        us = {"GSDK_US/Steam/gsdk.dll", "same.bin"}
        owner = pipeline.choose_owners([("3282301", cn), ("3282302", us)])
        self.assertEqual(owner["same.bin"], "3282301")
        self.assertEqual(owner["GSDK_CN/Steam/gsdk.dll"], "3282301")
        self.assertEqual(owner["GSDK_US/Steam/gsdk.dll"], "3282302")

    def test_choose_owners_falls_back_to_last_on_tie(self):
        owner = pipeline.choose_owners([("1", {"a.bin"}), ("2", {"a.bin"})])
        self.assertEqual(owner["a.bin"], "2")

    def test_choose_owners_order_schinese_tchinese_english(self):
        """0.1.51：简中 → 繁中 → 英文（US/EN）。"""
        cn = {"GSDK_CN/Steam/gsdk.dll", "same.bin"}
        tw = {"GSDK_TW/Steam/gsdk.dll", "same.bin"}
        us = {"GSDK_US/Steam/gsdk.dll", "same.bin"}
        self.assertEqual(
            pipeline.choose_owners([("1", cn), ("2", tw), ("3", us)])["same.bin"],
            "1")
        self.assertEqual(
            pipeline.choose_owners([("1", tw), ("2", us)])["same.bin"], "1")
        self.assertEqual(
            pipeline.choose_owners([("1", us), ("2", tw)])["same.bin"], "2")

    def test_all_depots_missing_key_raises_clear_error(self):
        """0.1.39：全部 depot 缺 key → 直接报「所有 depot 缺 depot key」。

        以前会继续走到落盘阶段，报「找不到源目录 out」，完全看不出是缺 key。
        """
        plan = {"appid": "4818880", "name": "NewGame", "installdir": "NewGame",
                "buildid": "1", "shared": {},
                "depots": {"4818881": {"gid": "1", "manifest": "m1.manifest",
                                       "key": ""}}}
        events = []
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "4818880"
            (work / "stage").mkdir(parents=True)
            with mock.patch.object(pipeline, "prepare_stage",
                                   return_value=plan), \
                    mock.patch.object(pipeline.cdn, "pick_fastest_host",
                                      return_value=""), \
                    mock.patch.object(pipeline.installer, "install",
                                      side_effect=AssertionError("不应进入落盘")):
                with self.assertRaises(RuntimeError) as ctx:
                    pipeline.run("4818880", work, progress=events.append)
        self.assertIn("所有 depot 缺 depot key", str(ctx.exception))
        self.assertIn("4818881", str(ctx.exception))
        self.assertTrue(
            any("所有 depot 缺 depot key" in str(e) for e in events))

    def test_drop_skipped_depots_rewrites_depots_json(self):
        """缺 key 被跳过的 depot 要从 plan + depots.json 剔除（否则会进 ACF）。"""
        plan = {"appid": "1145360", "name": "Hades", "installdir": "Hades",
                "buildid": "1", "shared": {},
                "depots": {"1145361": {"gid": "11", "manifest": "a.manifest"},
                           "1145362": {"gid": "22", "manifest": "b.manifest"}}}
        with tempfile.TemporaryDirectory() as td:
            removed = pipeline._drop_skipped_depots(plan, td, ["1145362"])
            self.assertEqual(removed, ["1145362"])
            self.assertNotIn("1145362", plan["depots"])
            saved = json.loads(
                (Path(td) / "depots.json").read_text(encoding="utf-8"))
            self.assertEqual(sorted(saved["depots"]), ["1145361"])

    def test_dedup_returns_early_when_any_depot_lacks_key(self):
        """去重先判 key：有 depot 缺 key 就直接返回，不去解几千个文件名。"""
        plan = {"depots": {"1": {"key": "aa" * 32, "manifest": "1_1.manifest"},
                           "2": {"key": "", "manifest": "2_2.manifest"}}}
        events = []
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(pipeline.manifest, "load",
                                   side_effect=AssertionError("不应读 manifest")):
                pipeline._dedup_contained_depots(plan, td, progress=events.append)
        self.assertTrue(any("缺 key" in str(e) for e in events))
        self.assertIn("1", plan["depots"])

    def test_clean_work_removes_stage_and_out(self):
        """安装成功后默认删掉 <work>/<appid>（stage + out 一起删）。"""
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "646570"
            (work / "out").mkdir(parents=True)
            (work / "out" / "a.bin").write_bytes(b"x" * 1024)
            (work / "stage").mkdir()
            (work / "stage" / "depots.json").write_text(
                "{}", encoding="utf-8")

            freed = pipeline._clean_work(work)
            self.assertGreaterEqual(freed, 1024)
            self.assertFalse(work.exists())
            # 幂等：目录已不在时返回 0
            self.assertEqual(pipeline._clean_work(work), 0)

    def test_keep_cache_flag_exists(self):
        import inspect
        params = inspect.signature(pipeline.run).parameters
        self.assertIn("keep_cache", params)
        self.assertFalse(params["keep_cache"].default)

    def test_help_exits_zero(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as ctx:
                pipeline.main(["--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("appid", buf.getvalue())


class VdfKeysTest(unittest.TestCase):
    CONFIG = (
        '"InstallConfigStore"\n{\n\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n'
        '\t\t\t"Steam"\n\t\t\t{\n\t\t\t\t"depots"\n\t\t\t\t{\n'
        '\t\t\t\t\t"111"\n\t\t\t\t\t{\n'
        '\t\t\t\t\t\t"DecryptionKey"\t\t"aa"\n'
        "\t\t\t\t\t}\n\t\t\t\t}\n\t\t\t}\n\t\t}\n\t}\n}\n")

    def test_insert_and_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.vdf"
            path.write_text(self.CONFIG, encoding="utf-8")

            changed, written, errors = vdf_keys.patch_depot_keys(
                path, {"111": "aa", "222": "bb"})
            self.assertEqual(errors, [])
            self.assertTrue(changed)
            self.assertEqual(written, ["222"])

            text = path.read_text(encoding="utf-8")
            self.assertIn('"222"', text)
            self.assertIn('"DecryptionKey"', text)
            self.assertTrue(path.with_name(path.name + ".bak").is_file())

            # 幂等：再写一次不应改动
            changed2, written2, errors2 = vdf_keys.patch_depot_keys(
                path, {"111": "aa", "222": "bb"})
            self.assertFalse(changed2)
            self.assertEqual(written2, [])
            self.assertEqual(errors2, [])

    def test_missing_depots_node(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.vdf"
            path.write_text('"X" { }', encoding="utf-8")
            changed, written, errors = vdf_keys.patch_depot_keys(
                path, {"1": "aa"})
            self.assertFalse(changed)
            self.assertTrue(errors)


class WorkCacheTest(unittest.TestCase):
    """下载缓存（~/.sff-dd-work）的统计与清理。"""

    def _build(self, root):
        for appid, out_size, stage_size in (("111", 2048, 512),
                                            ("222", 4096, 256)):
            stage = root / appid / "stage"
            stage.mkdir(parents=True)
            (stage / "depots.json").write_bytes(b"s" * stage_size)
            out = root / appid / "out"
            out.mkdir()
            (out / "game.bin").write_bytes(b"g" * out_size)
        # 非数字目录必须忽略
        (root / "notes").mkdir()

    def test_scan_totals(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._build(root)
            entries = workcache.scan(root)
            self.assertEqual([e.appid for e in entries], ["111", "222"])
            self.assertEqual(entries[0].total, 2048 + 512)
            self.assertEqual(workcache.total_bytes(root),
                             2048 + 512 + 4096 + 256)
            self.assertIn("111", entries[0].describe())

    def test_clean_keep_stage(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._build(root)
            freed = workcache.clean("111", root, keep_stage=True)
            self.assertEqual(freed, 2048)
            self.assertTrue((root / "111" / "stage" / "depots.json").is_file())
            self.assertFalse((root / "111" / "out").exists())
            # 再次调用已无可删内容
            self.assertEqual(workcache.clean("111", root, keep_stage=True), 0)

    def test_clean_all_and_bad_appid(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._build(root)
            freed = workcache.clean("222", root)
            self.assertEqual(freed, 4096 + 256)
            self.assertFalse((root / "222").exists())

            cleaned, total = workcache.clean_all(root)
            self.assertEqual(cleaned, ["111"])
            self.assertEqual(total, 2048 + 512)
            self.assertEqual(workcache.scan(root), [])
            with self.assertRaises(ValueError):
                workcache.clean("abc", root)


# 原 SingleShTest（单文件 sff-dd.sh 的载荷生成与还原）已移除：
# 它测的 tools/build_single.py 属旧 Tkinter 形态（sff-dd.sh），
# 2026-12-20 并入时随 sff-droiddeck 归档，未随本仓库分发。
# 同理，下面依赖 app/（presets / gamepad / ui_theme / dialogs 等）的
# 旧 GUI 用例会因 skipUnless 条件不满足而自动跳过。


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class StoreSearchTest(unittest.TestCase):
    """Steam 商店搜索（按名找 appid）的解析与错误处理。"""

    def setUp(self):
        storesearch.reset_cache()

    def _items(self):
        return [
            {"id": 504230, "name": "Celeste",
             "tiny_image": "http://cdn/capsule.jpg",
             "price": {"final": 7000, "final_formatted": "¥ 70.00"},
             "platforms": {"windows": True, "linux": True, "mac": True}},
            {"id": 1794680, "name": "Vampire Survivors",
             "price": {"final": 0, "final_formatted": "Free"},
             "platforms": {"windows": True}},
            {"name": "没有 appid 的脏数据"},
        ]

    def test_search_parses_items(self):
        body = json.dumps({"total": 3, "items": self._items()}).encode("utf-8")
        with mock.patch.object(storesearch.urllib.request, "urlopen",
                               return_value=_FakeResponse(body)):
            games = storesearch.search("celeste")
        # 脏数据（无 appid）被丢弃
        self.assertEqual([g.appid for g in games], ["504230", "1794680"])
        self.assertEqual(games[0].name, "Celeste")
        self.assertEqual(games[0].platforms, "Win/Linux/macOS")
        self.assertEqual(games[0].price, "¥ 70.00")
        self.assertEqual(games[0].image, "http://cdn/capsule.jpg")
        self.assertEqual(games[1].price, "免费")
        self.assertIn("504230", games[0].describe())

    def test_search_empty_term_returns_empty(self):
        self.assertEqual(storesearch.search("   "), [])
        self.assertEqual(storesearch.search(None), [])

    def test_search_network_error(self):
        with mock.patch.object(storesearch, "RETRY_DELAY", 0):
            with mock.patch.object(storesearch.urllib.request, "urlopen",
                                   side_effect=OSError("boom")):
                with self.assertRaises(storesearch.SearchError):
                    storesearch.search("x")

    def test_search_retries_after_timeout(self):
        """该源约 1/4 请求会卡死：第一次超时，第二次必须能成功。"""
        body = json.dumps(
            {"total": 1, "items": self._items()[:1]}).encode("utf-8")
        with mock.patch.object(storesearch, "RETRY_DELAY", 0):
            with mock.patch.object(
                    storesearch.urllib.request, "urlopen",
                    side_effect=[OSError("timed out"),
                                 _FakeResponse(body)]) as patched:
                games = storesearch.search("celeste")
        self.assertEqual([game.appid for game in games], ["504230"])
        self.assertEqual(patched.call_count, 2)

    def test_search_result_is_cached(self):
        """同一关键词第二次搜索不应再发请求（限速下这很重要）。"""
        body = json.dumps(
            {"total": 1, "items": self._items()[:1]}).encode("utf-8")
        with mock.patch.object(storesearch.urllib.request, "urlopen",
                               return_value=_FakeResponse(body)) as patched:
            first = storesearch.search("celeste")
            second = storesearch.search("celeste")
        self.assertEqual(patched.call_count, 1)
        self.assertEqual([game.appid for game in first],
                         [game.appid for game in second])

    def test_stale_result_used_when_rate_limited(self):
        """被限速时宁可返回上次的旧结果，也不要让界面空白。"""
        body = json.dumps(
            {"total": 1, "items": self._items()[:1]}).encode("utf-8")
        with mock.patch.object(storesearch, "RETRY_DELAY", 0):
            with mock.patch.object(storesearch.urllib.request, "urlopen",
                                   return_value=_FakeResponse(body)):
                first = storesearch.search("celeste")
        self.assertEqual([game.appid for game in first], ["504230"])
        # 把缓存改成「已过期」，模拟 10 分钟后又搜一次
        key = ("celeste", "schinese", "CN")
        storesearch._CACHE[key] = (0, list(first),
                                   storesearch.CACHE_TTL, None)
        with mock.patch.object(storesearch, "RETRY_DELAY", 0):
            with mock.patch.object(storesearch.urllib.request, "urlopen",
                                   side_effect=OSError("timed out")):
                games = storesearch.search("celeste")
        self.assertEqual([game.appid for game in games], ["504230"])

    def test_search_all_retries_fail(self):
        with mock.patch.object(storesearch, "RETRY_DELAY", 0):
            with mock.patch.object(
                    storesearch.urllib.request, "urlopen",
                    side_effect=OSError("timed out")) as patched:
                with self.assertRaises(storesearch.SearchError) as ctx:
                    storesearch.search("x", retries=2)
        self.assertEqual(patched.call_count, 2)
        self.assertIn("联网搜索不可用", str(ctx.exception))

    def test_search_bad_json(self):
        with mock.patch.object(storesearch.urllib.request, "urlopen",
                               return_value=_FakeResponse(b"<html>")):
            with self.assertRaises(storesearch.SearchError):
                storesearch.search("x")


@unittest.skipUnless(HAVE_PRESETS, "需要 app 目录（presets.py）")
class PresetsTest(unittest.TestCase):
    """本地常用游戏表：中英文与 appid 都能命中。"""

    def test_match_by_chinese_name(self):
        found = presets.match("杀戮尖塔")
        self.assertEqual([g.appid for g in found], ["646570"])

    def test_match_case_insensitive_english(self):
        found = presets.match("CELESTE")
        self.assertEqual(found[0].appid, "504230")

    def test_match_by_appid(self):
        found = presets.match("1794680")
        self.assertEqual(found[0].appid, "1794680")

    def test_no_match_and_empty(self):
        self.assertEqual(presets.match("不存在的游戏xyz"), [])
        self.assertEqual(presets.match("   "), [])

    def test_no_duplicate_appid(self):
        """重复 appid 会让同一游戏出两张卡片，必须拦住。"""
        appids = [appid for appid, _ in presets.PRESETS]
        self.assertEqual(len(appids), len(set(appids)))

    def test_covers_verified_games(self):
        """已经实机跑通的三个游戏必须在本地表里。"""
        got = {game.appid for game in presets.all_games()}
        self.assertTrue({"646570", "504230", "1794680"} <= got)


@unittest.skipUnless(HAVE_UI_THEME, "需要 tkinter（仅 UI 环境）")
class UiThemeScaleTest(unittest.TestCase):
    """字号缩放纯函数：小屏放大、上下限收敛。"""

    def test_small_screen_gets_bigger_font(self):
        small = ui_theme.fit_scale(1024, 600)
        base = ui_theme.fit_scale(1180, 760)
        self.assertGreater(small, base)
        self.assertGreaterEqual(base, 1.0)
        self.assertLessEqual(small, 1.6)
        self.assertGreaterEqual(small, 0.85)

    def test_user_scale_is_clamped(self):
        self.assertLessEqual(ui_theme.fit_scale(1180, 760, 10), 1.6)
        self.assertGreaterEqual(ui_theme.fit_scale(1180, 760, 0.01), 0.85)
        # 用户值 1.0 时不应改变自动缩放结果
        self.assertAlmostEqual(
            ui_theme.fit_scale(1024, 600, 1.0),
            ui_theme.fit_scale(1024, 600), places=6)


@unittest.skipUnless(HAVE_GAMEPAD, "需要 app 目录（gamepad.py）")
class GamepadTest(unittest.TestCase):
    """evdev 事件 → 逻辑动作（按真实的 struct input_event 布局喂数据）。"""

    def _pad(self):
        actions = []
        return gamepad.Gamepad(actions.append), actions

    def _pack(self, ev_type, code, value):
        fmt, _size = gamepad.event_struct()
        return struct.pack(fmt, 0, 0, ev_type, code, value)

    def test_event_struct_size(self):
        _fmt, size = gamepad.event_struct()
        self.assertIn(size, (16, 24))

    def test_x_button_is_backspace_and_y_is_log(self):
        """DroidDeck 虚拟手柄：X=0x133(307) → 退格，Y=0x134(308) → 日志/确定。

        FakeInputWriter.BTN_X=0x133 / BTN_Y=0x134 —— 和标准 evdev 的
        NORTH(307)/WEST(308) 命名不同，写反了实体手柄的 X 键就会去切日志页。
        """
        self.assertEqual(gamepad.BTN_ACTIONS.get(307), "backspace")
        self.assertEqual(gamepad.BTN_ACTIONS.get(308), "log")

    def test_button_press_triggers_and_release_does_not(self):
        pad, actions = self._pad()
        pad._consume(self._pack(1, 304, 1))   # BTN_SOUTH(A) 按下
        pad._consume(self._pack(1, 304, 0))   # 松开不该再触发
        self.assertEqual(actions, ["confirm"])

    def test_hat_direction_fires_once_then_clears(self):
        pad, actions = self._pad()
        pad._consume(self._pack(3, 16, -1))   # ABS_HAT0X = -1 → left
        pad._consume(self._pack(3, 16, -1))   # 同样值不重复触发
        self.assertEqual(actions, ["left"])
        pad._consume(self._pack(3, 16, 0))    # 松手 → 方向清空
        self.assertIsNone(pad._direction)

    def test_hat_vertical_direction(self):
        pad, actions = self._pad()
        pad._consume(self._pack(3, 17, 1))    # ABS_HAT0Y = 1 → down
        pad._consume(self._pack(3, 17, -1))   # 反向 → up
        self.assertEqual(actions, ["down", "up"])

    def test_hold_repeats_on_tick(self):
        pad, actions = self._pad()
        pad._consume(self._pack(3, 16, 1))    # right
        self.assertEqual(actions, ["right"])
        pad._repeat_at = 0                    # 模拟重复时间已到
        pad._tick()
        self.assertEqual(actions, ["right", "right"])

    def test_no_repeat_without_direction(self):
        pad, actions = self._pad()
        pad._tick()
        self.assertEqual(actions, [])

    def test_unknown_events_are_ignored(self):
        pad, actions = self._pad()
        pad._consume(self._pack(4, 4, 304))    # EV_MSC 扫描码
        pad._consume(self._pack(0, 0, 0))      # EV_SYN
        pad._consume(self._pack(1, 9999, 1))   # 未知键
        self.assertEqual(actions, [])

    def test_find_devices_never_raises(self):
        """没有 /dev/input 的开发机上也应安全返回空列表。"""
        self.assertIsInstance(gamepad.find_devices(), list)


@unittest.skipUnless(HAVE_SOFTKBD, "需要 tkinter（softkeyboard.py）")
class SoftKeyboardTest(unittest.TestCase):
    """自绘软键盘：默认位置、边界移动、按键回调。"""

    def setUp(self):
        import tkinter as tk

        self.root = tk.Tk()
        self.root.withdraw()
        self.events = []
        self.kbd = softkeyboard.SoftKeyboard(
            self.root, on_action=lambda a, v=None: self.events.append((a, v)))

    def tearDown(self):
        try:
            self.root.destroy()
        except Exception:  # noqa: BLE001
            pass

    def test_default_focus_is_q(self):
        row, col = self.kbd._pos
        self.assertEqual(softkeyboard.ROWS[row][col], "Q")

    def test_move_stays_inside_grid(self):
        for _ in range(50):
            self.kbd.move(-1, 0)
        self.assertEqual(self.kbd._pos[1], 0)
        for _ in range(50):
            self.kbd.move(1, 1)
        row, col = self.kbd._pos
        self.assertEqual(row, len(softkeyboard.ROWS) - 1)
        self.assertLess(col, len(softkeyboard.ROWS[row]))

    def test_press_current_emits_char(self):
        self.kbd._pos = (1, 0)          # Q
        self.kbd.press_current()
        self.assertEqual(self.events[-1], ("char", "Q"))

    def test_special_keys(self):
        for key in ("SPACE", "BACK", "CLEAR", "OK", "CANCEL"):
            self.kbd.press(key)
        self.assertEqual([e[0] for e in self.events],
                         ["char", "backspace", "clear", "ok", "cancel"])
        self.assertEqual(self.events[0][1], " ")


@unittest.skipUnless(HAVE_DIALOGS, "需要 tkinter（dialogs.py）")
class DialogsTest(unittest.TestCase):
    """自绘确认框：手柄左/右切按钮、A 确认、B 取消。"""

    def setUp(self):
        import tkinter as tk

        self.root = tk.Tk()
        self.root.withdraw()
        dialogs.set_root(self.root)

    def tearDown(self):
        dialogs.set_root(None)
        try:
            self.root.destroy()
        except Exception:  # noqa: BLE001
            pass

    def _dialog(self):
        return dialogs._Dialog(self.root, "标题", "内容",
                               [(True, "是"), (False, "否")],
                               cancel_value=False)

    def test_default_focus_is_first(self):
        dialog = self._dialog()
        self.assertEqual(dialog._index, 0)
        self.assertIs(dialog._values[dialog._index], True)

    def test_right_then_confirm_picks_second(self):
        dialog = self._dialog()
        dialog.handle("right")
        dialog.handle("confirm")
        self.assertIs(dialog.result, False)

    def test_back_is_cancel(self):
        dialog = self._dialog()
        dialog.handle("back")
        self.assertIs(dialog.result, False)

    def test_left_wraps_to_last(self):
        dialog = self._dialog()
        dialog.handle("left")
        self.assertEqual(dialog._index, len(dialog._values) - 1)

    def test_default_index_custom(self):
        """A3：default_index=1 时默认停在「否」（危险确认安全默认）。"""
        dialog = dialogs._Dialog(self.root, "标题", "内容",
                                 [(True, "是"), (False, "否")],
                                 cancel_value=False, default_index=1)
        self.assertEqual(dialog._index, 1)
        self.assertIs(dialog._values[dialog._index], False)

    def test_default_index_out_of_range_clamped(self):
        """default_index 越界时收敛到有效范围（不抛异常）。"""
        dialog = dialogs._Dialog(self.root, "标题", "内容",
                                 [(True, "确定")], cancel_value=True,
                                 default_index=5)
        self.assertEqual(dialog._index, 0)


def _fmt_size_quiet(num):
    """在无 tk 环境下也能测 _fmt_size（仅导入纯函数，不建窗口）。"""
    if not HAVE_UI_THEME:
        return None
    # 从 app 目录导入 main 会拉起 tkinter 依赖，这里直接以源码方式取函数
    import importlib.util
    path = Path(__file__).resolve().parent.parent / "app" / "main.py"
    spec = importlib.util.spec_from_file_location("sff_main_fmt", path)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception:  # noqa: BLE001 - 无 tk 环境下导入失败则跳过
        return None
    return module._fmt_size


@unittest.skipUnless(HAVE_UI_THEME, "需要 tkinter 环境（main._fmt_size）")
class FmtSizeTest(unittest.TestCase):
    """B4：字节 → 人类可读单位的边界值。"""

    def test_boundaries(self):
        import importlib.util
        path = Path(__file__).resolve().parent.parent / "app" / "main.py"
        spec = importlib.util.spec_from_file_location("sff_main_fmt", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        fmt = module._fmt_size
        self.assertEqual(fmt(0), "0 B")
        self.assertEqual(fmt(1023), "1023 B")
        self.assertEqual(fmt(1024), "1.0 KB")
        self.assertEqual(fmt(1024 * 1024), "1.0 MB")
        self.assertEqual(fmt(1024 * 1024 * 1024), "1.0 GB")
        self.assertEqual(fmt(None), "-")
        self.assertEqual(fmt("bad"), "-")


@unittest.skipUnless(HAVE_GAMEPAD, "需要 app 目录（gamepad.py）")
class GamepadRobustTest(unittest.TestCase):
    """C1-C5 健壮性：capability 过滤安全、摇杆/帽子分离、长按加速、EOF。"""

    def _pack(self, ev_type, code, value):
        fmt, _size = gamepad.event_struct()
        return struct.pack(fmt, 0, 0, ev_type, code, value)

    def test_find_devices_safe_on_devmachine(self):
        """无 /dev/input 的机器上必须返回 []（C1/C5 回退路径）。"""
        result = gamepad.find_devices()
        self.assertIsInstance(result, list)

    def test_stick_and_hat_are_separate(self):
        """C2：摇杆方向写 _stick，不污染 _hat；hat 优先。"""
        pad, actions = gamepad.Gamepad.__new__(gamepad.Gamepad), None
        pad._on_action = actions = []
        pad._on_log = None
        pad._on_debug = None
        pad._fmt, pad._size = gamepad.event_struct()
        pad._hat = [0, 0]
        pad._stick = [0, 0]
        pad._direction = None
        pad._repeat_at = 0.0
        pad._hold_since = 0.0
        pad._stick_range = {"min": -32768, "max": 32767}

        # 摇杆推到右（幅度超阈值）→ 方向 right，但 _hat 保持 [0, 0]
        pad._consume(self._pack(3, 0, 32767))
        self.assertEqual(pad._direction, "right")
        self.assertEqual(pad._hat, [0, 0])
        self.assertEqual(pad._stick, [1, 0])

        # 摇杆回中 → 方向清空
        pad._consume(self._pack(3, 0, 0))
        self.assertIsNone(pad._direction)
        self.assertEqual(pad._stick, [0, 0])

    def test_hat_overrides_stick(self):
        """C2：hat 有方向时优先于摇杆（hat 清零前摇杆不抢方向）。"""
        pad = gamepad.Gamepad.__new__(gamepad.Gamepad)
        pad._on_action = []
        pad._on_log = None
        pad._on_debug = None
        pad._fmt, pad._size = gamepad.event_struct()
        pad._hat = [0, 0]
        pad._stick = [0, 0]
        pad._direction = None
        pad._repeat_at = 0.0
        pad._hold_since = 0.0
        pad._stick_range = {"min": -32768, "max": 32767}

        # 摇杆推右
        pad._consume(self._pack(3, 0, 32767))
        self.assertEqual(pad._direction, "right")
        # 再按 hat 左 → 方向切到 left（hat 优先）
        pad._consume(self._pack(3, 16, -1))
        self.assertEqual(pad._direction, "left")
        self.assertEqual(pad._hat, [-1, 0])

    def test_repeat_accelerates(self):
        """C3：首段间隔 0.14s，持续按住 1.5s 后加速到 0.07s。"""
        self.assertEqual(gamepad.REPEAT_INTERVAL, 0.14)
        self.assertEqual(gamepad.REPEAT_FAST_INTERVAL, 0.07)
        # 加速阈值（按住 1.5s）应大于首段重复间隔（0.14s）
        self.assertGreater(gamepad.REPEAT_FAST_AFTER,
                           gamepad.REPEAT_INTERVAL)
        self.assertGreater(gamepad.REPEAT_FAST_AFTER,
                           gamepad.REPEAT_FAST_INTERVAL)

        pad, actions = gamepad.Gamepad([]), None
        actions = []
        pad._on_action = actions.append
        pad._direction = "right"
        pad._hold_since = 10.0
        pad._repeat_at = 0.0

        # 刚按住不久（held < 1.5s，假设 now≈0）：用首段间隔
        pad._tick()
        self.assertEqual(actions[-1], "right")

    def test_repeat_at_semantics_unchanged(self):
        """兼容：置 _repeat_at=0 后调 _tick() 必须立刻触发一次。"""
        pad, actions = gamepad.Gamepad([]), None
        actions = []
        pad._on_action = actions.append
        pad._direction = "down"
        pad._repeat_at = 0.0
        pad._tick()
        self.assertEqual(actions, ["down"])

    def test_find_devices_capability_filter_runs(self):
        """C1：在有 /dev/input 的机器上 capability 过滤不抛异常。"""
        result = gamepad.find_devices()
        for path, label in result:
            self.assertTrue(str(path).startswith("/dev/input/event"))


class VerifyTest(unittest.TestCase):
    """sff_dd.verify：已装游戏的「验证文件完整性 + 自动修复」（Steam 同款）。"""

    KEY = "00" * 32      # 文件名未加密的测试 manifest，key 只需 64 位 hex

    @staticmethod
    def _manifest(td, plain, fname="a.bin"):
        mp = Path(td) / "1_2.manifest"
        mp.write_bytes(_make_manifest_one_chunk(1, 2, fname, plain))
        return mp

    def test_verify_depot_ok(self):
        plain = b"v" * 300
        with tempfile.TemporaryDirectory() as td:
            mp = self._manifest(td, plain)
            game = Path(td) / "game"
            game.mkdir()
            (game / "a.bin").write_bytes(plain)
            r = verify.verify_depot(mp, self.KEY, "1", game, repair=True)
            self.assertEqual(r["checked"], 1)
            self.assertEqual(r["bad"], 0)
            self.assertEqual(r["repaired"], 0)

    def test_verify_depot_repairs_corrupt(self):
        """内容被改坏（同长度）→ 校验发现 → 自动重下写回。"""
        plain = b"v" * 300
        with tempfile.TemporaryDirectory() as td:
            mp = self._manifest(td, plain)
            game = Path(td) / "game"
            game.mkdir()
            (game / "a.bin").write_bytes(b"?" * len(plain))
            with mock.patch.object(chunk_dl.cdn, "fetch_chunk",
                                   return_value=plain):
                r = verify.verify_depot(mp, self.KEY, "1", game, repair=True)
            self.assertEqual(r["bad"], 1)
            self.assertEqual(r["repaired"], 1)
            self.assertEqual(r["failed"], 0)
            self.assertEqual((game / "a.bin").read_bytes(), plain)

    def test_verify_depot_repairs_missing_file(self):
        """整个文件缺失 → 校验失败 → 修复要能新建文件并写入。"""
        plain = b"v" * 300
        with tempfile.TemporaryDirectory() as td:
            mp = self._manifest(td, plain)
            game = Path(td) / "game"
            game.mkdir()
            with mock.patch.object(chunk_dl.cdn, "fetch_chunk",
                                   return_value=plain):
                r = verify.verify_depot(mp, self.KEY, "1", game, repair=True)
            self.assertEqual(r["bad"], 1)
            self.assertEqual(r["repaired"], 1)
            self.assertEqual((game / "a.bin").read_bytes(), plain)

    def test_verify_depot_bad_key_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            mp = self._manifest(td, b"v" * 10)
            with self.assertRaises(ValueError):
                verify.verify_depot(mp, "00", "1", td)

    def test_find_manifest_in_depotcache(self):
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "depotcache"
            cache.mkdir()
            f = cache / "1_2.manifest"
            f.write_bytes(b"x")
            self.assertEqual(verify.find_manifest(td, "1", "2"), f)
            self.assertIsNone(verify.find_manifest(td, "1", "3"))

    def test_verify_emits_progress_with_bytes(self):
        """校验要发结构化进度（bytes/bytes_total）——队列页的进度条靠它。"""
        plain = b"v" * 300
        with tempfile.TemporaryDirectory() as td:
            mp = self._manifest(td, plain)
            game = Path(td) / "game"
            game.mkdir()
            (game / "a.bin").write_bytes(plain)
            events = []
            r = verify.verify_depot(mp, self.KEY, "1", game,
                                    progress=events.append)
            self.assertEqual(r["bytes_total"], 300)
            kinds = [e.get("type") for e in events if isinstance(e, dict)]
            self.assertIn("verify_start", kinds)
            self.assertIn("verify_progress", kinds)
            prog = [e for e in events
                    if isinstance(e, dict) and e.get("type") == "verify_progress"]
            self.assertEqual(prog[-1]["done"], 1)
            self.assertEqual(prog[-1]["total"], 1)
            self.assertEqual(prog[-1]["bytes"], 300)
            self.assertEqual(prog[-1]["bytes_total"], 300)

    def test_verify_game_accumulates_bytes_across_depots(self):
        """多 depot：后一个 depot 的字节进度要接在前一个的 base 上，进度条不倒退。"""
        p1, p2 = b"a" * 100, b"b" * 200
        with tempfile.TemporaryDirectory() as td:
            m1 = Path(td) / "1_1.manifest"
            m1.write_bytes(_make_manifest_one_chunk(1, 1, "a.bin", p1))
            m2 = Path(td) / "2_2.manifest"
            m2.write_bytes(_make_manifest_one_chunk(2, 2, "b.bin", p2))
            game = Path(td) / "game"
            game.mkdir()
            (game / "a.bin").write_bytes(p1)
            (game / "b.bin").write_bytes(p2)
            events = []
            with mock.patch.object(
                    verify, "find_manifest",
                    side_effect=lambda root, d, g: m1 if str(d) == "1" else m2), \
                    mock.patch.object(verify.library, "describe",
                                      return_value={"game_dir": str(game)}), \
                    mock.patch.object(verify.library, "list_acf_depots",
                                      return_value={"1": "1", "2": "2"}), \
                    mock.patch.object(verify.depotkeys, "get_keys",
                                      return_value={"1": self.KEY,
                                                    "2": self.KEY}):
                r = verify.verify_game("100", td, repair=False,
                                       progress=events.append)
            self.assertEqual(r["checked"], 2)
            prog = [e for e in events
                    if isinstance(e, dict) and e.get("type") == "verify_progress"]
            self.assertEqual(prog[-1]["bytes"], 300)
            self.assertEqual(prog[-1]["bytes_total"], 300)
            starts = [e for e in events
                      if isinstance(e, dict) and e.get("type") == "verify_start"]
            self.assertEqual([s["bytes"] for s in starts], [0, 100])

    def test_verify_depot_truncates_oversize_tail(self):
        """0.1.50：文件比本 depot 期望大（前版尾字节）→ 修复时截断，chunk 仍通过。"""
        plain = b"v" * 300
        with tempfile.TemporaryDirectory() as td:
            mp = self._manifest(td, plain)
            game = Path(td) / "game"
            game.mkdir()
            (game / "a.bin").write_bytes(plain + b"Z" * 100)
            r = verify.verify_depot(mp, self.KEY, "1", game, repair=True)
            self.assertEqual(r["bad"], 0)
            self.assertEqual((game / "a.bin").stat().st_size, 300)

    def test_verify_game_merged_mapping_skips_shadowed(self):
        """0.1.50：同名文件以后面的 depot 为准；前面 depot 不再校验它。"""
        p1, p2 = b"a" * 100, b"b" * 200
        with tempfile.TemporaryDirectory() as td:
            m1 = Path(td) / "1_1.manifest"
            m1.write_bytes(_make_manifest_one_chunk(1, 1, "same.bin", p1))
            m2 = Path(td) / "2_2.manifest"
            m2.write_bytes(_make_manifest_one_chunk(2, 2, "same.bin", p2))
            game = Path(td) / "game"
            game.mkdir()
            (game / "same.bin").write_bytes(p2)
            with mock.patch.object(
                    verify, "find_manifest",
                    side_effect=lambda root, d, g: m1 if str(d) == "1" else m2), \
                    mock.patch.object(verify.library, "describe",
                                      return_value={"game_dir": str(game)}), \
                    mock.patch.object(verify.library, "list_acf_depots",
                                      return_value={"1": "1", "2": "2"}), \
                    mock.patch.object(verify.depotkeys, "get_keys",
                                      return_value={"1": self.KEY,
                                                    "2": self.KEY}):
                r = verify.verify_game("100", td, repair=False)
            self.assertEqual(r["checked"], 1)
            self.assertEqual(r["bad"], 0)
            self.assertTrue(any(x.get("skipped") == "shadowed"
                                for x in r["depots"]))

    def test_verify_game_prefers_cn_depot_on_conflict(self):
        """0.1.51：同名文件冲突时 CN 版胜出（与安装的归属规则一致）。"""
        p1, p2 = b"c" * 100, b"u" * 100
        with tempfile.TemporaryDirectory() as td:
            m1 = Path(td) / "1_1.manifest"
            m1.write_bytes(_make_manifest_shared_chunk(
                1, 1, ["GSDK_CN/Steam/gsdk.dll", "same.bin"], p1))
            m2 = Path(td) / "2_2.manifest"
            m2.write_bytes(_make_manifest_shared_chunk(
                2, 2, ["GSDK_US/Steam/gsdk.dll", "same.bin"], p2))
            game = Path(td) / "game"
            (game / "GSDK_CN" / "Steam").mkdir(parents=True)
            (game / "GSDK_US" / "Steam").mkdir(parents=True)
            (game / "same.bin").write_bytes(p1)
            (game / "GSDK_CN" / "Steam" / "gsdk.dll").write_bytes(p1)
            (game / "GSDK_US" / "Steam" / "gsdk.dll").write_bytes(p2)
            with mock.patch.object(
                    verify, "find_manifest",
                    side_effect=lambda root, d, g: m1 if str(d) == "1" else m2), \
                    mock.patch.object(verify.library, "describe",
                                      return_value={"game_dir": str(game)}), \
                    mock.patch.object(verify.library, "list_acf_depots",
                                      return_value={"1": "1", "2": "2"}), \
                    mock.patch.object(verify.depotkeys, "get_keys",
                                      return_value={"1": self.KEY,
                                                    "2": self.KEY}):
                r = verify.verify_game("100", td, repair=False)
            self.assertEqual(r["checked"], 3)
            self.assertEqual(r["bad"], 0)


if __name__ == "__main__":
    unittest.main()
