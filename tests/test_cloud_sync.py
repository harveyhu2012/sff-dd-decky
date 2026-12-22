# -*- coding: utf-8 -*-
"""方案 A（存档手动云同步）离线单测。

覆盖 ``sff_dd.cloud_sync``：
  * WebDAV 客户端：URL 拼接/编码、PROPFIND 解析（跳过自身）、test_connection 建目录；
  * 本地扫描：``userdata/<account>/<appid>/remote`` 的文件/sha256；
  * 比较矩阵：local_only / remote_only / in_sync / local_newer / remote_newer / conflict；
  * 上传 → 清本地 → 下载 往返；未变化文件跳过；拉取前备份 + 恢复备份；
  * prune_remote / prune_local；CloudRedirect 互斥检测。

用内存版 FakeDav 顶替 ``WebDavClient._request``（不起 HTTP 服务）。

运行：
    cd sff-dd-decky
    python -m unittest discover -s tests -v
"""

import http.server
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sff_dd import cloud_sync  # noqa: E402


# 0.1.46：cloud_sync.ufs_root_addpaths 会查 AppInfo（网络）——
# 单测里默认让它离线失败，避免每个 resolve_local_files 都打网络等超时。
_APPINFO_PATCH = None


def setUpModule():
    global _APPINFO_PATCH
    _APPINFO_PATCH = mock.patch(
        "sff_dd.appinfo.fetch_info", side_effect=RuntimeError("offline"))
    _APPINFO_PATCH.start()


def tearDownModule():
    if _APPINFO_PATCH is not None:
        _APPINFO_PATCH.stop()


# --------------------------------------------------------------------------
# 内存版 WebDAV（只实现 cloud_sync 用到的 5 个方法）
# --------------------------------------------------------------------------

class FakeDav(object):
    def __init__(self, base_path="/dav"):
        self.base_path = base_path
        self.files = {}          # path -> bytes
        self.dirs = {base_path}

    @staticmethod
    def _path(url):
        return urllib.parse.urlsplit(url).path.rstrip("/") or "/"

    def _children(self, path):
        out = []
        prefix = path.rstrip("/") + "/"
        for d in sorted(self.dirs):
            if d == path or not d.startswith(prefix):
                continue
            if "/" in d[len(prefix):]:
                continue
            out.append((d, True, 0))
        for f, body in sorted(self.files.items()):
            if not f.startswith(prefix):
                continue
            if "/" in f[len(prefix):]:
                continue
            out.append((f, False, len(body)))
        return out

    @staticmethod
    def _entry(href, is_dir, size):
        # FakeDav 内部路径本来就是 percent-encoded（_url 已经 quote 过），
        # 这里不能再 quote（否则 "a b" → "a%20b" → "a%2520b"）
        q = href
        if is_dir:
            return (
                "<d:response><d:href>{}/</d:href><d:propstat><d:prop>"
                "<d:resourcetype><d:collection/></d:resourcetype>"
                "</d:prop><d:status>HTTP/1.1 200 OK</d:status>"
                "</d:propstat></d:response>").format(q)
        return (
            "<d:response><d:href>{}</d:href><d:propstat><d:prop>"
            "<d:resourcetype/><d:getcontentlength>{}</d:getcontentlength>"
            "<d:getlastmodified>Mon, 01 Jan 2024 00:00:00 GMT</d:getlastmodified>"
            "</d:prop><d:status>HTTP/1.1 200 OK</d:status>"
            "</d:propstat></d:response>").format(q, size)

    def _propfind_xml(self, path):
        parts = ['<?xml version="1.0" encoding="utf-8"?>',
                 '<d:multistatus xmlns:d="DAV:">']
        parts.append(self._entry(path, True, 0))
        for href, is_dir, size in self._children(path):
            parts.append(self._entry(href, is_dir, size))
        parts.append("</d:multistatus>")
        return "".join(parts).encode("utf-8")

    def handle(self, method, url, data=None, headers=None,
               allowed=(200, 201, 204, 207, 404, 405)):
        path = self._path(url)
        parent = path.rsplit("/", 1)[0] or "/"
        if method == "MKCOL":
            if path in self.dirs:
                return 405, {}, b""
            if parent not in self.dirs:
                return 409, {}, b""
            self.dirs.add(path)
            return 201, {}, b""
        if method == "PROPFIND":
            if path not in self.dirs:
                return 404, {}, b""
            return 207, {}, self._propfind_xml(path)
        if method == "PUT":
            if parent not in self.dirs:
                return 409, {}, b""
            self.files[path] = data or b""
            return 201, {}, b""
        if method == "GET":
            if path in self.files:
                return 200, {}, self.files[path]
            return 404, {}, b""
        if method == "DELETE":
            if path in self.files:
                del self.files[path]
                return 204, {}, b""
            if path in self.dirs:
                self.dirs.discard(path)
                for d in [d for d in self.dirs if d.startswith(path + "/")]:
                    self.dirs.discard(d)
                for f in [f for f in self.files if f.startswith(path + "/")]:
                    del self.files[f]
                return 204, {}, b""
            return 404, {}, b""
        return 405, {}, b""


def _make_client(dav):
    client = cloud_sync.WebDavClient(
        base_url="http://dav.example/dav/",
        username="u",
        password="p",
        key_prefix="sff-deck",
    )
    client._request = dav.handle      # 绕开真实 HTTP
    return client


def _seed_local(steam_root, account="1741611280", appid="620"):
    """造一份本地存档：remote/save.dat + remote/saves/slot1.sav。"""
    rdir = Path(steam_root) / "userdata" / account / appid / "remote"
    (rdir / "saves").mkdir(parents=True, exist_ok=True)
    (rdir / "save.dat").write_bytes(b"hello-save")
    (rdir / "saves" / "slot1.sav").write_bytes(b"x" * 100)
    return rdir


# --------------------------------------------------------------------------
# WebDAV 客户端
# --------------------------------------------------------------------------

class WebDavClientTest(unittest.TestCase):
    def test_url_build_and_quote(self):
        client = cloud_sync.WebDavClient("https://dav.jianguoyun.com/dav",
                                         key_prefix="sff-deck")
        url = client._url(["1741611280", "620", "存档 1.sav"])
        self.assertTrue(url.startswith("https://dav.jianguoyun.com/dav/sff-deck/"))
        self.assertIn("1741611280/620/", url)
        self.assertNotIn(" ", url)
        self.assertIn("%E5%AD%98%E6%A1%A3%201.sav", url)

    def test_reject_empty_or_bad_url(self):
        with self.assertRaises(cloud_sync.WebDavError):
            cloud_sync.WebDavClient("")
        with self.assertRaises(cloud_sync.WebDavError):
            cloud_sync.WebDavClient("ftp://x")
        with self.assertRaises(cloud_sync.WebDavError):
            cloud_sync.WebDavClient("http://x", allow_insecure_http=False)

    def test_list_dir_skips_self_and_reads_children(self):
        dav = FakeDav()
        dav.dirs.add("/dav/sff-deck")
        dav.files["/dav/sff-deck/a.txt"] = b"12345"
        dav.dirs.add("/dav/sff-deck/sub")
        client = _make_client(dav)
        entries = client.list_dir()
        names = sorted(e["name"] for e in entries)
        self.assertEqual(names, ["a.txt", "sub"])
        a = [e for e in entries if e["name"] == "a.txt"][0]
        self.assertFalse(a["is_dir"])
        self.assertEqual(a["size"], 5)
        self.assertGreater(a["mtime"], 0)
        sub = [e for e in entries if e["name"] == "sub"][0]
        self.assertTrue(sub["is_dir"])

    def test_list_dir_missing_returns_none(self):
        dav = FakeDav()
        client = _make_client(dav)
        self.assertIsNone(client.list_dir("nope"))

    def test_test_connection_creates_prefix(self):
        dav = FakeDav()
        client = _make_client(dav)
        info = client.test_connection()
        self.assertTrue(info["ok"])
        self.assertTrue(info["prefix_created"])
        self.assertIn("/dav/sff-deck", dav.dirs)
        # 第二次就不该再创建
        info2 = client.test_connection()
        self.assertFalse(info2["prefix_created"])


