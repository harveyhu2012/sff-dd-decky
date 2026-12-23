# -*- coding: utf-8 -*-
"""D 加密授权（ticket_auth / ticket_store / main RPC）离线单测。"""

import asyncio
import base64
import hashlib
import json
import os
import struct
import sys
import tempfile
import time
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
    _stub.DECKY_PLUGIN_RUNTIME_DIR = tempfile.mkdtemp(prefix="sff-ticket-test-")
    sys.modules["decky"] = _stub

from sff_dd import _aes_native  # noqa: E402
from sff_dd import ticket_auth as ta  # noqa: E402
from sff_dd import ticket_store as ts  # noqa: E402

APP_ID = 100001
STEAM_ID = 76561198000000001
STEAM_ID_2 = 76561198000000002
CW_SEED = (b"af0a3329787c9e6a6f3a1b69f841fd09a67cdfcade8b182d67a4442357815f60")


def _varint(value):
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _f_varint(num, value):
    return _varint((num << 3) | 0) + _varint(value)


def _f_bytes(num, data):
    return _varint((num << 3) | 2) + _varint(len(data)) + data


def make_eticket(inner=None, version=2):
    if inner is None:
        inner = bytes(range(128))
    return (_f_varint(1, version) + _f_varint(2, 123456) + _f_varint(3, 0)
            + _f_varint(4, len(inner)) + _f_bytes(5, inner))


def make_app_ticket(app_id=APP_ID, steam_id=STEAM_ID, length=48):
    data = bytearray(length)
    # 头部偏移表指向尾部（值不是 AppID，走 offset 16 兜底，贴近真实样本）
    struct.pack_into("<I", data, 0, length - 4)
    struct.pack_into("<I", data, 4, 4)
    struct.pack_into("<Q", data, 8, steam_id)
    struct.pack_into("<I", data, 16, app_id)
    struct.pack_into("<I", data, length - 4, 1234)
    return bytes(data)


def make_ticket(app_id=APP_ID, steam_id=STEAM_ID, e_ticket=None):
    return ta.validate_ticket_parts(
        app_id, make_app_ticket(app_id, steam_id),
        e_ticket if e_ticket is not None else make_eticket())


def make_txt(ticket, header="", eol="\n"):
    lines = []
    if header:
        lines.append(header)
    lines += [
        "appid: {}".format(ticket.app_id),
        "appticket ({} bytes): {}".format(
            len(ticket.app_ticket), ticket.app_ticket.hex()),
        "eticket ({} bytes): {}".format(
            len(ticket.e_ticket), ticket.e_ticket.hex()),
    ]
    return eol.join(lines) + eol


def custom_cw(obj, created, iv=b"0123456789abcdef"):
    json_bytes = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    clear = b"CWSQ" + struct.pack("<Q", created) + struct.pack(
        "<I", len(json_bytes)) + json_bytes
    key = hashlib.sha256(CW_SEED).digest()
    return iv + _aes_native.encrypt_cbc(key, iv, clear)


def cw_obj(ticket, created=1798000000, expires=None, version="3.0",
           steam_id=None, sizes=None):
    if expires is None:
        expires = created + 1800
    return {
        "format_version": version,
        "metadata": {
            "appid": ticket.app_id,
            "steam_id": ticket.steam_id if steam_id is None else steam_id,
            "created_timestamp": created,
            "expires_timestamp": expires,
        },
        "auth_data": {
            "app_ticket": ticket.app_ticket.hex(),
            "encrypted_ticket": ticket.e_ticket.hex(),
            "ticket_sizes": sizes or {
                "app_ticket": len(ticket.app_ticket),
                "encrypted_ticket": len(ticket.e_ticket),
            },
        },
        "lua_script": {"enabled": False, "content": ""},
        "extensions": {},
    }


