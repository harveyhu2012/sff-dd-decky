# -*- coding: utf-8 -*-
"""D 加密授权文件（FlSteamLua TXT / CW 3.0）解析、校验与导出。

完全不执行 Lua、不联网。格式与 FlSteamLua
（ORIGIN/FlSteamLua-master/lib/features/patching/）保持一致：

* TXT::

    appid: <数字>
    appticket (<字节数> bytes): <hex>
    eticket (<字节数> bytes): <hex>

* CW 3.0: 16 字节 IV + AES-256-CBC/PKCS7 密文。密钥为
  ``sha256(_CW_KEY_SEED)``；明文 = 16 字节头（``CWSQ`` + 创建时间
  little-endian u64 + JSON 长度 little-endian u32）+ JSON。JSON 含
  ``format_version`` / ``metadata`` / ``auth_data`` / ``lua_script`` /
  ``extensions``。``expires_timestamp = created_timestamp + 1800`` 只是
  分享时效声明，过期仍允许解析（由上层提示警告，不阻止应用）。

票据字节映射（与 SLSsteam ``<slsDir>/cache/`` 一致）：
* AppTicket = Steam 原始所有权票据（GetAppOwnershipTicketExtendedData；
  内嵌 AppID 与 SteamID 的偏移随版本变化，按 FlSteamLua 的优先级定位）
* ETicket = 序列化后的 ``EncryptedAppTicket`` protobuf
  （SLS ``encryptedTicket_<appid>.yaml`` version 2 直接 ParseFromString）
"""

import hashlib
import json
import os
import re
import struct
import time

from . import _aes_native

__all__ = [
    "MAX_TICKET_FILE_BYTES",
    "CW_VALIDITY_SECONDS",
    "TicketFormatError",
    "CwAuthorizationError",
    "TicketCryptoError",
    "AuthorizationTicket",
    "parse_ticket_text",
    "parse_cw_bytes",
    "parse_ticket_file",
    "parse_ticket_input",
    "export_ticket_text",
    "encode_cw",
    "ticket_summary",
    "validate_ticket_parts",
    "parse_encrypted_app_ticket",
]

MAX_TICKET_FILE_BYTES = 2 * 1024 * 1024
CW_VALIDITY_SECONDS = 30 * 60
_MAX_UNIX_SECONDS = 253402300799
_CW_MAGIC = b"CWSQ"
_CW_FORMAT_VERSION = "3.0"
_CW_KEY_SEED = (
    b"af0a3329787c9e6a6f3a1b69f841fd09a67cdfcade8b182d67a4442357815f60")

_HEADER_RE = re.compile(
    r"^\s*(?:Extracted by|由)\s*FlSteamLua[^\r\n]*(?:\r?\n|$)",
    re.IGNORECASE)
_APPID_LINE_RE = re.compile(r"^appid\s*:\s*(\d+)\s*$", re.IGNORECASE)
_TICKET_LINE_RE = re.compile(
    r"^(appticket|eticket)\s*\(\s*(\d+)\s*bytes\s*\)\s*:\s*([0-9a-f]+)\s*$",
    re.IGNORECASE)
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_DIGITS_RE = re.compile(r"^\d+$")


class TicketFormatError(ValueError):
    """授权文件格式或票据内容校验失败。"""


class CwAuthorizationError(TicketFormatError):
    """CW 授权文件专用失败（kind: decrypt / unsupported_version / invalid_file）。"""

    def __init__(self, kind, message=None):
        self.kind = kind
        default = {
            "decrypt": "无法解密 CW 授权文件（文件可能已损坏或使用了不兼容的加密格式）",
            "unsupported_version": "不支持此 CW 授权文件的版本",
            "invalid_file": "CW 授权文件格式无效（缺少或无法校验 AppID、SteamID 与票据数据）",
        }.get(kind, "CW 授权文件无效")
        super(CwAuthorizationError, self).__init__(message or default)