class WebDavRetryTest(unittest.TestCase):
    """0.1.49：坚果云 429/503 限流 → 自动退避重试（最多 2 次），不把红框丢给用户。"""

    class _Resp(object):
        status = 200
        headers = {"Content-Type": "application/xml"}

        def read(self):
            return b"<ok/>"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _client(self):
        return cloud_sync.WebDavClient("https://dav.example.com", "u", "p",
                                       key_prefix="sff-deck")

    def test_retry_on_503_then_success(self):
        client = self._client()
        calls = []

        def fake_urlopen(req, timeout=None, context=None):
            calls.append(req.full_url)
            if len(calls) <= 2:
                raise urllib.error.HTTPError(
                    req.full_url, 503, "Service Unavailable",
                    {"Retry-After": "0"}, io.BytesIO(
                        b"<html><body><h1>503 Service Temporarily "
                        b"Unavailable</h1></body></html>"))
            return self._Resp()

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), \
                mock.patch("time.sleep") as slept:
            status, _h, body = client._request(
                "GET", "https://dav.example.com/x")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"<ok/>")
        self.assertEqual(len(calls), 3)
        self.assertEqual(slept.call_count, 2)

    def test_retry_on_429_then_success(self):
        client = self._client()
        calls = []

        def fake_urlopen(req, timeout=None, context=None):
            calls.append(req.full_url)
            if len(calls) == 1:
                raise urllib.error.HTTPError(
                    req.full_url, 429, "Too Many Requests", {},
                    io.BytesIO(b"slow down"))
            return self._Resp()

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), \
                mock.patch("time.sleep"):
            status, _h, _b = client._request(
                "GET", "https://dav.example.com/x")
        self.assertEqual(status, 200)
        self.assertEqual(len(calls), 2)

    def test_no_retry_on_403_and_message_cleaned(self):
        client = self._client()
        calls = []

        def fake_urlopen(req, timeout=None, context=None):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(
                req.full_url, 403, "Forbidden", {},
                io.BytesIO(b"<html><body>quota <b>exceeded</b></body></html>"))

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), \
                mock.patch("time.sleep") as slept:
            with self.assertRaises(cloud_sync.WebDavError) as cm:
                client._request("GET", "https://dav.example.com/x")
        self.assertEqual(len(calls), 1)
        self.assertEqual(slept.call_count, 0)
        msg = cm.exception.message
        self.assertIn("HTTP 403", msg)
        self.assertNotIn("<html>", msg)
        self.assertIn("quota exceeded", msg)


# --------------------------------------------------------------------------
# 本地扫描 & 比较
# --------------------------------------------------------------------------

class ScanCompareTest(unittest.TestCase):
    def test_scan_local_saves(self):
        with tempfile.TemporaryDirectory() as td:
            _seed_local(td)
            saves = cloud_sync.scan_local_saves(td)
            self.assertIn("1741611280", saves)
            game = saves["1741611280"]["620"]
            self.assertEqual(game["file_count"], 2)
            self.assertEqual(game["total_size"], len(b"hello-save") + 100)
            rels = sorted(f["rel"] for f in game["files"])
            self.assertEqual(rels, ["save.dat", "saves/slot1.sav"])
            for f in game["files"]:
                self.assertEqual(len(f["sha256"]), 64)

    def test_scan_ignores_account_without_remote(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "userdata" / "123" / "620").mkdir(parents=True)
            self.assertEqual(cloud_sync.scan_local_saves(td), {})

    def test_compare_local_only(self):
        local = [{"rel": "a.sav", "size": 3, "sha256": "aa", "mtime": 10}]
        res = cloud_sync.compare_save(local, [], None)
        self.assertEqual(res["state"], "local_only")
        self.assertEqual(res["local_only"], ["a.sav"])

    def test_compare_remote_only(self):
        remote = [{"rel": "a.sav", "size": 3, "mtime": 10}]
        res = cloud_sync.compare_save([], remote, None)
        self.assertEqual(res["state"], "remote_only")
        self.assertEqual(res["remote_only"], ["a.sav"])

    def test_compare_in_sync_by_sha(self):
        local = [{"rel": "a.sav", "size": 3, "sha256": "aa", "mtime": 10}]
        remote = [{"rel": "a.sav", "size": 3, "mtime": 10}]
        manifest = {"files": {"a.sav": {"size": 3, "sha256": "aa", "mtime": 10}}}
        res = cloud_sync.compare_save(local, remote, manifest)
        self.assertEqual(res["state"], "in_sync")
        self.assertEqual(res["same"], ["a.sav"])

    def test_compare_local_newer(self):
        local = [{"rel": "a.sav", "size": 4, "sha256": "bb", "mtime": 100}]
        remote = [{"rel": "a.sav", "size": 3, "mtime": 10}]
        manifest = {"files": {"a.sav": {"size": 3, "sha256": "aa", "mtime": 10}}}
        res = cloud_sync.compare_save(local, remote, manifest)
        self.assertEqual(res["state"], "local_newer")
        self.assertEqual(res["changed_local"], ["a.sav"])

    def test_compare_remote_newer(self):
        local = [{"rel": "a.sav", "size": 3, "sha256": "aa", "mtime": 10}]
        remote = [{"rel": "a.sav", "size": 4, "mtime": 100}]
        manifest = {"files": {"a.sav": {"size": 4, "sha256": "bb", "mtime": 100}}}
        res = cloud_sync.compare_save(local, remote, manifest)
        self.assertEqual(res["state"], "remote_newer")
        self.assertEqual(res["changed_remote"], ["a.sav"])

    def test_compare_conflict(self):
        local = [{"rel": "a.sav", "size": 4, "sha256": "bb", "mtime": 100}]
        remote = [{"rel": "a.sav", "size": 3, "mtime": 10}]
        manifest = {"files": {"a.sav": {"size": 3, "sha256": "aa", "mtime": 10}}}
        local2 = local + [{"rel": "b.sav", "size": 1, "sha256": "cc", "mtime": 100}]
        remote2 = remote + [{"rel": "c.sav", "size": 1, "mtime": 10}]
        res = cloud_sync.compare_save(local2, remote2, manifest)
        self.assertEqual(res["state"], "conflict")

    def test_compare_same_size_different_mtime_without_manifest(self):
        local = [{"rel": "a.sav", "size": 3, "sha256": "", "mtime": 100}]
        remote = [{"rel": "a.sav", "size": 3, "mtime": 10}]
        res = cloud_sync.compare_save(local, remote, None)
        self.assertEqual(res["state"], "conflict")

    def test_compare_empty(self):
        self.assertEqual(cloud_sync.compare_save([], [], None)["state"], "empty")


# --------------------------------------------------------------------------
# 上传 / 下载 往返
# --------------------------------------------------------------------------

class RoundTripTest(unittest.TestCase):
    def test_upload_then_download(self):
        with tempfile.TemporaryDirectory() as td, \
                tempfile.TemporaryDirectory() as bk:
            rdir = _seed_local(td)
            dav = FakeDav()
            client = _make_client(dav)
            events = []

            res = cloud_sync.upload_save(client, td, "1741611280", "620",
                                         progress=events.append)
            self.assertEqual(res["uploaded"], 2)
            self.assertEqual(res["skipped"], 0)
            self.assertEqual(res["bytes"], len(b"hello-save") + 100)
            # 远端布局：<prefix>/<account>/<appid>/<rel> + 清单
            base = "/dav/sff-deck/1741611280/620"
            self.assertIn(base + "/save.dat", dav.files)
            self.assertIn(base + "/saves/slot1.sav", dav.files)
            self.assertIn(base + "/" + cloud_sync.MANIFEST_NAME, dav.files)
            self.assertGreaterEqual(len(events), 2)
            self.assertEqual(events[0]["phase"], "upload")

            # 清掉本地，模拟「另一台设备」
            rdir2 = Path(td) / "userdata" / "1741611280" / "620" / "remote"
            for p in sorted(rdir2.rglob("*"), reverse=True):
                if p.is_file():
                    p.unlink()
                elif p.is_dir():
                    p.rmdir()
            rdir2.rmdir()

            res2 = cloud_sync.download_save(client, td, "1741611280", "620",
                                            backup_root=bk)
            self.assertEqual(res2["downloaded"], 2)
            self.assertEqual(res2["skipped"], 0)
            self.assertEqual((rdir2 / "save.dat").read_bytes(), b"hello-save")
            self.assertEqual((rdir2 / "saves" / "slot1.sav").read_bytes(), b"x" * 100)

            # 再上传一次：内容没变 → 全部跳过
            res3 = cloud_sync.upload_save(client, td, "1741611280", "620")
            self.assertEqual(res3["uploaded"], 0)
            self.assertEqual(res3["skipped"], 2)

    def test_upload_rejects_missing_local(self):
        with tempfile.TemporaryDirectory() as td:
            client = _make_client(FakeDav())
            with self.assertRaises(cloud_sync.WebDavError):
                cloud_sync.upload_save(client, td, "1741611280", "620")

    def test_download_rejects_missing_remote(self):
        with tempfile.TemporaryDirectory() as td:
            client = _make_client(FakeDav())
            client.ensure_collection()
            with self.assertRaises(cloud_sync.WebDavError):
                cloud_sync.download_save(client, td, "1741611280", "620")

    def test_download_backs_up_local_and_restore(self):
        with tempfile.TemporaryDirectory() as td, \
                tempfile.TemporaryDirectory() as bk:
            rdir = _seed_local(td)
            dav = FakeDav()
            client = _make_client(dav)
            cloud_sync.upload_save(client, td, "1741611280", "620")

            # 本地改成「另一版」→ 拉取应覆盖并备份旧内容
            (rdir / "save.dat").write_bytes(b"local-modified")
            res = cloud_sync.download_save(client, td, "1741611280", "620",
                                           backup_root=bk)
            self.assertEqual(res["downloaded"], 1)   # 只有 save.dat 被覆盖
            self.assertEqual(res["skipped"], 1)      # slot1.sav sha 相同跳过
            self.assertTrue(res["backup"])
            self.assertEqual((rdir / "save.dat").read_bytes(), b"hello-save")

            snaps = cloud_sync.list_backups(bk, "1741611280", "620")
            self.assertEqual(len(snaps), 1)
            snap = snaps[0]
            self.assertEqual(snap["file_count"], 2)

            # 再把备份恢复回来 → save.dat 应回到 local-modified
            cloud_sync.restore_backup(bk, td, "1741611280", "620", snap["name"])
            self.assertEqual((rdir / "save.dat").read_bytes(), b"local-modified")

    def test_prune_remote_and_local(self):
        with tempfile.TemporaryDirectory() as td:
            rdir = _seed_local(td)
            dav = FakeDav()
            client = _make_client(dav)
            cloud_sync.upload_save(client, td, "1741611280", "620")
            (rdir / "saves" / "slot1.sav").unlink()
            res = cloud_sync.upload_save(client, td, "1741611280", "620",
                                         prune_remote=True)
            self.assertEqual(res["removed"], 1)
            self.assertNotIn("/dav/sff-deck/1741611280/620/saves/slot1.sav",
                             dav.files)

            # 本地多一个远端没有的文件 → prune_local 删掉它
            (rdir / "stray.tmp").write_bytes(b"zz")
            res2 = cloud_sync.download_save(client, td, "1741611280", "620",
                                            prune_local=True)
            self.assertEqual(res2["removed"], 1)
            self.assertFalse((rdir / "stray.tmp").exists())

    def test_dry_run_changes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            _seed_local(td)
            dav = FakeDav()
            client = _make_client(dav)
            res = cloud_sync.upload_save(client, td, "1741611280", "620",
                                         dry_run=True)
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["uploaded"], 2)
            self.assertEqual(dav.files, {})

    def test_cancel_aborts_upload(self):
        with tempfile.TemporaryDirectory() as td:
            _seed_local(td)
            client = _make_client(FakeDav())

            class _Ev(object):
                def is_set(self):
                    return True

            with self.assertRaises(cloud_sync.WebDavError):
                cloud_sync.upload_save(client, td, "1741611280", "620",
                                       cancel=_Ev())

    def test_build_overview(self):
        with tempfile.TemporaryDirectory() as td:
            _seed_local(td)
            dav = FakeDav()
            client = _make_client(dav)
            client.ensure_collection()
            ov = cloud_sync.build_overview(td, client)
            self.assertEqual(len(ov["rows"]), 1)
            row = ov["rows"][0]
            self.assertEqual(row["appid"], "620")
            self.assertEqual(row["state"], "local_only")
            self.assertIsNone(row["remote"])
            self.assertEqual(ov["local_accounts"], ["1741611280"])

            cloud_sync.upload_save(client, td, "1741611280", "620")
            ov2 = cloud_sync.build_overview(td, client)
            self.assertEqual(ov2["rows"][0]["state"], "in_sync")


