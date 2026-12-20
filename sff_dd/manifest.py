# -*- coding: utf-8 -*-
"""manifest 容器解析（protobuf 裸解析，零第三方依赖）。

对应 docs/半移植方案.md §4。

容器结构（§4.1）::

    ZIP 包装 -> 单文件 'z'
      [8] magic=0x71F617D0 + size -> payload（protobuf）
      [8] magic=0x1F4812BE + size -> metadata（protobuf）
      [8] magic=0x1B81B817 + size -> signature
      [4] magic=0x32C415AB

metadata 字段（§4.2）：

======  ======================  ==================================
field   名称                    用途
======  ======================  ==================================
1       depot_id
2       gid_manifest            与文件名、ACF 交叉校验
4       filenames_encrypted     为 1 时文件名必须解密
5       cb_disk_original        **总字节数，ACF 的 size 基准**
6       cb_disk_compressed
======  ======================  ==================================

payload 的 FileMapping（§4.3）与 chunk（ChunkData）字段见 :func:`load`。

注意：本模块**不解密文件名、不解压 chunk**，只做结构化读取。
文件名解密与 chunk 处理在 ``chunk_dl``（Phase 7 迁移）中完成。
"""

import io
import struct
import zipfile
from pathlib import Path

__all__ = [
    "PAYLOAD_MAGIC",
    "METADATA_MAGIC",
    "SIGNATURE_MAGIC",
    "END_MAGIC",
    "META_DEPOT_ID",
    "META_GID",
    "META_FILE_NAMES_ENCRYPTED",
    "META_CB_DISK_ORIGINAL",
    "META_CB_DISK_COMPRESSED",
    "read_varint",
    "iter_fields",
    "read_sections",
    "read_all_sections",
    "read_meta",
    "load",
    "validate",
    "verify_identity",
]

PAYLOAD_MAGIC = 0x71F617D0
METADATA_MAGIC = 0x1F4812BE
SIGNATURE_MAGIC = 0x1B81B817
END_MAGIC = 0x32C415AB

# metadata 字段编号
META_DEPOT_ID = 1
META_GID = 2
META_FILE_NAMES_ENCRYPTED = 4
META_CB_DISK_ORIGINAL = 5
META_CB_DISK_COMPRESSED = 6


# ---------------------------------------------------------------------------
# protobuf 裸解析
# ---------------------------------------------------------------------------
def read_varint(buf, i):
    """读取一个无符号 varint，返回 ``(值, 新位置)``。"""
    result = 0
    shift = 0
    while True:
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, i
        shift += 7


def iter_fields(buf):
    """遍历 protobuf 字段，产出 ``(field_number, wire_type, value)``。

    wire_type 0（varint）的 value 是 int；2（length-delimited）是 bytes；
    5 / 1 分别是 4 / 8 字节的 bytes。
    """
    i = 0
    n = len(buf)
    while i < n:
        key, i = read_varint(buf, i)
        field, wire = key >> 3, key & 7
        if wire == 0:
            val, i = read_varint(buf, i)
            yield field, wire, val
        elif wire == 2:
            size, i = read_varint(buf, i)
            yield field, wire, buf[i:i + size]
            i += size
        elif wire == 5:
            yield field, wire, buf[i:i + 4]
            i += 4
        elif wire == 1:
            yield field, wire, buf[i:i + 8]
            i += 8
        else:
            raise ValueError("不支持的 protobuf wire type {}".format(wire))


# ---------------------------------------------------------------------------
# 容器读取
# ---------------------------------------------------------------------------
def _load_raw(path):
    path = Path(path)
    if zipfile.is_zipfile(str(path)):
        with zipfile.ZipFile(str(path)) as zf:
            return zf.read("z")
    return path.read_bytes()


def read_sections(path):
    """读取 manifest 容器，返回 ``(payload_bytes, metadata_bytes)``。"""
    raw = _load_raw(path)
    buf = io.BytesIO(raw)

    def section(magic, name):
        head = buf.read(8)
        if len(head) != 8:
            raise ValueError("manifest 截断：读不到 {} 段头部".format(name))
        m, size = struct.unpack("<II", head)
        if m != magic:
            raise ValueError("manifest 的 {} 段 magic 错误：{:#x}".format(name, m))
        return buf.read(size)

    payload = section(PAYLOAD_MAGIC, "payload")
    metadata = section(METADATA_MAGIC, "metadata")
    return payload, metadata