class TicketCryptoError(RuntimeError):
    """当前环境缺少 CW 加解密所需的 libcrypto。"""


class AuthorizationTicket(object):
    """已校验的 D 加密授权票据。"""

    __slots__ = ("app_id", "steam_id", "app_ticket", "e_ticket",
                 "source", "format_version", "created_at", "expires_at")

    def __init__(self, app_id, steam_id, app_ticket, e_ticket,
                 source="txt", format_version="",
                 created_at=0, expires_at=0):
        self.app_id = int(app_id)
        self.steam_id = int(steam_id)
        self.app_ticket = bytes(app_ticket)
        self.e_ticket = bytes(e_ticket)
        self.source = str(source or "txt")
        self.format_version = str(format_version or "")
        self.created_at = int(created_at or 0)
        self.expires_at = int(expires_at or 0)

    @property
    def format_label(self):
        if self.source == "cw":
            return "CW " + (self.format_version or _CW_FORMAT_VERSION)
        if self.source == "cache":
            return "本机缓存"
        return "TXT"

    @property
    def has_validity(self):
        return bool(self.expires_at)

    def is_expired(self, now=None):
        if not self.expires_at:
            return False
        now = int(time.time() if now is None else now)
        return now >= self.expires_at

    def remaining_seconds(self, now=None):
        if not self.expires_at:
            return 0
        now = int(time.time() if now is None else now)
        return max(0, self.expires_at - now)

    def __repr__(self):
        return ("AuthorizationTicket(app_id={}, steam_id={}, source={}, "
                "app_ticket={}B, e_ticket={}B)").format(
                    self.app_id, self.steam_id, self.source,
                    len(self.app_ticket), len(self.e_ticket))


# ---------------------------------------------------------------------------
# 基础校验
# ---------------------------------------------------------------------------
def _as_uint32(value, what="AppID"):
    if isinstance(value, bool) or not isinstance(value, int):
        raise TicketFormatError("{} 必须是整数".format(what))
    if value <= 0 or value > 0xFFFFFFFF:
        raise TicketFormatError("{} 超出 32 位正整数范围".format(what))
    return value


def _as_uint64(value, what="SteamID"):
    if isinstance(value, bool):
        raise TicketFormatError("{} 非法".format(what))
    if isinstance(value, str):
        if not _DIGITS_RE.match(value.strip()):
            raise TicketFormatError("{} 非法".format(what))
        value = int(value.strip())
    if not isinstance(value, int) or value <= 0 or value > 0xFFFFFFFFFFFFFFFF:
        raise TicketFormatError("{} 超出 64 位正整数范围".format(what))
    return value


def _as_hex_bytes(value, what):
    if not isinstance(value, str) or not value or len(value) % 2:
        raise TicketFormatError("{} 不是合法的十六进制数据".format(what))
    if not _HEX_RE.match(value):
        raise TicketFormatError("{} 含非十六进制字符".format(what))
    return bytes.fromhex(value)


def locate_embedded_app_id(app_ticket, app_id):
    """按 FlSteamLua 的优先级定位 AppTicket 内嵌 AppID 的偏移，找不到返回 -1。"""
    data = bytes(app_ticket)
    n = len(data)
    app_id = int(app_id)
    if n >= 8:
        offset = struct.unpack_from("<I", data, 0)[0]
        declared_length = struct.unpack_from("<I", data, 4)[0]
        if (declared_length == 4 and offset <= n - 4
                and struct.unpack_from("<I", data, offset)[0] == app_id):
            return offset
    if n >= 20 and struct.unpack_from("<I", data, 16)[0] == app_id:
        return 16
    for offset in range(0, n - 3):
        if offset != 16 and struct.unpack_from("<I", data, offset)[0] == app_id:
            return offset
    return -1


def embedded_steam_id(app_ticket):
    """AppTicket 偏移 8 起的 8 字节 little-endian SteamID64。"""
    data = bytes(app_ticket)
    if len(data) < 16:
        raise TicketFormatError("AppTicket 长度不足，无法读取 SteamID")
    return struct.unpack_from("<Q", data, 8)[0]


