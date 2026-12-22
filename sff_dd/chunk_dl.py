# -*- coding: utf-8 -*-
"""chunk 下载 + AES 解密 + VZ 解压 + 按 offset 组装（Phase 7.1）。

从验证脚本 ``m0/m0-tools/dl.py`` 迁移为库函数，差异：
  * CDN 抓取统一走 :mod:`sff_dd.cdn`（HOSTS 已并集）
  * manifest 解析统一走 :mod:`sff_dd.manifest`
  * 参数改为函数签名，**支持进度回调**（事件字典，便于 GUI 消费）

依赖（任一）：
  A) ``pycryptodome``（AES） + ``zstandard``（VSZa）
  B) 系统 ``openssl``（AES） + ``zstd``（VSZa）
  LZMA 用标准库 ``lzma``。

关键坑（docs/手工验证记录.md 第六节）：
  * ``lzma.decompress`` 必须传 ``max_length``，否则多 chunk 流报 ``VZ1 size mismatch``
  * openssl 必须走 stdin/stdout 管道，不落临时文件（并发时 fd 耗尽）
"""

import base64
import hashlib
import json
import lzma
import os
import struct
import subprocess
import time
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import cdn, manifest as manifest_mod

__all__ = [
    "HAVE_PYCRYPTODOME",
    "HAVE_AES_NATIVE",
    "HAVE_ZSTD_LIB",
    "aes_backend",
    "aes_symmetric_decrypt",
    "decrypt_filename",
    "decrypt_names",
    "decompress_chunk",
    "decompress_vz1",
    "decompress_vzstd",
    "safe_relpath",
    "write_at",
    "chunk_present",
    "download_depot",
]

try:
    from Crypto.Cipher import AES as _AES
    HAVE_PYCRYPTODOME = True
except Exception:
    _AES = None
    HAVE_PYCRYPTODOME = False

# B 方案：ctypes 调 libcrypto（pycryptodome 不可用时的快路径，C 速度零子进程）
try:
    from . import _aes_native
    HAVE_AES_NATIVE = _aes_native.available()
except Exception:
    _aes_native = None
    HAVE_AES_NATIVE = False

try:
    import zstandard as _zstd
    HAVE_ZSTD_LIB = True
except Exception:
    _zstd = None
    HAVE_ZSTD_LIB = False


def _emit(progress, event):
    if progress is not None:
        try:
            progress(event)
        except Exception:
            # 进度回调不应中断下载
            pass


