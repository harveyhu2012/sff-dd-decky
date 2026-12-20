# -*- coding: utf-8 -*-
"""Steam CDN 节点选择与基础抓取（Phase 7.4）。

节点选择优先级：
  1. :func:`set_preferred_hosts`（GUI / CLI 调用）
  2. 环境变量 ``SFF_DD_CDN``（逗号分隔）
  3. 内置 :data:`HOSTS`，做一次 TTFB 测速选最快

内置顺序把国内阿里云节点放第一位（本机实测国内访问明显更快）。
"""

import http.client
import os
import threading
import time
import urllib.error
import urllib.request

__all__ = [
    "HOSTS",
    "UA",
    "BROWSER_UA",
    "set_preferred_hosts",
    "preferred_hosts",
    "set_pinned_host",
    "pinned_host",
    "pick_fastest_host",
    "reset_fast_host",
    "get",
    "fetch_chunk",
    "fetch_manifest",
]

# 国内优先：阿里云 -> akamai -> 东京 -> fastly
HOSTS = [
    "alibaba.cdn.steampipe.steamcontent.com",
    "steampipe.akamaized.net",
    "cache11-tyo3.steamcontent.com",
    "fastly.cdn.steampipe.steamcontent.com",
]

UA = {"User-Agent": "Valve/Steam HTTP Client 1.0"}
BROWSER_UA = {"User-Agent": "Mozilla/5.0"}

_PREFERRED = []
_PINNED = None               # 用户固定的首选节点（None=自动测速）
_TLS = threading.local()     # 每线程的 HTTP(S) 连接池（chunk keep-alive）
_FAST_HOST = None
_FAST_HOST_AT = 0.0          # _FAST_HOST 的测速时间（配 TTL 用）
_HOST_DOWN = {}              # host -> 冷却到期时间（time.time()）
FAST_HOST_TTL = 600.0        # 测速结果有效期（秒）
HOST_DOWN_SECONDS = 30.0     # 节点失败后的冷却时间（秒）


def _env_hosts():
    raw = os.environ.get("SFF_DD_CDN", "").strip()
    if not raw:
        return []
    return [h.strip() for h in raw.split(",") if h.strip()]


def set_preferred_hosts(hosts):
    """设置优先节点列表；传空表示恢复「环境变量或自动测速」。"""
    global _PREFERRED, _FAST_HOST, _FAST_HOST_AT
    _PREFERRED = [str(h).strip() for h in (hosts or []) if str(h).strip()]
    _FAST_HOST = None
    _FAST_HOST_AT = 0.0
    _HOST_DOWN.clear()
    _drop_all_conns()


def set_pinned_host(host):
    """固定首选节点（空串/None = 恢复自动测速）。

    固定节点会排在尝试顺序最前，且 ``pick_fastest_host`` 不再测速改选它；
    但它失败被冷却时会自动让位给其余健康节点（保留 failover）。
    """
    global _PINNED, _FAST_HOST, _FAST_HOST_AT
    text = str(host).strip() if host else ""
    _PINNED = text or None
    _FAST_HOST = None
    _FAST_HOST_AT = 0.0
    _HOST_DOWN.clear()
    _drop_all_conns()


def pinned_host():
    """返回当前固定的首选节点；未固定返回 ``None``。"""
    return _PINNED


def preferred_hosts():
    """返回当前生效的节点列表（可能为空，表示使用内置 HOSTS）。"""
    return list(_PREFERRED) if _PREFERRED else _env_hosts()


def reset_fast_host():
    """清空测速结果、节点冷却表与连接池（下一个任务重新测速）。"""
    global _FAST_HOST, _FAST_HOST_AT
    _FAST_HOST = None
    _FAST_HOST_AT = 0.0
    _HOST_DOWN.clear()
    _drop_all_conns()