def _read_varint(data, pos):
    value = 0
    shift = 0
    n = len(data)
    while True:
        if pos >= n:
            raise TicketFormatError("ETicket protobuf 数据被截断")
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return value, pos
        shift += 7
        if shift > 70:
            raise TicketFormatError("ETicket protobuf 变长整数过长")


def parse_encrypted_app_ticket(e_ticket):
    """解析序列化 EncryptedAppTicket protobuf，返回摘要；非法时抛错。

    只做结构解析（不验证密码学签名），确保 SLSsteam 的
    ``EncryptedAppTicket::ParseFromString`` 能接住这份数据。
    """
    data = bytes(e_ticket or b"")
    if not data:
        raise TicketFormatError("ETicket 为空")
    if len(data) > MAX_TICKET_FILE_BYTES:
        raise TicketFormatError("ETicket 数据过大")
    fields = {}
    pos = 0
    n = len(data)
    while pos < n:
        key, pos = _read_varint(data, pos)
        field_no = key >> 3
        wire_type = key & 0x07
        if field_no <= 0:
            raise TicketFormatError("ETicket protobuf 字段编号非法")
        if wire_type == 0:
            value, pos = _read_varint(data, pos)
            fields[field_no] = value
        elif wire_type == 1:
            if pos + 8 > n:
                raise TicketFormatError("ETicket protobuf 数据被截断")
            fields[field_no] = data[pos:pos + 8]
            pos += 8
        elif wire_type == 2:
            length, pos = _read_varint(data, pos)
            if pos + length > n:
                raise TicketFormatError("ETicket protobuf 数据被截断")
            fields[field_no] = data[pos:pos + length]
            pos += length
        elif wire_type == 5:
            if pos + 4 > n:
                raise TicketFormatError("ETicket protobuf 数据被截断")
            fields[field_no] = data[pos:pos + 4]
            pos += 4
        else:
            raise TicketFormatError("ETicket protobuf 含不支持的 wire type")
    encrypted = fields.get(5)
    if not isinstance(encrypted, (bytes, bytearray)) or not encrypted:
        raise TicketFormatError("ETicket 缺少 encrypted_ticket 载荷（字段 5）")

    def _uint(name):
        val = fields.get(name)
        return val if isinstance(val, int) else 0

    return {
        "ticketVersionNo": _uint(1),
        "crc": _uint(2),
        "encryptedUserDataBytes": _uint(3),
        "appOwnershipTicketBytes": _uint(4),
        "encryptedTicketBytes": len(encrypted),
    }


def validate_ticket_parts(app_id, app_ticket, e_ticket, steam_id=None,
                          source="txt", format_version="",
                          created_at=0, expires_at=0):
    """校验并构造 AuthorizationTicket（供 TXT 解析 / CW 解析 / 缓存导出共用）。"""
    app_id = _as_uint32(app_id, "AppID")
    app_bytes = bytes(app_ticket or b"")
    e_bytes = bytes(e_ticket or b"")
    if len(app_bytes) < 20:
        raise TicketFormatError("AppTicket 载荷过短（少于 20 字节）")
    if not e_bytes:
        raise TicketFormatError("ETicket 载荷为空")
    if locate_embedded_app_id(app_bytes, app_id) < 0:
        raise TicketFormatError("AppTicket 内未找到声明的 AppID {}".format(app_id))
    owner = embedded_steam_id(app_bytes)
    if owner == 0:
        raise TicketFormatError("AppTicket 内未包含有效 SteamID")
    if steam_id is not None:
        expected = _as_uint64(steam_id, "metadata.steam_id")
        if owner != expected:
            raise TicketFormatError(
                "AppTicket 内嵌 SteamID 与声明的 SteamID 不一致")
    parse_encrypted_app_ticket(e_bytes)
    created = int(created_at or 0)
    expires = int(expires_at or 0)
    if created and (created <= 0 or created > _MAX_UNIX_SECONDS):
        raise TicketFormatError("授权创建时间非法")
    if expires and (expires <= 0 or expires > _MAX_UNIX_SECONDS):
        raise TicketFormatError("授权过期时间非法")
    if expires and expires < created:
        raise TicketFormatError("授权过期时间早于创建时间")
    return AuthorizationTicket(
        app_id=app_id, steam_id=owner, app_ticket=app_bytes, e_ticket=e_bytes,
        source=source, format_version=format_version,
        created_at=created, expires_at=expires)


