# -*- coding: utf-8 -*-
"""Steam 存档「手动云同步」（方案 A：纯 Python，完全不动 Steam 进程）。

背景与定位：
  * SLSsteam 没有云存档；方案 B（CloudRedirect / cloud_redirect.so）要注入 Steam
    进程，arm64 还要重做 protobuf 签名扫描，且与 SLSsteam 抢同一个 vtable slot，
    风险高、周期长；
  * 方案 A 只搬文件：把 ``userdata/<account>/<appid>/remote/**`` 与 WebDAV
    （坚果云 / AList / OpenList / Nextcloud / 自建 …）之间双向复制，Steam 无感。

设计约束：
  * **手动同步**：DroidDeck 上只能从 Steam 的 QAM 进插件页面，所以**不要求退出 Steam**；
    :func:`steam_running` 只用来给 UI 提示（上传只读磁盘；拉取前整份备份，被覆盖可恢复）；
  * **与方案 B 互斥**：:func:`cloudredirect_status` 检测到 CloudRedirect 已启用
    时调用方应禁用本模块（同一份 userdata 被两个方向同时写会乱）；
  * 远端布局：``<prefix>/<account>/<appid>/<rel>``，外加每个 appid 一份
    ``_sff_manifest.json``（记 sha256 / size / mtime），用于「谁更新」判定与
    跳过未变化的文件；
  * 纯标准库（urllib + 正则手写 PROPFIND 解析），Python 3.9 可跑；
    **刻意不用 ``xml.etree`` / ``email.utils``** —— DroidDeck 里 Decky 插件进程的
    Python 是精简版，实测缺 ``xml.etree``（0.1.18 实机 ModuleNotFoundError）。

对外 API（全部无副作用，除显式写操作）：
  * :class:`WebDavClient` / :class:`WebDavError`
  * :func:`scan_local_saves` / :func:`list_remote_saves` / :func:`compare_save`
  * :func:`build_overview`（UI 总览）
  * :func:`upload_save` / :func:`download_save`
  * :func:`list_backups` / :func:`restore_backup`
  * :func:`cloudredirect_status` / :func:`steam_running`
"""

import base64
import datetime
import hashlib
import json
import os
import re
import shutil
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:  # pragma: no cover - 标准库，缺了也得上 try 兜底
    import ssl
except ImportError:  # pragma: no cover
    ssl = None

__all__ = [
    "MANIFEST_NAME", "WebDavClient", "WebDavError",
    "account_ids", "save_dir", "scan_save_files", "scan_local_saves",
    "list_remote_accounts", "list_remote_appids", "list_remote_saves", "compare_save",
    "build_overview", "upload_save", "download_save",
    "list_backups", "restore_backup",
    "cloudredirect_status", "steam_running",
    "running_game_appids", "running_games_from_console_log",
    "steam_owned_state", "read_remote_manifest",
    "list_local_save_dirs", "installed_appids", "read_remotecache",
    "resolve_local_files", "ufs_root_addpaths",
    "refresh_ufs_root_addpaths", "set_override_cache_file",
    "missing_override_appids",
    "is_game_appid",
    "make_client",
]

# 每个 appid 目录下的清单文件名（不以 "." 开头，兼容性更好）
MANIFEST_NAME = "_sff_manifest.json"
_MANIFEST_VERSION = 1
# 判定「谁更新」时容忍的 mtime 抖动（秒）
_MTIME_SLACK = 2.0
# 单个存档文件上限（超过就不算 sha256，防极端大文件拖死）
_HASH_LIMIT = 64 * 1024 * 1024
# 0.1.29：sha256 结果缓存（(路径, 大小, mtime_ns) → 摘要）。
# 每次打开「存档同步」页都全量哈希一遍本地存档太慢；文件没变就复用上次结果。
_SHA_CACHE = {}
_SHA_CACHE_LOCK = threading.Lock()
_SHA_CACHE_MAX = 4096
# 并发取远端摘要的线程数（别太多：坚果云对高频请求有限速）
# 0.1.49：6 → 2 —— 实测并发 6 抓 12 个 manifest 时个别请求被坚果云 nginx 返回 503，
# 打开页面顶部就顶一条「远端：…503…」红框。
_REMOTE_FETCH_WORKERS = 2
# 0.1.49：限流/临时故障（429/5xx）自动退避重试（首次 + 2 次重试）
_RETRY_STATUS = (429, 500, 502, 503, 504)
_RETRY_BACKOFF = (0.8, 2.0)


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------

# 手写 PROPFIND（multistatus）解析：不依赖 xml.etree。
# 覆盖常见命名空间前缀（d: / D: / 无前缀），标签之间允许换行与属性。
_RESPONSE_RE = re.compile(
    r"<(?:\w+:)?response\b[^>]*>(.*?)</(?:\w+:)?response\s*>", re.S | re.I)
_HREF_RE = re.compile(
    r"<(?:\w+:)?href\b[^>]*>(.*?)</(?:\w+:)?href\s*>", re.S | re.I)
_COLLECTION_RE = re.compile(r"<(?:\w+:)?collection\b", re.I)
_LEN_RE = re.compile(
    r"<(?:\w+:)?getcontentlength\b[^>]*>(.*?)</(?:\w+:)?getcontentlength\s*>",
    re.S | re.I)
_LASTMOD_RE = re.compile(
    r"<(?:\w+:)?getlastmodified\b[^>]*>(.*?)</(?:\w+:)?getlastmodified\s*>",
    re.S | re.I)
# 源码里不要写字面实体（编辑器/序列化会把它们当 XML 实体解掉），用 \x26 拼出 &
_XML_ENTITIES = (
    ("\x26lt;", "<"), ("\x26gt;", ">"), ("\x26quot;", "\""),
    ("\x26apos;", "'"), ("\x26amp;", "\x26"),
)


def _unescape(text):
    """解 XML/HTML 常见实体（lt / gt / quot / apos / amp，amp 放最后替换）。"""
    out = str(text or "")
    for src, dst in _XML_ENTITIES:
        out = out.replace(src, dst)
    return out


def _sha256_file(path):
    """算文件 sha256（超过 _HASH_LIMIT 返回空串）。

    0.1.29：按 ``(路径, 大小, mtime_ns)`` 做进程内缓存。存档文件没变时
    不再重复读盘（文件一改 mtime/大小就变 → 自动重算）。
    """
    try:
        st = os.stat(path)
    except OSError:
        return ""
    if int(st.st_size) > _HASH_LIMIT:
        return ""
    key = (str(path), int(st.st_size), int(getattr(st, "st_mtime_ns", 0)))
    with _SHA_CACHE_LOCK:
        cached = _SHA_CACHE.get(key)
    if cached is not None:
        return cached
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
    except OSError:
        return ""
    digest = h.hexdigest()
    with _SHA_CACHE_LOCK:
        if len(_SHA_CACHE) >= _SHA_CACHE_MAX:
            _SHA_CACHE.clear()
        _SHA_CACHE[key] = digest
    return digest


def _parse_http_date(text):
    """解析 HTTP 日期 → POSIX 秒；失败返回 0。

    手写 ``datetime.strptime`` 而不用 ``email.utils.parsedate_to_datetime``
    （Decky 精简 Python 上 email 子模块不一定齐）。支持：
      * ``Mon, 01 Jan 2024 00:00:00 GMT``（RFC 1123，最常见）
      * ``Mon, 01-Jan-2024 00:00:00 GMT``（RFC 850）
      * ``Sun Nov  6 08:49:37 1994``（asctime）
    """
    if not text:
        return 0.0
    s = " ".join(str(text).split())
    candidates = [s]
    if " " in s:
        # 去掉末尾时区 token（GMT / UTC / +0000）
        candidates.append(s.rsplit(" ", 1)[0])
    for cand in candidates:
        for fmt in ("%a, %d %b %Y %H:%M:%S",
                    "%a, %d-%b-%Y %H:%M:%S",
                    "%a, %d-%b-%y %H:%M:%S",
                    "%a %b %d %H:%M:%S %Y"):
            try:
                dt = datetime.datetime.strptime(cand, fmt)
                return dt.replace(tzinfo=datetime.timezone.utc).timestamp()
            except ValueError:
                continue
    return 0.0


def _safe_rel(rel):
    """把相对路径规范化；含 ``..`` 或空段返回空串（防路径穿越）。"""
    text = str(rel or "").replace("\\", "/").strip()
    if not text:
        return ""
    parts = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return ""
        parts.append(part)
    return "/".join(parts)


def _is_cancelled(cancel):
    """cancel 可以是 threading.Event 或返回 bool 的函数；None = 不取消。"""
    if cancel is None:
        return False
    try:
        if hasattr(cancel, "is_set"):
            return bool(cancel.is_set())
        if callable(cancel):
            return bool(cancel())
    except Exception:
        return False
    return False


def _emit(progress, **payload):
    if progress is None:
        return
    try:
        progress(payload)
    except Exception:
        pass


# --------------------------------------------------------------------------
# WebDAV 客户端（Basic 认证；PROPFIND/MKCOL/PUT/GET/DELETE）
# --------------------------------------------------------------------------

class WebDavError(Exception):
    """"WebDAV 操作失败（``status`` 是 HTTP 状态码，连接失败时为 None）。"""

    def __init__(self, message, status=None):
        Exception.__init__(self, message)
        self.message = str(message)
        self.status = status


def _short_url(url):
    """日志里用的短 URL（去掉查询串，避免把凭据带进日志）。"""
    try:
        sp = urllib.parse.urlsplit(url)
        return urllib.parse.urlunsplit((sp.scheme, sp.netloc, sp.path, "", ""))
    except Exception:
        return url