def _mark_host_down(host, seconds=HOST_DOWN_SECONDS):
    """节点彻底失败（两种 scheme 都不行）→ 冷却若干秒，并从测速结果里剔除。"""
    global _FAST_HOST
    _HOST_DOWN[host] = time.time() + seconds
    if host == _FAST_HOST:
        _FAST_HOST = None


def pick_fastest_host(timeout=6, ttl=None):
    """在候选节点中测 TTFB 选最快；只指定一个时直接返回。

    用户用 ``set_pinned_host`` 固定了节点且它没在冷却期时，直接返回该节点
    （不测速、不被 TTFB 改选）；它冷却时退回下面的自动测速。
    结果带 TTL（默认 FAST_HOST_TTL 秒）：过期后会重新测速（旧实现
    一旦选定就永远不重测，一整个进程生命周期都压在同一个节点上）。
    处于冷却期的节点不参与测速。
    """
    global _FAST_HOST, _FAST_HOST_AT
    ttl = FAST_HOST_TTL if ttl is None else ttl
    now = time.time()
    if _PINNED and _HOST_DOWN.get(_PINNED, 0) <= now:
        _FAST_HOST, _FAST_HOST_AT = _PINNED, now
        return _PINNED
    if _FAST_HOST and (now - _FAST_HOST_AT) < ttl:
        return _FAST_HOST

    candidates = preferred_hosts() or list(HOSTS)
    if len(candidates) == 1:
        _FAST_HOST, _FAST_HOST_AT = candidates[0], time.time()
        return _FAST_HOST

    usable = [h for h in candidates if _HOST_DOWN.get(h, 0) <= now] or candidates
    probe_path = "/depot/1/chunk/0"
    best, best_ms = None, None
    for host in usable:
        url = "http://{}{}".format(host, probe_path)
        started = time.time()
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp.read(1)
            elapsed_ms = (time.time() - started) * 1000
        except urllib.error.HTTPError:
            # 404 也说明节点可达
            elapsed_ms = (time.time() - started) * 1000
        except Exception:
            continue
        if best_ms is None or elapsed_ms < best_ms:
            best, best_ms = host, elapsed_ms

    _FAST_HOST, _FAST_HOST_AT = best, time.time()
    return best


def _host_order():
    """尝试顺序：固定节点 → 测速最优 → 其余按候选 → 冷却中的排最后（不丢，兜底用）。"""
    candidates = preferred_hosts() or list(HOSTS)
    ordered = []
    for h in (_PINNED, _FAST_HOST):
        if h and h not in ordered:
            ordered.append(h)
    for h in candidates:
        if h not in ordered:
            ordered.append(h)
    now = time.time()
    healthy = [h for h in ordered if _HOST_DOWN.get(h, 0) <= now]
    cooling = [h for h in ordered if _HOST_DOWN.get(h, 0) > now]
    return healthy + cooling