class TicketAuthTest(unittest.TestCase):
    def test_aes_cbc_roundtrip(self):
        key = hashlib.sha256(b"k").digest()
        iv = b"0123456789abcdef"
        for length in (0, 1, 15, 16, 31, 100):
            plain = bytes((i * 7) & 0xFF for i in range(length))
            enc = _aes_native.encrypt_cbc(key, iv, plain)
            self.assertEqual(len(enc) % 16, 0)
            self.assertEqual(_aes_native.decrypt_cbc(key, iv, enc), plain)
        with self.assertRaises(ValueError):
            _aes_native.decrypt_cbc(key, iv, b"not-cipher")

    def test_txt_roundtrip_header_bom_and_crlf(self):
        t = make_ticket()
        text = "\ufeff" + make_txt(
            t, header="Extracted by FlSteamLua. Use before expiry.",
            eol="\r\n")
        parsed = ta.parse_ticket_text(text)
        self.assertEqual(parsed.app_id, t.app_id)
        self.assertEqual(parsed.steam_id, t.steam_id)
        self.assertEqual(parsed.app_ticket, t.app_ticket)
        self.assertEqual(parsed.e_ticket, t.e_ticket)
        self.assertEqual(parsed.source, "txt")
        exported = ta.export_ticket_text(parsed)
        again = ta.parse_ticket_text(exported)
        self.assertEqual(again.app_ticket, t.app_ticket)
        self.assertEqual(again.e_ticket, t.e_ticket)

    def test_txt_rejects_bad_inputs(self):
        t = make_ticket()
        good = make_txt(t)
        lines = good.strip().splitlines()
        cases = [
            (good + "garbage line\n", "无法识别"),
            (good + "appid: 99\n", "重复 AppID"),
            (good.replace(
                "appticket ({} bytes)".format(len(t.app_ticket)),
                "appticket ({} bytes)".format(len(t.app_ticket) + 1)),
             "字节数"),
            ("\n".join(lines[:2]) + "\n", "缺少"),
            (good.replace(t.app_ticket.hex(), "zz" + t.app_ticket.hex()[2:]),
             "无法识别"),
        ]
        for text, needle in cases:
            with self.assertRaises(ta.TicketFormatError) as ctx:
                ta.parse_ticket_text(text)
            self.assertIn(needle, str(ctx.exception))
        with self.assertRaises(ta.TicketFormatError):
            ta.parse_ticket_text("x" * (ta.MAX_TICKET_FILE_BYTES + 1))

    def test_txt_embedded_appid_missing_or_bad_eticket(self):
        bad_app = bytearray(make_app_ticket())
        struct.pack_into("<I", bad_app, 16, 999)
        with self.assertRaises(ta.TicketFormatError):
            ta.parse_ticket_text(
                "appid: {}\nappticket ({} bytes): {}\neticket ({} bytes): {}\n"
                .format(APP_ID, len(bad_app), bytes(bad_app).hex(),
                        len(make_eticket()), make_eticket().hex()))
        with self.assertRaises(ta.TicketFormatError):
            ta.validate_ticket_parts(APP_ID, make_app_ticket(),
                                     b"\xff\xff\xff")
        with self.assertRaises(ta.TicketFormatError):
            ta.validate_ticket_parts(
                APP_ID, make_app_ticket(), make_eticket(inner=b""))

    def test_locate_embedded_app_id_table_priority(self):
        data = bytearray(40)
        struct.pack_into("<I", data, 0, 20)
        struct.pack_into("<I", data, 4, 4)
        struct.pack_into("<Q", data, 8, STEAM_ID)
        struct.pack_into("<I", data, 20, APP_ID)
        self.assertEqual(ta.locate_embedded_app_id(bytes(data), APP_ID), 20)
        data2 = bytearray(40)
        struct.pack_into("<Q", data2, 8, STEAM_ID)
        struct.pack_into("<I", data2, 16, APP_ID)
        self.assertEqual(ta.locate_embedded_app_id(bytes(data2), APP_ID), 16)
        self.assertEqual(ta.locate_embedded_app_id(bytes(data2), 777), -1)

    def test_cw_roundtrip_and_expiry_is_advisory(self):
        t = make_ticket()
        raw = ta.encode_cw(t, created_at=1798000000, iv=b"0123456789abcdef")
        parsed = ta.parse_cw_bytes(raw)
        self.assertEqual(parsed.source, "cw")
        self.assertEqual(parsed.format_version, "3.0")
        self.assertEqual(parsed.app_id, t.app_id)
        self.assertEqual(parsed.steam_id, t.steam_id)
        self.assertEqual(parsed.created_at, 1798000000)
        self.assertEqual(parsed.expires_at, 1798000000 + 1800)
        self.assertFalse(parsed.is_expired(1798001799))
        self.assertTrue(parsed.is_expired(1798001800))
        summary = ta.ticket_summary(parsed, now=1798001800)
        self.assertTrue(summary["expired"])
        self.assertEqual(summary["remainingSeconds"], 0)

    def test_cw_error_kinds(self):
        t = make_ticket()
        valid = ta.encode_cw(t, created_at=1798000000, iv=b"0123456789abcdef")
        with self.assertRaises(ta.CwAuthorizationError) as ctx:
            ta.parse_cw_bytes(valid[:-1])
        self.assertEqual(ctx.exception.kind, "invalid_file")
        with self.assertRaises(ta.CwAuthorizationError) as ctx:
            ta.parse_cw_bytes(bytes([valid[0] ^ 0xFF]) + valid[1:])
        self.assertEqual(ctx.exception.kind, "decrypt")
        with self.assertRaises(ta.CwAuthorizationError) as ctx:
            ta.parse_cw_bytes(custom_cw(
                cw_obj(t, version="2.0"), 1798000000))
        self.assertEqual(ctx.exception.kind, "unsupported_version")
        for obj, created in [
            (cw_obj(t, steam_id=STEAM_ID_2), 1798000000),
            (cw_obj(t, sizes={"app_ticket": 1, "encrypted_ticket": 1}),
             1798000000),
            (cw_obj(t, expires=1797999999), 1798000000),
            (cw_obj(t, created=1798000001), 1798000000),
        ]:
            with self.assertRaises(ta.CwAuthorizationError) as ctx:
                ta.parse_cw_bytes(custom_cw(obj, created))
            self.assertEqual(ctx.exception.kind, "invalid_file")

    def test_parse_ticket_file_by_extension(self):
        t = make_ticket()
        with tempfile.TemporaryDirectory() as td:
            txt = Path(td) / "tickets.txt"
            txt.write_text(make_txt(t), encoding="utf-8")
            cw = Path(td) / "t.wc"
            cw.write_bytes(ta.encode_cw(t, created_at=1798000000))
            with self.assertRaises(ta.TicketFormatError):
                ta.parse_ticket_file(str(cw.rename(Path(td) / "t.bin")))
            cw2 = Path(td) / "t.cw"
            cw2.write_bytes(ta.encode_cw(t, created_at=1798000000))
            self.assertEqual(ta.parse_ticket_file(str(cw2)).source, "cw")
            self.assertEqual(ta.parse_ticket_file(str(txt)).source, "txt")
            with self.assertRaises(ta.TicketFormatError):
                ta.parse_ticket_input("", "")

    def test_real_fixtures_if_present(self):
        root = _PLUGIN_ROOT.parent / "DEBUG" / "ticket"
        txt = root / "tickets.txt"
        cw = root / "2358720.cw"
        if txt.is_file():
            t = ta.parse_ticket_file(str(txt))
            self.assertEqual(t.app_id, 2852190)
            self.assertEqual(t.source, "txt")
        if cw.is_file():
            t = ta.parse_ticket_file(str(cw))
            self.assertEqual(t.app_id, 2358720)
            self.assertEqual(t.source, "cw")
            self.assertEqual(t.expires_at - t.created_at, 1800)


class TicketStoreTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        root = Path(self._td.name)
        self.sls = str(root / "SLSsteam")
        self.base = str(root / "tickets")
        self.t1 = make_ticket(APP_ID, STEAM_ID)
        self.t2 = make_ticket(APP_ID, STEAM_ID_2)
        os.makedirs(os.path.join(self.sls, "cache"), exist_ok=True)

    def tearDown(self):
        self._td.cleanup()

    def _raw(self, appid=APP_ID):
        return ts._capture_raw_pair(self.sls, appid)

    def test_apply_writes_sls_yaml_and_records(self):
        res = ts.apply_ticket(self.t1, self.sls, self.base, game_name="Game")
        self.assertEqual(res["appId"], str(APP_ID))
        self.assertEqual(res["ownerSteamId"], str(STEAM_ID))
        self.assertEqual(res["yamlSteamId"], str(STEAM_ID))
        self.assertFalse(res["identityMismatch"])
        self.assertTrue(res["backupId"].startswith("backups/{}/".format(APP_ID)))
        tp = Path(ts.ticket_path(self.sls, APP_ID))
        ep = Path(ts.encrypted_ticket_path(self.sls, APP_ID))
        text_t = tp.read_text(encoding="utf-8")
        text_e = ep.read_text(encoding="utf-8")
        lines_t = text_t.strip().splitlines()
        self.assertEqual(lines_t[0], "steamId: {}".format(STEAM_ID))
        self.assertTrue(lines_t[1].startswith("ticket: "))
        self.assertEqual(base64.b64decode(lines_t[1].split(": ", 1)[1]),
                         self.t1.app_ticket)
        lines_e = text_e.strip().splitlines()
        self.assertEqual(lines_e[0], "steamId: {}".format(STEAM_ID))
        self.assertTrue(lines_e[1].startswith("encryptedTicket: "))
        self.assertEqual(base64.b64decode(lines_e[1].split(": ", 1)[1]),
                         self.t1.e_ticket)
        self.assertEqual(lines_e[2], "version: 2")
        state = ts.read_cache_state(self.sls, APP_ID)
        self.assertEqual(state["status"], "full")
        self.assertTrue(state["full"])
        self.assertEqual(state["ownerSteamId"], str(STEAM_ID))
        self.assertNotIn("_raw", state["ticket"])
        self.assertNotIn("data", state["ticket"])
        records = ts.load_records(self.base)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["operation"], "apply")
        self.assertEqual(records[0]["source"], "txt")
        backups = ts.list_backups(self.base)
        self.assertEqual(backups[0]["operation"], "apply")
        self.assertFalse(backups[0]["hasTicket"])
        self.assertFalse(backups[0]["hasEncrypted"])

    def test_identity_modes(self):
        ts.apply_ticket(self.t1, self.sls, self.base)
        # preserve：沿用现有缓存身份（此时为 t1 所有者）
        r1 = ts.apply_ticket(self.t2, self.sls, self.base, identity="preserve")
        self.assertEqual(r1["yamlSteamId"], str(STEAM_ID))
        self.assertTrue(r1["identityMismatch"])
        state = ts.read_cache_state(self.sls, APP_ID)
        self.assertEqual(state["ownerSteamId"], str(STEAM_ID_2))
        self.assertEqual(state["yamlSteamId"], str(STEAM_ID))
        self.assertTrue(state["identityMismatch"])
        # current
        r2 = ts.apply_ticket(self.t1, self.sls, self.base, identity="current",
                             current_steam_id="76561198000000099")
        self.assertEqual(r2["yamlSteamId"], "76561198000000099")
        self.assertTrue(r2["identityMismatch"])
        with self.assertRaises(ts.TicketStoreError) as ctx:
            ts.apply_ticket(self.t1, self.sls, self.base, identity="current")
        self.assertEqual(ctx.exception.code, "no_current_account")
        with self.assertRaises(ts.TicketStoreError) as ctx:
            ts.apply_ticket(self.t1, self.sls, self.base, identity="bogus")
        self.assertEqual(ctx.exception.code, "invalid_identity")

    def test_apply_failure_rolls_back(self):
        ts.apply_ticket(self.t1, self.sls, self.base)
        before = self._raw()
        orig = ts._atomic_write_bytes
        state = {"failed": False}

        def flaky(path, data, mode=0o600):
            if (not state["failed"]
                    and Path(path).name.startswith("encryptedTicket_")):
                state["failed"] = True
                raise OSError("disk full")
            return orig(path, data, mode)

        with mock.patch.object(ts, "_atomic_write_bytes", side_effect=flaky):
            with self.assertRaises(ts.TicketStoreError) as ctx:
                ts.apply_ticket(self.t2, self.sls, self.base)
        self.assertEqual(ctx.exception.code, "write_failed")
        self.assertIn("已回滚", str(ctx.exception))
        after = self._raw()
        self.assertEqual(after["ticket"], before["ticket"])
        self.assertEqual(after["encryptedTicket"], before["encryptedTicket"])
        self.assertEqual(ts.read_cache_state(self.sls, APP_ID)["ownerSteamId"],
                         str(STEAM_ID))

    def test_state_detects_partial_invalid_and_version(self):
        self.assertEqual(ts.read_cache_state(self.sls, APP_ID)["status"], "none")
        ts.apply_ticket(self.t1, self.sls, self.base)
        ep = Path(ts.encrypted_ticket_path(self.sls, APP_ID))
        tp = Path(ts.ticket_path(self.sls, APP_ID))
        orig_e = ep.read_bytes()
        ep.write_bytes(orig_e.replace(b"version: 2", b"version: 1"))
        st = ts.read_cache_state(self.sls, APP_ID)
        self.assertEqual(st["status"], "invalid")
        self.assertFalse(st["full"])
        self.assertIn("version", st["error"])
        ep.unlink()
        self.assertEqual(ts.read_cache_state(self.sls, APP_ID)["status"],
                         "partial")
        tp.write_text("steamId: 1\nticket: !!!\n", encoding="utf-8")
        self.assertEqual(ts.read_cache_state(self.sls, APP_ID)["status"],
                         "invalid")

    def test_export_build_and_formats(self):
        with self.assertRaises(ts.TicketStoreError) as ctx:
            ts.build_export_ticket(self.sls, APP_ID)
        self.assertEqual(ctx.exception.code, "ticket_cache_incomplete")
        ts.apply_ticket(self.t1, self.sls, self.base, identity="current",
                        current_steam_id="76561198000000099")
        built = ts.build_export_ticket(self.sls, APP_ID)
        self.assertEqual(built.steam_id, STEAM_ID)  # 导出用 AppTicket 内嵌所有者
        txt = ts.export_ticket_bytes(built, "txt").decode("utf-8")
        again = ta.parse_ticket_text(txt)
        self.assertEqual(again.app_ticket, self.t1.app_ticket)
        cw = ts.export_ticket_bytes(built, "cw", created_at=1798000000)
        parsed = ta.parse_cw_bytes(cw)
        self.assertEqual(parsed.steam_id, STEAM_ID)
        self.assertEqual(parsed.expires_at, 1798001800)
        with self.assertRaises(ts.TicketStoreError):
            ts.export_ticket_bytes(built, "bin")
        with tempfile.TemporaryDirectory() as td:
            out = ts.write_export_file(str(Path(td) / "a.cw"), cw)
            self.assertEqual(Path(out).read_bytes(), cw)

    def test_clear_suppress_auto_restore_and_capture(self):
        ts.apply_ticket(self.t1, self.sls, self.base, game_name="Game")
        self.assertEqual(ts.auto_capture(self.sls, self.base,
                                         names={str(APP_ID): "Game"}),
                         [str(APP_ID)])
        self.assertEqual(ts.auto_capture(self.sls, self.base), [])
        snap_meta = ts.load_snapshot_meta(self.base, APP_ID)
        self.assertTrue(snap_meta["exists"])
        res = ts.clear_ticket(self.sls, self.base, APP_ID, game_name="Game")
        self.assertTrue(res["changed"])
        self.assertTrue(res["suppressed"])
        self.assertEqual(ts.read_cache_state(self.sls, APP_ID)["status"], "none")
        self.assertTrue(ts.load_state(self.base)["suppressed"])
        out = ts.auto_restore(self.sls, self.base, [str(APP_ID)])
        self.assertEqual(out["restored"], [])
        # 关闭自动恢复时同样不恢复
        ts.set_auto_restore(self.base, False)
        state_data = ts.load_state(self.base)
        state_data["suppressed"].clear()
        ts._save_state(self.base, state_data)
        out = ts.auto_restore(self.sls, self.base, [str(APP_ID)])
        self.assertEqual(out["restored"], [])
        ts.set_auto_restore(self.base, True)
        out = ts.auto_restore(self.sls, self.base,
                              [str(APP_ID)], names={str(APP_ID): "Game"})
        self.assertEqual([r["appId"] for r in out["restored"]], [str(APP_ID)])
        self.assertTrue(ts.read_cache_state(self.sls, APP_ID)["full"])
        records = ts.load_records(self.base)
        self.assertEqual(records[0]["operation"], "auto_restore")

    def test_auto_capture_clears_manual_clear_suppression(self):
        ts.apply_ticket(self.t1, self.sls, self.base)
        raw_before = self._raw()
        ts.capture_snapshot(self.sls, self.base, APP_ID)
        ts.clear_ticket(self.sls, self.base, APP_ID)
        self.assertIn(str(APP_ID), ts.load_state(self.base)["suppressed"])
        # 模拟 SLS 重新写出完整缓存
        ts._replace_cache_files(self.sls, APP_ID, raw_before)
        changed = ts.auto_capture(self.sls, self.base)
        self.assertEqual(changed, [])
        self.assertNotIn(str(APP_ID), ts.load_state(self.base)["suppressed"])

    def test_auto_restore_does_not_overwrite_full_cache(self):
        ts.set_auto_restore(self.base, True)
        ts.apply_ticket(self.t1, self.sls, self.base)
        ts.capture_snapshot(self.sls, self.base, APP_ID)
        ts.apply_ticket(self.t2, self.sls, self.base)
        out = ts.auto_restore(self.sls, self.base, [str(APP_ID)])
        self.assertEqual(out["restored"], [])
        state = ts.read_cache_state(self.sls, APP_ID)
        self.assertEqual(state["ownerSteamId"], str(STEAM_ID_2))

    def test_restore_backup_snapshot_and_traversal(self):
        r1 = ts.apply_ticket(self.t1, self.sls, self.base)
        r2 = ts.apply_ticket(self.t2, self.sls, self.base)
        self.assertEqual(ts.read_cache_state(self.sls, APP_ID)["ownerSteamId"],
                         str(STEAM_ID_2))
        # r2 的备份是写入 t2 之前的 t1
        res = ts.restore_backup(self.base, self.sls, r2["backupId"])
        self.assertTrue(res["changed"])
        self.assertEqual(ts.read_cache_state(self.sls, APP_ID)["ownerSteamId"],
                         str(STEAM_ID))
        # 恢复 r1 的备份（原本不存在）→ 清空缓存
        res = ts.restore_backup(self.base, self.sls, r1["backupId"])
        self.assertFalse(res["hasTicket"])
        self.assertEqual(ts.read_cache_state(self.sls, APP_ID)["status"], "none")
        # 快照恢复
        ts.apply_ticket(self.t1, self.sls, self.base)
        ts.capture_snapshot(self.sls, self.base, APP_ID, "Game")
        ts.apply_ticket(self.t2, self.sls, self.base)
        res = ts.restore_backup(
            self.base, self.sls, "snapshots/{}.json".format(APP_ID), "Game")
        self.assertEqual(res["kind"], "snapshot")
        self.assertEqual(ts.read_cache_state(self.sls, APP_ID)["ownerSteamId"],
                         str(STEAM_ID))
        for bad in ("../x.json", "backups/../x.json", "/etc/passwd",
                    "state.json", "backups/1/nope.txt"):
            with self.assertRaises(ts.TicketStoreError):
                ts.restore_backup(self.base, self.sls, bad)
        with self.assertRaises(ts.TicketStoreError) as ctx:
            ts.restore_backup(self.base, self.sls,
                              "backups/{}/missing.json".format(APP_ID))
        self.assertEqual(ctx.exception.code, "backup_not_found")

    def test_restore_empty_backup_suppresses_auto_restore(self):
        self.assertFalse(ts.load_state(self.base)["autoRestore"])
        ts.set_auto_restore(self.base, True)
        r1 = ts.apply_ticket(self.t1, self.sls, self.base)
        ts.capture_snapshot(self.sls, self.base, APP_ID)
        # r1 的备份是首次写入前的空状态；恢复它 = 清空，应抑制自动恢复
        res = ts.restore_backup(self.base, self.sls, r1["backupId"])
        self.assertFalse(res["hasTicket"])
        self.assertEqual(ts.read_cache_state(self.sls, APP_ID)["status"], "none")
        self.assertIn(str(APP_ID), ts.load_state(self.base)["suppressed"])
        out = ts.auto_restore(self.sls, self.base, [str(APP_ID)])
        self.assertEqual(out["restored"], [])

    def test_records_capped_at_100(self):
        with mock.patch.object(ts, "_now", return_value=1798000000):
            for i in range(105):
                ts._append_record(self.base, {"appId": str(i), "operation": "x"})
        records = ts.load_records(self.base)
        self.assertEqual(len(records), 100)
        self.assertEqual(records[0]["appId"], "104")

    def test_scan_ticket_files_filters_and_sorts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sub = root / "sub"
            sub.mkdir()
            (root / ".hidden").mkdir()
            t = make_ticket()
            good_txt = root / "tickets.txt"
            good_txt.write_text(make_txt(t), encoding="utf-8")
            other_txt = root / "notes.txt"
            other_txt.write_text("hello world appid: 1\n", encoding="utf-8")
            cw = sub / "12345.cw"
            cw.write_bytes(b"not-real-cw-but-listed")
            hidden = root / ".hidden" / "x.cw"
            hidden.write_bytes(b"x")
            deeper = sub / "deep" / "deeper"
            deeper.mkdir(parents=True)
            (deeper / "too-deep.cw").write_bytes(b"x")
            os.utime(good_txt, (1000, 1000))
            os.utime(cw, (2000, 2000))
            res = ts.scan_ticket_files([str(root)])
            names = [f["name"] for f in res["files"]]
            self.assertEqual(names, ["12345.cw", "tickets.txt"])
            self.assertEqual(res["files"][0]["kind"], "cw")
            self.assertEqual(res["files"][0]["appid"], "12345")
            self.assertEqual(res["files"][1]["kind"], "txt")
            self.assertEqual(res["files"][1]["appid"], str(APP_ID))
            self.assertEqual(ts.scan_ticket_files([str(root)], limit=1)["files"][0]["name"],
                             "12345.cw")
            self.assertEqual(ts.scan_ticket_files(["/no/such/dir"])["files"], [])