# ---------------------------------------------------------------------------
# AES（Valve 格式：前 16 字节 = AES-ECB(IV)，其余 = AES-CBC(body)）
# ---------------------------------------------------------------------------
def _openssl_decrypt(mode, key_hex, data, iv_hex=None):
    cmd = ["openssl", "enc", "-d", "-aes-256-" + mode, "-K", key_hex, "-nopad"]
    if mode == "cbc" and iv_hex:
        cmd += ["-iv", iv_hex]
    proc = subprocess.run(cmd, input=data, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError("openssl {} 失败: {}".format(
            mode, proc.stderr.decode("utf-8", "replace")[:200]))
    return proc.stdout


def aes_backend():
    """当前生效的 AES 后端名（诊断/日志用）。

    优先级：pycryptodome → ctypes-libcrypto（B）→ openssl 子进程（兜底）。
    """
    if HAVE_PYCRYPTODOME:
        return "pycryptodome"
    if HAVE_AES_NATIVE:
        return "ctypes-libcrypto"
    return "openssl-subprocess"


def aes_symmetric_decrypt(ciphertext, key):
    if len(ciphertext) < 32:
        raise ValueError("密文过短")
    iv_block = ciphertext[:16]
    body = ciphertext[16:]

    if HAVE_PYCRYPTODOME:
        from Crypto.Util.Padding import unpad
        iv = _AES.new(key, _AES.MODE_ECB).decrypt(iv_block)
        plain = _AES.new(key, _AES.MODE_CBC, iv=iv).decrypt(body)
        try:
            plain = unpad(plain, 16)
        except Exception:
            pass
        return plain

    if HAVE_AES_NATIVE:
        return _aes_native.decrypt(ciphertext, key)

    iv = _openssl_decrypt("ecb", key.hex(), iv_block)
    plain = _openssl_decrypt("cbc", key.hex(), body, iv.hex())
    if plain and 0 < plain[-1] <= 16:
        plain = plain[:-plain[-1]]
    return plain


def decrypt_filename(encoded, key):
    """解密 manifest 里的文件名（密文是 base64 + Valve AES 格式）。"""
    stripped = "".join(c for c in encoded if not c.isspace())
    try:
        plain = aes_symmetric_decrypt(base64.b64decode(stripped), key)
        end = plain.find(0)
        return (plain[:end] if end >= 0 else plain).decode("utf-8", "replace")
    except Exception:
        return encoded


def _names_cache_path(manifest_path):
    """文件名解密缓存的路径（与 manifest 同目录）。"""
    p = Path(manifest_path)
    return p.with_name(p.name + ".names.json")


def decrypt_names(manifest_path, key_hex, meta=None, mappings=None):
    """按 manifest 顺序返回解密后的文件名列表（带磁盘缓存）。

    无 pycryptodome 时每个文件名要起 2 个 ``openssl`` 子进程（实测约
    50 ms/个；Hades 1145361 有 4673 个文件名 → 一次就要 ~235 秒）。
    缓存文件 ``<manifest>.names.json`` 以 (gid, key) 为键，gid 或 key
    变了、或条目数对不上就自动失效并重算。
    """
    if meta is None or mappings is None:
        meta, mappings = manifest_mod.load(manifest_path)
    raw = [m.get("filename") or "" for m in mappings]
    if not key_hex or not meta.get(manifest_mod.META_FILE_NAMES_ENCRYPTED, 0):
        return raw

    cache = _names_cache_path(manifest_path)
    gid = str(meta.get(manifest_mod.META_GID, ""))
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
        names = data.get("names")
        if (data.get("gid") == gid and data.get("key") == key_hex
                and isinstance(names, list) and len(names) == len(mappings)):
            return names
    except Exception:
        pass

    key = bytes.fromhex(key_hex)
    names = [decrypt_filename(n, key) if n else "" for n in raw]
    try:
        tmp = cache.with_name(cache.name + ".tmp")
        tmp.write_text(
            json.dumps({"gid": gid, "key": key_hex, "names": names},
                       ensure_ascii=False),
            encoding="utf-8")
        os.replace(str(tmp), str(cache))
    except OSError:
        pass
    return names


# ---------------------------------------------------------------------------
# VZ 解压
# ---------------------------------------------------------------------------
def decompress_vz1(data):
    if len(data) < 22 or data[:3] != b"VZa" or data[-2:] != b"zv":
        raise ValueError("无效的 VZ1")
    filt = lzma._decode_filter_properties(lzma.FILTER_LZMA1, data[7:12])
    dec = lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=[filt])
    body_end = len(data) - 10
    crc, size = struct.unpack("<II", data[body_end:body_end + 8])
    out = dec.decompress(data[12:body_end], max_length=size if size else -1)
    if len(out) != size:
        raise ValueError("VZ1 size {} != {}".format(len(out), size))
    if (zlib.crc32(out) & 0xFFFFFFFF) != crc:
        raise ValueError("VZ1 crc 不匹配")
    return out


def decompress_vzstd(data):
    if len(data) < 23 or data[:4] != b"VSZa" or data[-3:] != b"zsv":
        raise ValueError("无效的 VSZTD")
    trl = len(data) - 15
    crc, size = struct.unpack("<IQ", data[trl:trl + 12])
    body = data[8:trl]
    if HAVE_ZSTD_LIB:
        out = _zstd.decompress(body, max_output_size=size)
    else:
        proc = subprocess.run(["zstd", "-d", "-q", "-c"], input=body,
                              stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=120)
        if proc.returncode != 0:
            raise RuntimeError("zstd 失败: {}".format(
                proc.stderr.decode("utf-8", "replace")[:200]))
        out = proc.stdout
    if len(out) != size:
        raise ValueError("VSZTD size {} != {}".format(len(out), size))
    if (zlib.crc32(out) & 0xFFFFFFFF) != crc:
        raise ValueError("VSZTD crc 不匹配")
    return out


def decompress_chunk(data):
    if data[:3] == b"VZa":
        return decompress_vz1(data)
    if data[:4] == b"VSZa":
        return decompress_vzstd(data)
    raise ValueError("未知 chunk magic {}".format(data[:4].hex()))


# ---------------------------------------------------------------------------
# 路径与写盘
# ---------------------------------------------------------------------------
def safe_relpath(name):
    """把 manifest 里的路径转为安全的相对路径；非法返回 ``None``。"""
    if not name:
        return None
    parts = []
    for p in str(name).replace("\\", "/").split("/"):
        p = p.strip()
        if not p or p == ".":
            continue
        if p == "..":
            return None
        parts.append(p)
    return "/".join(parts) if parts else None