def _error_snippet(body, limit=120):
    """0.1.49：把错误响应体压成单行短文本（去 HTML 标签 / 多余空白 / 限长）。

    坚果云 503 会回一整页 nginx HTML，直接塞进界面红框太长、也没信息量。
    """
    try:
        text = (body or b"")[:2000].decode("utf-8", "replace")
    except Exception:
        return ""
    text = re.sub(r"<[^>]*>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


class WebDavClient(object):
    """最小可用 WebDAV 客户端（只做我们需要的 6 个动作）。

    :param base_url: 形如 ``https://dav.jianguoyun.com/dav/`` 的根地址
    :param key_prefix: 根下的子目录（如 ``sff-deck``；可多级 ``a/b``）
    """

    def __init__(self, base_url, username="", password="", key_prefix="sff-deck",
                 allow_insecure_http=True, allow_insecure_tls=True, timeout=30,
                 extra_headers=None):
        base = str(base_url or "").strip()
        if not base:
            raise WebDavError("WebDAV 地址为空")
        if not base.lower().startswith(("http://", "https://")):
            raise WebDavError("WebDAV 地址必须以 http:// 或 https:// 开头")
        if base.lower().startswith("http://") and not allow_insecure_http:
            raise WebDavError("当前设置不允许明文 HTTP（请改用 HTTPS，或打开「允许 HTTP」）")
        self.base_url = base.rstrip("/")
        self.username = str(username or "")
        self.password = str(password or "")
        self.prefix_segments = tuple(
            s for s in str(key_prefix or "").strip("/").split("/") if s
        )
        self.allow_insecure_http = bool(allow_insecure_http)
        self.allow_insecure_tls = bool(allow_insecure_tls)
        self.timeout = int(timeout or 30)
        self.extra_headers = dict(extra_headers or {})
        # 第一次 ensure_collection 建好 key_prefix 根后置 True（省一次 MKCOL）
        self._prefix_ready = False

    # ---- URL 与 HTTP ----

    def _url(self, segments, collection=False):
        """拼 URL：base + key_prefix + segments（逐段 percent-encode）。

        每个 segment 里若还带 ``/``（如相对路径 ``saves/slot1.sav``）要拆开分别
        编码 —— 否则 ``/`` 会被编成 ``%2F``，多数 WebDAV 服务器直接 404。
        """
        parts = list(self.prefix_segments) + [str(s) for s in segments if s not in (None, "")]
        encoded = []
        for part in parts:
            for piece in str(part).split("/"):
                if piece:
                    encoded.append(urllib.parse.quote(piece, safe=""))
        url = self.base_url
        if encoded:
            url = url + "/" + "/".join(encoded)
        if collection and not url.endswith("/"):
            url += "/"
        return url

    def _auth_headers(self):
        headers = dict(self.extra_headers)
        if self.username:
            raw = "{}:{}".format(self.username, self.password).encode("utf-8")
            headers["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
        headers.setdefault("User-Agent", "SFFDeck-CloudSync/1.0")
        return headers

    def _request(self, method, url, data=None, headers=None,
                 allowed=(200, 201, 204, 207, 404, 405)):
        req_headers = self._auth_headers()
        req_headers.update(headers or {})
        ctx = None
        if url.lower().startswith("https://") and self.allow_insecure_tls and ssl:
            try:
                ctx = ssl._create_unverified_context()
            except Exception:
                ctx = None
        attempt = 0
        while True:
            req = urllib.request.Request(str(url), data=data,
                                         headers=req_headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout,
                                            context=ctx) as resp:
                    body = resp.read()
                    return resp.status, dict(resp.headers.items()), body
            except urllib.error.HTTPError as exc:
                body = b""
                try:
                    body = exc.read()
                except Exception:
                    pass
                if exc.code in allowed:
                    return exc.code, dict((exc.headers or {}).items()), body
                # 0.1.49：429/5xx（坚果云限流/临时故障）→ 退避重试，别把 503 直接丢给界面
                if exc.code in _RETRY_STATUS and attempt < len(_RETRY_BACKOFF):
                    wait = _RETRY_BACKOFF[attempt]
                    ra = None
                    try:
                        ra = (exc.headers or {}).get("Retry-After")
                    except Exception:
                        ra = None
                    if ra:
                        try:
                            wait = min(6.0, max(0.2, float(str(ra).strip())))
                        except (TypeError, ValueError):
                            pass
                    attempt += 1
                    time.sleep(wait)
                    continue
                snippet = _error_snippet(body)
                raise WebDavError(
                    "WebDAV {} {} 失败：HTTP {}{}".format(
                        method, _short_url(url), exc.code,
                        ("\n" + snippet) if snippet else ""),
                    status=exc.code)
            except (urllib.error.URLError, socket.timeout, OSError) as exc:
                raise WebDavError("WebDAV {} {} 连接失败：{}".format(
                    method, _short_url(url), exc))

    # ---- 目录 ----

    def _mkcol(self, url):
        """对一个目录发 MKCOL（405=已存在，视为成功）。"""
        status, _h, _b = self._request("MKCOL", url, allowed=(200, 201, 204, 405))
        if status >= 400 and status != 405:
            raise WebDavError("MKCOL {} 失败：HTTP {}".format(
                _short_url(url), status), status=status)

    def ensure_collection(self, *segments):
        """逐级 MKCOL 建目录（先确保 key_prefix 根，再逐级往下）。

        真实 WebDAV 里父目录不存在时 MKCOL 返回 409，所以必须先建 prefix 根
        ——``test_connection`` 与第一次上传都会走到这里。
        """
        segs = [str(s) for s in segments if s not in (None, "")]
        if not self._prefix_ready:
            self._mkcol(self._url([], collection=True))
            self._prefix_ready = True
        for i in range(1, len(segs) + 1):
            self._mkcol(self._url(segs[:i], collection=True))

    def list_dir(self, *segments):
        """PROPFIND Depth:1。目录不存在返回 None；否则返回子项列表。

        每项：``{"name", "is_dir", "size", "mtime"}``（已排除自身）。
        """
        url = self._url(segments, collection=True)
        body = (
            b'<?xml version="1.0" encoding="utf-8"?>'
            b'<propfind xmlns="DAV:"><prop>'
            b'<resourcetype/><getcontentlength/><getlastmodified/>'
            b'</prop></propfind>'
        )
        status, _h, resp_body = self._request(
            "PROPFIND", url, data=body,
            headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
            allowed=(200, 207, 404),
        )
        if status == 404:
            return None
        if status not in (200, 207):
            raise WebDavError("PROPFIND {} 失败：HTTP {}".format(
                _short_url(url), status), status=status)
        return self._parse_propfind(resp_body, url)

    @staticmethod
    def _parse_propfind(xml_body, req_url):
        """解析 207 multistatus（正则，不依赖 xml.etree）。"""
        if isinstance(xml_body, (bytes, bytearray)):
            text = xml_body.decode("utf-8", "replace")
        else:
            text = str(xml_body or "")
        req_path = urllib.parse.unquote(
            urllib.parse.urlsplit(req_url).path).rstrip("/")
        entries = []
        for block_match in _RESPONSE_RE.finditer(text):
            block = block_match.group(1)
            href_match = _HREF_RE.search(block)
            href = _unescape(href_match.group(1).strip()) if href_match else ""
            if not href:
                continue
            href_path = urllib.parse.unquote(
                urllib.parse.urlsplit(href).path).rstrip("/")
            if href_path == req_path:      # 自身那条跳过
                continue
            seg = href_path.rsplit("/", 1)[-1] if href_path else ""
            if not seg:
                continue
            is_dir = bool(_COLLECTION_RE.search(block))
            size = 0
            len_match = _LEN_RE.search(block)
            if len_match:
                try:
                    size = int(float(_unescape(len_match.group(1)).strip() or 0))
                except (TypeError, ValueError):
                    size = 0
            mtime = 0.0
            lm_match = _LASTMOD_RE.search(block)
            if lm_match:
                mtime = _parse_http_date(_unescape(lm_match.group(1)).strip())
            entries.append({
                "name": seg,
                "is_dir": is_dir,
                "size": int(size or 0),
                "mtime": float(mtime or 0.0),
            })
        return entries

    # ---- 文件 ----

    def get_bytes(self, *segments):
        """GET 一个文件；不存在返回 None。"""
        url = self._url(segments)
        status, _h, body = self._request("GET", url, allowed=(200, 404))
        if status == 404:
            return None
        return body

    def put_bytes(self, data, *segments, **kw):
        """PUT 一个文件；返回 HTTP 状态码。"""
        url = self._url(segments)
        headers = {"Content-Type": kw.get("content_type", "application/octet-stream"),
                   "Content-Length": str(len(data or b""))}
        status, _h, _b = self._request(
            "PUT", url, data=data or b"", headers=headers,
            allowed=(200, 201, 204, 405))
        if status >= 400:
            raise WebDavError("PUT {} 失败：HTTP {}".format(
                _short_url(url), status), status=status)
        return status

    def delete(self, *segments):
        """DELETE 一个文件/目录；不存在也算成功。"""
        url = self._url(segments)
        status, _h, _b = self._request("DELETE", url, allowed=(200, 202, 204, 404))
        if status >= 400 and status != 404:
            raise WebDavError("DELETE {} 失败：HTTP {}".format(
                _short_url(url), status), status=status)

    def test_connection(self):
        """连通性自检：读 prefix 根；不存在则创建。返回信息 dict（失败抛异常）。"""
        entries = self.list_dir()
        created = False
        if entries is None:
            self.ensure_collection()
            created = True
            entries = self.list_dir() or []
        return {
            "ok": True,
            "url": self.base_url,
            "prefix": "/".join(self.prefix_segments),
            "prefix_created": created,
            "entries": len(entries),
        }


def make_client(webdav_conf):
    """由设置字典构造 :class:`WebDavClient`（兼容 None/缺字段）。"""
    conf = dict(webdav_conf or {})
    return WebDavClient(
        base_url=conf.get("url") or "",
        username=conf.get("username") or "",
        password=conf.get("password") or "",
        key_prefix=conf.get("key_prefix") or "sff-deck",
        allow_insecure_http=bool(conf.get("allow_insecure_http", True)),
        allow_insecure_tls=bool(conf.get("allow_insecure_tls", True)),
        timeout=int(conf.get("timeout_sec") or 30),
    )


# --------------------------------------------------------------------------
# 本地存档扫描（userdata/<account>/<appid>/remote）
# --------------------------------------------------------------------------

def save_dir(steam_root, account, appid):
    """``<steam_root>/userdata/<account>/<appid>/remote``。"""
    return Path(str(steam_root)) / "userdata" / str(account) / str(appid) / "remote"


# Steam 自身的非游戏 appid（客户端配置，不是游戏存档）
# * 7 = Steam Client（userdata/<acct>/7/remote/sharedconfig.vdf：客户端共享配置）
# * 241100 = Steam Input / 控制器配置（remote 里是 <acct>/config/<appid>/*.vdf）
_NON_GAME_APPIDS = frozenset({"7", "241100"})


def is_game_appid(appid):
    """是否游戏 appid（过滤 Steam 客户端 / 控制器配置这类非存档条目）。

    appid < 10 是 Valve 内部编号（7 = Steam Client），外加 ``_NON_GAME_APPIDS``。
    """
    text = str(appid or "").strip()
    if not text.isdigit():
        return False
    if int(text) < 10:
        return False
    return text not in _NON_GAME_APPIDS


def account_ids(steam_root):
    """列出 ``userdata`` 下的账号目录（纯数字目录名，已排序）。"""
    base = Path(str(steam_root)) / "userdata"
    out = []
    try:
        for child in sorted(base.iterdir(), key=lambda p: p.name):
            if child.is_dir() and child.name.isdigit():
                out.append(child.name)
    except OSError:
        pass
    return out


def scan_save_files(root):
    """把一个 remote/ 目录摊平成文件列表（含 sha256）。

    返回 ``[{"rel", "size", "sha256", "mtime"}, ...]``（按 rel 排序）。
    """
    root = Path(str(root))
    if not root.is_dir():
        return []
    out = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            p = Path(dirpath) / fn
            rel = _safe_rel(p.relative_to(root).as_posix())
            if not rel:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            out.append({
                "rel": rel,
                "size": int(st.st_size),
                "sha256": _sha256_file(p),
                "mtime": float(st.st_mtime),
            })
    out.sort(key=lambda item: item["rel"])
    return out


def _list_rel_files(root):
    """列出目录下所有文件的相对路径（**不算哈希**，只遍历目录）。

    0.1.29：``resolve_local_files`` 只要 rel → 路径的映射，以前调
    ``scan_save_files`` 会顺带把每个文件哈希一遍（`scan_local_saves` 随后
    又哈希一次 → 每个文件读两遍盘）。
    """
    root = Path(str(root))
    if not root.is_dir():
        return []
    out = []
    for dirpath, _dirnames, filenames in os.walk(str(root)):
        for fn in filenames:
            p = Path(dirpath) / fn
            try:
                rel = _safe_rel(p.relative_to(root).as_posix())
            except ValueError:
                continue
            if rel:
                out.append(rel)
    out.sort()
    return out


def _dir_stats(root):
    """统计目录下「文件数 / 总字节」（**不算哈希**，只 stat；0.1.29）。"""
    count = 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(str(root)):
        for fn in filenames:
            try:
                total += int(os.path.getsize(os.path.join(dirpath, fn)))
            except OSError:
                continue
            count += 1
    return count, total


def _save_summary(steam_root, account, appid, remote_dir, files):
    return {
        "account": str(account),
        "appid": str(appid),
        "path": str(remote_dir),
        "files": files,
        "file_count": len(files),
        "total_size": sum(int(f.get("size") or 0) for f in files),
        "latest_mtime": max([float(f.get("mtime") or 0) for f in files] or [0.0]),
    }


# ---- Steam Auto-Cloud（remotecache.vdf 里 root != 0 的条目）----

def _remotecache_path(steam_root, account, appid):
    return (Path(str(steam_root)) / "userdata" / str(account) / str(appid)
            / "remotecache.vdf")


def read_remotecache(steam_root, account, appid):
    """解析 ``userdata/<acct>/<appid>/remotecache.vdf`` → 条目列表。

    返回 ``[{"rel", "root", "size", "sha"}, ...]``（按 rel 排序）。
    ``root == "0"`` 是 Steam Cloud（文件在 ``remote/<rel>``）；其它值是
    Steam Auto-Cloud（文件在游戏自己的目录，如 Proton 前缀里的
    ``AppData/LocalLow``，实测 Animal Well 的 root=12）。
    """
    path = _remotecache_path(steam_root, account, appid)
    if not path.is_file():
        return []
    try:
        from . import vdf as _vdf
        data = _vdf.load(path)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    # 真实文件是 {"<appid>": {"ChangeNumber": ..., "<rel>": {...}}}；兼容扁平结构
    root = data
    for k, v in data.items():
        if str(k) == str(appid) and isinstance(v, dict):
            root = v
            break
    out = []
    for key, value in root.items():
        if not isinstance(value, dict):
            continue
        if "root" not in value and "size" not in value:
            continue
        rel = _safe_rel(key)
        if not rel:
            continue
        out.append({
            "rel": rel,
            "root": str(value.get("root") or "0"),
            "size": int(value.get("size") or 0),
            "sha": str(value.get("sha") or ""),
        })
    out.sort(key=lambda item: item["rel"])
    return out


_AUTOCLOUD_SUBDIRS = (
    "AppData/LocalLow", "AppData/Local", "AppData/Roaming", "Documents",
    # 0.1.32：实测 Hades II（1145350）的 Auto-Cloud root=9 落在
    # ``%USERPROFILE%/Saved Games``（pfx/drive_c/users/<user>/Saved Games/…）；
    # 以前没有这个候选根 → resolve_local_files 找不到存档 → 自动同步整条跳过
    "Saved Games",
)


def _autocloud_user_roots(steam_root, appid, include_user=True):
    """Proton 前缀里可能放 Auto-Cloud 存档的目录候选（pfx/drive_c/users/*/…）。"""
    base = (Path(str(steam_root)) / "steamapps" / "compatdata" / str(appid)
            / "pfx" / "drive_c" / "users")
    roots = []
    try:
        users = sorted(base.iterdir())
    except OSError:
        return roots
    for user in users:
        if not user.is_dir():
            continue
        for sub in _AUTOCLOUD_SUBDIRS:
            cand = user / sub
            if cand.is_dir():
                roots.append(cand)
        if include_user:
            roots.append(user)      # 兜底：用户根（walk 时不要带上，太慢）
    return roots


_INSTALLDIR_CACHE = {}
# ACF 里的 installdir（"installdir"		"SlayTheSpire"）
_ACF_INSTALLDIR_RE = re.compile(r'"installdir"\s+"([^"]*)"', re.I)


def game_installdir(steam_root, appid):
    """游戏安装目录 ``<lib>/steamapps/common/<installdir>``；找不到返回 None。

    0.1.33：Auto-Cloud 的 root 1 就落在游戏安装目录里（实测 Slay the Spire 的
    ``preferences/`` 与 ``saves/`` 都在 ``steamapps/common/SlayTheSpire/`` 下）。
    """
    key = (str(steam_root), str(appid))
    if key in _INSTALLDIR_CACHE:
        return _INSTALLDIR_CACHE[key]
    install = None
    try:
        from . import libraries as _libraries
        libs = _libraries.list_libraries(steam_root) or []
    except Exception:
        libs = []
    for lib in libs:
        steamapps = Path(str(getattr(lib, "path", lib))) / "steamapps"
        acf = steamapps / "appmanifest_{}.acf".format(str(appid))
        try:
            text = acf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        m = _ACF_INSTALLDIR_RE.search(text)
        name = m.group(1) if m else ""
        if not name:
            continue
        cand = steamapps / "common" / name
        try:
            if cand.is_dir():
                install = cand
                break
        except OSError:
            continue
    if len(_INSTALLDIR_CACHE) >= 256:
        _INSTALLDIR_CACHE.clear()
    _INSTALLDIR_CACHE[key] = install
    return install


# 0.1.34：Auto-Cloud root 编号 → Proton 前缀内目录（Windows 的
# ERemoteStorageFileRoot 枚举，见 CloudRedirect 的 steam_root_ids.h / IDA 反查）：
#   1=GameInstall、2=WinMyDocuments、3=WinAppDataLocal、4=WinAppDataRoaming、
#   9=WinSavedGames、10=WinProgramData、12=WinAppDataLocalLow、18=WindowsHome
# 值是相对 pfx/drive_c 的模板。有 root 就按它精确找/落盘（同一 rel 在多个 root
# 下都有时不会找错）；没 root（旧 manifest）才回退盲搜目录。
_ROOT_DIRS = {
    "1": "GameInstall",
    "2": ("users/{user}/My Documents", "users/{user}/Documents"),
    "3": ("users/{user}/AppData/Local",
          "users/{user}/Local Settings/Application Data"),
    "4": ("users/{user}/AppData/Roaming",
          "users/{user}/Application Data"),
    "9": ("users/{user}/Saved Games",),
    "10": ("ProgramData",),
    "12": ("users/{user}/AppData/LocalLow",),
    "18": ("users/{user}",),
}

# 0.1.46：AppInfo ufs.rootoverrides 里的 root 是**名字**（WinAppDataLocal 等），
# remotecache.vdf 里的 root 是**编号**（3 等）；这里做名字 → 编号的映射。
# 0.1.47：key 全部小写（查找时 .lower()，对齐 CloudRedirect 的 _stricmp），
# 并补上 WinCommonAppData（= ProgramData）。
_UFS_ROOT_IDS = {
    "gameinstall": "1",
    "winmydocuments": "2",
    "winappdatalocal": "3",
    "winappdataroaming": "4",
    "winsavedgames": "9",
    "winprogramdata": "10",
    "wincommonappdata": "10",
    "winappdatalocallow": "12",
    "windowshome": "18",
    "winuserprofile": "18",
}

# {appid: (ts, {root_num: addpath}, ok)} —— 避免每个文件每个 watchdog 轮都打 AppInfo
# 0.1.47：AppInfo 取不到（离线/失败）时只缓存 60 秒（ok=False），下次自动重试；
# 成功结果缓存 1 小时。
_UFS_OVERRIDE_CACHE = {}
_UFS_OVERRIDE_TTL = 3600.0
_UFS_OVERRIDE_RETRY_TTL = 60.0

# 0.1.48：addpath 结果落盘（main.py 在引擎加载后 set_override_cache_file）；
# 扫描存档路径（resolve_local_files / scan_local_saves / build_overview）默认
# **只读缓存、不联网** —— 0.1.46/0.1.47 是每个 Auto-Cloud 游戏现拉 AppInfo
# （3~7 秒/次），打开「存档同步」页要 12 秒，退出那一拍容易拿不到 → 扫到 0 个。
_OVERRIDE_DISK_FILE = ""
_OVERRIDE_DISK = None          # {appid: {root_num: addpath}}（惰性读入）


def set_override_cache_file(path):
    """设置 addpath 磁盘缓存文件路径（main.py 在引擎加载后调用）。"""
    global _OVERRIDE_DISK_FILE, _OVERRIDE_DISK
    _OVERRIDE_DISK_FILE = str(path or "")
    _OVERRIDE_DISK = None


def _disk_overrides():
    """读入 addpath 磁盘缓存（只读一次；文件缺失/损坏返回 {}）。"""
    global _OVERRIDE_DISK
    if _OVERRIDE_DISK is not None:
        return _OVERRIDE_DISK
    data = {}
    if _OVERRIDE_DISK_FILE:
        try:
            with open(_OVERRIDE_DISK_FILE, "r", encoding="utf-8") as fh:
                raw = fh.read()
            obj = json.loads(raw) if raw.strip() else {}
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if isinstance(v, dict):
                        data[str(k)] = {str(r): str(p) for r, p in v.items()
                                        if p}
        except Exception:
            data = {}
    _OVERRIDE_DISK = data
    return data


def _save_disk_override(appid, data):
    """把一个 appid 的 addpath 写进磁盘缓存（原子写；失败忽略）。"""
    global _OVERRIDE_DISK
    if not _OVERRIDE_DISK_FILE:
        return
    cur = dict(_disk_overrides())
    cur[str(appid)] = dict(data or {})
    tmp = _OVERRIDE_DISK_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cur, fh, ensure_ascii=False)
        os.replace(tmp, _OVERRIDE_DISK_FILE)
        _OVERRIDE_DISK = cur
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _fetch_ufs_overrides(appid):
    """联网拉 AppInfo 的 ``ufs.rootoverrides`` → ``({root_num: addpath}, ok)``。"""
    out = {}
    try:
        from . import appinfo as _appinfo
        info = _appinfo.fetch_info(appid) or {}
        ovs = ((info.get("ufs") or {}).get("rootoverrides") or {})
        for _k, ov in (ovs.items() if isinstance(ovs, dict) else []):
            if not isinstance(ov, dict):
                continue
            osname = str(ov.get("os") or "").strip().lower()
            if osname and osname != "windows":
                continue
            addpath = str(ov.get("addpath") or "").replace("\\", "/").strip("/")
            name = str(ov.get("useinstead") or ov.get("root") or "").strip().lower()
            rid = _UFS_ROOT_IDS.get(name, "")
            if rid and addpath:
                out[rid] = addpath
        return out, True
    except Exception:
        return {}, False


def ufs_root_addpaths(appid, allow_fetch=False):
    """AppInfo ``ufs.rootoverrides``（Windows 条目）→ ``{root_num: addpath}``。

    实机例子（Alabaster Dawn 3110760）::

        "ufs": {"rootoverrides": {"0": {"root": "WinAppDataLocal",
                "useinstead": "WinAppDataLocal", "os": "Windows",
                "addpath": "Alabaster Dawn/Saves/"}}}

    remotecache.vdf 里 rel = ``Default/System.save``（root=3），但真实文件在
    ``AppData/Local/Alabaster Dawn/Saves/Default/System.save`` —— 少了 addpath
    这一层就找不到存档（0.1.45 前 3110760 扫到 0 个文件 → 被自动同步跳过）。

    0.1.47：root 名字比较不区分大小写；AppInfo 失败只缓存 60 秒（下次重试），
    成功结果缓存 1 小时。

    0.1.48：默认 ``allow_fetch=False`` —— **扫描存档路径不联网**，只读内存 /
    磁盘缓存；需要联网的地方显式用 ``allow_fetch=True`` 或
    :func:`refresh_ufs_root_addpaths`。

    磁盘缓存里「查过但没有 addpath」记成空 dict（``appid in disk`` 即视为
    已查过），避免普通游戏每次扫描都重新联网查 AppInfo。
    """
    appid = str(appid)
    now = time.time()
    cached = _UFS_OVERRIDE_CACHE.get(appid)
    if cached is not None:
        ttl = _UFS_OVERRIDE_TTL if cached[2] else _UFS_OVERRIDE_RETRY_TTL
        if now - cached[0] < ttl:
            return cached[1]
    disk_all = _disk_overrides()
    if appid in disk_all:
        data = dict(disk_all.get(appid) or {})
        _UFS_OVERRIDE_CACHE[appid] = (now, data, True)
        return data
    if not allow_fetch:
        return {}
    data, ok = _fetch_ufs_overrides(appid)
    _UFS_OVERRIDE_CACHE[appid] = (now, data, ok)
    if ok:
        _save_disk_override(appid, data)      # 空结果也落盘（标记已查过）
    return data


def refresh_ufs_root_addpaths(appid):
    """强制尝试联网刷新 addpath（绕过失败缓存）；成功写内存 + 磁盘。

    调用点（0.1.48）：安装完成后拉取 / 云端同步任务 / 退出后自动上传 /
    自动拉取扫描 / 打开存档同步页时的预热。
    """
    appid = str(appid)
    cached = _UFS_OVERRIDE_CACHE.get(appid)
    if cached is not None and cached[2]:
        return cached[1]
    data, ok = _fetch_ufs_overrides(appid)
    _UFS_OVERRIDE_CACHE[appid] = (time.time(), data, ok)
    if ok:
        _save_disk_override(appid, data)      # 空结果也落盘（标记已查过）
    return data


def _autocloud_appids(steam_root):
    """有 Auto-Cloud 痕迹（``remotecache.vdf`` 里 root != 0）的 ``{账号: [appid]}``。

    0.1.48：addpath 只对 Auto-Cloud 游戏有意义，用它挑「需要预热 addpath」的候选。
    """
    out = {}
    for acc in account_ids(steam_root):
        acc_dir = Path(str(steam_root)) / "userdata" / str(acc)
        try:
            children = sorted(acc_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        games = []
        for c in children:
            if not c.is_dir() or not is_game_appid(c.name):
                continue
            try:
                entries = read_remotecache(steam_root, acc, c.name)
            except Exception:
                entries = []
            if any(e.get("root") not in ("0", "") for e in entries):
                games.append(c.name)
        if games:
            out[str(acc)] = games
    return out


def missing_override_appids(steam_root):
    """0.1.48：本机已安装、有 Auto-Cloud 痕迹、但 addpath 还没查过的 appid 列表。

    供 main.py 在「打开存档同步页 / 自动拉取扫描」前做一次预热：联网一次后
    结果（含空结果）落盘，之后扫描路径只读缓存、不再打 AppInfo。
    """
    try:
        installed = installed_appids(steam_root) or set()
    except Exception:
        installed = set()
    if not installed:
        return []
    disk = _disk_overrides()
    missing = []
    seen = set()
    for _acc, games in _autocloud_appids(steam_root).items():
        for appid in games:
            if appid in seen or appid not in installed:
                continue
            seen.add(appid)
            cached = _UFS_OVERRIDE_CACHE.get(appid)
            if appid in disk or (cached is not None and cached[2]):
                continue
            missing.append(appid)
    return sorted(missing)


def _pfx_user_names(steam_root, appid):
    """pfx 里的 Windows 用户目录名（steamuser 优先，其次其它）。"""
    base = (Path(str(steam_root)) / "steamapps" / "compatdata" / str(appid)
            / "pfx" / "drive_c" / "users")
    try:
        names = sorted(p.name for p in base.iterdir() if p.is_dir())
    except OSError:
        return []
    if "steamuser" in names:
        names.remove("steamuser")
        names.insert(0, "steamuser")
    return names


def _autocloud_root_dirs(steam_root, appid, root):
    """按 Auto-Cloud root 编号给出「精确的本地目录」候选（可能为空列表）。

    0.1.46：该 root 在 AppInfo ``ufs.rootoverrides`` 里有 ``addpath`` 时
    （如 Alabaster Dawn：WinAppDataLocal + ``Alabaster Dawn/Saves/``），
    把「基础目录 / addpath」**前置**为第一候选 —— 实际存档文件就在这里。
    """
    spec = _ROOT_DIRS.get(str(root or ""))
    if not spec:
        return []
    if spec == "GameInstall":
        install = game_installdir(steam_root, appid)
        return [install] if install is not None else []
    drive_c = (Path(str(steam_root)) / "steamapps" / "compatdata" / str(appid)
               / "pfx" / "drive_c")
    users = _pfx_user_names(steam_root, appid) or ["steamuser"]
    out = []
    for tpl in spec:
        if "{user}" in tpl:
            for user in users:
                cand = drive_c / tpl.format(user=user)
                if cand not in out:
                    out.append(cand)
        else:
            cand = drive_c / tpl
            if cand not in out:
                out.append(cand)
    addpath = ufs_root_addpaths(appid).get(str(root or "")) or ""
    if addpath:
        with_ap = []
        for base in out:
            cand = base / addpath
            if cand not in with_ap:
                with_ap.append(cand)
        out = with_ap + out
    return out


def _autocloud_search_roots(steam_root, appid, include_user=True):
    """Auto-Cloud 文件可能的根（没 root 提示时的盲搜）：pfx 候选目录 +
    drive_c/ProgramData + 游戏安装目录（root 1）。"""
    roots = list(_autocloud_user_roots(steam_root, appid,
                                       include_user=include_user))
    candidates = [game_installdir(steam_root, appid)]
    try:
        candidates.append(
            Path(str(steam_root)) / "steamapps" / "compatdata" / str(appid)
            / "pfx" / "drive_c" / "ProgramData")
    except Exception:
        pass
    for cand in candidates:
        if cand is None or cand in roots:
            continue
        try:
            if cand.is_dir():
                roots.append(cand)
        except OSError:
            continue
    return roots


def locate_autocloud_file(steam_root, appid, rel, root=""):
    """按相对路径找 Auto-Cloud 真实文件；找不到返回 None。

    0.1.34：给了 root 编号就先按「root → 精确目录」找，找不到再回退盲搜。
    """
    rel = _safe_rel(rel)
    if not rel:
        return None
    bases = _autocloud_root_dirs(steam_root, appid, root) \
        + _autocloud_search_roots(steam_root, appid)
    for base in bases:
        cand = base / rel
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def locate_autocloud_parent(steam_root, appid, rel, root=""):
    """无 root 提示时（旧版 manifest）：rel 的父目录若已在某个候选根下存在，
    就认为这个 Auto-Cloud 文件的落点在那里（如 pfx 里已有
    ``.../AppData/LocalLow/<公司>/<游戏>/steam_autocloud.vdf``，或安装目录里
    已有 ``preferences/``）。找不到返回 None。
    """
    rel = _safe_rel(rel)
    if not rel or "/" not in rel:
        return None
    parent_rel = rel.rsplit("/", 1)[0]
    bases = _autocloud_root_dirs(steam_root, appid, root) \
        + _autocloud_search_roots(steam_root, appid)
    for base in bases:
        try:
            if (base / parent_rel).is_dir():
                return base / rel
        except OSError:
            continue
    return None


def _autocloud_marker_files(steam_root, appid):
    """没有 remotecache 时的兜底：在 pfx 的 Auto-Cloud 候选根里找
    ``steam_autocloud.vdf`` 标记文件，把它所在目录的其它文件当作 Auto-Cloud 存档
    （rel = 相对该候选根的路径，与上次上传时的 rel 布局一致）。

    0.1.32：不再只限 ``AppData/LocalLow`` —— Hades II 的标记在
    ``Saved Games/Hades II/steam_autocloud.vdf``。候选根不含 ``steamuser``
    用户根（``include_user=False``），避免全盘 walk。
    """
    out = {}
    for root in _autocloud_user_roots(steam_root, appid, include_user=False):
        try:
            for dirpath, dirnames, filenames in os.walk(str(root)):
                if "steam_autocloud.vdf" in filenames:
                    for fn in filenames:
                        if fn == "steam_autocloud.vdf":
                            continue
                        p = Path(dirpath) / fn
                        try:
                            rel = _safe_rel(p.relative_to(root).as_posix())
                        except ValueError:
                            continue
                        if rel:
                            out[rel] = p
                    dirnames[:] = []          # 该目录就是游戏存档根，不再往下
        except OSError:
            continue
    return out


def autocloud_target(steam_root, appid, rel, root_hint=""):
    """拉取时 Auto-Cloud 文件的落盘目标。

    顺序：文件已存在 → 用它；rel 的父目录已存在（Auto-Cloud 痕迹）→ 用它；
    root 编号 → 精确目录（`_ROOT_DIRS`，含 root 1 安装目录）；
    否则沿用旧 root 映射 / LocalLow 兜底。
    """
    existing = locate_autocloud_file(steam_root, appid, rel, root_hint)
    if existing is not None:
        return existing
    by_parent = locate_autocloud_parent(steam_root, appid, rel, root_hint)
    if by_parent is not None:
        return by_parent
    rel = _safe_rel(rel)
    dirs = _autocloud_root_dirs(steam_root, appid, str(root_hint))
    if dirs:
        return dirs[0] / rel
    base = (Path(str(steam_root)) / "steamapps" / "compatdata" / str(appid)
            / "pfx" / "drive_c" / "users")
    # 兜底（root 未知）：沿用旧映射
    root_map = {"12": "AppData/LocalLow", "9": "Saved Games",
                "8": "AppData/Roaming"}
    sub = root_map.get(str(root_hint), "AppData/LocalLow")
    names = _pfx_user_names(steam_root, appid)
    user = names[0] if names else "steamuser"
    return base / user / sub / rel


def resolve_local_files(steam_root, account, appid):
    """该游戏「本地存档文件」的 ``{rel: 绝对路径}`` 映射。

    * 常规 Steam Cloud：``userdata/<acct>/<appid>/remote/**``（rel 相对 remote/）
    * Steam Auto-Cloud：``remotecache.vdf`` 里 root != 0 的条目
      （rel 就是 remotecache 里的 key），在 Proton 前缀里按 rel 定位真实文件
    """
    steam_root = str(steam_root)
    account, appid = str(account), str(appid)
    rdir = save_dir(steam_root, account, appid)
    out = {}
    if rdir.is_dir():
        for rel in _list_rel_files(rdir):
            out[rel] = rdir / rel
    for entry in read_remotecache(steam_root, account, appid):
        rel = entry["rel"]
        if rel in out:
            continue
        if entry["root"] == "0":
            cand = rdir / rel
            if cand.is_file():
                out[rel] = cand
        else:
            cand = locate_autocloud_file(steam_root, appid, rel,
                                         root=entry["root"])
            if cand is not None:
                out[rel] = cand
    if not out:
        # 刚装完还没跑过、Steam 也没写 remotecache：靠 pfx 里的 Auto-Cloud 标记兜底
        out.update(_autocloud_marker_files(steam_root, appid))
    return out


def list_local_save_dirs(steam_root):
    """只列「有本地存档的 account/appid」，**不算哈希**（轻量，供自动扫描用）。

    判定：有 ``remote/`` 目录，或 ``remotecache.vdf`` 里有 root != 0 的条目
    （Steam Auto-Cloud）。返回 ``{account: [appid, ...]}``。
    """
    out = {}
    for acc in account_ids(steam_root):
        acc_dir = Path(str(steam_root)) / "userdata" / acc
        try:
            children = sorted(acc_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        games = []
        for c in children:
            if not c.is_dir() or not is_game_appid(c.name):
                continue
            if (c / "remote").is_dir():
                games.append(c.name)
                continue
            try:
                entries = read_remotecache(steam_root, acc, c.name)
            except Exception:
                entries = []
            if any(e.get("root") not in ("0", "") for e in entries):
                games.append(c.name)
        if games:
            out[acc] = games
    return out


_ACF_NAME_RE = re.compile(r'"name"\s+"([^"]*)"', re.I)


def installed_appids(steam_root, include_tools=False):
    """本机已安装的 AppID 集合（各库 ``steamapps/appmanifest_*.acf``）。

    0.1.30：自动同步只用「本机有的游戏」做候选（本地有存档 ∪ 本机已安装），
    不再把云端所有 AppID 都当候选 —— 否则玩过的游戏一多，另一台机器会把
    几百个游戏的存档全拉回本机。

    默认过滤 Steam 系统工具（Steam Linux Runtime / Proton / Steamworks 等，
    它们在 ``steamapps`` 里同样有 ACF，但不是游戏）。
    """
    out = set()
    try:
        from . import libraries as _libraries
        libs = _libraries.list_libraries(steam_root)
    except Exception:
        return out
    is_tool = None
    try:
        from . import library as _library
        is_tool = getattr(_library, "_is_tool", None)
    except Exception:
        is_tool = None
    for lib in libs or []:
        steamapps = Path(str(getattr(lib, "path", lib))) / "steamapps"
        try:
            acfs = sorted(steamapps.glob("appmanifest_*.acf"))
        except OSError:
            continue
        for acf in acfs:
            stem = acf.stem
            if not stem.startswith("appmanifest_"):
                continue
            appid = stem[len("appmanifest_"):]
            if not appid.isdigit() or not is_game_appid(appid):
                continue
            if not include_tools and callable(is_tool):
                try:
                    text = acf.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    text = ""
                m = _ACF_NAME_RE.search(text)
                name = m.group(1) if m else ""
                try:
                    if is_tool(name):
                        continue
                except Exception:
                    pass
            out.add(appid)
    return out


def scan_local_saves(steam_root, accounts=None, appids=None, include_empty=False):
    """扫描本地存档（含 Steam Auto-Cloud）：``{account: {appid: <summary>}}``。"""
    steam_root = str(steam_root)
    accs = [str(a) for a in accounts] if accounts else account_ids(steam_root)
    appid_filter = set(str(a) for a in appids) if appids else None
    out = {}
    for acc in accs:
        acc_dir = Path(steam_root) / "userdata" / acc
        if not acc_dir.is_dir():
            continue
        games = {}
        try:
            children = sorted(acc_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for child in children:
            if not child.is_dir() or not is_game_appid(child.name):
                continue
            if appid_filter and child.name not in appid_filter:
                continue
            files_map = resolve_local_files(steam_root, acc, child.name)
            files = []
            for rel in sorted(files_map):
                p = files_map[rel]
                try:
                    st = p.stat()
                except OSError:
                    continue
                files.append({
                    "rel": rel,
                    "size": int(st.st_size),
                    "sha256": _sha256_file(p),
                    "mtime": float(st.st_mtime),
                })
            if not files and not include_empty:
                continue
            games[child.name] = _save_summary(
                steam_root, acc, child.name, child / "remote", files)
        if games:
            out[acc] = games
    return out


# --------------------------------------------------------------------------
# 远端扫描（<prefix>/<account>/<appid>/<rel>）
# --------------------------------------------------------------------------

def list_remote_accounts(client):
    """远端 prefix 下的账号目录（纯数字）。"""
    entries = client.list_dir() or []
    return sorted(e["name"] for e in entries if e.get("is_dir") and e["name"].isdigit())


def list_remote_appids(client, account):
    """远端 ``<prefix>/<account>`` 下的 appid 目录（1 次 PROPFIND）。

    自动拉取用它发现「本地还没装/没跑过、但云端已有存档」的游戏。
    """
    entries = client.list_dir(str(account)) or []
    return sorted(e["name"] for e in entries
                  if e.get("is_dir") and is_game_appid(e.get("name")))


def _walk_remote_files(client, *segments):
    """递归列出一个目录下的所有文件（relative path 基于该目录）。"""
    base = [str(s) for s in segments]
    out = []
    stack = [[]]
    while stack:
        sub = stack.pop()
        entries = client.list_dir(*(base + sub))
        if not entries:
            continue
        for item in entries:
            if item.get("is_dir"):
                stack.append(sub + [item["name"]])
            else:
                rel = _safe_rel("/".join(sub + [item["name"]]))
                if rel:
                    out.append({
                        "rel": rel,
                        "size": int(item.get("size") or 0),
                        "mtime": float(item.get("mtime") or 0.0),
                    })
    out.sort(key=lambda item: item["rel"])
    return out


def _parse_manifest(raw):
    """解析 _sff_manifest.json；坏数据返回 None。"""
    if not raw:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    files = data.get("files")
    if isinstance(files, dict):
        cleaned = {}
        for rel, meta in files.items():
            key = _safe_rel(rel)
            if not key or not isinstance(meta, dict):
                continue
            cleaned[key] = {
                "size": int(meta.get("size") or 0),
                "sha256": str(meta.get("sha256") or ""),
                "mtime": float(meta.get("mtime") or 0.0),
                # 0.1.25：Auto-Cloud 条目的 root（拉取到「本地没有该游戏」的机器时用）
                "root": str(meta.get("root") or ""),
            }
        data["files"] = cleaned
    else:
        data["files"] = {}
    return data


def list_remote_saves(client, accounts=None, appids=None):
    """读远端存档：``{account: {appid: <summary+manifest>}}``。"""
    accs = [str(a) for a in accounts] if accounts else list_remote_accounts(client)
    appid_filter = set(str(a) for a in appids) if appids else None
    out = {}
    for acc in accs:
        entries = client.list_dir(acc)
        if not entries:
            continue
        games = {}
        for item in entries:
            if not item.get("is_dir") or not is_game_appid(item["name"]):
                continue
            appid = item["name"]
            if appid_filter and appid not in appid_filter:
                continue
            files = _walk_remote_files(client, acc, appid)
            manifest = _parse_manifest(client.get_bytes(acc, appid, MANIFEST_NAME))
            # 清单文件不算存档本体
            files = [f for f in files if f["rel"] != MANIFEST_NAME]
            if not files and manifest is None:
                continue
            games[appid] = {
                "account": acc,
                "appid": appid,
                "files": files,
                "manifest": manifest,
                "file_count": len(files),
                "total_size": sum(int(f.get("size") or 0) for f in files),
                "latest_mtime": max(
                    [float(f.get("mtime") or 0) for f in files] or [0.0]),
            }
        if games:
            out[acc] = games
    return out


# --------------------------------------------------------------------------
# 比较
# --------------------------------------------------------------------------

def compare_save(local_files, remote_files, remote_manifest=None):
    """比较本地与远端，给出同步建议。

    返回 dict：
      * ``state``: empty / in_sync / local_only / remote_only / local_newer /
        remote_newer / conflict
      * ``local_only`` / ``remote_only`` / ``same`` / ``changed_local`` /
        ``changed_remote`` / ``conflict``：rel 列表
    """
    lmap = {f["rel"]: f for f in (local_files or [])}
    rmap = {f["rel"]: f for f in (remote_files or [])}
    mfiles = (remote_manifest or {}).get("files") or {}

    local_only, remote_only, same = [], [], []
    changed_local, changed_remote, conflict = [], [], []

    for rel in sorted(set(lmap) | set(rmap)):
        lf = lmap.get(rel)
        rf = rmap.get(rel)
        if lf is not None and rf is None:
            local_only.append(rel)
            continue
        if rf is not None and lf is None:
            remote_only.append(rel)
            continue
        # 两边都有：先比 sha256（远端有清单时）
        meta = mfiles.get(rel) or {}
        lsha = lf.get("sha256") or ""
        rsha = meta.get("sha256") or ""
        if lsha and rsha:
            if lsha == rsha:
                same.append(rel)
                continue
        elif int(lf.get("size") or 0) == int(rf.get("size") or 0):
            # 没清单时：大小一样 + mtime 接近就当相同
            if abs(float(lf.get("mtime") or 0) - float(rf.get("mtime") or 0)) <= _MTIME_SLACK:
                same.append(rel)
                continue
            # 大小一样但时间差太大 → 需要人来裁决
            conflict.append(rel)
            continue
        # 内容不同 → 用 mtime 判定谁新
        lm = float(lf.get("mtime") or 0)
        rm = float(meta.get("mtime") or rf.get("mtime") or 0)
        if lm > rm + _MTIME_SLACK:
            changed_local.append(rel)
        elif rm > lm + _MTIME_SLACK:
            changed_remote.append(rel)
        else:
            conflict.append(rel)

    if not lmap and not rmap:
        state = "empty"
    elif local_only and not rmap:
        state = "local_only"
    elif remote_only and not lmap:
        state = "remote_only"
    elif local_only or changed_local:
        state = "conflict" if (remote_only or changed_remote or conflict) else "local_newer"
    elif remote_only or changed_remote:
        state = "remote_newer" if not conflict else "conflict"
    elif conflict:
        state = "conflict"
    else:
        # 文件集完全一致（local_only/remote_only 为空）且无差异
        state = "in_sync"

    return {
        "state": state,
        "local_only": local_only,
        "remote_only": remote_only,
        "same": same,
        "changed_local": changed_local,
        "changed_remote": changed_remote,
        "conflict": conflict,
    }


def _remote_summary_for(client, account, appid):
    """单游戏远端摘要（轻量）：**优先只读 ``_sff_manifest.json``**（1 次 GET）。

    远端没有清单（很旧的数据 / 手工放的文件）才回退递归列目录。
    两边都没有存档时返回 None。
    """
    _uploaded_at, manifest = read_remote_manifest(client, account, appid)
    files = []
    if manifest:
        for rel, meta in (manifest.get("files") or {}).items():
            files.append({
                "rel": rel,
                "size": int(meta.get("size") or 0),
                "mtime": float(meta.get("mtime") or 0.0),
            })
    if not files:
        files = [f for f in _walk_remote_files(client, account, appid)
                 if f.get("rel") != MANIFEST_NAME]
        if not files:
            return None
    files.sort(key=lambda item: item["rel"])
    return {
        "account": str(account),
        "appid": str(appid),
        "files": files,
        "manifest": manifest,
        "file_count": len(files),
        "total_size": sum(int(f.get("size") or 0) for f in files),
        "latest_mtime": max([float(f.get("mtime") or 0) for f in files] or [0.0]),
    }


def _remote_summaries(client, pairs, workers=_REMOTE_FETCH_WORKERS):
    """并发取多个 ``(account, appid)`` 的远端摘要。

    返回 ``({account: {appid: summary}}, [错误文本, ...])``。
    """
    out = {}
    errors = []
    if not pairs:
        return out, errors
    lock = threading.Lock()

    def _one(account, appid):
        try:
            summary = _remote_summary_for(client, account, appid)
        except WebDavError as exc:
            with lock:
                errors.append(exc.message)
            return
        except Exception as exc:
            with lock:
                errors.append(str(exc))
            return
        if summary is not None:
            with lock:
                out.setdefault(str(account), {})[str(appid)] = summary

    n = max(1, min(int(workers or 1), len(pairs)))
    if n == 1:
        for account, appid in pairs:
            _one(account, appid)
        return out, errors

    def _worker(chunk):
        for account, appid in chunk:
            _one(account, appid)

    threads = []
    for i in range(n):
        t = threading.Thread(target=_worker, args=(pairs[i::n],), daemon=True)
        threads.append(t)
        t.start()
    for t in threads:
        t.join()
    return out, errors


def build_overview(steam_root, client=None, accounts=None, installed_only=True):
    """UI 总览：**只列本机「已安装」且有存档的游戏**，并给出各自状态。

    0.1.29：
      * 不再遍历「远端独有」的 appid —— 本机没装/没存档的游戏不进列表
        （以前对每个远端 appid 递归 PROPFIND，几十个游戏能卡好几秒）；
      * 远端摘要只在「本机有存档」的 appid 上取，且优先 1 次 GET manifest；
      * 多个 appid 并发取（线程数 ≤ 6）。

    0.1.46（用户确认）：**存档同步只对本机已安装的游戏生效** —— 卸载/没装的
    游戏即使 userdata 里还留着存档，也不再出现在列表里（也不参与自动同步）；
    ``installed_only=False`` 可关掉该过滤（排查/测试用）。

    返回 ``{"rows": [...], "local_accounts": [...], "remote_accounts": [...],
    "remote_error": ""}``。
    """
    local = scan_local_saves(steam_root, accounts=accounts) or {}
    if installed_only:
        try:
            installed = installed_appids(steam_root) or set()
        except Exception:
            installed = set()
        if installed:
            kept_local = {}
            for acc, games in local.items():
                kept = {a: v for a, v in (games or {}).items()
                        if a in installed}
                if kept:
                    kept_local[acc] = kept
            local = kept_local
    remote = {}
    remote_error = ""
    remote_accounts = []
    if client is not None:
        try:
            remote_accounts = list_remote_accounts(client)
        except WebDavError as exc:
            remote_error = exc.message
            remote_accounts = []
        except Exception as exc:
            remote_error = str(exc)
            remote_accounts = []
        remote_set = set(str(a) for a in remote_accounts)
        pairs = []
        for acc in sorted(local):
            if str(acc) not in remote_set:
                continue          # 远端没有这个账号 → 全是 local_only，不用发请求
            for appid in sorted(local.get(acc) or {}):
                pairs.append((acc, appid))
        if pairs:
            remote, errors = _remote_summaries(client, pairs)
            if errors and not remote_error:
                remote_error = errors[0]
    rows = []
    for acc in sorted(local):
        for appid in sorted(local.get(acc) or {}):
            ls = local.get(acc, {}).get(appid)
            rs = remote.get(acc, {}).get(appid)
            cmp_result = compare_save(
                (ls or {}).get("files") or [],
                (rs or {}).get("files") or [],
                (rs or {}).get("manifest"),
            )
            rows.append({
                "account": acc,
                "appid": appid,
                "local": ls,
                "remote": rs,
                "state": cmp_result["state"],
                "compare": cmp_result,
            })
    return {
        "rows": rows,
        "local_accounts": sorted(local),
        "remote_accounts": sorted(remote_accounts),
        "remote_error": remote_error,
    }


# --------------------------------------------------------------------------
# 清单读写
# --------------------------------------------------------------------------

def build_manifest(account, appid, local_files, roots=None):
    """按本地文件列表生成清单 dict（``roots`` = {rel: remotecache root}，可选）。"""
    roots = roots or {}
    files = {}
    for f in local_files or []:
        files[f["rel"]] = {
            "size": int(f.get("size") or 0),
            "sha256": str(f.get("sha256") or ""),
            "mtime": float(f.get("mtime") or 0.0),
            "root": str(roots.get(f["rel"]) or ""),
        }
    return {
        "version": _MANIFEST_VERSION,
        "account": str(account),
        "appid": str(appid),
        "uploaded_at": time.time(),
        "files": files,
    }


# --------------------------------------------------------------------------
# 上传 / 下载
# --------------------------------------------------------------------------

def upload_save(client, steam_root, account, appid, cancel=None, progress=None,
                prune_remote=False, dry_run=False):
    """把本地 ``remote/`` 上传到远端（跳过 sha 相同的文件）。

    返回 ``{"uploaded", "skipped", "removed", "bytes", "files", "dry_run"}``。
    """
    account, appid = str(account), str(appid)
    files_map = resolve_local_files(steam_root, account, appid)
    if not files_map:
        raise WebDavError("本地没有存档文件（{}/{}）".format(account, appid))
    local_files = []
    for rel in sorted(files_map):
        p = files_map[rel]
        try:
            st = p.stat()
        except OSError:
            continue
        local_files.append({
            "rel": rel, "size": int(st.st_size),
            "sha256": _sha256_file(p), "mtime": float(st.st_mtime),
        })
    if not local_files:
        raise WebDavError("本地存档文件都读不到（{}/{}）".format(account, appid))

    rc_roots = {}
    for entry in read_remotecache(steam_root, account, appid):
        rc_roots[entry["rel"]] = entry["root"]
    manifest = _parse_manifest(client.get_bytes(account, appid, MANIFEST_NAME))
    remote_files = _walk_remote_files(client, account, appid)
    remote_rels = set(f["rel"] for f in remote_files)
    manifest_files = (manifest or {}).get("files") or {}

    total = len(local_files)
    _emit(progress, type="cloud_sync_progress", phase="upload",
          done=0, total=total, bytes=0, bytes_total=sum(
              int(f.get("size") or 0) for f in local_files))
    if not dry_run:
        client.ensure_collection(account, appid)

    uploaded = 0
    skipped = 0
    done_bytes = 0
    for idx, f in enumerate(local_files, 1):
        if _is_cancelled(cancel):
            raise WebDavError("已取消")
        rel = f["rel"]
        remote_meta = manifest_files.get(rel) or {}
        same_sha = (remote_meta.get("sha256")
                    and remote_meta.get("sha256") == f.get("sha256"))
        if same_sha and rel in remote_rels:
            skipped += 1
        else:
            if not dry_run:
                parent = rel.split("/")[:-1]
                if parent:
                    client.ensure_collection(account, appid, *parent)
                with open(str(files_map[rel]), "rb") as fh:
                    payload = fh.read()
                client.put_bytes(payload, account, appid, rel)
            uploaded += 1
            done_bytes += int(f.get("size") or 0)
        _emit(progress, type="cloud_sync_progress", phase="upload",
              done=idx, total=total, bytes=done_bytes,
              bytes_total=sum(int(x.get("size") or 0) for x in local_files),
              current=rel)

    removed = 0
    if prune_remote:
        local_rels = set(f["rel"] for f in local_files)
        for rel in sorted(remote_rels - local_rels):
            if rel == MANIFEST_NAME:
                continue
            if _is_cancelled(cancel):
                raise WebDavError("已取消")
            if not dry_run:
                client.delete(account, appid, rel)
            removed += 1

    if not dry_run:
        # 清单按「本地文件集」写：prune 之后远端正好等于本地；不 prune 时远端残留的
        # 旧文件不在清单里，下次比较会落进 remote_only，用户可自行清理。
        payload = json.dumps(
            build_manifest(account, appid, local_files, roots=rc_roots),
            ensure_ascii=False, indent=1, sort_keys=True).encode("utf-8")
        client.put_bytes(payload, account, appid, MANIFEST_NAME,
                         content_type="application/json")

    _emit(progress, type="cloud_sync_progress", phase="upload",
          done=total, total=total, bytes=done_bytes,
          bytes_total=sum(int(x.get("size") or 0) for x in local_files),
          current="")
    return {
        "uploaded": uploaded,
        "skipped": skipped,
        "removed": removed,
        "bytes": sum(int(f.get("size") or 0) for f in local_files),
        "files": total,
        "dry_run": bool(dry_run),
    }


def _backup_local_save(files_map, backup_root, account, appid):
    """把本地存档文件（``{rel: Path}``）复制到备份目录；返回备份路径（失败返回 ""）。

    快照里就是 ``<rel>`` 原样（rel 相对该游戏的存档根），恢复时按 rel 写回。
    """
    if not backup_root or not files_map:
        return ""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = Path(str(backup_root)) / str(account) / str(appid) / stamp
    try:
        q = 1
        base = dest
        while dest.exists():
            dest = base.parent / "{}-{}".format(base.name, q)
            q += 1
        dest.mkdir(parents=True, exist_ok=True)
        for rel, src in files_map.items():
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(src), str(target))
        return str(dest)
    except OSError:
        return ""


def download_save(client, steam_root, account, appid, backup_root=None,
                  cancel=None, progress=None, prune_local=False, dry_run=False):
    """把远端存档拉回本地（先备份本地 remote/），**两阶段提交**。

    Phase 1：需要更新的文件先下到 ``<steam>/userdata/<acct>/<appid>/.sff_staging/``，
             边下边按清单 sha256 校验；任何失败/取消 → 删 staging，
             ``remote/`` 原样不动（多文件存档不会出现「半套」）。
    Phase 2：全部就绪后一次性搬进 ``remote/``（逐文件 ``os.replace``）；
             可选 prune_local 删掉远端没有的本地文件。

    返回 ``{"downloaded", "skipped", "removed", "bytes", "backup", "dry_run"}``。
    """
    account, appid = str(account), str(appid)
    manifest = _parse_manifest(client.get_bytes(account, appid, MANIFEST_NAME))
    manifest_files = (manifest or {}).get("files") or {}
    remote_files = [f for f in _walk_remote_files(client, account, appid)
                    if f["rel"] != MANIFEST_NAME]
    if not remote_files:
        raise WebDavError("远端没有这份存档（{}/{}）".format(account, appid))

    rdir = save_dir(steam_root, account, appid)
    staging = rdir.parent / ".sff_staging"
    files_map = resolve_local_files(steam_root, account, appid)
    local_files = []
    for rel in sorted(files_map):
        p = files_map[rel]
        try:
            st = p.stat()
        except OSError:
            continue
        local_files.append({
            "rel": rel, "size": int(st.st_size),
            "sha256": _sha256_file(p), "mtime": float(st.st_mtime),
        })
    lmap = dict((f["rel"], f) for f in local_files)
    rc_roots = {}
    for entry in read_remotecache(steam_root, account, appid):
        rc_roots[entry["rel"]] = entry["root"]

    def _target_for(rel):
        """拉取时该 rel 的落盘位置：常规 Steam Cloud → remote/<rel>；
        Auto-Cloud 条目 → 它在 Proton 前缀里的真实位置。

        本地没有该游戏（首次拉取）时 root 提示来自 manifest 里记的 root。
        """
        p = files_map.get(rel)
        if p is not None:
            return p
        hint = (rc_roots.get(rel)
                or str((manifest_files.get(rel) or {}).get("root") or ""))
        if hint and hint != "0":
            return autocloud_target(steam_root, appid, rel, hint)
        # 旧版 manifest（没记 root）：看 pfx 里有没有 rel 的父目录 → 认为那是 Auto-Cloud 位置
        by_parent = locate_autocloud_parent(steam_root, appid, rel)
        if by_parent is not None:
            return by_parent
        return rdir / rel
    bytes_total = sum(int(f.get("size") or 0) for f in remote_files)
    total = len(remote_files)

    # 先算「哪些文件需要下载」（清单 sha 相同就跳过）
    todo = []
    skipped = 0
    for rf in remote_files:
        rel = rf["rel"]
        meta = manifest_files.get(rel) or {}
        lf = lmap.get(rel)
        if lf is not None and meta.get("sha256") and lf.get("sha256") == meta.get("sha256"):
            skipped += 1
            continue
        todo.append(rf)

    backup_path = ""
    if not dry_run and files_map and backup_root:
        backup_path = _backup_local_save(files_map, backup_root, account, appid)

    downloaded = 0
    done_bytes = 0
    removed = 0
    _emit(progress, type="cloud_sync_progress", phase="download",
          done=0, total=total, bytes=0, bytes_total=bytes_total)

    if dry_run:
        downloaded = len(todo)
        done_bytes = sum(int(f.get("size") or 0) for f in todo)
    elif todo:
        # ---- Phase 1：全部下到 staging 并校验（失败/取消 → 本地原样不动）----
        shutil.rmtree(str(staging), ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        try:
            for idx, rf in enumerate(todo, 1):
                if _is_cancelled(cancel):
                    raise WebDavError("已取消")
                rel = rf["rel"]
                meta = manifest_files.get(rel) or {}
                payload = client.get_bytes(account, appid, rel)
                if payload is None:
                    raise WebDavError("远端文件读取失败：{}/{}".format(account, rel))
                want_sha = str(meta.get("sha256") or "")
                if want_sha and hashlib.sha256(payload).hexdigest() != want_sha:
                    raise WebDavError("下载校验失败（sha256 不符）：{}".format(rel))
                dest = staging / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                with open(str(dest), "wb") as fh:
                    fh.write(payload)
                downloaded += 1
                done_bytes += int(rf.get("size") or 0)
                _emit(progress, type="cloud_sync_progress", phase="download",
                      done=idx, total=total, bytes=done_bytes,
                      bytes_total=bytes_total, current=rel)
        except BaseException:
            # 任何异常（含取消 / 网络错误 / 校验失败）：清 staging，本地不动
            shutil.rmtree(str(staging), ignore_errors=True)
            raise
        # ---- Phase 2：一次性搬到目标位置（常规 → remote/；Auto-Cloud → pfx 真实路径）----
        rdir.mkdir(parents=True, exist_ok=True)
        for rf in todo:
            rel = rf["rel"]
            meta = manifest_files.get(rel) or {}
            src = staging / rel
            dest = _target_for(rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(str(src), str(dest))
            rm = float(meta.get("mtime") or rf.get("mtime") or 0.0)
            if rm > 0:
                try:
                    os.utime(str(dest), (rm, rm))
                except OSError:
                    pass
        shutil.rmtree(str(staging), ignore_errors=True)

    if not dry_run and prune_local:
        remote_rels = set(f["rel"] for f in remote_files)
        for rel in sorted(set(lmap) - remote_rels):
            if _is_cancelled(cancel):
                raise WebDavError("已取消")
            try:
                os.remove(str(files_map.get(rel) or (rdir / rel)))
            except OSError:
                pass
            removed += 1

    _emit(progress, type="cloud_sync_progress", phase="download",
          done=total, total=total, bytes=done_bytes,
          bytes_total=bytes_total, current="")
    return {
        "downloaded": downloaded,
        "skipped": skipped,
        "removed": removed,
        "bytes": bytes_total,
        "backup": backup_path,
        "dry_run": bool(dry_run),
    }


# --------------------------------------------------------------------------
# 本地备份（拉取前自动做的那些）
# --------------------------------------------------------------------------

def list_backups(backup_root, account=None, appid=None):
    """列备份：``[{account, appid, name, path, file_count, total_size, mtime}]``（新的在前）。

    0.1.29：只统计文件数与字节数（``_dir_stats``），**不再给每个备份哈希**。
    """
    root = Path(str(backup_root or ""))
    if not root.is_dir():
        return []
    out = []
    acc_dirs = [root / str(account)] if account else [
        p for p in root.iterdir() if p.is_dir()]
    for acc_dir in acc_dirs:
        if not acc_dir.is_dir():
            continue
        game_dirs = [acc_dir / str(appid)] if appid else [
            p for p in acc_dir.iterdir() if p.is_dir()]
        for game_dir in game_dirs:
            if not game_dir.is_dir():
                continue
            for snap in game_dir.iterdir():
                if not snap.is_dir():
                    continue
                file_count, total_size = _dir_stats(snap)
                try:
                    mtime = snap.stat().st_mtime
                except OSError:
                    mtime = 0.0
                out.append({
                    "account": acc_dir.name,
                    "appid": game_dir.name,
                    "name": snap.name,
                    "path": str(snap),
                    "file_count": file_count,
                    "total_size": total_size,
                    "mtime": float(mtime),
                })
    out.sort(key=lambda item: item["mtime"], reverse=True)
    return out


def restore_backup(backup_root, steam_root, account, appid, name):
    """把某个备份快照覆盖回本地（覆盖前会先给当前状态再倒一次备份）。

    按快照里的 rel 逐个写回：常规存档 → ``remote/<rel>``；Auto-Cloud 条目 →
    它原来的真实路径（Proton 前缀里）。快照里多出来的文件写回 ``remote/``。
    """
    snap = Path(str(backup_root)) / str(account) / str(appid) / str(name)
    if not snap.is_dir():
        raise WebDavError("备份不存在：{}".format(snap))
    rdir = save_dir(steam_root, account, appid)
    files_map = resolve_local_files(steam_root, account, appid)
    rc_roots = {}
    for entry in read_remotecache(steam_root, account, appid):
        rc_roots[entry["rel"]] = entry["root"]
    safety = ""
    if files_map:
        safety = _backup_local_save(files_map, backup_root, account, appid)
    restored = 0
    for src in sorted(snap.rglob("*")):
        if not src.is_file():
            continue
        rel = _safe_rel(src.relative_to(snap).as_posix())
        if not rel:
            continue
        dest = files_map.get(rel)
        if dest is None:
            if rel in rc_roots and rc_roots[rel] != "0":
                dest = autocloud_target(steam_root, appid, rel, rc_roots[rel])
            else:
                dest = rdir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(src), str(dest))
        restored += 1
    return {"restored": str(snap), "target": str(rdir),
            "files": restored, "safety_backup": safety}


# --------------------------------------------------------------------------
# 方案 B 互斥检测 & Steam 运行检测
# --------------------------------------------------------------------------

def cloudredirect_status(home=None, env=None):
    """检测 CloudRedirect（方案 B）是否已启用。

    判定依据：
      * ``$XDG_CONFIG_HOME/CloudRedirect/config.json`` 存在且 ``provider`` 非空
        （或 provider 不是 ``local``）；
      * ``LD_PRELOAD`` 里出现 ``cloud_redirect``（droiddeck-env 注入痕迹）。

    返回 ``{"enabled": bool, "reasons": [...], "config_path": str, "provider": str}``。
    """
    reasons = []
    env = dict(env if env is not None else os.environ)
    home_dir = home or env.get("HOME") or os.path.expanduser("~")
    xdg = env.get("XDG_CONFIG_HOME") or os.path.join(home_dir, ".config")
    config_path = os.path.join(xdg, "CloudRedirect", "config.json")
    provider = ""
    if os.path.isfile(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                provider = str(data.get("provider") or "").strip()
        except Exception:
            provider = ""
        if provider and provider.lower() != "local":
            reasons.append("CloudRedirect 已配置 provider={}".format(provider))
        elif provider.lower() == "local":
            reasons.append("CloudRedirect 存在但 provider=local（本机模式，可能未启用远端）")
    preload = env.get("LD_PRELOAD", "")
    if "cloud_redirect" in preload:
        reasons.append("LD_PRELOAD 里存在 cloud_redirect.so")
    enabled = any("已配置 provider" in r or "LD_PRELOAD" in r for r in reasons)
    return {
        "enabled": bool(enabled),
        "reasons": reasons,
        "config_path": config_path,
        "provider": provider,
    }


def steam_running():
    """扫 /proc 判断 steam / steamwebhelper 是否在跑（非 Linux 返回 False）。"""
    proc = "/proc"
    if not os.path.isdir(proc):
        return False
    try:
        names = os.listdir(proc)
    except OSError:
        return False
    for pid in names:
        if not pid.isdigit():
            continue
        try:
            with open(os.path.join(proc, pid, "comm"), "r",
                      encoding="utf-8", errors="ignore") as fh:
                comm = fh.read().strip().lower()
        except OSError:
            continue
        if comm in ("steam", "steamwebhelper", "steam.sh"):
            return True
    return False


_REAPER_APPID_RE = re.compile(r"^-?appid=(\d+)$", re.I)


def _read_proc_file(proc_dir, pid, name, limit=8192):
    """读 /proc/<pid>/<name> 的文本（\0 分隔转成 \n）；读不到返回空串。"""
    try:
        with open(os.path.join(proc_dir, pid, name), "rb") as fh:
            raw = fh.read(limit)
    except OSError:
        return ""
    return raw.decode("utf-8", "ignore").replace("\x00", "\n")


def _running_game_appids_proc(proc_dir="/proc"):
    """从 /proc 找正在运行的游戏 appid（reaper 的 AppId= / environ 的 SteamAppId）。"""
    out = set()
    try:
        names = os.listdir(proc_dir)
    except OSError:
        return out
    for pid in names:
        if not pid.isdigit():
            continue
        cmd = _read_proc_file(proc_dir, pid, "cmdline", 4096)
        if "reaper" in cmd.lower():
            for part in cmd.split("\n"):
                m = _REAPER_APPID_RE.match(part.strip())
                if m and m.group(1) != "0":
                    out.add(m.group(1))
            continue
        env = _read_proc_file(proc_dir, pid, "environ")
        for part in env.split("\n"):
            if part.startswith("SteamAppId="):
                value = part.split("=", 1)[1].strip()
                if value.isdigit() and value != "0":
                    out.add(value)
                break
    return out


_GAME_PROC_RE = re.compile(
    r"Game process (added|updated|removed)\s*:\s*AppID\s*(\d+)", re.I)


def running_games_from_console_log(path, tail_bytes=131072):
    """从 Steam ``logs/console_log.txt`` 尾部推断「当前正在运行的游戏」。

    Steam 每次启动/退出游戏都会写 ``Game process added/updated : AppID X`` 与
    ``Game process removed: AppID X``；按顺序扫一遍，最后状态不是 removed 的
    就是在跑（0.1.23 实测：Decky 进程的 /proc 里看不到 Steam reaper，
    所以用它兜底，才是 Animal Well 退出后没触发自动上传的真因）。
    """
    try:
        with open(str(path), "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - int(tail_bytes)))
            data = fh.read().decode("utf-8", "ignore")
    except OSError:
        return set()
    state = {}
    for line in data.splitlines():
        m = _GAME_PROC_RE.search(line)
        if not m:
            continue
        state[m.group(2)] = (m.group(1).lower() != "removed")
    return set(k for k, alive in state.items() if alive)


def running_game_appids(proc_dir="/proc", console_log=None):
    """正在运行的游戏 appid 集合（禁止对运行中的游戏拉取 / 自动同步用）。

    来源：
      * ``/proc``：Steam ``reaper`` 的 ``AppId=<id>`` 与 environ 的 ``SteamAppId=<id>``
      * ``console_log``（可选）：Steam ``logs/console_log.txt`` 的
        ``Game process added/updated/removed`` 事件（兜底）
    """
    out = _running_game_appids_proc(proc_dir)
    if console_log:
        out |= running_games_from_console_log(console_log)
    return out


def steam_owned_state(pinned_depots, app_depots, cloud_enabled=False):
    """判定某游戏是否「Steam 真拥有 / 官方云接管」（方案 A 应自动禁用）。

    判据优先级：
      1. 该游戏 ACF 的 depot 命中 SLSsteam 的 ``ManifestIds`` 版本锁
         → 是 sff_dd 装的「假装拥有」→ 返回 False（允许方案 A）；
      2. ``localconfig.vdf`` 里该 app 的云开关为 1 → 返回 True（官方云接管）；
      3. 其余（没有锁、也没云开关）→ 保守返回 True（默认禁用方案 A）。
    """
    depot_ids = set(str(d) for d in (app_depots or {}).keys())
    pinned = set(str(d) for d in (pinned_depots or ()))
    if depot_ids & pinned:
        return False
    if not depot_ids:
        # 0.1.28：本机没装这个游戏（拿不到 ACF/depots）→ 无从判定，
        # 只按 localconfig.vdf 的云开关；否则「云上有、本机没装」的游戏
        # 会被误标成 Steam 真拥有（UI 置灰 + 自动拉取被跳过）
        return bool(cloud_enabled)
    if cloud_enabled:
        return True
    return True


def read_remote_manifest(client, account, appid):
    """轻量读远端清单（1 次 GET）：返回 ``(uploaded_at, manifest)``。"""
    raw = client.get_bytes(str(account), str(appid), MANIFEST_NAME)
    manifest = _parse_manifest(raw)
    uploaded_at = 0.0
    if manifest:
        try:
            uploaded_at = float(manifest.get("uploaded_at") or 0.0)
        except (TypeError, ValueError):
            uploaded_at = 0.0
    return uploaded_at, manifest
