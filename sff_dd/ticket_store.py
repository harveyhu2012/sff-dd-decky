# -*- coding: utf-8 -*-
"""SLSsteam 票据缓存读写、备份/恢复、自动快照与使用记录（纯标准库）。

缓存位置（SLSsteam 自己的约定，见 sls-upstream/src/feats/ticket.cpp）::

    <slsDir>/cache/ticket_<appid>.yaml
        steamId: <SteamID64>
        ticket: <base64 原始 AppTicket>

    <slsDir>/cache/encryptedTicket_<appid>.yaml
        steamId: <SteamID64>
        encryptedTicket: <base64 序列化 EncryptedAppTicket>
        version: 2

插件自己的运行数据放在 ``base_dir``（由 main.py 传入插件 runtime 下的
``tickets/``）：

    backups/<appid>/<ns>.json     每次改动前的原始缓存文件（0600）
    snapshots/<appid>.json        自动捕获到的完整票据对（最新一份）
    records.json                  使用记录（最多 100 条）
    state.json                    自动恢复开关 + 手动清除抑制标记

所有写操作串行（模块级可重入锁），先备份再原子写、回读校验，任何一步
失败整组回滚。票据内容不进日志；RPC 层只消费 :func:`read_cache_state`
等公开摘要，里面不含原始票据字节。
"""

import base64
import binascii
import hashlib
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path

from . import ticket_auth

__all__ = [
    "TicketStoreError",
    "cache_dir",
    "ticket_path",
    "encrypted_ticket_path",
    "cache_appids",
    "read_cache_state",
    "build_export_ticket",
    "export_ticket_bytes",
    "write_export_file",
    "apply_ticket",
    "clear_ticket",
    "restore_backup",
    "list_backups",
    "load_snapshot_meta",
    "capture_snapshot",
    "auto_capture",
    "auto_capture_app",
    "auto_restore",
    "load_state",
    "set_auto_restore",
    "load_records",
    "scan_ticket_files",
]

_LOCK = threading.RLock()
_BACKUP_VERSION = 1
_MAX_RECORDS = 100
_MAX_FILE_BYTES = 2 * 1024 * 1024
_MAX_RAW_BACKUP_BYTES = 4 * 1024 * 1024
_CACHE_FILE_RE = re.compile(r"^(?:ticket|encryptedTicket)_(\d+)\.yaml$")
_APPID_RE = re.compile(r"^\d+$")
_B64_RE = re.compile(r"^[A-Za-z0-9+/=]+$")
_FILE_SLOTS = (("ticket", "ticket"), ("encryptedTicket", "encryptedTicket"))


class TicketStoreError(RuntimeError):
    """票据缓存/备份操作失败；``code`` 供 RPC 映射用户提示。"""

    def __init__(self, message, code="store_error"):
        super(TicketStoreError, self).__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 路径、原子写与 JSON 小工具
# ---------------------------------------------------------------------------
def _norm_appid(appid):
    text = str(appid if appid is not None else "").strip()
    if not _APPID_RE.match(text):
        raise TicketStoreError("AppID 必须是正整数", "invalid_app_id")
    value = int(text)
    if value <= 0 or value > 0xFFFFFFFF:
        raise TicketStoreError("AppID 超出 32 位正整数范围", "invalid_app_id")
    return str(value)


def _norm_steamid(value, what="SteamID"):
    if isinstance(value, bool):
        raise TicketStoreError("{} 非法".format(what), "invalid_steam_id")
    text = str(value if value is not None else "").strip()
    if not _APPID_RE.match(text):
        raise TicketStoreError("{} 非法".format(what), "invalid_steam_id")
    number = int(text)
    if number <= 0 or number > 0xFFFFFFFFFFFFFFFF:
        raise TicketStoreError("{} 超出 64 位正整数范围".format(what),
                               "invalid_steam_id")
    return str(number)


def _ensure_dir(path, private=True):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    if private:
        try:
            os.chmod(str(path), 0o700)
        except OSError:
            pass


def _atomic_write_bytes(path, data, mode=0o600):
    path = Path(path)
    _ensure_dir(path.parent, private=path.parent.name != "cache")
    fd, tmp = tempfile.mkstemp(
        dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(bytes(data))
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _atomic_write_json(path, obj, mode=0o600):
    text = json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=False)
    _atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def _read_json(path):
    with open(str(path), "r", encoding="utf-8") as f:
        return json.load(f)


def _unlink_if_exists(path):
    try:
        os.unlink(str(path))
    except FileNotFoundError:
        return False
    return True


def cache_dir(sls_dir):
    return Path(sls_dir) / "cache"


def ticket_path(sls_dir, appid):
    return cache_dir(sls_dir) / "ticket_{}.yaml".format(_norm_appid(appid))


def encrypted_ticket_path(sls_dir, appid):
    return cache_dir(sls_dir) / "encryptedTicket_{}.yaml".format(
        _norm_appid(appid))


def cache_appids(sls_dir):
    """扫描缓存目录里出现过票据文件（任意一半）的 AppID 列表。"""
    directory = cache_dir(sls_dir)
    if not directory.is_dir():
        return []
    found = set()
    try:
        names = os.listdir(str(directory))
    except OSError:
        return []
    for name in names:
        m = _CACHE_FILE_RE.match(name)
        if m:
            found.add(m.group(1))
    return sorted(found, key=lambda s: (len(s), s))