def read_all_sections(path):
    """读取完整容器（payload / metadata / signature）并校验结尾 magic。

    与 :func:`read_sections` 的区别：本函数要求 signature 段与结尾 magic
    都存在。Steam 对缺段/截断的 manifest 会判 ``parsing_failed``，
    因此写 depotcache 前应使用本函数校验。
    """
    raw = _load_raw(path)
    buf = io.BytesIO(raw)

    def section(magic, name):
        head = buf.read(8)
        if len(head) != 8:
            raise ValueError("manifest 截断：读不到 {} 段头部".format(name))
        m, size = struct.unpack("<II", head)
        if m != magic:
            raise ValueError("manifest 的 {} 段 magic 错误：{:#x}".format(name, m))
        data = buf.read(size)
        if len(data) != size:
            raise ValueError("manifest 的 {} 段被截断".format(name))
        return data

    payload = section(PAYLOAD_MAGIC, "payload")
    metadata = section(METADATA_MAGIC, "metadata")
    signature = section(SIGNATURE_MAGIC, "signature")

    end = buf.read(4)
    if len(end) != 4:
        raise ValueError("manifest 缺少结尾 magic")
    if struct.unpack("<I", end)[0] != END_MAGIC:
        raise ValueError("manifest 结尾 magic 错误")

    return payload, metadata, signature


def _parse_meta(metadata):
    meta = {}
    for field, wire, value in iter_fields(metadata):
        meta[field] = value
    return meta


def read_meta(path):
    """只读取 metadata 段，返回字段字典（field_number -> value）。"""
    _payload, metadata = read_sections(path)
    return _parse_meta(metadata)


def _parse_mappings(payload):
    mappings = []
    for field, wire, mapping in iter_fields(payload):
        if field != 1 or wire != 2:
            continue

        name, size, flags, sha_content = None, 0, 0, ""
        chunks = []
        for f2, w2, v2 in iter_fields(mapping):
            if f2 == 1 and w2 == 2:
                name = v2.decode("utf-8", "replace")
            elif f2 == 2 and w2 == 0:
                size = v2
            elif f2 == 3 and w2 == 0:
                flags = v2
            elif f2 == 5 and w2 == 2:
                sha_content = v2.hex()
            elif f2 == 6 and w2 == 2:
                chunk = {}
                for f3, w3, v3 in iter_fields(v2):
                    if f3 == 1 and w3 == 2:
                        chunk["sha"] = v3.hex()
                    elif f3 == 3 and w3 == 0:
                        chunk["offset"] = v3
                    elif f3 == 4 and w3 == 0:
                        chunk["cb_original"] = v3
                if chunk.get("sha"):
                    chunks.append(chunk)

        mappings.append({
            "filename": name,
            "size": size,
            "flags": flags,
            "sha_content": sha_content,
            "chunks": chunks,
        })
    return mappings


def load(path):
    """解析 manifest，返回 ``(meta, mappings)``（不校验 signature）。"""
    payload, metadata = read_sections(path)
    return _parse_meta(metadata), _parse_mappings(payload)


def validate(path):
    """完整校验容器（含 signature 与结尾 magic），返回 ``(meta, mappings)``。

    Steam 对缺段/截断的 manifest 会判 ``parsing_failed``，
    写入 depotcache 前应使用本函数。
    """
    payload, metadata, _signature = read_all_sections(path)
    return _parse_meta(metadata), _parse_mappings(payload)


def verify_identity(meta, depot_id, gid):
    """校验 manifest 内部 depot / gid 与期望一致，返回错误列表。"""
    errors = []
    got_depot = str(meta.get(META_DEPOT_ID, ""))
    got_gid = str(meta.get(META_GID, ""))
    if got_depot != str(depot_id):
        errors.append("manifest 内部 depot={} 与期望 {} 不一致".format(
            got_depot, depot_id))
    if got_gid != str(gid):
        errors.append("manifest 内部 gid={} 与期望 {} 不一致".format(
            got_gid, gid))
    return errors