# ---------------------------------------------------------------------------
# TXT
# ---------------------------------------------------------------------------
def parse_ticket_text(text):
    """解析 FlSteamLua TXT 授权文本。"""
    if not isinstance(text, str):
        raise TicketFormatError("TXT 授权内容必须是文本")
    if len(text.encode("utf-8")) > MAX_TICKET_FILE_BYTES:
        raise TicketFormatError("授权文件超过 2 MiB")
    normalized = text.replace("\ufeff", "", 1) if text.startswith("\ufeff") else text
    normalized = _HEADER_RE.sub("", normalized, count=1)
    app_id = None
    app_ticket = None
    e_ticket = None
    for raw in normalized.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        m = _APPID_LINE_RE.match(line)
        if m:
            if app_id is not None:
                raise TicketFormatError("TXT 授权文件出现重复 AppID")
            app_id = _as_uint32(int(m.group(1)), "AppID")
            continue
        m = _TICKET_LINE_RE.match(line)
        if not m:
            raise TicketFormatError("TXT 授权文件含无法识别的行")
        name = m.group(1).lower()
        declared = int(m.group(2))
        hex_value = m.group(3)
        if len(hex_value) % 2:
            raise TicketFormatError("票据十六进制长度必须为偶数")
        data = bytes.fromhex(hex_value)
        if len(data) != declared:
            raise TicketFormatError("票据字节数与声明不一致")
        if name == "appticket":
            if app_ticket is not None:
                raise TicketFormatError("TXT 授权文件出现重复 AppTicket")
            app_ticket = data
        else:
            if e_ticket is not None:
                raise TicketFormatError("TXT 授权文件出现重复 ETicket")
            e_ticket = data
    if app_id is None or app_ticket is None or e_ticket is None:
        raise TicketFormatError("TXT 授权文件缺少 AppID、AppTicket 或 ETicket")
    return validate_ticket_parts(app_id, app_ticket, e_ticket, source="txt")


def export_ticket_text(ticket):
    """导出 FlSteamLua TXT 文本（无有效期字段）。"""
    return "appid: {}\nappticket ({} bytes): {}\neticket ({} bytes): {}\n".format(
        ticket.app_id, len(ticket.app_ticket), ticket.app_ticket.hex(),
        len(ticket.e_ticket), ticket.e_ticket.hex())


# ---------------------------------------------------------------------------
# CW 3.0
# ---------------------------------------------------------------------------
def _cw_key():
    return hashlib.sha256(_CW_KEY_SEED).digest()


def _cw_seconds(value, what):
    if isinstance(value, bool) or not isinstance(value, int):
        raise CwAuthorizationError("invalid_file", "{} 非法".format(what))
    if value <= 0 or value > _MAX_UNIX_SECONDS:
        raise CwAuthorizationError("invalid_file", "{} 超出有效范围".format(what))
    return value


def _cw_big_int(value, what):
    if isinstance(value, bool):
        raise CwAuthorizationError("invalid_file", "{} 非法".format(what))
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        if not _DIGITS_RE.match(value.strip()):
            raise CwAuthorizationError("invalid_file", "{} 非法".format(what))
        parsed = int(value.strip())
    else:
        raise CwAuthorizationError("invalid_file", "{} 非法".format(what))
    if parsed <= 0 or parsed > 0xFFFFFFFFFFFFFFFF:
        raise CwAuthorizationError("invalid_file", "{} 超出范围".format(what))
    return parsed