# --------------------------------------------------------------------------
# 方案 B 互斥检测
# --------------------------------------------------------------------------

class CloudRedirectStatusTest(unittest.TestCase):
    def test_disabled_when_nothing(self):
        st = cloud_sync.cloudredirect_status(home="/nonexistent-home", env={})
        self.assertFalse(st["enabled"])
        self.assertEqual(st["reasons"], [])

    def test_enabled_when_provider_configured(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / ".config" / "CloudRedirect"
            cfg.mkdir(parents=True)
            (cfg / "config.json").write_text(
                '{"provider": "webdav"}', encoding="utf-8")
            st = cloud_sync.cloudredirect_status(home=td, env={})
            self.assertTrue(st["enabled"])
            self.assertEqual(st["provider"], "webdav")

    def test_local_provider_not_enabled(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / ".config" / "CloudRedirect"
            cfg.mkdir(parents=True)
            (cfg / "config.json").write_text('{"provider": "local"}',
                                             encoding="utf-8")
            st = cloud_sync.cloudredirect_status(home=td, env={})
            self.assertFalse(st["enabled"])
            self.assertTrue(st["reasons"])

    def test_enabled_when_ld_preload(self):
        st = cloud_sync.cloudredirect_status(
            home="/nonexistent-home",
            env={"LD_PRELOAD": "/path/cloud_redirect.so"})
        self.assertTrue(st["enabled"])

    def test_xdg_config_home_respected(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "CloudRedirect"
            cfg.mkdir(parents=True)
            (cfg / "config.json").write_text('{"provider": "s3"}', encoding="utf-8")
            st = cloud_sync.cloudredirect_status(
                home="/nonexistent-home", env={"XDG_CONFIG_HOME": td})
            self.assertTrue(st["enabled"])


# --------------------------------------------------------------------------
# 真 HTTP 端到端（把 FakeDav 挂到 127.0.0.1 随机端口）
# --------------------------------------------------------------------------

def _make_dav_handler(dav, seen_auth):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):     # 静音测试输出
            return

        def _dispatch(self, method):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            seen_auth.append(self.headers.get("Authorization") or "")
            status, _headers, payload = dav.handle(
                method, "http://x" + self.path, data=body)
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload or b"")))
            self.end_headers()
            if payload:
                self.wfile.write(payload)

        def do_PROPFIND(self):
            self._dispatch("PROPFIND")

        def do_MKCOL(self):
            self._dispatch("MKCOL")

        def do_PUT(self):
            self._dispatch("PUT")

        def do_GET(self):
            self._dispatch("GET")

        def do_DELETE(self):
            self._dispatch("DELETE")

    return Handler


class HttpWebDavTest(unittest.TestCase):
    """走真实 HTTP（验证 urllib + PROPFIND XML 解析 + Basic 认证头）。"""

    def test_roundtrip_over_http(self):
        dav = FakeDav()
        seen = []
        server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), _make_dav_handler(dav, seen))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            base = "http://127.0.0.1:{}/dav/".format(port)
            with tempfile.TemporaryDirectory() as td:
                _seed_local(td)
                client = cloud_sync.WebDavClient(
                    base_url=base, username="u", password="p",
                    key_prefix="sff-deck", timeout=10)
                info = client.test_connection()
                self.assertTrue(info["ok"])
                self.assertTrue(info["prefix_created"])

                res = cloud_sync.upload_save(client, td, "1741611280", "620")
                self.assertEqual(res["uploaded"], 2)

                # 换一个新 client（重新走 PROPFIND + GET 清单）
                client2 = cloud_sync.WebDavClient(
                    base_url=base, username="u", password="p",
                    key_prefix="sff-deck", timeout=10)
                ov = cloud_sync.build_overview(td, client2)
                self.assertEqual(len(ov["rows"]), 1)
                self.assertEqual(ov["rows"][0]["state"], "in_sync")
                self.assertEqual(ov["remote_error"], "")

                # 清本地再拉回 → 内容一致
                rdir = Path(td) / "userdata" / "1741611280" / "620" / "remote"
                for p in sorted(rdir.rglob("*"), reverse=True):
                    p.unlink() if p.is_file() else p.rmdir()
                rdir.rmdir()
                res2 = cloud_sync.download_save(client2, td, "1741611280", "620")
                self.assertEqual(res2["downloaded"], 2)
                self.assertEqual((rdir / "save.dat").read_bytes(), b"hello-save")
                self.assertEqual(
                    (rdir / "saves" / "slot1.sav").read_bytes(), b"x" * 100)

                # Basic 认证头确实发出去了
                self.assertTrue(any(h.startswith("Basic ") for h in seen))
        finally:
            server.shutdown()
            server.server_close()


# --------------------------------------------------------------------------
# 精简 Python 兼容（0.1.18 实机事故：Decky 的 Python 没有 xml.etree）
# --------------------------------------------------------------------------