def write_at(path, data, offset):
    """按偏移写文件（优先 ``os.pwrite``，避免并发 seek 竞争）。

    ``O_CREAT`` 兜底：预分配已后置（见 ``download_depot``），万一目标文件
    还没被 ``_ensure_size`` 建出来也不至于 FileNotFoundError。
    """
    if hasattr(os, "pwrite"):
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT, 0o666)
        try:
            os.pwrite(fd, data, offset)
        finally:
            os.close(fd)
    else:
        with open(str(path), "r+b") as f:
            f.seek(offset)
            f.write(data)


def chunk_present(path, offset, cb, sha):
    """磁盘上这个 chunk 是否已完整且 SHA1 匹配。"""
    try:
        if not path.exists():
            return False
        if path.stat().st_size < offset + cb:
            return False
        with open(str(path), "rb") as f:
            f.seek(offset)
            data = f.read(cb)
        return len(data) == cb and hashlib.sha1(data).hexdigest() == sha
    except Exception:
        return False


def _chunk_key(chunk, rel):
    """chunk 的身份键：(sha, rel, offset)。

    **不能用 sha 当全局键**：Steam manifest 里同一个 chunk sha 可以被多个
    文件共享（例如 Hades 的 5 份 ja.xnb 字体、15 个 .shader）。旧实现按 sha
    去重，验证到其中一个文件后就把其余文件从下载列表里剔掉，它们只剩下
    ``_ensure_size`` 预分配的全零占位（2026-12-21 Hades 报 "Shader file read
    error / did not compile" 就是这个原因）。
    """
    return (chunk["sha"], rel, int(chunk.get("offset", 0) or 0))


def _ensure_size(path, size):
    """把文件设为精确 ``size``（不存在则创建；偏小扩展、偏大截断）。

    0.1.50：旧实现「只扩不缩」——同一游戏的两个 depot 有同名文件时（Mistfall
    Hunter 3282301/3282302 的 pak/ucas），后一个 depot 的文件比前一个**小**会
    留下前一版的尾字节；UE 对 pak 做签名校验就报
    "Pak chunk signature check failed!"。
    """
    try:
        if not path.exists():
            with open(str(path), "wb") as f:
                f.truncate(size)
            return
        if path.stat().st_size != size:
            with open(str(path), "r+b") as f:
                f.truncate(size)
    except OSError:
        pass


def _process_one(item, key, depot_id, out):
    chunk, rel = item
    sha = chunk["sha"]
    offset = chunk.get("offset", 0)
    raw = cdn.fetch_chunk(depot_id, sha)

    if hashlib.sha1(raw).hexdigest() == sha:
        plain, mode = raw, "明文"
    else:
        dec = aes_symmetric_decrypt(raw, key)
        if hashlib.sha1(dec).hexdigest() == sha:
            plain, mode = dec, "解密"
        else:
            plain, mode = decompress_chunk(dec), "解密+解压"

    got = hashlib.sha1(plain).hexdigest()
    if got != sha:
        raise ValueError("sha1 {} != {}".format(got, sha))
    write_at(out / rel, plain, offset)
    return rel, offset, len(plain), mode


# 下载过程中每隔多少秒把「已验证」集合落盘一次：中断后再跑时可省掉
# 重读早已写完的那几十 GB（以前只在整轮结束才写，断了就全丢）。
_VERIFIED_SAVE_INTERVAL = 30.0

# verify 阶段每多少个 chunk 回报一次进度（sink 里检查 cancelled 的检查点：
# 没有它的话校验 2 万个 chunk 的几十秒内点暂停毫无反应）。
_VERIFY_PROGRESS_EVERY = 500


def _verified_cache_path(manifest_path):
    """verify_existing 结果的缓存文件（与 manifest 同目录）。"""
    p = Path(manifest_path)
    return p.with_name(p.name + ".verified.json")