def parse_cw_bytes(raw):
    """解析并解密 CW 3.0 授权文件字节。"""
    raw = bytes(raw or b"")
    if len(raw) > MAX_TICKET_FILE_BYTES:
        raise CwAuthorizationError("invalid_file", "CW 授权文件超过 2 MiB")
    if len(raw) < 48 or (len(raw) - 16) % 16 != 0:
        raise CwAuthorizationError("invalid_file")
    iv = raw[:16]
    ciphertext = raw[16:]
    try:
        clear = _aes_native.decrypt_cbc(_cw_key(), iv, ciphertext)
    except RuntimeError:
        raise TicketCryptoError("CW 授权需要 libcrypto（OpenSSL）支持，当前设备不可用")
    except Exception:
        raise CwAuthorizationError("decrypt")
    if len(clear) < 16 or clear[:4] != _CW_MAGIC:
        raise CwAuthorizationError("decrypt")
    header_created = struct.unpack_from("<Q", clear, 4)[0]
    json_length = struct.unpack_from("<I", clear, 12)[0]
    if json_length != len(clear) - 16:
        raise CwAuthorizationError("invalid_file")
    try:
        obj = json.loads(clear[16:].decode("utf-8"))
    except Exception:
        raise CwAuthorizationError("invalid_file")
    if not isinstance(obj, dict):
        raise CwAuthorizationError("invalid_file")
    if obj.get("format_version") != _CW_FORMAT_VERSION:
        raise CwAuthorizationError("unsupported_version")
    metadata = obj.get("metadata")
    auth_data = obj.get("auth_data")
    if not isinstance(metadata, dict) or not isinstance(auth_data, dict):
        raise CwAuthorizationError("invalid_file")
    app_id = metadata.get("appid")
    if isinstance(app_id, bool) or not isinstance(app_id, int):
        raise CwAuthorizationError("invalid_file")
    if app_id <= 0 or app_id > 0xFFFFFFFF:
        raise CwAuthorizationError("invalid_file")
    steam_id = _cw_big_int(metadata.get("steam_id"), "metadata.steam_id")
    created = _cw_seconds(metadata.get("created_timestamp"),
                          "metadata.created_timestamp")
    expires = _cw_seconds(metadata.get("expires_timestamp"),
                          "metadata.expires_timestamp")
    if created != header_created or expires < created:
        raise CwAuthorizationError("invalid_file")
    try:
        app_ticket = _as_hex_bytes(auth_data.get("app_ticket"), "auth_data.app_ticket")
        e_ticket = _as_hex_bytes(auth_data.get("encrypted_ticket"),
                                 "auth_data.encrypted_ticket")
    except TicketFormatError:
        raise CwAuthorizationError("invalid_file")
    sizes = auth_data.get("ticket_sizes")
    if not isinstance(sizes, dict):
        raise CwAuthorizationError("invalid_file")
    if sizes.get("app_ticket") != len(app_ticket) or \
            sizes.get("encrypted_ticket") != len(e_ticket):
        raise CwAuthorizationError("invalid_file")
    try:
        return validate_ticket_parts(
            app_id, app_ticket, e_ticket, steam_id=steam_id, source="cw",
            format_version=_CW_FORMAT_VERSION,
            created_at=created, expires_at=expires)
    except TicketFormatError:
        raise CwAuthorizationError("invalid_file")


