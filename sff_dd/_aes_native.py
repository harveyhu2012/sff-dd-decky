# -*- coding: utf-8 -*-
"""AES-256 解密（ctypes 调 libcrypto 的 EVP 接口，方案 B）。

动机：设备上的 PluginLoader（PyInstaller 冻结 Python）没有 pycryptodome，
只能落回 ``openssl enc`` 子进程——而子进程是 **每个数据块 fork+exec 两次**
（实测文件名解密 50 ms/个；Hades 1145361 有 4673 个文件名 → 一次 ≈ 235 秒）。
本模块用 ctypes 直接调 libcrypto（guest 的 /usr/lib 与 PluginLoader 的
/tmp/_MEI* 里都带 ``libcrypto.so.3``），C 速度、零子进程、线程安全。

格式与 pycryptodome / openssl 分支完全一致（Valve depot 惯例）：

    ciphertext = AES-256-ECB(key)[IV] (16B) || AES-256-CBC(key, iv=IV)[body]
    body 结尾可能带 PKCS#7 填充（解密后按“末字节 1..16”的约定去掉）

加载不到 libcrypto 时 :func:`available` 返回 False，调用方会自动落回
``openssl`` 子进程（旧路径），不会抛错。
"""

import ctypes
import ctypes.util
import os
import sys
import threading

__all__ = ["available", "library_path", "decrypt", "encrypt_cbc",
           "decrypt_cbc"]

_LOCK = threading.Lock()
_LOAD_TRIED = False
_LIB = None
_LIB_NAME = ""

# 候选 soname：Linux 新版 → 旧版 → 通用名；顺带 Windows（本地开发用）
_SO_CANDIDATES = (
    "libcrypto.so.3",
    "libcrypto.so.1.1",
    "libcrypto.so",
    "libcrypto-3-x64.dll",
    "libcrypto-3.dll",
)


def _candidate_paths():
    """Windows 下 Python 自带的 libcrypto 不在 PATH 上：按安装目录找一遍。

    （Linux/guest 走 soname 就够了；这条只为本地 Windows 开发时能真跑 B 单测。）
    """
    paths = []
    if os.name == "nt":
        base = getattr(sys, "base_prefix", "") or sys.prefix
        for name in ("libcrypto-3-x64.dll", "libcrypto-3.dll",
                     "libcrypto-1_1-x64.dll", "libcrypto-1_1.dll"):
            paths.append(os.path.join(base, "DLLs", name))
    return paths


def _load_lib():
    """按 soname → find_library → Windows Python DLL 目录 的顺序找并 CDLL。"""
    for name in _SO_CANDIDATES:
        try:
            return ctypes.CDLL(name), name
        except OSError:
            continue
    # soname 全没中时才调 find_library（它会 fork ldconfig/gcc，慢，Linux 常走不到）
    try:
        found = ctypes.util.find_library("crypto")
    except Exception:
        found = None
    if found:
        try:
            return ctypes.CDLL(found), found
        except OSError:
            pass
    for path in _candidate_paths():
        try:
            return ctypes.CDLL(path), path
        except OSError:
            continue
    return None, ""


def _load():
    """加载 libcrypto 并设置 EVP 函数签名；失败返回 None（只尝试一次）。"""
    global _LOAD_TRIED, _LIB, _LIB_NAME
    with _LOCK:
        if _LOAD_TRIED:
            return _LIB
        _LOAD_TRIED = True
        lib, lib_name = _load_lib()
        if lib is None:
            return None
        _LIB_NAME = lib_name
        try:
            lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
            lib.EVP_CIPHER_CTX_new.argtypes = []
            lib.EVP_CIPHER_CTX_free.restype = None
            lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
            lib.EVP_aes_256_ecb.restype = ctypes.c_void_p
            lib.EVP_aes_256_ecb.argtypes = []
            lib.EVP_aes_256_cbc.restype = ctypes.c_void_p
            lib.EVP_aes_256_cbc.argtypes = []
            lib.EVP_DecryptInit_ex.restype = ctypes.c_int
            lib.EVP_DecryptInit_ex.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                ctypes.c_char_p, ctypes.c_char_p]
            lib.EVP_CIPHER_CTX_set_padding.restype = ctypes.c_int
            lib.EVP_CIPHER_CTX_set_padding.argtypes = [ctypes.c_void_p,
                                                       ctypes.c_int]
            lib.EVP_DecryptUpdate.restype = ctypes.c_int
            lib.EVP_DecryptUpdate.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int),
                ctypes.c_void_p, ctypes.c_int]
            lib.EVP_DecryptFinal_ex.restype = ctypes.c_int
            lib.EVP_DecryptFinal_ex.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_int)]
            lib.EVP_EncryptInit_ex.restype = ctypes.c_int
            lib.EVP_EncryptInit_ex.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                ctypes.c_char_p, ctypes.c_char_p]
            lib.EVP_EncryptUpdate.restype = ctypes.c_int
            lib.EVP_EncryptUpdate.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int),
                ctypes.c_void_p, ctypes.c_int]
            lib.EVP_EncryptFinal_ex.restype = ctypes.c_int
            lib.EVP_EncryptFinal_ex.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_int)]
        except AttributeError:
            _LIB_NAME = ""
            return None
        _LIB = lib
        return lib


def available():
    """libcrypto 是否可用（加载失败过就不会再试）。"""
    return _load() is not None


def library_path():
    """诊断用：实际加载到的库名；不可用返回空串。"""
    _load()
    return _LIB_NAME