class StdlibIndependenceTest(unittest.TestCase):
    """cloud_sync 不得依赖 xml.etree / email.utils（Decky 精简 Python 缺 xml.etree）。"""

    def test_import_and_parse_without_xml_module(self):
        import subprocess
        root = str(Path(__file__).resolve().parent.parent)
        code = (
            "import sys\n"
            "sys.modules['xml'] = None\n"
            "sys.modules['xml.etree'] = None\n"
            "sys.path.insert(0, {root!r})\n"
            "from sff_dd import cloud_sync\n"
            "body = ("
            "'<?xml version=\"1.0\"?>'\n"
            "        '<d:multistatus xmlns:d=\"DAV:\">'\n"
            "        '<d:response><d:href>/dav/sff-deck/</d:href>'\n"
            "        '<d:propstat><d:prop>'\n"
            "        '<d:resourcetype><d:collection/></d:resourcetype>'\n"
            "        '</d:prop></d:propstat></d:response>'\n"
            "        '<d:response><d:href>/dav/sff-deck/a.txt</d:href>'\n"
            "        '<d:propstat><d:prop><d:resourcetype/>'\n"
            "        '<d:getcontentlength>5</d:getcontentlength>'\n"
            "        '<d:getlastmodified>Mon, 01 Jan 2024 00:00:00 GMT"
            "</d:getlastmodified>'\n"
            "        '</d:prop></d:propstat></d:response>'\n"
            "        '</d:multistatus>')\n"
            "entries = cloud_sync.WebDavClient._parse_propfind("
            "body, 'http://h/dav/sff-deck/')\n"
            "assert len(entries) == 1, entries\n"
            "e = entries[0]\n"
            "assert e['name'] == 'a.txt', e\n"
            "assert e['size'] == 5, e\n"
            "assert e['is_dir'] is False, e\n"
            "assert e['mtime'] > 0, e\n"
            "print('OK_NO_XML')\n"
        ).format(root=root)
        proc = subprocess.run([sys.executable, "-c", code],
                              capture_output=True, text=True)
        self.assertIn("OK_NO_XML", proc.stdout, proc.stderr)

    def test_parse_http_date_formats(self):
        self.assertGreater(
            cloud_sync._parse_http_date("Mon, 01 Jan 2024 00:00:00 GMT"), 0)
        self.assertGreater(
            cloud_sync._parse_http_date("Mon, 01-Jan-2024 00:00:00 GMT"), 0)
        self.assertGreater(
            cloud_sync._parse_http_date("Sun Nov  6 08:49:37 1994"), 0)
        self.assertEqual(cloud_sync._parse_http_date(""), 0.0)
        self.assertEqual(cloud_sync._parse_http_date("not a date"), 0.0)

    def test_propfind_handles_plain_namespace_and_entities(self):
        amp = "\x26amp;"          # 源码里不写字面实体
        body = (
            '<?xml version="1.0"?>'
            '<multistatus xmlns="DAV:">'
            '<response><href>/dav/x/</href><propstat><prop>'
            '<resourcetype><collection/></resourcetype>'
            '</prop></propstat></response>'
            '<response><href>/dav/x/a%20b%20%26.txt</href>'
            '<propstat><prop><resourcetype/>'
            '<getcontentlength>7</getcontentlength>'
            '</prop></propstat></response>'
            '</multistatus>')
        entries = cloud_sync.WebDavClient._parse_propfind(
            body, "http://h/dav/x/")
        self.assertEqual(len(entries), 1)
        # %26 → &（percent-decode）
        self.assertEqual(entries[0]["name"], "a b " + "\x26" + ".txt")
        self.assertEqual(entries[0]["size"], 7)

        # href 里裸 & 不合法，服务器会写成实体（amp 变量），要还原成 &
        body2 = ('<multistatus xmlns="DAV:"><response>'
                 '<href>/dav/x/foo' + amp + 'bar.txt</href>'
                 '<propstat><prop><resourcetype/></prop></propstat>'
                 '</response></multistatus>')
        entries2 = cloud_sync.WebDavClient._parse_propfind(
            body2, "http://h/dav/x/")
        self.assertEqual([e["name"] for e in entries2],
                         ["foo" + "\x26" + "bar.txt"])


# --------------------------------------------------------------------------
# 0.1.21：自动同步配套（运行中 appid / 真拥有判定 / 两阶段拉取回滚）
# --------------------------------------------------------------------------

class AutoSyncHelpersTest(unittest.TestCase):
    def test_running_game_appids_from_reaper_and_environ(self):
        with tempfile.TemporaryDirectory() as proc:
            d1 = Path(proc) / "101"
            d1.mkdir()
            (d1 / "cmdline").write_bytes(
                b"/home/steam/reaper\x00SteamLaunch\x00AppId=620\x00--\x00")
            d2 = Path(proc) / "102"
            d2.mkdir()
            (d2 / "environ").write_bytes(
                b"PATH=/usr/bin\x00SteamAppId=570\x00HOME=/root\x00")
            d3 = Path(proc) / "103"
            d3.mkdir()
            (d3 / "cmdline").write_bytes(b"/home/steam/reaper\x00AppId=0\x00")
            (Path(proc) / "self").mkdir()
            self.assertEqual(cloud_sync.running_game_appids(proc), {"620", "570"})

    def test_running_game_appids_missing_proc_dir(self):
        self.assertEqual(cloud_sync.running_game_appids("/nonexistent-proc"), set())

    def test_steam_owned_state(self):
        # 有 ManifestIds 版本锁 → 假拥有 → 允许方案 A（False）
        self.assertFalse(cloud_sync.steam_owned_state({"12345"}, {"12345": "1"}))
        # 无锁 + 无云开关 → 保守视为真拥有（True）
        self.assertTrue(cloud_sync.steam_owned_state(set(), {"999": "1"}))
        # 无锁 + 云开关 1 → 真拥有
        self.assertTrue(cloud_sync.steam_owned_state(
            set(), {"999": "1"}, cloud_enabled=True))
        # 0.1.28：本机没装该游戏（拿不到 ACF/depots）→ 不能判成真拥有
        self.assertFalse(cloud_sync.steam_owned_state(set(), {}))
        self.assertTrue(cloud_sync.steam_owned_state(
            set(), {}, cloud_enabled=True))

    def test_is_game_appid(self):
        # 7 = Steam Client；241100 = Steam Input 控制器配置；<10 全是 Valve 内部
        self.assertFalse(cloud_sync.is_game_appid("7"))
        self.assertFalse(cloud_sync.is_game_appid("241100"))
        self.assertFalse(cloud_sync.is_game_appid("3"))
        self.assertFalse(cloud_sync.is_game_appid("abc"))
        self.assertFalse(cloud_sync.is_game_appid(""))
        self.assertTrue(cloud_sync.is_game_appid("10"))
        self.assertTrue(cloud_sync.is_game_appid("620"))
        self.assertTrue(cloud_sync.is_game_appid("813230"))

    def test_scan_and_overview_skip_non_game_appids(self):
        with tempfile.TemporaryDirectory() as td:
            _seed_local(td)                       # 620
            d7 = Path(td) / "userdata" / "1741611280" / "7" / "remote"
            d7.mkdir(parents=True)
            (d7 / "sharedconfig.vdf").write_bytes(b"x")
            saves = cloud_sync.scan_local_saves(td)
            self.assertNotIn("7", saves["1741611280"])
            self.assertIn("620", saves["1741611280"])
            self.assertNotIn("7",
                             cloud_sync.list_local_save_dirs(td)["1741611280"])
            ov = cloud_sync.build_overview(td, None)
            self.assertEqual([r["appid"] for r in ov["rows"]], ["620"])

    def test_list_local_save_dirs(self):
        with tempfile.TemporaryDirectory() as td:
            _seed_local(td)
            self.assertEqual(cloud_sync.list_local_save_dirs(td),
                             {"1741611280": ["620"]})
            # 没有 remote/ 的 appid 目录不算
            (Path(td) / "userdata" / "1741611280" / "999").mkdir()
            self.assertEqual(cloud_sync.list_local_save_dirs(td),
                             {"1741611280": ["620"]})

    def test_read_remote_manifest(self):
        dav = FakeDav()
        client = _make_client(dav)
        client.ensure_collection("1", "2")
        client.put_bytes(b'{"version":1,"uploaded_at":123.0,"files":{}}',
                         "1", "2", cloud_sync.MANIFEST_NAME)
        uploaded_at, manifest = cloud_sync.read_remote_manifest(client, "1", "2")
        self.assertEqual(uploaded_at, 123.0)
        self.assertEqual(manifest.get("version"), 1)
        uploaded_at2, manifest2 = cloud_sync.read_remote_manifest(client, "1", "3")
        self.assertEqual(uploaded_at2, 0.0)
        self.assertIsNone(manifest2)


class TransactionalDownloadTest(unittest.TestCase):
    def _prepare(self, td):
        """本地先 upload 一份远端，再把本地改成「另一版」→ 拉取需要下载 2 个文件。"""
        rdir = _seed_local(td)
        dav = FakeDav()
        client = _make_client(dav)
        cloud_sync.upload_save(client, td, "1741611280", "620")
        (rdir / "save.dat").write_bytes(b"local-version")
        (rdir / "saves" / "slot1.sav").write_bytes(b"y" * 100)
        return rdir, dav, client

    def test_failure_during_phase1_leaves_local_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            rdir, dav, client = self._prepare(td)
            orig = dav.handle

            def flaky(method, url, data=None, headers=None,
                      allowed=(200, 201, 204, 207, 404, 405)):
                if method == "GET" and "slot1.sav" in url:
                    raise cloud_sync.WebDavError("模拟下载失败")
                return orig(method, url, data, headers, allowed)

            client._request = flaky
            with self.assertRaises(cloud_sync.WebDavError):
                cloud_sync.download_save(client, td, "1741611280", "620")
            # 本地两个文件都还是改动后的内容（没有被换掉一半）
            self.assertEqual((rdir / "save.dat").read_bytes(), b"local-version")
            self.assertEqual((rdir / "saves" / "slot1.sav").read_bytes(), b"y" * 100)
            # staging 已清理
            self.assertFalse((rdir.parent / ".sff_staging").exists())

    def test_cancel_mid_phase1_keeps_local(self):
        with tempfile.TemporaryDirectory() as td:
            rdir, _dav, client = self._prepare(td)

            class _Ev(object):
                def __init__(self):
                    self.calls = 0

                def is_set(self):
                    self.calls += 1
                    return self.calls > 1      # 第 2 个文件时取消

            with self.assertRaises(cloud_sync.WebDavError):
                cloud_sync.download_save(client, td, "1741611280", "620",
                                         cancel=_Ev())
            self.assertEqual((rdir / "save.dat").read_bytes(), b"local-version")
            self.assertEqual((rdir / "saves" / "slot1.sav").read_bytes(), b"y" * 100)
            self.assertFalse((rdir.parent / ".sff_staging").exists())

    def test_sha_mismatch_aborts_without_touching_local(self):
        with tempfile.TemporaryDirectory() as td:
            rdir, dav, client = self._prepare(td)
            # 篡改远端 slot1.sav（与 manifest 记录的 sha 不一致）
            key = "/dav/sff-deck/1741611280/620/saves/slot1.sav"
            self.assertIn(key, dav.files)
            dav.files[key] = b"z" * 100
            with self.assertRaises(cloud_sync.WebDavError):
                cloud_sync.download_save(client, td, "1741611280", "620")
            self.assertEqual((rdir / "save.dat").read_bytes(), b"local-version")
            self.assertEqual((rdir / "saves" / "slot1.sav").read_bytes(), b"y" * 100)
            self.assertFalse((rdir.parent / ".sff_staging").exists())