def _load_verified(manifest_path, out, depot_id, gid):
    """读取上次 verify 命中的 ``(sha, rel, offset)`` 集合（命中还需配合 _size_ok 才可信）。

    没有它时，重试一次要把整份盘上的数据读出来算 sha1（Hades 11.9 GB 实测
    3.9 s / A Way Out 22.2 GB 7.7 s）；有它之后只做 stat，不读盘。

    旧版缓存里存的是裸 sha 列表（键 ``shas``），那正是「共享 chunk 被误判
    已存在」的根源，一律不复用（等同没有缓存，会重新校验一次）。
    0.1.13 的 ``"sha|rel|offset"`` 字符串仍可读（兼容），新写的是 JSON 三元组。
    """
    try:
        data = json.loads(_verified_cache_path(manifest_path)
                          .read_text(encoding="utf-8"))
        if (str(data.get("gid", "")) == str(gid)
                and str(data.get("depot", "")) == str(depot_id)
                and data.get("out") == str(Path(out))):
            items = set()
            for raw in (data.get("items") or []):
                if isinstance(raw, (list, tuple)) and len(raw) == 3:
                    sha, rel, off = raw
                    if sha and rel:
                        items.add((str(sha), str(rel), int(off or 0)))
                elif isinstance(raw, str):      # 0.1.13 的 "sha|rel|offset"
                    parts = raw.split("|")
                    if len(parts) == 3 and parts[0] and parts[1]:
                        items.add((parts[0], parts[1], int(parts[2] or 0)))
            return items
    except Exception:
        pass
    return set()


def _save_verified(manifest_path, out, depot_id, gid, items):
    path = _verified_cache_path(manifest_path)
    try:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(
            {"gid": str(gid), "depot": str(depot_id),
             "out": str(Path(out)),
             "items": [[s, r, int(o)] for s, r, o in sorted(items)]}),
            encoding="utf-8")
        os.replace(str(tmp), str(path))
    except OSError:
        pass


def _size_ok(path, offset, cb):
    """文件存在且长度够（不读盘）——缓存命中时的廉价复核。"""
    try:
        return path.is_file() and path.stat().st_size >= offset + cb
    except OSError:
        return False


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def _shutdown_pool(pool):
    """取消所有还没开始的 future，并立刻返回（不等在跑的任务）。

    **不能用** ``with ThreadPoolExecutor(...)``：它的 ``__exit__`` 等价于
    ``shutdown(wait=True)``，会把已提交的全部 future 等完（一个 2 万 chunk
    的 depot 能卡几分钟）——这就是「点暂停/取消停不下来」的根因。
    """
    try:
        pool.shutdown(wait=False, cancel_futures=True)
    except TypeError:              # Python < 3.9 没有 cancel_futures 参数
        pool.shutdown(wait=False)


