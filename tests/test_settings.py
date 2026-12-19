# -*- coding: utf-8 -*-
"""插件 settings.json 读写单测（stub decky 模块，不需要 Decky 环境）。"""

import json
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


if __name__ == "__main__":
    unittest.main()