# --------------------------------------------------------------------------
# Steam Auto-Cloud（remotecache.vdf root != 0，实测 Animal Well root=12）
# --------------------------------------------------------------------------

class AutoCloudTest(unittest.TestCase):
    VDF = (
        '"813230"\n'
        '{\n'
        '\t"ChangeNumber"\t\t"0"\n'
        '\t"Billy Basso/Animal Well/AnimalWell.sav"\n'
        '\t{\n'
        '\t\t"root"\t\t"12"\n'
        '\t\t"size"\t\t"11"\n'
        '\t\t"sha"\t\t"abc"\n'
        '\t}\n'
        '}\n'
    )

    def _seed(self, td, appid="813230"):
        steam = Path(td) / "Steam"
        ud = steam / "userdata" / "1741611280" / appid
        ud.mkdir(parents=True, exist_ok=True)
        (ud / "remotecache.vdf").write_text(self.VDF, encoding="utf-8")
        pfx = (steam / "steamapps" / "compatdata" / appid / "pfx" / "drive_c"
               / "users" / "steamuser" / "AppData" / "LocalLow"
               / "Billy Basso" / "Animal Well")
        pfx.mkdir(parents=True, exist_ok=True)
        (pfx / "AnimalWell.sav").write_bytes(b"save-data-1")
        return steam

    def test_read_remotecache(self):
        with tempfile.TemporaryDirectory() as td:
            steam = self._seed(td)
            entries = cloud_sync.read_remotecache(steam, "1741611280", "813230")
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["rel"],
                             "Billy Basso/Animal Well/AnimalWell.sav")
            self.assertEqual(entries[0]["root"], "12")

    def test_resolve_and_scan_autocloud(self):
        with tempfile.TemporaryDirectory() as td:
            steam = self._seed(td)
            files = cloud_sync.resolve_local_files(steam, "1741611280", "813230")
            self.assertIn("Billy Basso/Animal Well/AnimalWell.sav", files)
            saves = cloud_sync.scan_local_saves(steam)
            game = saves["1741611280"]["813230"]
            self.assertEqual(game["file_count"], 1)
            self.assertEqual(game["files"][0]["size"], len(b"save-data-1"))

    def test_resolve_local_files_falls_back_to_autocloud_marker(self):
        """刚装完没跑过、没有 remotecache：靠 pfx 里的 steam_autocloud.vdf 标记定位。"""
        with tempfile.TemporaryDirectory() as td:
            steam = Path(td) / "Steam"
            gap = (steam / "steamapps" / "compatdata" / "813230" / "pfx" / "drive_c"
                   / "users" / "steamuser" / "AppData" / "LocalLow"
                   / "Billy Basso" / "Animal Well")
            gap.mkdir(parents=True)
            (gap / "steam_autocloud.vdf").write_text("x", encoding="utf-8")
            (gap / "AnimalWell.sav").write_bytes(b"save-data-1")
            files = cloud_sync.resolve_local_files(steam, "1741611280", "813230")
            self.assertIn("Billy Basso/Animal Well/AnimalWell.sav", files)

    def test_list_local_save_dirs_includes_autocloud(self):
        with tempfile.TemporaryDirectory() as td:
            steam = self._seed(td)
            self.assertEqual(cloud_sync.list_local_save_dirs(steam),
                             {"1741611280": ["813230"]})

    def test_autocloud_upload_download_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            steam = self._seed(td)
            dav = FakeDav()
            client = _make_client(dav)
            res = cloud_sync.upload_save(client, steam, "1741611280", "813230")
            self.assertEqual(res["uploaded"], 1)
            self.assertIn(
                "/dav/sff-deck/1741611280/813230/"
                "Billy%20Basso/Animal%20Well/AnimalWell.sav", dav.files)
            # 删本地（模拟另一台）→ 拉取 → 落回 pfx 里同一位置
            target = cloud_sync.locate_autocloud_file(
                steam, "813230", "Billy Basso/Animal Well/AnimalWell.sav")
            self.assertIsNotNone(target)
            target.unlink()
            res2 = cloud_sync.download_save(client, steam, "1741611280", "813230")
            self.assertEqual(res2["downloaded"], 1)
            self.assertEqual(target.read_bytes(), b"save-data-1")


class SavedGamesRootTest(unittest.TestCase):
    """0.1.32：Auto-Cloud root 9 = ``%USERPROFILE%/Saved Games``（实测 Hades II）。"""

    VDF = (
        '"1145350"\n'
        '{\n'
        '\t"ChangeNumber"\t\t"2"\n'
        '\t"Hades II/Profile1.sav"\n'
        '\t{\n'
        '\t\t"root"\t\t"9"\n'
        '\t\t"size"\t\t"44501"\n'
        '\t\t"sha"\t\t"abc"\n'
        '\t}\n'
        '}\n'
    )

    def _seed(self, td):
        steam = Path(td) / "Steam"
        ud = steam / "userdata" / "1741611280" / "1145350"
        ud.mkdir(parents=True, exist_ok=True)
        (ud / "remotecache.vdf").write_text(self.VDF, encoding="utf-8")
        d = (steam / "steamapps" / "compatdata" / "1145350" / "pfx"
             / "drive_c" / "users" / "steamuser" / "Saved Games" / "Hades II")
        d.mkdir(parents=True, exist_ok=True)
        (d / "Profile1.sav").write_bytes(b"save-data-2")
        (d / "steam_autocloud.vdf").write_text("x", encoding="utf-8")
        return steam, d

    def test_resolve_and_scan_saved_games_root(self):
        with tempfile.TemporaryDirectory() as td:
            steam, d = self._seed(td)
            files = cloud_sync.resolve_local_files(steam, "1741611280", "1145350")
            self.assertIn("Hades II/Profile1.sav", files)
            self.assertEqual(files["Hades II/Profile1.sav"], d / "Profile1.sav")
            saves = cloud_sync.scan_local_saves(steam)
            game = saves["1741611280"]["1145350"]
            self.assertEqual(game["file_count"], 1)
            self.assertEqual(game["files"][0]["rel"], "Hades II/Profile1.sav")

    def test_marker_fallback_in_saved_games(self):
        """没有 remotecache：靠 Saved Games/Hades II/steam_autocloud.vdf 兜底。"""
        with tempfile.TemporaryDirectory() as td:
            steam = Path(td) / "Steam"
            d = (steam / "steamapps" / "compatdata" / "1145350" / "pfx"
                 / "drive_c" / "users" / "steamuser" / "Saved Games" / "Hades II")
            d.mkdir(parents=True)
            (d / "steam_autocloud.vdf").write_text("x", encoding="utf-8")
            (d / "Profile1.sav").write_bytes(b"save-data-2")
            files = cloud_sync.resolve_local_files(steam, "1741611280", "1145350")
            self.assertIn("Hades II/Profile1.sav", files)

    def test_autocloud_target_root9_maps_to_saved_games(self):
        with tempfile.TemporaryDirectory() as td:
            users = (Path(td) / "Steam" / "steamapps" / "compatdata"
                     / "1145350" / "pfx" / "drive_c" / "users")
            (users / "steamuser").mkdir(parents=True)
            target = cloud_sync.autocloud_target(
                Path(td) / "Steam", "1145350", "Hades II/New.sav", "9")
            norm = str(target).replace("\\", "/")
            self.assertIn("/steamuser/Saved Games/Hades II/New.sav", norm)

    def test_upload_writes_root9_into_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            steam, _d = self._seed(td)
            dav = FakeDav()
            client = _make_client(dav)
            res = cloud_sync.upload_save(client, steam, "1741611280", "1145350")
            self.assertEqual(res["uploaded"], 1)
            manifest = cloud_sync._parse_manifest(
                client.get_bytes("1741611280", "1145350",
                                 cloud_sync.MANIFEST_NAME))
            self.assertEqual(
                manifest["files"]["Hades II/Profile1.sav"]["root"], "9")