def download_depot(manifest_path, depot_key_hex, out_dir, depot_id=None,
                   workers=8, verify_existing=True, limit=None, progress=None,
                   only_rels=None):
    """下载并组装一个 depot 的所有文件。

    :param progress: 可选回调 ``progress(event: dict)``；事件 type 见下：
        ``start`` / ``verified`` / ``verify_progress`` / ``chunk_ok`` /
        ``chunk_fail`` / ``done``。
    :param only_rels: 可选，只处理这些相对路径（0.1.50 合并映射：同名文件被
        后一个 depot 覆盖时，前一个 depot 不用下载那些文件）。
    :return: ``{ok, fail, bytes, present, total}``
    """
    # 命名要分清：aes_key = 32 字节 AES 密钥；_chunk_key() 是
    # (sha, rel, offset) 三元组。0.1.13 曾把 verify 循环里的变量也叫 key，
    # 把这里覆盖掉 → 加密 chunk 全部报「key 必须是 32 字节」。
    aes_key = bytes.fromhex(depot_key_hex)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    meta, mappings = manifest_mod.load(manifest_path)
    depot_id = str(depot_id or meta.get(manifest_mod.META_DEPOT_ID, ""))
    gid = str(meta.get(manifest_mod.META_GID, ""))
    # 带磁盘缓存的文件名解密（无 pycryptodome 时每个名字要 2 次 openssl）
    names = decrypt_names(manifest_path, depot_key_hex,
                          meta=meta, mappings=mappings)

    plan = []
    total_bytes = 0
    file_count = 0
    sizes = {}
    empty_rels = set()          # 没有 chunk 的文件（0 字节等）：不会进 remaining，单独建
    allow = None if only_rels is None else set(str(r) for r in only_rels)
    for idx, m in enumerate(mappings):
        if m["flags"] & 0x40:
            continue
        name = names[idx] if idx < len(names) else (m.get("filename") or "")
        rel = safe_relpath(name)
        if not rel:
            continue
        if allow is not None and rel not in allow:
            continue
        target = out / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        sizes[rel] = m["size"]
        file_count += 1
        total_bytes += m["size"]
        if m["chunks"]:
            for chunk in m["chunks"]:
                plan.append((chunk, rel))
        else:
            empty_rels.add(rel)

    host = cdn.pick_fastest_host()
    _emit(progress, {"type": "host", "host": host or "(默认顺序)"})
    _emit(progress, {"type": "start", "depot": depot_id,
                     "files": file_count, "chunks": len(plan),
                     "bytes": total_bytes})

    present = set()
    if verify_existing and plan:
        cached = _load_verified(manifest_path, out, depot_id, gid)
        todo = []
        for ch, rel in plan:
            ckey = _chunk_key(ch, rel)
            if ckey in cached and _size_ok(out / rel,
                                           ch.get("offset", 0),
                                           ch.get("cb_original", 0)):
                present.add(ckey)               # 上次校验过 + 文件长度对 => 不再读盘
            else:
                todo.append((ch, rel))
        if todo:
            pool = ThreadPoolExecutor(max_workers=max(4, workers * 2))
            try:
                futures = {
                    pool.submit(chunk_present, out / rel,
                                ch.get("offset", 0),
                                ch.get("cb_original", 0), ch["sha"]):
                        _chunk_key(ch, rel)
                    for ch, rel in todo
                }
                for n, fut in enumerate(as_completed(futures), 1):
                    try:
                        if fut.result():
                            present.add(futures[fut])
                    except Exception:
                        pass
                    # 每 N 个回报一次：sink 里检查 cancelled → 暂停/取消能及时生效
                    if n % _VERIFY_PROGRESS_EVERY == 0:
                        _emit(progress, {"type": "verify_progress",
                                         "done": n, "total": len(todo)})
            finally:
                _shutdown_pool(pool)

    remaining = [it for it in plan if _chunk_key(it[0], it[1]) not in present]
    _emit(progress, {"type": "verified", "present": len(present),
                     "remaining": len(remaining)})

    if limit:
        remaining = remaining[:limit]

    # 预分配（truncate）放在「校验 + 决定要下什么」之后：
    #   * 全新安装时文件还不存在 → chunk_present 第一行就 `not exists → False`
    #     （不再先把 20 GB 造出来当全零再读一遍；实测 22.21 GB 7.7 s → ~0 s）；
    #   * 续传时文件已存在 → 照旧逐 chunk SHA1，跳过已完成的块；
    #   * 写盘前必须保证目标文件存在（write_at 是 O_WRONLY，只在兜底里 O_CREAT）。
    # 0.1.50：不只 remaining —— 本 depot 的**所有**文件都精确设 size（含 present
    # 跳过与 empty_rels）；后一个 depot 的文件比前面同名文件小时要截掉前版尾字节。
    for rel in sorted(set(sizes) | empty_rels):
        _ensure_size(out / rel, sizes.get(rel, 0))

    if not remaining:
        _save_verified(manifest_path, out, depot_id, gid, present)
        result = {"ok": 0, "fail": 0, "bytes": 0,
                  "present": len(present), "total": 0}
        _emit(progress, dict(result, type="done", depot=depot_id))
        return result

    ok = fail = done_bytes = 0
    total = len(remaining)
    errors = []
    done_keys = set()
    last_saved = time.time()
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        futures = {
            pool.submit(_process_one, item, aes_key, depot_id, out): item
            for item in remaining
        }
        for n, fut in enumerate(as_completed(futures), 1):
            try:
                rel, _offset, size, mode = fut.result()
                ok += 1
                done_bytes += size
                done_keys.add(_chunk_key(futures[fut][0], futures[fut][1]))
                _emit(progress, {"type": "chunk_ok", "done": n, "total": total,
                                 "rel": rel, "bytes": done_bytes, "mode": mode})
                # 周期落盘：中断后再跑时，本轮已确认的块不必重读校验
                if time.time() - last_saved >= _VERIFIED_SAVE_INTERVAL:
                    _save_verified(manifest_path, out, depot_id, gid,
                                   present | done_keys)
                    last_saved = time.time()
            except Exception as exc:
                fail += 1
                item = futures[fut]
                reason = str(exc)
                if len(errors) < 10:
                    errors.append("{}: {}".format(item[1], reason))
                _emit(progress, {"type": "chunk_fail", "done": n, "total": total,
                                 "rel": item[1], "reason": reason})
    finally:
        # 暂停/取消时 sink 会抛 KeyboardInterrupt：必须不等剩余 future 立刻返回；
        # 本轮已确认的 chunk 顺手落盘，继续时不用重读。
        _shutdown_pool(pool)
        if done_keys:
            _save_verified(manifest_path, out, depot_id, gid, present | done_keys)

    _save_verified(manifest_path, out, depot_id, gid, present | done_keys)
    result = {"ok": ok, "fail": fail, "bytes": done_bytes,
              "present": len(present), "total": total, "errors": errors}
    _emit(progress, dict(result, type="done", depot=depot_id))
    return result