def encode_cw(ticket, created_at=None, iv=None):
    """生成 CW 3.0 文件字节；声明有效期固定为 created + 30 分钟。"""
    created = int(time.time() if created_at is None else created_at)
    if created <= 0 or created > _MAX_UNIX_SECONDS:
        raise TicketFormatError("CW 创建时间非法")
    expires = created + CW_VALIDITY_SECONDS
    if expires > _MAX_UNIX_SECONDS:
        raise TicketFormatError("CW 过期时间超出范围")
    payload = {
        "format_version": _CW_FORMAT_VERSION,
        "metadata": {
            "appid": int(ticket.app_id),
            "steam_id": int(ticket.steam_id),
            "created_timestamp": created,
            "expires_timestamp": expires,
        },
        "auth_data": {
            "app_ticket": ticket.app_ticket.hex(),
            "encrypted_ticket": ticket.e_ticket.hex(),
            "ticket_sizes": {
                "app_ticket": len(ticket.app_ticket),
                "encrypted_ticket": len(ticket.e_ticket),
            },
        },
        "lua_script": {"enabled": False, "content": ""},
        "extensions": {},
    }
    json_bytes = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    header = (_CW_MAGIC + struct.pack("<Q", created)
              + struct.pack("<I", len(json_bytes)))
    clear = header + json_bytes
    file_iv = bytes(iv) if iv is not None else os.urandom(16)
    if len(file_iv) != 16:
        raise ValueError("CW IV 必须是 16 字节")
    try:
        encrypted = _aes_native.encrypt_cbc(_cw_key(), file_iv, clear)
    except RuntimeError:
        raise TicketCryptoError("CW 授权需要 libcrypto（OpenSSL）支持，当前设备不可用")
    return file_iv + encrypted


# ---------------------------------------------------------------------------
# 文件入口与非敏感摘要
# ---------------------------------------------------------------------------
def parse_ticket_file(path):
    """读取并解析 .txt / .cw 授权文件。"""
    path = str(path or "")
    if not path:
        raise TicketFormatError("缺少授权文件路径")
    ext = os.path.splitext(path)[1].lower()
    if ext not in (".txt", ".cw"):
        raise TicketFormatError("仅支持 .txt 或 .cw 授权文件")
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        raise TicketFormatError("无法读取授权文件：{}".format(exc))
    if size > MAX_TICKET_FILE_BYTES:
        raise TicketFormatError("授权文件超过 2 MiB")
    if not os.path.isfile(path):
        raise TicketFormatError("授权路径不是文件")
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_TICKET_FILE_BYTES + 1)
    except OSError as exc:
        raise TicketFormatError("无法读取授权文件：{}".format(exc))
    if len(raw) > MAX_TICKET_FILE_BYTES:
        raise TicketFormatError("授权文件超过 2 MiB")
    if ext == ".cw":
        return parse_cw_bytes(raw)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise TicketFormatError("TXT 授权文件不是有效的 UTF-8 文本")
    return parse_ticket_text(text)


def parse_ticket_input(text="", path=""):
    """按「文本优先，其次路径」解析授权输入。"""
    if str(text or "").strip():
        return parse_ticket_text(str(text))
    path = str(path or "").strip()
    if not path:
        raise TicketFormatError("请提供授权文件路径或粘贴授权内容")
    return parse_ticket_file(path)


def ticket_summary(ticket, now=None):
    """给前端/RPC 的非敏感摘要（不含票据字节，仅长度与时间/归属信息）。"""
    now = int(time.time() if now is None else now)
    info = parse_encrypted_app_ticket(ticket.e_ticket)
    return {
        "appId": str(ticket.app_id),
        "steamId": str(ticket.steam_id),
        "source": ticket.source,
        "format": ticket.format_label,
        "formatVersion": ticket.format_version,
        "appTicketBytes": len(ticket.app_ticket),
        "eTicketBytes": len(ticket.e_ticket),
        "eTicketVersion": info.get("ticketVersionNo", 0),
        "encryptedPayloadBytes": info.get("encryptedTicketBytes", 0),
        "createdAt": int(ticket.created_at or 0),
        "expiresAt": int(ticket.expires_at or 0),
        "hasValidity": bool(ticket.expires_at),
        "expired": bool(ticket.is_expired(now)),
        "remainingSeconds": int(ticket.remaining_seconds(now)),
    }
