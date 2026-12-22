# -*- coding: utf-8 -*-
"""lua_sources（0.1.36）单测：按 appid 去社区 lua 源取 lua 的解析校验与源回退。"""

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PLUGIN_ROOT))

from sff_dd import lua_sources  # noqa: E402

KEY = "ba93faed" + "0" * 56
GID = "6432693176925973402"
LUA = (
    "addappid(2786680)\n"
    'addtoken(2786680,"16612582771884404058")\n'
    'addappid(2786681,0,"%s")\n'
    'setManifestid(2786681,"%s")\n'
) % (KEY, GID)


class ValidateLuaTest(unittest.TestCase):
    def test_ok(self):
        parsed = lua_sources.validate_lua("2786680", LUA)
        self.assertEqual(parsed["appid"], "2786680")
        self.assertEqual(parsed["keys"], {"2786681": KEY})
        self.assertEqual(parsed["gids"], {"2786681": GID})

    def test_appid_mismatch(self):
        with self.assertRaises(ValueError):
            lua_sources.validate_lua("999", LUA)

    def test_no_gid(self):
        text = 'addappid(2786680)\naddappid(2786681,0,"%s")\n' % KEY
        with self.assertRaises(ValueError) as ctx:
            lua_sources.validate_lua("2786680", text)
        self.assertIn("setManifestid", str(ctx.exception))

    def test_not_lua(self):
        with self.assertRaises(ValueError):
            lua_sources.validate_lua("2786680", "<html>Just a moment...</html>")

    def test_require_gid_false_accepts_key_only(self):
        """0.1.39：AppInfo 有 depots 只缺 key 时，只有 key 没有 gid 的 lua 也能用。"""
        text = 'addappid(2786680)\naddappid(2786681,0,"%s")\n' % KEY
        parsed = lua_sources.validate_lua("2786680", text, require_gid=False)
        self.assertEqual(parsed["keys"], {"2786681": KEY})
        self.assertEqual(parsed["gids"], {})

    def test_require_gid_false_needs_some_key(self):
        text = "addappid(2786680)\n"
        with self.assertRaises(ValueError):
            lua_sources.validate_lua("2786680", text, require_gid=False)


class FetchLuaTest(unittest.TestCase):
    def test_maniluahub_ok(self):
        def fake_get(url, timeout=60, headers=None):
            self.assertIn("maniluahub.com/api/files/2786680/lua", url)
            return LUA.encode("utf-8")

        with mock.patch.object(lua_sources.cdn, "get", side_effect=fake_get):
            got = lua_sources.fetch_lua("2786680")
        self.assertEqual(got["source"], "maniluahub")
        self.assertEqual(got["appid"], "2786680")
        self.assertEqual(got["gids"], {"2786681": GID})
        self.assertEqual(got["keys"], {"2786681": KEY})

    def test_trionine_fallback(self):
        index = json.dumps({"f": ["a65bf209b84c696d875714b0"],
                            "a": {"2786680": 0}}).encode("utf-8")

        def fake_get(url, timeout=60, headers=None):
            if "maniluahub.com" in url:
                raise OSError("maniluahub down")
            if url == lua_sources.TRIONINE_INDEX_URL:
                return index
            if url.endswith("/a65bf209b84c696d875714b0/2786680.lua"):
                return LUA.encode("utf-8")
            raise AssertionError(url)

        with mock.patch.object(lua_sources.cdn, "get", side_effect=fake_get):
            got = lua_sources.fetch_lua("2786680")
        self.assertEqual(got["source"], "trionine")
        self.assertEqual(got["gids"], {"2786681": GID})

    def test_all_fail_returns_none(self):
        with mock.patch.object(lua_sources.cdn, "get",
                               side_effect=OSError("net down")):
            self.assertIsNone(lua_sources.fetch_lua("2786680"))

    def test_source_without_gid_is_skipped(self):
        """只有 key 没有 setManifestid 的 lua（如 trionine 的部分条目）要跳过换源。"""
        nokey_lua = ('addappid(2786680)\naddappid(2786681,0,"%s")\n'
                     % KEY).encode("utf-8")
        index = json.dumps({"f": ["fold"], "a": {"2786680": 0}}).encode("utf-8")
        calls = []

        def fake_get(url, timeout=60, headers=None):
            calls.append(url)
            if "maniluahub.com" in url:
                return nokey_lua
            if url == lua_sources.TRIONINE_INDEX_URL:
                return index
            if url.endswith("/fold/2786680.lua"):
                return LUA.encode("utf-8")
            raise AssertionError(url)

        with mock.patch.object(lua_sources.cdn, "get", side_effect=fake_get):
            got = lua_sources.fetch_lua("2786680")
        self.assertEqual(got["source"], "trionine")
        self.assertEqual(got["gids"], {"2786681": GID})
        self.assertTrue(any("maniluahub" in c for c in calls))

    def test_key_only_lua_accepted_when_gid_not_required(self):
        """0.1.39：require_gid=False 时，无 setManifestid 的 key-only lua 被接受。"""
        nokey_lua = ('addappid(2786680)\naddappid(2786681,0,"%s")\n'
                     % KEY).encode("utf-8")

        def fake_get(url, timeout=60, headers=None):
            if "maniluahub.com" in url:
                return nokey_lua
            raise AssertionError(url)

        with mock.patch.object(lua_sources.cdn, "get", side_effect=fake_get):
            got = lua_sources.fetch_lua("2786680", require_gid=False)
        self.assertEqual(got["source"], "maniluahub")
        self.assertEqual(got["keys"], {"2786681": KEY})
        self.assertEqual(got["gids"], {})