class InstallDirRootTest(unittest.TestCase):
    """0.1.33：Auto-Cloud root 1 = 游戏安装目录（实测 Slay the Spire）。"""

    def _seed(self, td):
        steam = Path(td) / "Steam"
        common = steam / "steamapps" / "common" / "SlayTheSpire"
        (common / "preferences").mkdir(parents=True)
        (common / "saves").mkdir(parents=True)
        (common / "preferences" / "STSPlayer").write_bytes(b"p" * 49)
        (common / "saves" / "IRONCLAD.autosave").write_bytes(b"s" * 10112)
        (steam / "steamapps" / "appmanifest_646570.acf").write_text(
            '"AppState"\n{\n\t"appid"\t\t"646570"\n'
            '\t"installdir"\t\t"SlayTheSpire"\n}\n', encoding="utf-8")
        ud = steam / "userdata" / "1741611280" / "646570"
        ud.mkdir(parents=True)
        (ud / "remotecache.vdf").write_text(
            '"646570"\n{\n'
            '\t"preferences/STSPlayer"\n\t{\n\t\t"root"\t\t"1"\n'
            '\t\t"size"\t\t"49"\n\t}\n'
            '\t"saves/IRONCLAD.autosave"\n\t{\n\t\t"root"\t\t"1"\n'
            '\t\t"size"\t\t"10112"\n\t}\n'
            '}\n', encoding="utf-8")
        return steam, common

    def test_resolve_and_scan_installdir_root1(self):
        with tempfile.TemporaryDirectory() as td:
            steam, common = self._seed(td)
            self.assertEqual(cloud_sync.game_installdir(steam, "646570"), common)
            files = cloud_sync.resolve_local_files(steam, "1741611280", "646570")
            self.assertIn("preferences/STSPlayer", files)
            self.assertIn("saves/IRONCLAD.autosave", files)
            self.assertEqual(files["saves/IRONCLAD.autosave"],
                             common / "saves" / "IRONCLAD.autosave")
            saves = cloud_sync.scan_local_saves(steam)
            self.assertEqual(saves["1741611280"]["646570"]["file_count"], 2)

    def test_autocloud_target_root1_installdir(self):
        with tempfile.TemporaryDirectory() as td:
            steam, common = self._seed(td)
            # 父目录不存在的 rel → 走 root_hint="1" 分支
            target = cloud_sync.autocloud_target(
                steam, "646570", "otherdir/NEW.file", "1")
            self.assertEqual(target, common / "otherdir" / "NEW.file")

    def test_autocloud_target_by_parent_in_installdir(self):
        with tempfile.TemporaryDirectory() as td:
            steam, common = self._seed(td)
            # 没给 root_hint，但 saves/ 已存在 → 走父目录推断
            target = cloud_sync.autocloud_target(
                steam, "646570", "saves/NEW2.autosave", "")
            self.assertEqual(target, common / "saves" / "NEW2.autosave")

    def test_upload_from_installdir(self):
        with tempfile.TemporaryDirectory() as td:
            steam, _common = self._seed(td)
            dav = FakeDav()
            client = _make_client(dav)
            res = cloud_sync.upload_save(client, steam, "1741611280", "646570")
            self.assertEqual(res["uploaded"], 2)
            self.assertIn(
                "/dav/sff-deck/1741611280/646570/preferences/STSPlayer",
                dav.files)


class RootNumberDirTest(unittest.TestCase):
    """0.1.34：有 root 编号时按「root → 精确目录」定位（回退才盲搜）。

    root 编号（Windows 枚举）：2=WinMyDocuments、3=WinAppDataLocal、
    4=WinAppDataRoaming、9=WinSavedGames、10=WinProgramData、12=LocalLow。
    """

    def _seed(self, td, appid="900001"):
        steam = Path(td) / "Steam"
        user = (steam / "steamapps" / "compatdata" / appid / "pfx"
                / "drive_c" / "users" / "steamuser")
        (user / "AppData" / "Local" / "G").mkdir(parents=True)
        (user / "AppData" / "Roaming" / "G").mkdir(parents=True)
        (user / "My Documents" / "G").mkdir(parents=True)
        (steam / "steamapps" / "compatdata" / appid / "pfx"
         / "drive_c" / "ProgramData" / "G").mkdir(parents=True)
        (user / "AppData" / "Local" / "G" / "same.dat").write_bytes(b"LOCAL")
        (user / "AppData" / "Roaming" / "G" / "same.dat").write_bytes(b"ROAMING")
        (user / "My Documents" / "G" / "doc.dat").write_bytes(b"DOC")
        (steam / "steamapps" / "compatdata" / appid / "pfx"
         / "drive_c" / "ProgramData" / "G" / "pd.dat").write_bytes(b"PD")
        return steam, user

    def _write_rc(self, steam, appid, entries):
        ud = steam / "userdata" / "1741611280" / appid
        ud.mkdir(parents=True, exist_ok=True)
        lines = ['"%s"' % appid, "{", '\t"ChangeNumber"\t\t"0"']
        for rel, root in entries:
            lines += ['\t"%s"' % rel, "\t{", '\t\t"root"\t\t"%s"' % root,
                      '\t\t"size"\t\t"1"', "\t}"]
        lines.append("}")
        (ud / "remotecache.vdf").write_text("\n".join(lines) + "\n",
                                            encoding="utf-8")

    def test_root4_picks_roaming_when_same_rel_exists_in_local(self):
        with tempfile.TemporaryDirectory() as td:
            steam, user = self._seed(td)
            self._write_rc(steam, "900001", [("G/same.dat", "4")])
            files = cloud_sync.resolve_local_files(steam, "1741611280", "900001")
            self.assertEqual(files.get("G/same.dat"),
                             user / "AppData" / "Roaming" / "G" / "same.dat")

    def test_root3_picks_local_when_same_rel_exists_in_roaming(self):
        with tempfile.TemporaryDirectory() as td:
            steam, user = self._seed(td)
            self._write_rc(steam, "900001", [("G/same.dat", "3")])
            files = cloud_sync.resolve_local_files(steam, "1741611280", "900001")
            self.assertEqual(files.get("G/same.dat"),
                             user / "AppData" / "Local" / "G" / "same.dat")

    def test_root10_programdata(self):
        with tempfile.TemporaryDirectory() as td:
            steam, _user = self._seed(td)
            self._write_rc(steam, "900001", [("G/pd.dat", "10")])
            files = cloud_sync.resolve_local_files(steam, "1741611280", "900001")
            self.assertIn("G/pd.dat", files)
            self.assertIn("ProgramData", str(files["G/pd.dat"]).replace("\\", "/"))

    def test_root2_my_documents(self):
        with tempfile.TemporaryDirectory() as td:
            steam, user = self._seed(td)
            self._write_rc(steam, "900001", [("G/doc.dat", "2")])
            files = cloud_sync.resolve_local_files(steam, "1741611280", "900001")
            self.assertEqual(files.get("G/doc.dat"),
                             user / "My Documents" / "G" / "doc.dat")

    def test_autocloud_target_root10_programdata(self):
        with tempfile.TemporaryDirectory() as td:
            steam, _user = self._seed(td)
            target = cloud_sync.autocloud_target(
                steam, "900001", "G/NEW.dat", "10")
            norm = str(target).replace("\\", "/")
            self.assertTrue(norm.endswith("drive_c/ProgramData/G/NEW.dat"), norm)


class RemoteAppidsTest(unittest.TestCase):
    def test_list_remote_appids(self):
        dav = FakeDav()
        client = _make_client(dav)
        client.ensure_collection()
        client.ensure_collection("1741611280", "813230")
        client.ensure_collection("1741611280", "620")
        client.ensure_collection("1741611280", "config")   # 非数字不算
        self.assertEqual(
            cloud_sync.list_remote_appids(client, "1741611280"),
            ["620", "813230"])