# ---------------------------------------------------------------------------
# 最小 YAML 读取（只支持 SLS 写出的顶层 ``key: value``）
# ---------------------------------------------------------------------------
def _parse_yaml_scalar(raw):
    s = str(raw or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        if s[0] == '"':
            try:
                parsed = json.loads(s)
                if isinstance(parsed, str):
                    return parsed
            except Exception:
                pass
            return s[1:-1]
        return s[1:-1].replace("''", "'")
    return s


def _parse_yaml_text(text):
    data = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line in ("---", "..."):
            continue
        if ":" not in line:
            raise ValueError("YAML 行缺少冒号")
        key, value = line.split(":", 1)
        key = key.strip()
        if not key or key.startswith("- "):
            raise ValueError("YAML 键非法")
        if key in data:
            raise ValueError("YAML 键重复：{}".format(key))
        data[key] = _parse_yaml_scalar(value)
    return data


def _decode_b64(value, what):
    text = "".join(str(value or "").split())
    if not text or not _B64_RE.match(text):
        raise ValueError("{} 不是合法的 base64".format(what))
    text += "=" * (-len(text) % 4)
    try:
        return base64.b64decode(text.encode("ascii"), validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("{} 不是合法的 base64".format(what))


def _encode_b64(data):
    return base64.b64encode(bytes(data)).decode("ascii")


# ---------------------------------------------------------------------------
# 缓存文件检查
# ---------------------------------------------------------------------------
def _empty_slot():
    return {
        "exists": False, "valid": False, "bytes": 0,
        "yamlSteamId": "", "ownerSteamId": "", "error": "",
        "_raw": None, "data": None,
    }


def _inspect_ticket_raw(raw, appid):
    slot = _empty_slot()
    slot["exists"] = True
    slot["bytes"] = len(raw)
    slot["_raw"] = raw
    if len(raw) > _MAX_FILE_BYTES:
        slot["error"] = "AppTicket 缓存文件超过 2 MiB"
        return slot
    try:
        text = raw.decode("utf-8")
        data = _parse_yaml_text(text)
    except Exception as exc:
        slot["error"] = "YAML 解析失败：{}".format(exc)
        return slot
    if not data.get("steamId") or not data.get("ticket"):
        slot["error"] = "缺少 steamId 或 ticket 字段"
        return slot
    try:
        yaml_id = _norm_steamid(data.get("steamId"), "缓存蒸汽 ID")
        ticket_bytes = _decode_b64(data.get("ticket"), "ticket")
    except (ValueError, TicketStoreError) as exc:
        slot["error"] = str(exc)
        return slot
    if len(ticket_bytes) < 20:
        slot["error"] = "AppTicket 载荷过短"
        return slot
    app_id_int = int(appid)
    if ticket_auth.locate_embedded_app_id(ticket_bytes, app_id_int) < 0:
        slot["error"] = "AppTicket 不包含 AppID {}".format(appid)
        return slot
    try:
        owner = ticket_auth.embedded_steam_id(ticket_bytes)
    except ticket_auth.TicketFormatError as exc:
        slot["error"] = str(exc)
        return slot
    if not owner:
        slot["error"] = "AppTicket 不含有效 SteamID"
        return slot
    slot.update({
        "valid": True, "yamlSteamId": yaml_id, "ownerSteamId": str(owner),
        "data": ticket_bytes,
    })
    return slot


def _inspect_encrypted_raw(raw, appid):
    slot = _empty_slot()
    slot["exists"] = True
    slot["bytes"] = len(raw)
    slot["_raw"] = raw
    if len(raw) > _MAX_FILE_BYTES:
        slot["error"] = "ETicket 缓存文件超过 2 MiB"
        return slot
    try:
        text = raw.decode("utf-8")
        data = _parse_yaml_text(text)
    except Exception as exc:
        slot["error"] = "YAML 解析失败：{}".format(exc)
        return slot
    if not data.get("steamId") or not data.get("encryptedTicket"):
        slot["error"] = "缺少 steamId 或 encryptedTicket 字段"
        return slot
    version_text = str(data.get("version") or "").strip()
    if version_text != "2":
        slot["error"] = "缓存票据 version 不是 2（SLSsteam 需要 version: 2）"
        return slot
    try:
        yaml_id = _norm_steamid(data.get("steamId"), "缓存蒸汽 ID")
        e_bytes = _decode_b64(data.get("encryptedTicket"), "encryptedTicket")
    except (ValueError, TicketStoreError) as exc:
        slot["error"] = str(exc)
        return slot
    if not e_bytes:
        slot["error"] = "ETicket 载荷为空"
        return slot
    try:
        ticket_auth.parse_encrypted_app_ticket(e_bytes)
    except ticket_auth.TicketFormatError as exc:
        slot["error"] = "ETicket 结构非法：{}".format(exc)
        return slot
    slot.update({"valid": True, "yamlSteamId": yaml_id, "data": e_bytes})
    return slot


def _read_slot_file(path, inspector, appid, raw_override=None):
    if raw_override is not None:
        return inspector(raw_override, appid)
    if path is None or not path.is_file():
        return _empty_slot()
    try:
        raw = path.read_bytes()
    except OSError as exc:
        slot = _empty_slot()
        slot["exists"] = True
        slot["error"] = "读取缓存失败：{}".format(exc)
        return slot
    return inspector(raw, appid)


def _public_slot(slot):
    return {
        "exists": bool(slot.get("exists")),
        "valid": bool(slot.get("valid")),
        "bytes": int(slot.get("bytes") or 0),
        "yamlSteamId": str(slot.get("yamlSteamId") or ""),
        "ownerSteamId": str(slot.get("ownerSteamId") or ""),
        "error": str(slot.get("error") or ""),
    }


def _read_state_internal(sls_dir, appid, ticket_raw=None, encrypted_raw=None):
    appid = _norm_appid(appid)
    tp = ticket_path(sls_dir, appid) if sls_dir is not None else None
    ep = (encrypted_ticket_path(sls_dir, appid)
          if sls_dir is not None else None)
    t_slot = _read_slot_file(tp, _inspect_ticket_raw, appid, ticket_raw)
    e_slot = _read_slot_file(ep, _inspect_encrypted_raw, appid, encrypted_raw)

    t_exists, e_exists = t_slot["exists"], e_slot["exists"]
    t_valid, e_valid = t_slot["valid"], e_slot["valid"]
    if not t_exists and not e_exists:
        status = "none"
    elif (t_exists and not t_valid) or (e_exists and not e_valid):
        status = "invalid"
    elif t_exists and e_exists:
        status = "full"
    else:
        status = "partial"
    full = bool(status == "full" and t_valid and e_valid)
    owner = t_slot["ownerSteamId"] if t_valid else ""
    yaml_id = ""
    if t_valid and t_slot["yamlSteamId"]:
        yaml_id = t_slot["yamlSteamId"]
    elif e_valid and e_slot["yamlSteamId"]:
        yaml_id = e_slot["yamlSteamId"]
    mismatch = bool(
        (t_valid and t_slot["yamlSteamId"]
         and t_slot["yamlSteamId"] != t_slot["ownerSteamId"])
        or (t_valid and e_valid
            and t_slot["yamlSteamId"] != e_slot["yamlSteamId"]))
    errors = []
    if t_exists and not t_valid and t_slot["error"]:
        errors.append("ticket: " + t_slot["error"])
    if e_exists and not e_valid and e_slot["error"]:
        errors.append("encryptedTicket: " + e_slot["error"])
    return {
        "appId": appid,
        "cacheDir": str(cache_dir(sls_dir)) if sls_dir is not None else "",
        "ticketPath": str(tp) if tp is not None else "",
        "encryptedPath": str(ep) if ep is not None else "",
        "status": status,
        "full": full,
        "ownerSteamId": owner,
        "yamlSteamId": yaml_id,
        "identityMismatch": mismatch,
        "error": "；".join(errors),
        "ticket": t_slot,
        "encryptedTicket": e_slot,
    }


def read_cache_state(sls_dir, appid):
    """返回不含票据字节的缓存状态摘要（RPC 用）。"""
    state = _read_state_internal(sls_dir, appid)
    out = {k: v for k, v in state.items()
           if k not in ("ticket", "encryptedTicket")}
    out["ticket"] = _public_slot(state["ticket"])
    out["encryptedTicket"] = _public_slot(state["encryptedTicket"])
    return out


def _yaml_ticket_text(steam_id, ticket_bytes):
    return "steamId: {}\nticket: {}\n".format(
        _norm_steamid(steam_id), _encode_b64(ticket_bytes))


def _yaml_encrypted_text(steam_id, e_ticket_bytes):
    return "steamId: {}\nencryptedTicket: {}\nversion: 2\n".format(
        _norm_steamid(steam_id), _encode_b64(e_ticket_bytes))


def build_export_ticket(sls_dir, appid):
    """从完整缓存构造可再次导出的 AuthorizationTicket；缓存不完整时抛错。"""
    appid = _norm_appid(appid)
    state = _read_state_internal(sls_dir, appid)
    if not state["full"]:
        if state["status"] == "none":
            msg = ("本机缓存中没有该游戏的票据：需要拥有该游戏的账号在 SLSsteam "
                   "下启动过一次，或先导入授权文件")
        elif state["status"] == "partial":
            missing = []
            if not state["ticket"]["valid"]:
                missing.append("AppTicket")
            if not state["encryptedTicket"]["valid"]:
                missing.append("ETicket")
            msg = "本机票据缓存不完整（缺少 {}）".format("、".join(missing))
        else:
            msg = "本机票据缓存无效：{}".format(state["error"] or "未知原因")
        raise TicketStoreError(msg, "ticket_cache_incomplete")
    try:
        return ticket_auth.validate_ticket_parts(
            int(appid), state["ticket"]["data"],
            state["encryptedTicket"]["data"], source="cache")
    except ticket_auth.TicketFormatError as exc:
        raise TicketStoreError("本机票据缓存校验失败：{}".format(exc),
                               "ticket_cache_invalid")


def export_ticket_bytes(ticket, fmt="txt", created_at=None):
    fmt = str(fmt or "").strip().lower()
    if fmt == "txt":
        return ticket_auth.export_ticket_text(ticket).encode("utf-8")
    if fmt == "cw":
        return ticket_auth.encode_cw(ticket, created_at=created_at)
    raise TicketStoreError("未知导出格式：{}（只支持 txt / cw）".format(fmt),
                           "bad_export_format")


def write_export_file(path, data):
    path = Path(os.path.expanduser(str(path or "").strip()))
    if not str(path):
        raise TicketStoreError("导出路径为空", "bad_export_path")
    if path.exists() and path.is_dir():
        raise TicketStoreError("导出路径是一个目录：{}".format(path),
                               "bad_export_path")
    try:
        _atomic_write_bytes(path, data, mode=0o600)
    except OSError as exc:
        raise TicketStoreError("导出文件写入失败：{}".format(exc),
                               "export_failed")
    return str(path)


# ---------------------------------------------------------------------------
# 状态、记录、备份文件
# ---------------------------------------------------------------------------
def _state_path(base_dir):
    return Path(base_dir) / "state.json"


def _default_state():
    return {"autoRestore": False, "suppressed": {}}


def load_state(base_dir):
    path = _state_path(base_dir)
    data = _default_state()
    if not path.is_file():
        return data
    try:
        raw = _read_json(path)
    except Exception:
        return data
    if not isinstance(raw, dict):
        return data
    if isinstance(raw.get("autoRestore"), bool):
        data["autoRestore"] = raw["autoRestore"]
    suppressed = raw.get("suppressed")
    if isinstance(suppressed, dict):
        for appid, info in suppressed.items():
            key = str(appid)
            if _APPID_RE.match(key):
                data["suppressed"][key] = info if isinstance(info, dict) else {}
    return data


def _save_state(base_dir, state):
    _ensure_dir(base_dir)
    _atomic_write_json(_state_path(base_dir), state)


def set_auto_restore(base_dir, enabled):
    with _LOCK:
        state = load_state(base_dir)
        state["autoRestore"] = bool(enabled)
        _save_state(base_dir, state)
        return state["autoRestore"]


def _records_path(base_dir):
    return Path(base_dir) / "records.json"


def load_records(base_dir):
    path = _records_path(base_dir)
    if not path.is_file():
        return []
    try:
        raw = _read_json(path)
    except Exception:
        return []
    if not isinstance(raw, dict) or not isinstance(raw.get("records"), list):
        return []
    return [r for r in raw["records"] if isinstance(r, dict)][:_MAX_RECORDS]


def _append_record(base_dir, record):
    records = load_records(base_dir)
    records.insert(0, record)
    records = records[:_MAX_RECORDS]
    _ensure_dir(base_dir)
    _atomic_write_json(_records_path(base_dir),
                       {"version": 1, "records": records})


def _now():
    return int(time.time())


def _record_for_ticket(ticket, operation, source, identity_mode, game_name,
                       now=None):
    now = int(time.time() if now is None else now)
    info = {}
    try:
        info = ticket_auth.parse_encrypted_app_ticket(ticket.e_ticket)
    except Exception:
        info = {}
    expired = bool(ticket.expires_at and now >= ticket.expires_at)
    return {
        "appId": str(ticket.app_id),
        "gameName": str(game_name or ""),
        "steamId": str(ticket.steam_id),
        "ownerSteamId": str(ticket.steam_id),
        "source": str(source or ticket.source),
        "formatVersion": str(ticket.format_version or ""),
        "formatLabel": ticket.format_label,
        "operation": str(operation),
        "identityMode": str(identity_mode or ""),
        "appliedAt": now,
        "createdAt": int(ticket.created_at or 0),
        "expiresAt": int(ticket.expires_at or 0),
        "expiredAtApply": expired,
        "appTicketBytes": len(ticket.app_ticket),
        "eTicketBytes": len(ticket.e_ticket),
        "eTicketVersion": int(info.get("ticketVersionNo") or 0),
    }


def _capture_files(sls_dir, appid):
    """抓取缓存文件的原始字节（不管是否合法），用于备份/回滚。"""
    result = {}
    tp = ticket_path(sls_dir, appid)
    ep = encrypted_ticket_path(sls_dir, appid)
    for key, path in (("ticket", tp), ("encryptedTicket", ep)):
        if path.is_file():
            try:
                raw = path.read_bytes()
            except OSError as exc:
                raise TicketStoreError("读取现有缓存失败：{}".format(exc),
                                       "backup_failed")
            if len(raw) > _MAX_RAW_BACKUP_BYTES:
                raise TicketStoreError("现有缓存文件过大，拒绝备份",
                                       "backup_failed")
            result[key] = {"exists": True, "content": _encode_b64(raw)}
        else:
            result[key] = {"exists": False, "content": ""}
    return result


def _files_from_json(files, where="备份文件"):
    if not isinstance(files, dict):
        raise TicketStoreError("{}缺少 files".format(where), "invalid_backup")
    out = {}
    for key, _ in _FILE_SLOTS:
        entry = files.get(key)
        if not isinstance(entry, dict) or not isinstance(entry.get("exists"), bool):
            raise TicketStoreError("{}的 {} 条目非法".format(where, key),
                                   "invalid_backup")
        if entry["exists"]:
            content = entry.get("content")
            if not isinstance(content, str) or not content:
                raise TicketStoreError("{}的 {} 内容缺失".format(where, key),
                                       "invalid_backup")
            try:
                raw = base64.b64decode(content.encode("ascii"), validate=True)
            except Exception:
                raise TicketStoreError("{}的 {} base64 非法".format(where, key),
                                       "invalid_backup")
            if len(raw) > _MAX_RAW_BACKUP_BYTES:
                raise TicketStoreError("{}的 {} 内容过大".format(where, key),
                                       "invalid_backup")
            out[key] = raw
        else:
            out[key] = None
    return out


def _make_backup(base_dir, appid, files, operation, meta=None):
    appid = _norm_appid(appid)
    backup_root = Path(base_dir) / "backups" / appid
    _ensure_dir(backup_root)
    now = _now()
    while True:
        ns = time.time_ns()
        filename = "{}.json".format(ns)
        path = backup_root / filename
        if not path.exists():
            break
    payload = {
        "version": _BACKUP_VERSION,
        "kind": "backup",
        "appId": appid,
        "operation": str(operation or ""),
        "createdAt": now,
        "files": files,
    }
    if isinstance(meta, dict):
        for key in ("ownerSteamId", "steamId", "gameName", "source"):
            payload[key] = str(meta.get(key) or "")
    try:
        _atomic_write_json(path, payload)
    except OSError as exc:
        raise TicketStoreError("写入备份失败：{}".format(exc), "backup_failed")
    return "backups/{}/{}".format(appid, filename)


def _resolve_backup_path(base_dir, backup_id):
    text = str(backup_id or "").strip().replace("\\", "/")
    if not text or text.startswith("/") or ".." in text.split("/"):
        raise TicketStoreError("备份标识非法", "invalid_backup")
    if not (text.startswith("backups/") or text.startswith("snapshots/")):
        raise TicketStoreError("备份标识非法", "invalid_backup")
    if not text.endswith(".json"):
        raise TicketStoreError("备份标识非法", "invalid_backup")
    root = Path(base_dir).resolve()
    path = (root / text).resolve()
    try:
        common = os.path.commonpath([str(root), str(path)])
    except ValueError:
        raise TicketStoreError("备份标识非法", "invalid_backup")
    if common != str(root) or path == root:
        raise TicketStoreError("备份标识非法", "invalid_backup")
    return path


def _replace_cache_files(sls_dir, appid, desired_raw):
    """把缓存写成 desired_raw（dict: key -> bytes or None），不负责回滚。"""
    tp = ticket_path(sls_dir, appid)
    ep = encrypted_ticket_path(sls_dir, appid)
    for key, path in (("ticket", tp), ("encryptedTicket", ep)):
        raw = desired_raw.get(key)
        if raw is None:
            _unlink_if_exists(path)
        else:
            _atomic_write_bytes(path, raw, mode=0o600)


def _rollback_files(sls_dir, appid, backup_files):
    """用备份 files 恢复缓存原状；失败返回 False。"""
    try:
        tp = ticket_path(sls_dir, appid)
        ep = encrypted_ticket_path(sls_dir, appid)
        for key, path in (("ticket", tp), ("encryptedTicket", ep)):
            entry = backup_files.get(key) or {}
            if entry.get("exists"):
                raw = base64.b64decode(
                    str(entry.get("content") or "").encode("ascii"),
                    validate=True)
                _atomic_write_bytes(path, raw, mode=0o600)
            else:
                _unlink_if_exists(path)
        return True
    except Exception:
        return False


def _capture_raw_pair(sls_dir, appid):
    """返回当前两文件的原始字节字典（不存在为 None），不解析。"""
    out = {}
    for key, path in (("ticket", ticket_path(sls_dir, appid)),
                      ("encryptedTicket", encrypted_ticket_path(sls_dir, appid))):
        if path.is_file():
            try:
                out[key] = path.read_bytes()
            except OSError:
                out[key] = b""
        else:
            out[key] = None
    return out


# ---------------------------------------------------------------------------
# 应用 / 清除 / 恢复
# ---------------------------------------------------------------------------
def apply_ticket(ticket, sls_dir, base_dir, identity="ticket",
                 current_steam_id=None, game_name=""):
    """把授权票据写入 SLS 缓存。返回公开结果摘要（不含票据明文）。"""
    if not isinstance(ticket, ticket_auth.AuthorizationTicket):
        raise TicketStoreError("授权票据对象非法", "invalid_ticket")
    appid = _norm_appid(ticket.app_id)
    identity = str(identity or "ticket").strip().lower()
    if identity not in ("ticket", "preserve", "current"):
        raise TicketStoreError("未知身份选择：{}".format(identity),
                               "invalid_identity")
    with _LOCK:
        state = _read_state_internal(sls_dir, appid)
        owner_id = int(ticket.steam_id)
        if identity == "ticket":
            yaml_id = owner_id
        elif identity == "preserve":
            existing = 0
            for slot in (state["ticket"], state["encryptedTicket"]):
                if slot["valid"] and slot["yamlSteamId"]:
                    existing = int(slot["yamlSteamId"])
                    break
            yaml_id = existing or owner_id
        else:
            if not current_steam_id:
                raise TicketStoreError(
                    "当前未识别到已登录的 Steam 账号，无法使用「当前登录账号」身份",
                    "no_current_account")
            yaml_id = int(_norm_steamid(current_steam_id, "当前 SteamID"))
        ticket_yaml = _yaml_ticket_text(yaml_id, ticket.app_ticket).encode("utf-8")
        encrypted_yaml = _yaml_encrypted_text(
            yaml_id, ticket.e_ticket).encode("utf-8")

        before_files = _capture_files(sls_dir, appid)
        backup_id = _make_backup(
            base_dir, appid, before_files, "apply",
            {"ownerSteamId": str(owner_id), "steamId": str(yaml_id),
             "gameName": game_name, "source": ticket.source})
        try:
            _atomic_write_bytes(ticket_path(sls_dir, appid), ticket_yaml)
            _atomic_write_bytes(encrypted_ticket_path(sls_dir, appid),
                                encrypted_yaml)
            verify_state = _read_state_internal(sls_dir, appid)
            if not verify_state["full"]:
                raise TicketStoreError(
                    "写入后回读校验失败：{}".format(
                        verify_state["error"] or verify_state["status"]))
            if (verify_state["ticket"]["_raw"] != ticket_yaml
                    or verify_state["encryptedTicket"]["_raw"] != encrypted_yaml):
                raise TicketStoreError("写入后缓存内容与期望不一致")
            if (verify_state["ticket"]["yamlSteamId"] != str(yaml_id)
                    or verify_state["encryptedTicket"]["yamlSteamId"] != str(yaml_id)):
                raise TicketStoreError("写入后身份字段校验失败")
        except Exception as exc:
            if not _rollback_files(sls_dir, appid, before_files):
                raise TicketStoreError(
                    "写入授权失败且回滚不完整：{}".format(exc),
                    "rollback_failed")
            raise TicketStoreError(
                "写入授权失败（已回滚到修改前状态）：{}".format(exc),
                "write_failed")

        warnings = []
        try:
            state_data = load_state(base_dir)
            if state_data["suppressed"].pop(appid, None) is not None:
                _save_state(base_dir, state_data)
        except Exception as exc:
            warnings.append("清除自动恢复抑制标记失败：{}".format(exc))
        try:
            _append_record(base_dir, _record_for_ticket(
                ticket, "apply", ticket.source, identity, game_name))
        except Exception as exc:
            warnings.append("使用记录写入失败：{}".format(exc))
        return {
            "appId": appid,
            "ownerSteamId": str(owner_id),
            "yamlSteamId": str(yaml_id),
            "identityMismatch": int(yaml_id) != int(owner_id),
            "identityMode": identity,
            "backupId": backup_id,
            "appTicketBytes": len(ticket.app_ticket),
            "eTicketBytes": len(ticket.e_ticket),
            "warnings": warnings,
        }


def clear_ticket(sls_dir, base_dir, appid, game_name=""):
    """删除缓存并标记「手动清除」，阻止自动恢复把它带回。"""
    appid = _norm_appid(appid)
    with _LOCK:
        state = _read_state_internal(sls_dir, appid)
        before_files = _capture_files(sls_dir, appid)
        had_files = bool(before_files["ticket"]["exists"]
                         or before_files["encryptedTicket"]["exists"])
        backup_id = ""
        if had_files:
            backup_id = _make_backup(
                base_dir, appid, before_files, "clear",
                {"ownerSteamId": state.get("ownerSteamId") or "",
                 "steamId": state.get("yamlSteamId") or "",
                 "gameName": game_name, "source": "cache"})
        try:
            _replace_cache_files(sls_dir, appid, {
                "ticket": None, "encryptedTicket": None})
            after = _read_state_internal(sls_dir, appid)
            if after["ticket"]["exists"] or after["encryptedTicket"]["exists"]:
                raise TicketStoreError("删除后缓存文件仍然存在")
        except Exception as exc:
            if not _rollback_files(sls_dir, appid, before_files):
                raise TicketStoreError(
                    "清除授权失败且回滚不完整：{}".format(exc),
                    "rollback_failed")
            raise TicketStoreError(
                "清除授权失败（已回滚）：{}".format(exc), "clear_failed")

        warnings = []
        try:
            state_data = load_state(base_dir)
            state_data["suppressed"][appid] = {
                "at": _now(), "reason": "clear"}
            _save_state(base_dir, state_data)
        except Exception as exc:
            warnings.append("保存自动恢复抑制标记失败：{}".format(exc))
        try:
            _append_record(base_dir, {
                "appId": appid,
                "gameName": str(game_name or ""),
                "steamId": str(state.get("yamlSteamId") or ""),
                "ownerSteamId": str(state.get("ownerSteamId") or ""),
                "source": "cache",
                "formatVersion": "",
                "formatLabel": "",
                "operation": "clear",
                "identityMode": "",
                "appliedAt": _now(),
                "createdAt": 0,
                "expiresAt": 0,
                "expiredAtApply": False,
                "appTicketBytes": int(state["ticket"].get("bytes") or 0),
                "eTicketBytes": int(state["encryptedTicket"].get("bytes") or 0),
                "eTicketVersion": 0,
            })
        except Exception as exc:
            warnings.append("使用记录写入失败：{}".format(exc))
        return {
            "appId": appid,
            "changed": bool(had_files),
            "suppressed": True,
            "backupId": backup_id,
            "warnings": warnings,
        }


def restore_backup(base_dir, sls_dir, backup_id, game_name=""):
    """从操作前备份或自动快照恢复某个 AppID 的缓存文件。"""
    with _LOCK:
        path = _resolve_backup_path(base_dir, backup_id)
        if not path.is_file():
            raise TicketStoreError("备份不存在：{}".format(backup_id),
                                   "backup_not_found")
        try:
            obj = _read_json(path)
        except Exception as exc:
            raise TicketStoreError("备份文件损坏：{}".format(exc),
                                   "invalid_backup")
        if (not isinstance(obj, dict) or obj.get("version") != _BACKUP_VERSION
                or not obj.get("appId")):
            raise TicketStoreError("备份文件格式不受支持", "invalid_backup")
        appid = _norm_appid(obj.get("appId"))
        desired = _files_from_json(obj.get("files"))
        kind = str(obj.get("kind") or "backup")
        if kind == "snapshot":
            if desired.get("ticket") is None or desired.get("encryptedTicket") is None:
                raise TicketStoreError("自动快照缺少完整票据", "invalid_backup")
        before_files = _capture_files(sls_dir, appid)
        current_raw = _capture_raw_pair(sls_dir, appid)
        changed = any(current_raw.get(key) != desired.get(key)
                      for key, _ in _FILE_SLOTS)
        if changed:
            _make_backup(
                base_dir, appid, before_files, "restore",
                {"ownerSteamId": str(obj.get("ownerSteamId") or ""),
                 "steamId": str(obj.get("steamId") or ""),
                 "gameName": game_name or str(obj.get("gameName") or ""),
                 "source": "backup"})
        try:
            _replace_cache_files(sls_dir, appid, desired)
            after_raw = _capture_raw_pair(sls_dir, appid)
            if any(after_raw.get(key) != desired.get(key)
                   for key, _ in _FILE_SLOTS):
                raise TicketStoreError("恢复后缓存内容与备份不一致")
        except Exception as exc:
            if not _rollback_files(sls_dir, appid, before_files):
                raise TicketStoreError(
                    "恢复备份失败且回滚不完整：{}".format(exc),
                    "rollback_failed")
            raise TicketStoreError(
                "恢复备份失败（已回滚）：{}".format(exc), "restore_failed")

        warnings = []
        try:
            state_data = load_state(base_dir)
            empty_restore = (desired.get("ticket") is None
                             and desired.get("encryptedTicket") is None)
            if empty_restore:
                if appid not in state_data["suppressed"]:
                    state_data["suppressed"][appid] = {
                        "at": _now(), "reason": "restore_empty"}
                    _save_state(base_dir, state_data)
            elif state_data["suppressed"].pop(appid, None) is not None:
                _save_state(base_dir, state_data)
        except Exception as exc:
            warnings.append("保存自动恢复抑制标记失败：{}".format(exc))
        try:
            _append_record(base_dir, {
                "appId": appid,
                "gameName": game_name or str(obj.get("gameName") or ""),
                "steamId": str(obj.get("steamId") or ""),
                "ownerSteamId": str(obj.get("ownerSteamId") or ""),
                "source": "snapshot" if kind == "snapshot" else "backup",
                "formatVersion": "",
                "formatLabel": "",
                "operation": "restore",
                "identityMode": "snapshot" if kind == "snapshot" else "backup",
                "appliedAt": _now(),
                "createdAt": 0,
                "expiresAt": 0,
                "expiredAtApply": False,
                "appTicketBytes": len(desired.get("ticket") or b""),
                "eTicketBytes": len(desired.get("encryptedTicket") or b""),
                "eTicketVersion": 0,
            })
        except Exception as exc:
            warnings.append("使用记录写入失败：{}".format(exc))
        return {
            "appId": appid,
            "backupId": str(backup_id),
            "kind": kind,
            "changed": bool(changed),
            "hasTicket": desired.get("ticket") is not None,
            "hasEncrypted": desired.get("encryptedTicket") is not None,
            "warnings": warnings,
        }


def _decoded_len(entry):
    if not isinstance(entry, dict) or not entry.get("exists"):
        return 0
    try:
        return len(base64.b64decode(
            str(entry.get("content") or "").encode("ascii"), validate=True))
    except Exception:
        return 0


def list_backups(base_dir, appid=None):
    """列出全部操作前备份 + 自动快照（按时间倒序，不返回票据字节）。"""
    root = Path(base_dir)
    items = []
    wanted = _norm_appid(appid) if appid not in (None, "") else None
    folders = [("backups", "backup"), ("snapshots", "snapshot")]
    for folder, folder_kind in folders:
        directory = root / folder
        if not directory.is_dir():
            continue
        candidates = []
        if folder == "backups":
            for sub in directory.iterdir():
                if sub.is_dir() and _APPID_RE.match(sub.name):
                    for f in sub.iterdir():
                        if f.is_file() and f.suffix == ".json":
                            candidates.append(f)
        else:
            for f in directory.iterdir():
                if f.is_file() and f.suffix == ".json":
                    candidates.append(f)
        for path in candidates:
            try:
                rel = path.relative_to(root).as_posix()
            except ValueError:
                continue
            try:
                obj = _read_json(path)
            except Exception:
                continue
            if not isinstance(obj, dict) or not obj.get("appId"):
                continue
            item_appid = str(obj.get("appId") or "")
            if wanted and item_appid != wanted:
                continue
            files = obj.get("files") if isinstance(obj.get("files"), dict) else {}
            items.append({
                "id": rel,
                "appId": item_appid,
                "kind": str(obj.get("kind") or folder_kind),
                "operation": str(obj.get("operation") or ""),
                "createdAt": int(obj.get("createdAt") or 0),
                "hasTicket": bool(_decoded_len(files.get("ticket"))),
                "hasEncrypted": bool(
                    _decoded_len(files.get("encryptedTicket"))),
                "ticketBytes": _decoded_len(files.get("ticket")),
                "eTicketBytes": _decoded_len(files.get("encryptedTicket")),
                "ownerSteamId": str(obj.get("ownerSteamId") or ""),
                "steamId": str(obj.get("steamId") or ""),
                "gameName": str(obj.get("gameName") or ""),
                "source": str(obj.get("source") or ""),
            })
    items.sort(key=lambda it: (it["createdAt"], it["id"]), reverse=True)
    return items[:200]


# ---------------------------------------------------------------------------
# 自动快照 / 自动恢复
# ---------------------------------------------------------------------------
def _snapshot_path(base_dir, appid):
    return Path(base_dir) / "snapshots" / "{}.json".format(_norm_appid(appid))


def load_snapshot_meta(base_dir, appid):
    path = _snapshot_path(base_dir, appid)
    if not path.is_file():
        return {"exists": False}
    try:
        obj = _read_json(path)
    except Exception:
        return {"exists": False, "error": "自动快照文件损坏"}
    if not isinstance(obj, dict) or str(obj.get("appId")) != _norm_appid(appid):
        return {"exists": False, "error": "自动快照文件格式非法"}
    return {
        "exists": True,
        "createdAt": int(obj.get("createdAt") or 0),
        "ownerSteamId": str(obj.get("ownerSteamId") or ""),
        "steamId": str(obj.get("steamId") or ""),
        "gameName": str(obj.get("gameName") or ""),
        "id": "snapshots/{}.json".format(_norm_appid(appid)),
    }


def capture_snapshot(sls_dir, base_dir, appid, game_name=""):
    """当前缓存完整时保存/更新该 AppID 的自动快照（内容未变则不写）。"""
    appid = _norm_appid(appid)
    with _LOCK:
        state = _read_state_internal(sls_dir, appid)
        if not state["full"]:
            return False
        raw_ticket = state["ticket"]["_raw"]
        raw_enc = state["encryptedTicket"]["_raw"]
        content_hash = hashlib.sha256(
            raw_ticket + b"\0" + raw_enc).hexdigest()
        path = _snapshot_path(base_dir, appid)
        existing = None
        if path.is_file():
            try:
                existing = _read_json(path)
            except Exception:
                existing = None
        if isinstance(existing, dict) and existing.get("contentHash") == content_hash:
            return False
        name = str(game_name or "")
        if not name and isinstance(existing, dict):
            name = str(existing.get("gameName") or "")
        payload = {
            "version": _BACKUP_VERSION,
            "kind": "snapshot",
            "appId": appid,
            "operation": "snapshot",
            "createdAt": _now(),
            "ownerSteamId": str(state.get("ownerSteamId") or ""),
            "steamId": str(state.get("yamlSteamId") or ""),
            "gameName": name,
            "source": "auto",
            "contentHash": content_hash,
            "files": {
                "ticket": {"exists": True, "content": _encode_b64(raw_ticket)},
                "encryptedTicket": {"exists": True,
                                    "content": _encode_b64(raw_enc)},
            },
        }
        _ensure_dir(Path(base_dir) / "snapshots")
        _atomic_write_json(path, payload)
        return True


def _valid_snapshot_pair(appid, files):
    """校验快照里的两份原始 YAML 能组成完整合法缓存（不落盘）。"""
    raw_ticket = files.get("ticket")
    raw_enc = files.get("encryptedTicket")
    if raw_ticket is None or raw_enc is None:
        return False
    state = _read_state_internal(None, appid, ticket_raw=raw_ticket,
                                 encrypted_raw=raw_enc)
    return bool(state["full"])


def auto_capture(sls_dir, base_dir, appids=None, names=None, exclude_appids=None):
    """扫描缓存：完整票据对 → 自动快照；并解除该 AppID 的手动清除抑制。

    返回内容发生变化的 AppID 列表。
    """
    names = names if isinstance(names, dict) else {}
    exclude = set()
    for item in exclude_appids or []:
        try:
            exclude.add(_norm_appid(item))
        except TicketStoreError:
            continue
    with _LOCK:
        candidates = set(cache_appids(sls_dir)) - exclude
        if appids:
            for item in appids:
                try:
                    candidates.add(_norm_appid(item))
                except TicketStoreError:
                    continue
        candidates -= exclude
        changed = []
        state_dirty = False
        state_data = load_state(base_dir)
        for appid in sorted(candidates, key=lambda s: (len(s), s)):
            try:
                current = _read_state_internal(sls_dir, appid)
                if not current["full"]:
                    continue
                if state_data["suppressed"].pop(appid, None) is not None:
                    state_dirty = True
                if capture_snapshot(sls_dir, base_dir, appid,
                                    names.get(appid, "")):
                    changed.append(appid)
            except Exception:
                continue
        if state_dirty:
            try:
                _save_state(base_dir, state_data)
            except Exception:
                pass
        return changed


def auto_capture_app(sls_dir, base_dir, appid, name=""):
    """单 AppID 自动捕获：缓存完整且变化时更新快照，返回更新的 appid（未变返回空串）。"""
    appid = _norm_appid(appid)
    with _LOCK:
        state_data = load_state(base_dir)
        state_dirty = False
        try:
            current = _read_state_internal(sls_dir, appid)
        except Exception:
            return ""
        if not current["full"]:
            return ""
        if state_data["suppressed"].pop(appid, None) is not None:
            state_dirty = True
        changed = False
        try:
            changed = bool(capture_snapshot(sls_dir, base_dir, appid, name or ""))
        except Exception:
            changed = False
        if state_dirty:
            try:
                _save_state(base_dir, state_data)
            except Exception:
                pass
        return appid if changed else ""


def auto_restore(sls_dir, base_dir, appids, names=None, exclude_appids=None):
    """已装游戏中「缓存缺失/不完整 + 有完整快照」的自动补回。

    不覆盖已有的完整缓存，跳过被手动清除抑制的 AppID。
    """
    names = names if isinstance(names, dict) else {}
    exclude = set()
    for item in exclude_appids or []:
        try:
            exclude.add(_norm_appid(item))
        except TicketStoreError:
            continue
    result = {"restored": [], "errors": []}
    with _LOCK:
        state_data = load_state(base_dir)
        if not state_data.get("autoRestore", False):
            return result
        suppressed = state_data.get("suppressed") or {}
        seen = set()
        for raw_appid in appids or []:
            try:
                appid = _norm_appid(raw_appid)
            except TicketStoreError:
                continue
            if appid in seen or appid in suppressed or appid in exclude:
                continue
            seen.add(appid)
            try:
                current = _read_state_internal(sls_dir, appid)
                if current["full"]:
                    continue
                snap_path = _snapshot_path(base_dir, appid)
                if not snap_path.is_file():
                    continue
                obj = _read_json(snap_path)
                if (not isinstance(obj, dict)
                        or obj.get("kind") != "snapshot"
                        or str(obj.get("appId")) != appid):
                    continue
                desired = _files_from_json(obj.get("files"), "自动快照")
                if not _valid_snapshot_pair(appid, desired):
                    continue
                before_files = _capture_files(sls_dir, appid)
                current_raw = _capture_raw_pair(sls_dir, appid)
                changed = any(current_raw.get(key) != desired.get(key)
                              for key, _ in _FILE_SLOTS)
                if not changed:
                    continue
                backup_id = ""
                if (before_files["ticket"]["exists"]
                        or before_files["encryptedTicket"]["exists"]):
                    backup_id = _make_backup(
                        base_dir, appid, before_files, "auto_restore",
                        {"ownerSteamId": str(obj.get("ownerSteamId") or ""),
                         "steamId": str(obj.get("steamId") or ""),
                         "gameName": names.get(appid)
                         or str(obj.get("gameName") or ""),
                         "source": "snapshot"})
                try:
                    _replace_cache_files(sls_dir, appid, desired)
                    after_raw = _capture_raw_pair(sls_dir, appid)
                    if any(after_raw.get(key) != desired.get(key)
                           for key, _ in _FILE_SLOTS):
                        raise TicketStoreError("恢复后缓存内容与快照不一致")
                except Exception as exc:
                    if not _rollback_files(sls_dir, appid, before_files):
                        raise TicketStoreError(
                            "自动恢复失败且回滚不完整：{}".format(exc),
                            "rollback_failed")
                    raise TicketStoreError(
                        "自动恢复失败（已回滚）：{}".format(exc),
                        "restore_failed")
                warnings = []
                try:
                    _append_record(base_dir, {
                        "appId": appid,
                        "gameName": names.get(appid)
                        or str(obj.get("gameName") or ""),
                        "steamId": str(obj.get("steamId") or ""),
                        "ownerSteamId": str(obj.get("ownerSteamId") or ""),
                        "source": "snapshot",
                        "formatVersion": "",
                        "formatLabel": "",
                        "operation": "auto_restore",
                        "identityMode": "snapshot",
                        "appliedAt": _now(),
                        "createdAt": 0,
                        "expiresAt": 0,
                        "expiredAtApply": False,
                        "appTicketBytes": len(desired.get("ticket") or b""),
                        "eTicketBytes": len(
                            desired.get("encryptedTicket") or b""),
                        "eTicketVersion": 0,
                    })
                except Exception as exc:
                    warnings.append("使用记录写入失败：{}".format(exc))
                result["restored"].append({
                    "appId": appid,
                    "backupId": backup_id,
                    "warnings": warnings,
                })
            except Exception as exc:
                result["errors"].append(
                    {"appId": appid, "message": str(exc)})
        return result


# ---------------------------------------------------------------------------
# 扫描下载目录里的授权文件
# ---------------------------------------------------------------------------
_TXT_APPID_RE = re.compile(r"(?im)^\s*appid\s*:\s*(\d+)\s*$")
_TXT_APPTICKET_RE = re.compile(r"(?i)appticket\s*\(")


def _looks_like_ticket_txt(path):
    try:
        with open(str(path), "rb") as f:
            head = f.read(8192)
    except OSError:
        return ""
    text = head.decode("utf-8", "ignore")
    if text.startswith("\ufeff"):
        text = text[1:]
    if not _TXT_APPTICKET_RE.search(text):
        return ""
    m = _TXT_APPID_RE.search(text)
    if not m:
        return ""
    return m.group(1)


def scan_ticket_files(search_dirs, limit=50, depth=2):
    """扫描候选目录（深度 ``depth``）里的 .cw 与票据特征 .txt，按 mtime 倒序。"""
    found = []
    seen = set()
    used_dirs = []
    for base in search_dirs or []:
        base = str(base or "").strip()
        if not base or not os.path.isdir(base):
            continue
        used_dirs.append(base)
        for root, dirnames, filenames in os.walk(base):
            rel = os.path.relpath(root, base)
            cur_depth = 0 if rel in (".", "") else rel.count(os.sep) + 1
            if cur_depth >= depth:
                dirnames[:] = []
            else:
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for name in filenames:
                low = name.lower()
                is_cw = low.endswith(".cw")
                is_txt = low.endswith(".txt")
                if not (is_cw or is_txt):
                    continue
                path = os.path.join(root, name)
                real = os.path.realpath(path)
                if real in seen:
                    continue
                seen.add(real)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                if st.st_size <= 0 or st.st_size > _MAX_FILE_BYTES:
                    continue
                appid_hint = ""
                if is_cw:
                    kind = "cw"
                    stem = name[:-3]
                    if _APPID_RE.match(stem):
                        appid_hint = stem
                else:
                    appid_hint = _looks_like_ticket_txt(path)
                    if not appid_hint:
                        continue
                    kind = "txt"
                found.append({
                    "path": path,
                    "name": name,
                    "size": st.st_size,
                    "mtime": int(st.st_mtime),
                    "kind": kind,
                    "appid": appid_hint,
                })
    found.sort(key=lambda item: item["mtime"], reverse=True)
    return {"dirs": used_dirs, "files": found[:max(1, int(limit))]}