def get(url, timeout=60, headers=None):
    """GET 并返回响应字节。"""
    req = urllib.request.Request(url, headers=headers or UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _conn_store():
    """当前线程的连接池（dict[(scheme, host)] = 连接）。"""
    store = getattr(_TLS, "conns", None)
    if store is None:
        store = {}
        _TLS.conns = store
    return store


def _drop_conn(scheme, host):
    store = getattr(_TLS, "conns", None)
    if not store:
        return
    conn = store.pop((scheme, host), None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def _drop_all_conns():
    store = getattr(_TLS, "conns", None)
    if not store:
        return
    for key in list(store):
        conn = store.pop(key)
        try:
            conn.close()
        except Exception:
            pass


def _new_conn(scheme, host, timeout):
    if scheme == "https":
        return http.client.HTTPSConnection(host, timeout=timeout)
    return http.client.HTTPConnection(host, timeout=timeout)


def _keepalive_get(scheme, host, path, timeout=60, headers=None):
    """用线程局域 HTTP(S) 连接取字节（连接复用，替代每块新建 TCP）。

    实测手机上 8 并发时比 urllib 每块新建连接快 35~52%。连接池按线程
    隔离（ThreadPoolExecutor 的每个工作线程各持一条），无需加锁；异常
    或非 200 时关闭并移出池，下一次调用会重建连接。
    """
    store = _conn_store()
    key = (scheme, host)
    conn = store.get(key)
    if conn is None:
        conn = _new_conn(scheme, host, timeout)
        store[key] = conn
    try:
        conn.request("GET", path, headers=headers or UA)
        resp = conn.getresponse()
        data = resp.read()
        status = getattr(resp, "status", 200)
        if status != 200:
            raise RuntimeError("HTTP {} {}".format(status, path))
        if getattr(resp, "will_close", False):
            # 服务端要求短连接：移出池，下一次调用重建
            _drop_conn(scheme, host)
        return data
    except Exception:
        _drop_conn(scheme, host)
        raise


def _try_hosts(path, timeout, headers=None, prefer_http=False,
               keepalive=False):
    """按节点 × scheme 顺序尝试，成功即返回字节。

    prefer_http=True 时（大流量 chunk 下载）先 http 后 https——
    chunk 接口免授权，http 完全够用；移动网络下 https 高并发
    易触发 TLS 干扰（SSL: TLSV1_ALERT_RECORD_OVERFLOW 实机案例）。

    keepalive=True 时（chunk 下载）用线程局域连接复用 ``_keepalive_get``；
    manifest 等小请求仍走 ``get``（urllib，https）。

    某个 host 两种 scheme 都失败 → ``_mark_host_down`` 冷却 30 秒，
    后续请求不再每次都先撞它（旧实现每次失败都从 bad host 从头再来）。
    """
    schemes = ("http", "https") if prefer_http else ("https", "http")
    hdrs = headers if headers is not None else UA
    last_error = ""
    for host in _host_order():
        for scheme in schemes:
            url = "{}://{}{}".format(scheme, host, path)
            try:
                if keepalive:
                    data = _keepalive_get(scheme, host, path, timeout, hdrs)
                else:
                    data = get(url, timeout=timeout, headers=hdrs)
                _HOST_DOWN.pop(host, None)      # 成功即解除冷却
                return data
            except Exception as exc:  # 网络异常种类多，统一记录后换下一个
                last_error = "{} {}".format(url, exc)
        _mark_host_down(host)
    raise RuntimeError("CDN 抓取失败: " + last_error)


def fetch_chunk(depot_id, sha, timeout=60, retries=3):
    """下载单个 chunk（免授权），HTTP 优先 + 连接复用 + 失败重试。

    网络抖动类错误（TLS alert / connection reset）重试命中率极高：
    指数退避 1s / 2s / 3s，共最多 retries+1 次尝试（每次内部仍轮询全部节点）。
    """
    path = "/depot/{}/chunk/{}".format(depot_id, sha)
    last = None
    for attempt in range(max(1, retries + 1)):
        if attempt:
            time.sleep(1.0 * attempt)
        try:
            return _try_hosts(path, timeout, prefer_http=True, keepalive=True)
        except Exception as exc:
            last = exc
    raise last


def fetch_manifest(depot_id, gid, code, timeout=30):
    """下载 manifest 字节。

    :param code: ``manifest_ids.request_code(gid)`` 得到的请求码。

    timeout 从 120 降到 30：manifest 通常 1~3 秒（1 MB 左右），旧值让
    一个半死的节点能卡满 120 秒 × host × scheme（prepare 阶段"卡死"
    的主因之一）；再配合 host 冷却，坏节点只撞一次。
    """
    # 与验证脚本 prepare.py 一致使用浏览器 UA：
    # Valve UA 可能让 CDN 返回 Steam 客户端格式，Steam 会判 parsing_failed。
    path = "/depot/{}/manifest/{}/5/{}".format(depot_id, gid, code)
    return _try_hosts(path, timeout, headers=BROWSER_UA)