class FirstPullAutoCloudTest(unittest.TestCase):
    """另一台机器全新（无 userdata 目录 / 无 remotecache）→ 按 manifest 的 root 拉回。"""

    def test_first_pull_uses_manifest_root(self):
        with tempfile.TemporaryDirectory() as td:
            # 机器 A：Auto-Cloud 存档 → 上传（manifest 记 root=12）
            steam_a = Path(td) / "A" / "Steam"
            ud_a = steam_a / "userdata" / "1741611280" / "813230"
            ud_a.mkdir(parents=True)
            (ud_a / "remotecache.vdf").write_text(AutoCloudTest.VDF,
                                                  encoding="utf-8")
            pfx = (steam_a / "steamapps" / "compatdata" / "813230" / "pfx"
                   / "drive_c" / "users" / "steamuser" / "AppData" / "LocalLow"
                   / "Billy Basso" / "Animal Well")
            pfx.mkdir(parents=True)
            (pfx / "AnimalWell.sav").write_bytes(b"save-data-1")
            dav = FakeDav()
            client = _make_client(dav)
            cloud_sync.upload_save(client, steam_a, "1741611280", "813230")

            # 机器 B：全新 steam 根
            steam_b = Path(td) / "B" / "Steam"
            steam_b.mkdir(parents=True)
            res = cloud_sync.download_save(client, steam_b, "1741611280", "813230")
            self.assertEqual(res["downloaded"], 1)
            target = (steam_b / "steamapps" / "compatdata" / "813230" / "pfx"
                      / "drive_c" / "users" / "steamuser" / "AppData" / "LocalLow"
                      / "Billy Basso" / "Animal Well" / "AnimalWell.sav")
            self.assertTrue(target.is_file())
            self.assertEqual(target.read_bytes(), b"save-data-1")


    def test_first_pull_without_root_hint_uses_existing_parent_dir(self):
        """云上 manifest 是旧版（无 root）上传的；本机 pfx 里已有该游戏目录 →
        首次拉取应按「父目录存在」落到 LocalLow，而不是 remote/。"""
        import hashlib as _hashlib
        import json as _json
        dav = FakeDav()
        client = _make_client(dav)
        client.ensure_collection("1741611280", "813230",
                                 "Billy Basso", "Animal Well")
        payload = b"save-data-1"
        client.put_bytes(payload, "1741611280", "813230",
                         "Billy Basso/Animal Well/AnimalWell.sav")
        client.put_bytes(
            _json.dumps({
                "version": 1, "account": "1741611280", "appid": "813230",
                "uploaded_at": 123.0,
                "files": {"Billy Basso/Animal Well/AnimalWell.sav": {
                    "size": len(payload),
                    "sha256": _hashlib.sha256(payload).hexdigest(),
                    "mtime": 1.0, "root": ""}},
            }).encode("utf-8"),
            "1741611280", "813230", cloud_sync.MANIFEST_NAME)

        with tempfile.TemporaryDirectory() as td:
            steam = Path(td) / "Steam"
            gap = (steam / "steamapps" / "compatdata" / "813230" / "pfx"
                   / "drive_c" / "users" / "steamuser" / "AppData" / "LocalLow"
                   / "Billy Basso" / "Animal Well")
            gap.mkdir(parents=True)
            (gap / "steam_autocloud.vdf").write_text("x", encoding="utf-8")
            res = cloud_sync.download_save(client, steam, "1741611280", "813230")
            self.assertEqual(res["downloaded"], 1)
            self.assertEqual((gap / "AnimalWell.sav").read_bytes(), payload)