class TicketRpcTest(unittest.TestCase):
    def setUp(self):
        import main  # noqa: WPS433
        self.main = main
        self._td = tempfile.TemporaryDirectory()
        root = Path(self._td.name)
        self.sls = str(root / "SLSsteam")
        self.base = str(root / "runtime" / "tickets")
        self.scan = str(root / "Download")
        os.makedirs(self.scan, exist_ok=True)
        os.makedirs(os.path.join(self.sls, "cache"), exist_ok=True)
        self.ticket = make_ticket()
        self.txt_path = os.path.join(self.scan, "tickets.txt")
        Path(self.txt_path).write_text(make_txt(self.ticket), encoding="utf-8")
        self.patches = [
            mock.patch.object(main, "detect_sls_dir", return_value=self.sls),
            mock.patch.object(main, "detect_steam_root", return_value=None),
            mock.patch.object(main, "_ticket_base_dir", return_value=self.base),
            mock.patch.object(main, "_ticket_scan_dirs", return_value=[self.scan]),
            mock.patch.object(main, "_ticket_scan_installed",
                              return_value={str(APP_ID): "Test Game"}),
            mock.patch.object(main, "_ticket_game_name",
                              side_effect=lambda appid, root=None: "Test Game"),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patches])
        self.plugin = main.Plugin()
        self.assertTrue(main._ensure_engine(), main._ENGINE_ERROR)

    def tearDown(self):
        self._td.cleanup()

    def _get(self, name, *args):
        return getattr(self.plugin, name)(*args)

    def test_scan_preview_apply_export_clear_restore(self):
        scan = asyncio.run(self._get("scan_ticket_files"))
        self.assertTrue(scan["ok"])
        self.assertEqual([f["name"] for f in scan["files"]], ["tickets.txt"])
        pv = asyncio.run(self._get("preview_ticket", "", self.txt_path))
        self.assertTrue(pv["ok"], pv)
        self.assertEqual(pv["ticket"]["appId"], str(APP_ID))
        self.assertTrue(pv["identityOptions"]["ticket"]["available"])
        ap = asyncio.run(self._get("apply_ticket", "", self.txt_path,
                                   "ticket", ""))
        self.assertTrue(ap["ok"], ap)
        self.assertEqual(ap["appId"], str(APP_ID))
        ov = asyncio.run(self._get("get_ticket_overview"))
        self.assertTrue(ov["ok"], ov)
        self.assertFalse(ov["autoRestore"])
        row = next(r for r in ov["rows"] if r["appId"] == str(APP_ID))
        self.assertTrue(row["installed"])
        self.assertEqual(row["status"], "full")
        self.assertEqual(row["name"], "Test Game")
        self.assertEqual(row["source"], "manual")
        # 导出 CW / TXT 到指定路径
        with tempfile.TemporaryDirectory() as td:
            out_cw = os.path.join(td, "out.cw")
            ex = asyncio.run(self._get("export_ticket", str(APP_ID), "cw",
                                       out_cw))
            self.assertTrue(ex["ok"], ex)
            self.assertTrue(os.path.isfile(out_cw))
            self.assertTrue(ex["warning"])
            parsed = ta.parse_ticket_file(out_cw)
            self.assertEqual(parsed.app_id, APP_ID)
            pv2 = asyncio.run(self._get("preview_ticket", "", out_cw))
            self.assertTrue(pv2["ok"])
            self.assertEqual(pv2["ticket"]["format"], "CW 3.0")
            self.assertTrue(pv2["ticket"]["hasValidity"])
        # 自动开关
        auto = asyncio.run(self._get("set_ticket_auto", False))
        self.assertTrue(auto["ok"])
        self.assertFalse(auto["autoRestore"])
        # 清除 + 列表 + 恢复备份
        cl = asyncio.run(self._get("clear_ticket", str(APP_ID), "Test Game"))
        self.assertTrue(cl["ok"], cl)
        self.assertTrue(cl["changed"])
        bk = asyncio.run(self._get("list_ticket_backups", str(APP_ID)))
        self.assertTrue(bk["ok"])
        self.assertGreaterEqual(len(bk["items"]), 2)
        # 恢复 clear 前的备份（包含完整票据）
        target = next(b for b in bk["items"]
                      if b["kind"] == "backup" and b["hasTicket"]
                      and b["hasEncrypted"])
        rs = asyncio.run(self._get("restore_ticket_backup", target["id"], ""))
        self.assertTrue(rs["ok"], rs)
        self.assertEqual(ts.read_cache_state(self.sls, APP_ID)["status"],
                         "full")

    def test_preview_error_is_reported(self):
        bad = os.path.join(self.scan, "bad.cw")
        Path(bad).write_bytes(b"not a cw")
        pv = asyncio.run(self._get("preview_ticket", "", bad))
        self.assertFalse(pv["ok"])
        self.assertTrue(pv["message"])

    def test_auto_mode_default_off_and_toggle_controls_watchdog(self):
        ov = asyncio.run(self._get("get_ticket_overview"))
        self.assertFalse(ov["autoRestore"])
        self.assertTrue(asyncio.run(self._get("apply_ticket", "", self.txt_path,
                                              "ticket", ""))["ok"])
        # 默认关闭：tick 不做任何捕获
        self.main._ticket_auto_tick()
        self.assertFalse(ts.load_snapshot_meta(self.base, APP_ID)["exists"])
        with mock.patch.object(self.main, "_start_ticket_watcher") as start:
            r = asyncio.run(self._get("set_ticket_auto", True))
            self.assertTrue(r["ok"])
            self.assertTrue(r["autoRestore"])
            start.assert_called_once()
        # 打开后 tick 会捕获快照
        self.main._ticket_auto_tick()
        self.assertTrue(ts.load_snapshot_meta(self.base, APP_ID)["exists"])
        r = asyncio.run(self._get("set_ticket_auto", False))
        self.assertTrue(r["ok"])
        self.assertFalse(r["autoRestore"])
        self.assertTrue(self.main._TICKET_WATCHER_STOP.is_set())

    def test_auto_tick_captures_snapshot_and_auto_restores(self):
        self.assertTrue(asyncio.run(self._get("apply_ticket", "", self.txt_path,
                                              "ticket", ""))["ok"])
        raw = ts._capture_raw_pair(self.sls, APP_ID)
        src = self.main.ticket_store
        changed = src.auto_capture(self.sls, self.base,
                                   names={str(APP_ID): "Test Game"})
        self.assertEqual(changed, [str(APP_ID)])
        self.assertTrue(ts.clear_ticket(self.sls, self.base, APP_ID)["changed"])
        # 解除手动清除抑制 + 打开自动模式，自动恢复快照
        ts.set_auto_restore(self.base, True)
        st = ts.load_state(self.base)
        st["suppressed"].clear()
        ts._save_state(self.base, st)
        out = src.auto_restore(self.sls, self.base, [str(APP_ID)],
                               names={str(APP_ID): "Test Game"})
        self.assertEqual([r["appId"] for r in out["restored"]], [str(APP_ID)])
        self.assertEqual(self.main.ticket_store.read_cache_state(
            self.sls, APP_ID)["status"], "full")
        self.assertEqual(ts._capture_raw_pair(self.sls, APP_ID), raw)


    def test_ticket_extract_exit_appids_parses_console_log(self):
        text = ("Game process added : AppID 111\n"
                "Game process removed : AppID 123\n"
                "Game process removed: AppID 456\n"
                "Game process removed : AppID 123\n")
        self.assertEqual(self.main._ticket_extract_exit_appids(text),
                         ["123", "456"])

    def test_ticket_process_app_exit_restores_missing_cache(self):
        self.assertTrue(asyncio.run(self._get(
            "apply_ticket", "", self.txt_path, "ticket", ""))["ok"])
        ts.set_auto_restore(self.base, True)
        self.main.ticket_store.auto_capture(
            self.sls, self.base, appids=[str(APP_ID)],
            names={str(APP_ID): "Test Game"})
        self.assertTrue(ts.load_snapshot_meta(self.base, APP_ID)["exists"])
        raw = ts._capture_raw_pair(self.sls, APP_ID)
        ts.clear_ticket(self.sls, self.base, APP_ID)
        st = ts.load_state(self.base)
        st["suppressed"].clear()
        ts._save_state(self.base, st)
        self.assertNotEqual(ts.read_cache_state(self.sls, APP_ID)["status"],
                            "full")
        with mock.patch.object(self.main, "_ticket_installed_names_cached",
                               return_value={str(APP_ID): "Test Game"}):
            self.main._ticket_process_app_exit(str(APP_ID))
        self.assertEqual(ts.read_cache_state(self.sls, APP_ID)["status"],
                         "full")
        self.assertEqual(ts._capture_raw_pair(self.sls, APP_ID), raw)


    def test_owned_game_hidden_and_manual_actions_rejected(self):
        with mock.patch.object(self.main, "_cloud_owned_map",
                               return_value={str(APP_ID): True}):
            ov = asyncio.run(self._get("get_ticket_overview"))
            self.assertTrue(ov["ok"])
            self.assertFalse([r for r in ov["rows"]
                              if r["appId"] == str(APP_ID)])
            ap = asyncio.run(self._get(
                "apply_ticket", "", self.txt_path, "ticket", ""))
            self.assertFalse(ap["ok"])
            self.assertEqual(ap["code"], "steam_owned")
            cl = asyncio.run(self._get("clear_ticket", str(APP_ID), "Test Game"))
            self.assertEqual(cl["code"], "steam_owned")
            ex = asyncio.run(self._get(
                "export_ticket", str(APP_ID), "txt", self.txt_path))
            self.assertEqual(ex["code"], "steam_owned")

    def test_auto_tick_and_exit_skip_owned_game(self):
        self.assertTrue(asyncio.run(self._get(
            "apply_ticket", "", self.txt_path, "ticket", ""))["ok"])
        ts.set_auto_restore(self.base, True)
        with mock.patch.object(self.main, "_cloud_owned_map",
                               return_value={str(APP_ID): True}):
            self.main._ticket_auto_tick()
            self.assertFalse(ts.load_snapshot_meta(self.base, APP_ID)["exists"])
            with mock.patch.object(self.main.ticket_store,
                                   "auto_capture_app") as cap:
                self.main._ticket_process_app_exit(str(APP_ID))
                cap.assert_not_called()


    def test_owned_game_backups_hidden_and_restore_rejected(self):
        self.assertTrue(asyncio.run(self._get(
            "apply_ticket", "", self.txt_path, "ticket", ""))["ok"])
        self.assertTrue(asyncio.run(self._get(
            "clear_ticket", str(APP_ID), "Test Game"))["ok"])
        bk = asyncio.run(self._get("list_ticket_backups", str(APP_ID)))
        target = next(b for b in bk["items"]
                      if b["kind"] == "backup" and b["hasTicket"])
        with mock.patch.object(self.main, "_cloud_owned_map",
                               return_value={str(APP_ID): True}):
            bk2 = asyncio.run(self._get("list_ticket_backups", ""))
            self.assertEqual(bk2["items"], [])
            ov = asyncio.run(self._get("get_ticket_overview"))
            self.assertEqual(ov["backups"], [])
            rs = asyncio.run(self._get(
                "restore_ticket_backup", target["id"], ""))
            self.assertFalse(rs["ok"])
            self.assertEqual(rs["code"], "steam_owned")


if __name__ == "__main__":
    unittest.main()
