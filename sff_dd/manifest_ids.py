# -*- coding: utf-8 -*-
"""gid → manifest 请求码（Phase 7）。

端点：``http://gmrc.wudrm.com/manifest/{gid}``（实测可用，参数是 **gid** 不是 appid）。

请求码用于向 CDN 取 manifest 字节：

    <cdn>/depot/{depot_id}/manifest/{gid}/5/{code}
"""

from . import cdn

__all__ = ["GMRC_URL", "request_code"]

GMRC_URL = "http://gmrc.wudrm.com/manifest/{}"


def request_code(gid, timeout=20):
    """返回 manifest 请求码（纯数字字符串）。"""
    raw = cdn.get(GMRC_URL.format(gid), timeout=timeout,
                  headers=cdn.BROWSER_UA)
    code = raw.decode("utf-8", "ignore").strip()
    if not code.isdigit():
        raise ValueError("manifest 请求码异常：{!r}".format(code[:50]))
    return code