class ConsoleLogTest(unittest.TestCase):
    def test_running_games_from_console_log(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "console_log.txt"
            log.write_text(
                "[2026-12-21 15:07:36] Game process updated : AppID 813230 \"x\" ProcID 1\n"
                "[2026-12-21 15:07:54] Game process removed: AppID 813230 \"x\" ProcID 2\n"
                "[2026-12-21 16:49:27] Game process updated : AppID 813230 \"x\" ProcID 3\n",
                encoding="utf-8")
            self.assertEqual(
                cloud_sync.running_games_from_console_log(log), {"813230"})
            with open(log, "a", encoding="utf-8") as fh:
                fh.write("[2026-12-21 16:51:09] Game process removed: "
                         "AppID 813230 \"x\" ProcID 4\n")
            self.assertEqual(
                cloud_sync.running_games_from_console_log(log), set())

    def test_missing_console_log_returns_empty(self):
        self.assertEqual(
            cloud_sync.running_games_from_console_log(
                "/nonexistent/console_log.txt"),
            set())


class OverviewOnlyLocalTest(unittest.TestCase):
    """0.1.29：build_overview 只列本机有存档的游戏；远端摘要优先 1 次 GET manifest。"""

    def test_remote_only_appid_not_listed(self):
        with tempfile.TemporaryDirectory() as td, \
                tempfile.TemporaryDirectory() as other:
            _seed_local(td)                                    # 本机只有 620
            _seed_local(other, appid="813230")                 # 另一台机器的存档
            dav = FakeDav()
            client = _make_client(dav)
            client.ensure_collection()
            cloud_sync.upload_save(client, other, "1741611280", "813230")
            # 云端确实有 813230，但本机没有 → 不进列表
            self.assertIn("813230",
                          cloud_sync.list_remote_appids(client, "1741611280"))
            ov = cloud_sync.build_overview(td, client)
            self.assertEqual([r["appid"] for r in ov["rows"]], ["620"])
            self.assertIsNone(ov["rows"][0]["remote"])

    def test_overview_reads_manifest_without_walking_dirs(self):
        with tempfile.TemporaryDirectory() as td:
            _seed_local(td)
            dav = FakeDav()
            client = _make_client(dav)
            client.ensure_collection()
            cloud_sync.upload_save(client, td, "1741611280", "620")
            calls = []
            orig = dav.handle

            def spy(method, url, data=None, headers=None,
                    allowed=(200, 201, 204, 207, 404, 405)):
                calls.append((method, urllib.parse.urlsplit(url).path))
                return orig(method, url, data=data, headers=headers,
                            allowed=allowed)

            client._request = spy
            ov = cloud_sync.build_overview(td, client)
            self.assertEqual(ov["rows"][0]["state"], "in_sync")
            walks = [c for c in calls if c[0] == "PROPFIND"
                     and c[1].rstrip("/").endswith("620")]
            self.assertEqual(walks, [])           # 不再逐个 appid 递归列目录


class InstalledAppidsTest(unittest.TestCase):
    """0.1.30：installed_appids 只收游戏（过滤 Steam 系统工具 / 非游戏 appid）。"""

    def test_filters_tools_and_non_games(self):
        with tempfile.TemporaryDirectory() as td:
            sa = Path(td) / "steamapps"
            sa.mkdir(parents=True)
            (sa / "appmanifest_620.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"620"\n'
                '\t"name"\t\t"Portal 2"\n}\n', encoding="utf-8")
            (sa / "appmanifest_813230.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"813230"\n'
                '\t"name"\t\t"Animal Well"\n}\n', encoding="utf-8")
            (sa / "appmanifest_1070560.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"1070560"\n'
                '\t"name"\t\t"Steam Linux Runtime 1.0 (scout)"\n}\n',
                encoding="utf-8")
            (sa / "appmanifest_7.acf").write_text(
                '"AppState"\n{\n\t"name"\t\t"Steam Client"\n}\n',
                encoding="utf-8")
            (sa / "appmanifest_abc.acf").write_text(
                '"AppState"\n{\n\t"name"\t\t"bad"\n}\n', encoding="utf-8")
            self.assertEqual(cloud_sync.installed_appids(td), {"620", "813230"})
            self.assertIn("1070560",
                          cloud_sync.installed_appids(td, include_tools=True))

    def test_missing_steamapps_returns_empty(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(cloud_sync.installed_appids(td), set())


class OverviewInstalledOnlyTest(unittest.TestCase):
    """0.1.46：存档同步只对本机已安装的游戏生效 —— 没装/卸载的不再列出。"""

    @staticmethod
    def _seed_installed(steam_root, appid):
        sa = Path(steam_root) / "steamapps"
        sa.mkdir(parents=True, exist_ok=True)
        (sa / ("appmanifest_%s.acf" % appid)).write_text(
            '"AppState"\n{\n\t"appid"\t\t"%s"\n\t"name"\t\t"Game %s"\n}\n'
            % (appid, appid), encoding="utf-8")

    def test_uninstalled_appid_not_listed(self):
        with tempfile.TemporaryDirectory() as td:
            _seed_local(td, appid="620")        # 已安装 + 有存档
            _seed_local(td, appid="813230")     # 有存档但未安装
            self._seed_installed(td, "620")
            ov = cloud_sync.build_overview(td)
            self.assertEqual([r["appid"] for r in ov["rows"]], ["620"])

    def test_installed_only_filter_can_be_disabled(self):
        with tempfile.TemporaryDirectory() as td:
            _seed_local(td, appid="620")
            _seed_local(td, appid="813230")
            self._seed_installed(td, "620")
            ov = cloud_sync.build_overview(td, installed_only=False)
            self.assertEqual(sorted(r["appid"] for r in ov["rows"]),
                             ["620", "813230"])


class UfsRootOverrideTest(unittest.TestCase):
    """0.1.46：AppInfo ufs.rootoverrides.addpath（Alabaster Dawn 3110760）。"""

    VDF = (
        '"3110760"\n'
        '{\n'
        '\t"Default/System.save"\n'
        '\t{\n'
        '\t\t"root"\t\t"3"\n'
        '\t\t"size"\t\t"4"\n'
        '\t}\n'
        '}\n'
    )

    def setUp(self):
        self._orig_file = cloud_sync._OVERRIDE_DISK_FILE
        cloud_sync._UFS_OVERRIDE_CACHE.clear()
        cloud_sync.set_override_cache_file("")

    def tearDown(self):
        cloud_sync._UFS_OVERRIDE_CACHE.clear()
        cloud_sync.set_override_cache_file(self._orig_file)

    def test_addpath_finds_local_save(self):
        with tempfile.TemporaryDirectory() as td:
            save = (Path(td) / "steamapps" / "compatdata" / "3110760" / "pfx"
                    / "drive_c" / "users" / "steamuser" / "AppData" / "Local"
                    / "Alabaster Dawn" / "Saves" / "Default" / "System.save")
            save.parent.mkdir(parents=True)
            save.write_bytes(b"SAVE")
            rc = Path(td) / "userdata" / "acc" / "3110760" / "remotecache.vdf"
            rc.parent.mkdir(parents=True)
            rc.write_text(self.VDF, encoding="utf-8")
            info = {"ufs": {"rootoverrides": {"0": {
                "root": "WinAppDataLocal", "useinstead": "WinAppDataLocal",
                "addpath": "Alabaster Dawn/Saves/", "os": "Windows"}}}}
            with mock.patch("sff_dd.appinfo.fetch_info", return_value=info):
                # 0.1.48：扫描路径默认不联网 → 先刷新 addpath 缓存
                cloud_sync.refresh_ufs_root_addpaths("3110760")
                files = cloud_sync.resolve_local_files(td, "acc", "3110760")
            self.assertEqual(files.get("Default/System.save"), save)

    def test_no_appinfo_returns_empty_overrides(self):
        with mock.patch("sff_dd.appinfo.fetch_info",
                        side_effect=RuntimeError("offline")):
            self.assertEqual(
                cloud_sync.ufs_root_addpaths("3110760", allow_fetch=True), {})

    def test_allow_fetch_false_does_not_call_appinfo(self):
        """0.1.48：扫描路径默认不联网 —— 没缓存时直接返回 {}、不写缓存。"""
        with mock.patch("sff_dd.appinfo.fetch_info",
                        side_effect=AssertionError("不应联网")):
            self.assertEqual(cloud_sync.ufs_root_addpaths("999010"), {})
        self.assertNotIn("999010", cloud_sync._UFS_OVERRIDE_CACHE)

    def test_root_name_case_insensitive(self):
        """0.1.47：root/useinstead 名字比较不区分大小写（对齐 CloudRedirect 的 _stricmp）。"""
        info = {"ufs": {"rootoverrides": {"0": {
            "root": "WinAppDataRoaming", "useinstead": "winappdataroaming",
            "addpath": "SomeGame/Saves/", "os": "windows"}}}}
        with mock.patch("sff_dd.appinfo.fetch_info", return_value=info):
            got = cloud_sync.ufs_root_addpaths("999002", allow_fetch=True)
        self.assertEqual(got, {"4": "SomeGame/Saves"})

    def test_unknown_root_name_ignored(self):
        info = {"ufs": {"rootoverrides": {"0": {
            "root": "WinSomethingElse", "addpath": "X/", "os": "Windows"}}}}
        with mock.patch("sff_dd.appinfo.fetch_info", return_value=info):
            self.assertEqual(
                cloud_sync.ufs_root_addpaths("999003", allow_fetch=True), {})

    def test_wincommonappdata_mapped(self):
        info = {"ufs": {"rootoverrides": {"0": {
            "root": "WinCommonAppData", "addpath": "CommonSaves/",
            "os": "Windows"}}}}
        with mock.patch("sff_dd.appinfo.fetch_info", return_value=info):
            self.assertEqual(
                cloud_sync.ufs_root_addpaths("999004", allow_fetch=True),
                {"10": "CommonSaves"})

    def test_failure_retries_after_short_ttl(self):
        """0.1.47：AppInfo 失败只缓存 60 秒 —— TTL 过期后再调会重试并成功。"""
        calls = []

        def fake_fetch(aid):
            calls.append(aid)
            if len(calls) == 1:
                raise RuntimeError("offline")
            return {"ufs": {"rootoverrides": {"0": {
                "root": "winappdatalocal",
                "addpath": "Alabaster Dawn/Saves/", "os": "Windows"}}}}

        with mock.patch("sff_dd.appinfo.fetch_info", side_effect=fake_fetch):
            self.assertEqual(
                cloud_sync.ufs_root_addpaths("999005", allow_fetch=True), {})
            ts, data, ok = cloud_sync._UFS_OVERRIDE_CACHE["999005"]
            self.assertFalse(ok)
            # 把失败缓存时间往前拨 61 秒（模拟 60 秒重试 TTL 过期）
            cloud_sync._UFS_OVERRIDE_CACHE["999005"] = (ts - 61.0, data, ok)
            got = cloud_sync.ufs_root_addpaths("999005", allow_fetch=True)
        self.assertEqual(got, {"3": "Alabaster Dawn/Saves"})
        self.assertEqual(len(calls), 2)

    def test_empty_result_cached_on_disk(self):
        """0.1.48：查过但没有 addpath 也落盘（空 dict），下次扫描不再联网。"""
        with tempfile.TemporaryDirectory() as td:
            cache_file = str(Path(td) / "ufs_rootoverrides.json")
            cloud_sync.set_override_cache_file(cache_file)
            info = {"ufs": {"rootoverrides": {}}}
            with mock.patch("sff_dd.appinfo.fetch_info", return_value=info):
                self.assertEqual(
                    cloud_sync.refresh_ufs_root_addpaths("999012"), {})
            cloud_sync._UFS_OVERRIDE_CACHE.clear()
            cloud_sync._OVERRIDE_DISK = None
            with mock.patch("sff_dd.appinfo.fetch_info",
                            side_effect=AssertionError("不应联网")):
                self.assertEqual(cloud_sync.ufs_root_addpaths("999012"), {})
            self.assertIn("999012", json.loads(
                Path(cache_file).read_text(encoding="utf-8")))

    def test_disk_cache_survives_memory_clear(self):
        """0.1.48：addpath 落盘 —— 清内存缓存（模拟插件重启）后仍能命中、不联网。"""
        with tempfile.TemporaryDirectory() as td:
            cache_file = str(Path(td) / "ufs_rootoverrides.json")
            cloud_sync.set_override_cache_file(cache_file)
            info = {"ufs": {"rootoverrides": {"0": {
                "root": "WinAppDataLocal", "useinstead": "WinAppDataLocal",
                "addpath": "Alabaster Dawn/Saves/", "os": "Windows"}}}}
            with mock.patch("sff_dd.appinfo.fetch_info", return_value=info):
                cloud_sync.refresh_ufs_root_addpaths("999013")
            cloud_sync._UFS_OVERRIDE_CACHE.clear()
            cloud_sync._OVERRIDE_DISK = None
            with mock.patch("sff_dd.appinfo.fetch_info",
                            side_effect=AssertionError("不应联网")):
                got = cloud_sync.ufs_root_addpaths("999013")
            self.assertEqual(got, {"3": "Alabaster Dawn/Saves"})

    def test_missing_override_appids_lists_autocloud_installed(self):
        """0.1.48：预热候选 = 已安装 + Auto-Cloud（root != 0）+ addpath 未查过。"""
        with tempfile.TemporaryDirectory() as td:
            sa = Path(td) / "steamapps"
            sa.mkdir(parents=True)
            (sa / "appmanifest_3110760.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"3110760"\n'
                '\t"name"\t\t"Alabaster Dawn"\n}\n', encoding="utf-8")
            # account_ids 只认纯数字账号目录
            rc = (Path(td) / "userdata" / "1741611280" / "3110760"
                  / "remotecache.vdf")
            rc.parent.mkdir(parents=True)
            rc.write_text(self.VDF, encoding="utf-8")
            self.assertEqual(cloud_sync.missing_override_appids(td),
                             ["3110760"])
            info = {"ufs": {"rootoverrides": {"0": {
                "root": "WinAppDataLocal",
                "addpath": "Alabaster Dawn/Saves/", "os": "Windows"}}}}
            with mock.patch("sff_dd.appinfo.fetch_info", return_value=info):
                cloud_sync.refresh_ufs_root_addpaths("3110760")
            self.assertEqual(cloud_sync.missing_override_appids(td), [])


class PerfHelpersTest(unittest.TestCase):
    """0.1.29：sha256 缓存 / 备份列表不哈希 / 目录统计。"""

    def test_sha256_file_cached_and_invalidated(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "a.sav"
            p.write_bytes(b"hello")
            cloud_sync._SHA_CACHE.clear()
            first = cloud_sync._sha256_file(p)
            with mock.patch("builtins.open",
                            side_effect=AssertionError("不该重读磁盘")):
                second = cloud_sync._sha256_file(p)
            self.assertEqual(first, second)
            p.write_bytes(b"hello-2")
            third = cloud_sync._sha256_file(p)
            self.assertNotEqual(first, third)

    def test_list_backups_does_not_hash(self):
        with tempfile.TemporaryDirectory() as td:
            snap = Path(td) / "1741611280" / "620" / "20260101-000000"
            (snap / "saves").mkdir(parents=True)
            (snap / "save.dat").write_bytes(b"abc")
            (snap / "saves" / "slot1.sav").write_bytes(b"x" * 10)
            with mock.patch.object(cloud_sync, "_sha256_file",
                                   side_effect=AssertionError("不该哈希")):
                items = cloud_sync.list_backups(td)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["file_count"], 2)
            self.assertEqual(items[0]["total_size"], 13)

    def test_dir_stats(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "a").write_bytes(b"1234")
            (Path(td) / "sub").mkdir()
            (Path(td) / "sub" / "b").write_bytes(b"12")
            self.assertEqual(cloud_sync._dir_stats(td), (2, 6))


if __name__ == "__main__":
    unittest.main()