def _evp_decrypt(lib, cipher_getter, key, iv, data):
    """用 EVP 解一段数据（``iv=None`` 即 ECB）；失败抛 ValueError。

    每次调用自建 ``EVP_CIPHER_CTX``（chunk 是 8 线程并发的，不能共用 ctx）。
    """
    ctx = lib.EVP_CIPHER_CTX_new()
    if not ctx:
        raise ValueError("EVP_CIPHER_CTX_new 失败")
    try:
        cipher = cipher_getter()
        if lib.EVP_DecryptInit_ex(ctx, cipher, None, key, iv) != 1:
            raise ValueError("EVP_DecryptInit_ex 失败")
        # 关闭 EVP 自带去填充：与旧 openssl 分支的 -nopad + 手剥保持一致
        lib.EVP_CIPHER_CTX_set_padding(ctx, 0)
        n = len(data)
        outlen = ctypes.c_int(0)
        out_buf = ctypes.create_string_buffer(n + 32)
        if n:
            in_buf = ctypes.create_string_buffer(data, n)
            if lib.EVP_DecryptUpdate(
                    ctx, ctypes.cast(out_buf, ctypes.c_void_p),
                    ctypes.byref(outlen),
                    ctypes.cast(in_buf, ctypes.c_void_p), n) != 1:
                raise ValueError("EVP_DecryptUpdate 失败")
        fin_buf = ctypes.create_string_buffer(32)
        finlen = ctypes.c_int(0)
        if lib.EVP_DecryptFinal_ex(
                ctx, ctypes.cast(fin_buf, ctypes.c_void_p),
                ctypes.byref(finlen)) != 1:
            raise ValueError("EVP_DecryptFinal_ex 失败")
        return out_buf.raw[:outlen.value] + fin_buf.raw[:finlen.value]
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)


def decrypt(ciphertext, key):
    """Valve 格式的 AES-256 解密（与 ``chunk_dl.aes_symmetric_decrypt`` 等价）。"""
    lib = _load()
    if lib is None:
        raise RuntimeError("libcrypto 不可用")
    if len(key) != 32:
        raise ValueError("key 必须是 32 字节")
    if len(ciphertext) < 32:
        raise ValueError("密文过短")
    iv_block, body = ciphertext[:16], ciphertext[16:]
    iv = _evp_decrypt(lib, lib.EVP_aes_256_ecb, key, None, iv_block)
    if len(iv) < 16:
        raise ValueError("IV 解密失败（长度 {}）".format(len(iv)))
    plain = _evp_decrypt(lib, lib.EVP_aes_256_cbc, key, iv[:16], body)
    # 与 openssl 分支同一套“末字节 1..16 就剥”的约定（不严格校验全填充）
    if plain and 0 < plain[-1] <= 16:
        plain = plain[:-plain[-1]]
    return plain


def _evp_crypt_cbc(lib, encrypt, key, iv, data):
    """AES-256-CBC + PKCS#7（EVP 默认填充）加解密，返回密文/明文。"""
    if len(key) != 32:
        raise ValueError("key 必须是 32 字节")
    if len(iv) != 16:
        raise ValueError("iv 必须是 16 字节")
    if encrypt and iv is None:
        raise ValueError("加密需要 iv")
    ctx = lib.EVP_CIPHER_CTX_new()
    if not ctx:
        raise ValueError("EVP_CIPHER_CTX_new 失败")
    try:
        cipher = lib.EVP_aes_256_cbc()
        init = lib.EVP_EncryptInit_ex if encrypt else lib.EVP_DecryptInit_ex
        if init(ctx, cipher, None, key, iv) != 1:
            raise ValueError("EVP_CBC Init_ex 失败")
        out_cap = max(len(data), 1) + 32
        out_buf = ctypes.create_string_buffer(out_cap)
        outlen = ctypes.c_int(0)
        if data:
            in_buf = ctypes.create_string_buffer(data, len(data))
            update = lib.EVP_EncryptUpdate if encrypt else lib.EVP_DecryptUpdate
            if update(ctx, ctypes.cast(out_buf, ctypes.c_void_p),
                      ctypes.byref(outlen),
                      ctypes.cast(in_buf, ctypes.c_void_p),
                      len(data)) != 1:
                raise ValueError("EVP_CBC Update 失败")
        fin_buf = ctypes.create_string_buffer(32)
        finlen = ctypes.c_int(0)
        final = lib.EVP_EncryptFinal_ex if encrypt else lib.EVP_DecryptFinal_ex
        if final(ctx, ctypes.cast(fin_buf, ctypes.c_void_p),
                 ctypes.byref(finlen)) != 1:
            raise ValueError("AES 加解密失败（填充或密钥不正确）")
        return (out_buf.raw[:outlen.value]
                + fin_buf.raw[:finlen.value])
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)


def encrypt_cbc(key, iv, plaintext):
    """AES-256-CBC + PKCS#7 加密（CW 授权文件用）。"""
    lib = _load()
    if lib is None:
        raise RuntimeError("libcrypto 不可用")
    return _evp_crypt_cbc(lib, True, key, iv, bytes(plaintext))


def decrypt_cbc(key, iv, ciphertext):
    """AES-256-CBC + PKCS#7 解密（CW 授权文件用）。"""
    lib = _load()
    if lib is None:
        raise RuntimeError("libcrypto 不可用")
    data = bytes(ciphertext)
    if not data or len(data) % 16:
        raise ValueError("密文长度必须是 16 的倍数")
    return _evp_crypt_cbc(lib, False, key, iv, data)
