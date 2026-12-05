# -*- coding: utf-8 -*-
"""Direct streaming engine for multi-volume & encrypted 7z / RAR4 / RAR5 / split NZB archives.

Supports:
  - 7z (.7z, .7z.001..NNN): Store (Copy) + 7zAES (AES-256-CBC) data, plain or
    LZMA/LZMA2/Deflate/7zAES-encrypted headers (-mhe=on), O(1) random-access seeking.
  - RAR5 (.rar, .part01.rar..): Store (method 0) + AES-256-CBC data & encrypted headers (-hp),
    single & multi-volume, O(1) random-access seeking.
  - RAR4 (.rar, .r00.. / .part01.rar..): Store (method 0x30) + AES-128-CBC data,
    single & multi-volume, O(1) random-access seeking.
  - Generic numbered splits (.001..NNN) and obfuscated single files via Magic Byte probing.
"""

import bisect
import hashlib
import lzma
import os
import struct
import threading
import time
import zlib
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from resources.lib.priority_pool import PriorityFetchPool

try:
    import xbmc
except ImportError:
    class _DummyXBMC:
        LOGINFO = 1
        LOGWARNING = 2
        LOGERROR = 3
        @staticmethod
        def log(msg, level=1):
            pass
    xbmc = _DummyXBMC()

from resources.lib.yenc import decode_yenc

LOG_PREFIX = "[LocalNZB-Archive]"

VIDEO_EXTS = (
    '.mkv', '.mp4', '.avi', '.ts', '.m2ts', '.mov',
    '.wmv', '.webm', '.m4v', '.mpg', '.mpeg', '.flv',
)

SIG_7Z = b'7z\xbc\xaf\x27\x1c'
SIG_RAR5 = b'Rar!\x1a\x07\x01\x00'
SIG_RAR4 = b'Rar!\x1a\x07\x00'


def _log(msg, level=xbmc.LOGINFO):
    xbmc.log("{} {}".format(LOG_PREFIX, msg), level)


class ArchiveError(Exception):
    def __init__(self, code: str, message: str, method: str = ""):
        self.code = code
        self.message = message
        self.method = method
        super().__init__(message)


# ---------------------------------------------------------------------------
# AES-CBC Backend (Native OpenSSL EVP -> Cryptodome -> Crypto -> cryptography)
# ---------------------------------------------------------------------------

_AES_BACKEND = None
_OpenSSLDecryptorCls = None
_CryptodomeAES = None
_CryptoAES = None
_CryptographyCipher = None


def _try_load_openssl_evp():
    """Load native OpenSSL libcrypto EVP AES-CBC (ARM/NEON hardware-accelerated, GIL-releasing).
    Verified against official NIST SP 800-38A AES-256-CBC and AES-128-CBC test vectors."""
    import ctypes
    import ctypes.util
    candidates = [
        "libcrypto.so.3",
        "libcrypto.so.1.1",
        "libcrypto.so",
        ctypes.util.find_library("crypto"),
    ]
    lib = None
    loaded_name = None
    for name in candidates:
        if not name:
            continue
        try:
            cand = ctypes.CDLL(name)
            _ = cand.EVP_CIPHER_CTX_new
            _ = cand.EVP_CIPHER_CTX_free
            _ = cand.EVP_CIPHER_CTX_set_padding
            _ = cand.EVP_DecryptInit_ex
            _ = cand.EVP_DecryptUpdate
            _ = cand.EVP_aes_256_cbc
            _ = cand.EVP_aes_128_cbc
            lib = cand
            loaded_name = name
            break
        except Exception:
            continue
    if lib is None:
        return None, None

    lib.EVP_CIPHER_CTX_new.argtypes = []
    lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
    lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
    lib.EVP_CIPHER_CTX_free.restype = None
    lib.EVP_CIPHER_CTX_set_padding.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.EVP_CIPHER_CTX_set_padding.restype = ctypes.c_int
    lib.EVP_aes_256_cbc.argtypes = []
    lib.EVP_aes_256_cbc.restype = ctypes.c_void_p
    lib.EVP_aes_128_cbc.argtypes = []
    lib.EVP_aes_128_cbc.restype = ctypes.c_void_p
    lib.EVP_DecryptInit_ex.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_char_p, ctypes.c_char_p,
    ]
    lib.EVP_DecryptInit_ex.restype = ctypes.c_int
    lib.EVP_DecryptUpdate.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int),
        ctypes.c_char_p, ctypes.c_int,
    ]
    lib.EVP_DecryptUpdate.restype = ctypes.c_int

    class _OpenSSLAESCBCDecryptor:
        def __init__(self, key: bytes, iv: bytes):
            self._lib = lib
            self._ctx = lib.EVP_CIPHER_CTX_new()
            if not self._ctx:
                raise RuntimeError("EVP_CIPHER_CTX_new failed")
            cipher = lib.EVP_aes_256_cbc() if len(key) == 32 else lib.EVP_aes_128_cbc()
            if lib.EVP_DecryptInit_ex(self._ctx, cipher, None, key, iv) != 1:
                self.close()
                raise RuntimeError("EVP_DecryptInit_ex failed")
            lib.EVP_CIPHER_CTX_set_padding(self._ctx, 0)

        def decrypt(self, data: bytes) -> bytes:
            n = len(data)
            if not n:
                return b""
            out = ctypes.create_string_buffer(n)
            out_len = ctypes.c_int(0)
            if self._lib.EVP_DecryptUpdate(self._ctx, out, ctypes.byref(out_len), data, n) != 1:
                raise RuntimeError("EVP_DecryptUpdate failed")
            return out.raw[:out_len.value]

        def close(self):
            ctx = getattr(self, "_ctx", None)
            if ctx:
                self._ctx = None
                try:
                    self._lib.EVP_CIPHER_CTX_free(ctx)
                except Exception:
                    pass

        def __del__(self):
            self.close()

    # Self-test against NIST SP 800-38A vectors (multi-chunk streaming check)
    try:
        iv_t = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
        pt_t = bytes.fromhex("6bc1bee22e409f96e93d7e117393172aae2d8a571e03ac9c9eb76fac45af8e51")
        k256 = bytes.fromhex("603deb1015ca71be2b73aef0857d77811f352c073b6108d72d9810a30914dff4")
        ct256 = bytes.fromhex("f58c4c04d6e5f1ba779eabfb5f7bfbd69cfc4e967edb808d679f777bc6702c7d")
        d256 = _OpenSSLAESCBCDecryptor(k256, iv_t)
        try:
            if d256.decrypt(ct256[:16]) + d256.decrypt(ct256[16:]) != pt_t:
                return None, None
        finally:
            d256.close()

        k128 = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
        ct128 = bytes.fromhex("7649abac8119b246cee98e9b12e9197d5086cb9b507219ee95db113a917678b2")
        d128 = _OpenSSLAESCBCDecryptor(k128, iv_t)
        try:
            if d128.decrypt(ct128) != pt_t:
                return None, None
        finally:
            d128.close()
    except Exception:
        return None, None

    return _OpenSSLAESCBCDecryptor, loaded_name


_OpenSSLDecryptorCls, _openssl_lib_name = _try_load_openssl_evp()
if _OpenSSLDecryptorCls is not None:
    _AES_BACKEND = "OpenSSL ({})".format(_openssl_lib_name)
else:
    try:
        from Cryptodome.Cipher import AES as _CryptodomeAES
        _AES_BACKEND = "Cryptodome"
    except ImportError:
        try:
            from Crypto.Cipher import AES as _CryptoAES
            _AES_BACKEND = "Crypto"
        except ImportError:
            try:
                from cryptography.hazmat.primitives.ciphers import (
                    Cipher as _CryptographyCipher,
                    algorithms as _crypto_algorithms,
                    modes as _crypto_modes,
                )
                _AES_BACKEND = "cryptography"
            except ImportError:
                _AES_BACKEND = None


def has_aes_backend() -> bool:
    return _AES_BACKEND is not None


class _StreamingAESCBCDecryptor:
    """Persistent AES-CBC decryptor avoiding per-chunk key schedule expansion."""

    def __init__(self, key: bytes, iv: bytes):
        self._evp = None
        self._cipher = None
        if _OpenSSLDecryptorCls is not None:
            self._evp = _OpenSSLDecryptorCls(key, iv)
        elif _CryptodomeAES is not None:
            self._cipher = _CryptodomeAES.new(key, _CryptodomeAES.MODE_CBC, iv)
        elif _CryptoAES is not None:
            self._cipher = _CryptoAES.new(key, _CryptoAES.MODE_CBC, iv)
        elif _CryptographyCipher is not None:
            self._cipher = _CryptographyCipher(_crypto_algorithms.AES(key), _crypto_modes.CBC(iv)).decryptor()
        else:
            raise ArchiveError(
                "NO_AES_LIB",
                "Encrypted archive requires OpenSSL libcrypto or script.module.pycryptodome in Kodi."
            )

    def decrypt(self, data: bytes) -> bytes:
        if not data:
            return b""
        if len(data) % 16 != 0:
            data = data[: (len(data) // 16) * 16]
            if not data:
                return b""
        if self._evp is not None:
            return self._evp.decrypt(data)
        if _CryptographyCipher is not None and self._cipher is not None and _CryptodomeAES is None and _CryptoAES is None:
            return self._cipher.update(data)
        return self._cipher.decrypt(data)

    def close(self):
        if self._evp is not None:
            self._evp.close()
            self._evp = None
        self._cipher = None


def aes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    if not data:
        return b""
    dec = _StreamingAESCBCDecryptor(key, iv)
    try:
        return dec.decrypt(data)
    finally:
        dec.close()


# ---------------------------------------------------------------------------
# Magic Bytes Detection
# ---------------------------------------------------------------------------

def detect_magic(head: bytes) -> str:
    if not head or len(head) < 4:
        return "unknown"
    if head.startswith(SIG_7Z):
        return "7z"
    if head.startswith(SIG_RAR5):
        return "rar5"
    if head.startswith(SIG_RAR4):
        return "rar4"
    if head.startswith(b'\x1a\x45\xdf\xa3'):
        return "mkv"
    if len(head) >= 12 and head[4:8] in (b'ftyp', b'moov', b'mdat', b'free', b'wide'):
        return "mp4"
    if len(head) >= 12 and head[:4] == b'RIFF' and head[8:12] == b'AVI ':
        return "avi"
    if len(head) >= 564 and head[0] == 0x47 and head[188] == 0x47 and head[376] == 0x47:
        return "ts"
    if len(head) >= 576 and head[4] == 0x47 and head[196] == 0x47 and head[388] == 0x47:
        return "m2ts"
    return "unknown"


def _is_video_filename(name: str) -> bool:
    low = (name or "").lower()
    return low.endswith(VIDEO_EXTS)


# ---------------------------------------------------------------------------
# Multi-Volume Virtual Reader over NNTP MultiServerPool
# ---------------------------------------------------------------------------

class MultiVolumeVirtualReader:
    """Presents 1..N NZB file volumes as a single seekable virtual byte stream."""

    def __init__(self, volumes: list, pool, prefetch_count: int = 16, cache_size: int = 32):
        self.volumes = volumes
        self.pool = pool
        self.prefetch_count = max(1, int(prefetch_count))
        self.cache_size = max(24, int(cache_size), self.prefetch_count + 16)
        self._perf_lock = threading.Lock()
        self._perf_segs = 0
        self._perf_nntp_s = 0.0
        self._perf_yenc_s = 0.0
        self._perf_aes_s = 0.0
        self._perf_aes_calls = 0

        self.num_volumes = len(volumes)
        self.vol_sizes = [None] * self.num_volumes
        self.vol_seg_sizes = [None] * self.num_volumes
        self._probed_vols = set()
        self.vol_offsets = []
        self.total_size = 0

        self._lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._cache = OrderedDict()
        self._last_stream_pos = 0
        workers = min(48, max(8, self.prefetch_count + 4))
        self._executor = ThreadPoolExecutor(max_workers=workers)
        self._fetch_pool = PriorityFetchPool(max_workers=workers)
        self._initialized = False

    def _fetch_seg_raw(self, vol_idx: int, seg_idx: int):
        msgid = self.volumes[vol_idx]['segments'][seg_idx]['msgid']
        t0 = time.monotonic()
        raw = self.pool.fetch_body(msgid)
        t1 = time.monotonic()
        decoded, meta = decode_yenc(raw)
        t2 = time.monotonic()
        with self._perf_lock:
            self._perf_segs += 1
            self._perf_nntp_s += (t1 - t0)
            self._perf_yenc_s += (t2 - t1)
        return decoded, meta

    def pop_perf_stats(self):
        with self._perf_lock:
            res = (
                self._perf_segs,
                self._perf_nntp_s,
                self._perf_yenc_s,
                self._perf_aes_s,
                self._perf_aes_calls,
            )
            self._perf_segs = 0
            self._perf_nntp_s = 0.0
            self._perf_yenc_s = 0.0
            self._perf_aes_s = 0.0
            self._perf_aes_calls = 0
            return res

    def _put_cache(self, key: tuple, data: bytes):
        with self._cache_lock:
            self._cache[key] = data
            self._cache.move_to_end(key)
            while len(self._cache) > self.cache_size:
                self._cache.popitem(last=False)

    def _probe_volume_meta(self, vol_idx: int):
        segs = self.volumes[vol_idx]['segments']
        data0, meta0 = self._fetch_seg_raw(vol_idx, 0)
        self._put_cache((vol_idx, 0), data0)

        vsize = int(meta0['size']) if meta0.get('size') else None
        if meta0.get('begin') and meta0.get('end'):
            ssize = int(meta0['end']) - int(meta0['begin']) + 1
        else:
            ssize = len(data0)

        if len(segs) == 1:
            vsize = len(data0)
            ssize = len(data0)
        elif not vsize:
            last_i = len(segs) - 1
            datal, metal = self._fetch_seg_raw(vol_idx, last_i)
            self._put_cache((vol_idx, last_i), datal)
            if metal.get('end'):
                vsize = int(metal['end'])
            else:
                vsize = ssize * last_i + len(datal)

        self.vol_sizes[vol_idx] = vsize
        self.vol_seg_sizes[vol_idx] = ssize
        self._probed_vols.add(vol_idx)
        return vsize, ssize

    def _rebuild_offsets(self):
        offs = []
        acc = 0
        for sz in self.vol_sizes:
            offs.append(acc)
            acc += sz
        self.vol_offsets = offs
        self.total_size = acc

    def initialize(self):
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            if self.num_volumes == 1:
                self._probe_volume_meta(0)
            else:
                # Probe volume 0 and last volume in parallel immediately
                f0 = self._executor.submit(self._probe_volume_meta, 0)
                fl = self._executor.submit(self._probe_volume_meta, self.num_volumes - 1)
                v0_size, v0_seg = f0.result()
                fl.result()

                est0 = self.volumes[0].get('estimated_size') or 0
                nseg0 = len(self.volumes[0].get('segments') or [])
                unmatched = []
                for i in range(1, self.num_volumes - 1):
                    esti = self.volumes[i].get('estimated_size') or 0
                    nsegi = len(self.volumes[i].get('segments') or [])
                    size_close = (est0 > 0 and abs(esti - est0) <= max(1024, int(est0 * 0.02)))
                    segs_same = (nseg0 > 0 and nsegi == nseg0)
                    if size_close or segs_same:
                        self.vol_sizes[i] = v0_size
                        self.vol_seg_sizes[i] = v0_seg
                    else:
                        unmatched.append(i)

                if unmatched:
                    # Smart bucket probing: group intermediate volumes by segment count.
                    # Handles archives where vol 0 != vol 1..N-2 or progressive split tiers
                    # in ~1-10 probes instead of probing 186 volumes!
                    buckets = {}
                    for i in unmatched:
                        nsegi = len(self.volumes[i].get('segments') or [])
                        buckets.setdefault(nsegi, []).append(i)

                    if len(buckets) <= 12:
                        reps = [idxs[0] for idxs in buckets.values()]
                        _log("Smart-probing {} size tier(s) for {}/{} archive volumes".format(
                            len(reps), len(unmatched), self.num_volumes
                        ))
                        rep_futs = {
                            nsegi: self._executor.submit(self._probe_volume_meta, idxs[0])
                            for nsegi, idxs in buckets.items()
                        }
                        for nsegi, idxs in buckets.items():
                            r_size, r_seg = rep_futs[nsegi].result()
                            for vi in idxs:
                                self.vol_sizes[vi] = r_size
                                self.vol_seg_sizes[vi] = r_seg
                    else:
                        _log("Probing {}/{} non-uniform archive volumes".format(len(unmatched), self.num_volumes))
                        futs = [self._executor.submit(self._probe_volume_meta, i) for i in unmatched]
                        for f in futs:
                            f.result()
            self._rebuild_offsets()
            self._initialized = True

    def verify_exact_total_size(self, expected_total: int):
        if self.total_size == expected_total or self.num_volumes <= 2:
            return
        with self._lock:
            remaining = [i for i in range(1, self.num_volumes - 1) if i not in self._probed_vols]
            if not remaining:
                return
            _log("Volume total mismatch (assumed={} vs expected={}), probing {} remaining volumes".format(
                self.total_size, expected_total, len(remaining)
            ), xbmc.LOGWARNING)
            futs = [self._executor.submit(self._probe_volume_meta, i) for i in remaining]
            for f in futs:
                f.result()
            self._rebuild_offsets()

    def _load_segment(self, key: tuple) -> bytes:
        vol_idx, seg_idx = key
        with self._cache_lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
        data, meta = self._fetch_seg_raw(vol_idx, seg_idx)
        if seg_idx == 0 and meta.get('size'):
            actual_sz = int(meta['size'])
            if self.vol_sizes[vol_idx] != actual_sz:
                self.vol_sizes[vol_idx] = actual_sz
                self._rebuild_offsets()
        self._put_cache(key, data)
        return data

    def _schedule_prefetch(self, vol_idx: int, start_seg: int, max_segs: int = None, epoch: int = None):
        limit = self.prefetch_count if max_segs is None else min(self.prefetch_count, max_segs)
        count = 0
        v = vol_idx
        s = start_seg
        while count < limit and v < self.num_volumes:
            nsegs = len(self.volumes[v]['segments'])
            if s >= nsegs:
                v += 1
                s = 0
                continue
            key = (v, s)
            with self._cache_lock:
                in_cache = key in self._cache
            if not in_cache:
                self._fetch_pool.submit(
                    key, lambda k=key: self._load_segment(k),
                    priority=count + 1, is_prefetch=True, epoch=epoch,
                )
            s += 1
            count += 1

    def get_volume_segment(self, vol_idx: int, seg_idx: int, prefetch: bool = True,
                           max_prefetch: int = None, epoch: int = None) -> bytes:
        key = (vol_idx, seg_idx)
        with self._cache_lock:
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
        if cached is not None:
            if prefetch:
                self._schedule_prefetch(vol_idx, seg_idx + 1, max_segs=max_prefetch, epoch=epoch)
            return cached

        fut = self._fetch_pool.submit(
            key, lambda k=key: self._load_segment(k),
            priority=0, is_prefetch=False, epoch=epoch,
        )
        if prefetch:
            self._schedule_prefetch(vol_idx, seg_idx + 1, max_segs=max_prefetch, epoch=epoch)
        return fut.result()

    def read_volume_range(self, vol_idx: int, start: int, length: int, prefetch: bool = False) -> bytes:
        self.initialize()
        if length <= 0:
            return b""
        if self.vol_sizes[vol_idx] is None:
            self._probe_volume_meta(vol_idx)
        vsize = self.vol_sizes[vol_idx]
        ssize = self.vol_seg_sizes[vol_idx]
        if start >= vsize:
            return b""
        end = min(vsize - 1, start + length - 1)
        out = bytearray()
        pos = start
        nsegs = len(self.volumes[vol_idx]['segments'])
        while pos <= end:
            sidx = pos // ssize
            if sidx >= nsegs:
                break
            soff = pos - (sidx * ssize)
            sdata = self.get_volume_segment(vol_idx, sidx, prefetch=prefetch)
            if soff >= len(sdata):
                break
            take = min(len(sdata) - soff, end - pos + 1)
            out.extend(sdata[soff:soff + take])
            pos += take
        return bytes(out)

    def iter_volume_range(self, vol_idx: int, start: int, end: int,
                          max_prefetch: int = None, epoch: int = None):
        self.initialize()
        vsize = self.vol_sizes[vol_idx]
        ssize = self.vol_seg_sizes[vol_idx]
        if start > end or start >= vsize:
            return
        end = min(end, vsize - 1)
        pos = start
        nsegs = len(self.volumes[vol_idx]['segments'])
        while pos <= end:
            sidx = pos // ssize
            if sidx >= nsegs:
                break
            soff = pos - (sidx * ssize)
            sdata = self.get_volume_segment(
                vol_idx, sidx, prefetch=True, max_prefetch=max_prefetch, epoch=epoch
            )
            if soff >= len(sdata):
                break
            take = min(len(sdata) - soff, end - pos + 1)
            yield sdata[soff:soff + take]
            pos += take

    def read_exact(self, offset: int, length: int) -> bytes:
        self.initialize()
        if length <= 0 or offset >= self.total_size:
            return b""
        end = min(self.total_size - 1, offset + length - 1)
        out = bytearray()
        pos = offset
        while pos <= end:
            vidx = bisect.bisect_right(self.vol_offsets, pos) - 1
            vstart = self.vol_offsets[vidx]
            vend = vstart + self.vol_sizes[vidx] - 1
            local_start = pos - vstart
            chunk_len = min(end, vend) - pos + 1
            chunk = self.read_volume_range(vidx, local_start, chunk_len, prefetch=False)
            if not chunk:
                break
            out.extend(chunk)
            pos += len(chunk)
        return bytes(out)

    def iter_range(self, start: int, end: int):
        self.initialize()
        if start > end or start >= self.total_size:
            return
        end = min(end, self.total_size - 1)
        req_len = end - start + 1
        probe_thresh = min(2 * 1024 * 1024, max(1024, self.total_size // 4))
        is_small_probe = (req_len <= probe_thresh)

        if not is_small_probe:
            prev = self._last_stream_pos
            if prev is not None and abs(start - prev) > 4 * 1024 * 1024:
                self._fetch_pool.bump_epoch()
            self._last_stream_pos = start

        cur_epoch = self._fetch_pool.epoch
        max_pref = 2 if is_small_probe else None
        pos = start
        while pos <= end:
            if not is_small_probe:
                self._last_stream_pos = pos
            vidx = bisect.bisect_right(self.vol_offsets, pos) - 1
            vstart = self.vol_offsets[vidx]
            vend = vstart + self.vol_sizes[vidx] - 1
            local_start = pos - vstart
            local_end = min(end, vend) - vstart
            for chunk in self.iter_volume_range(vidx, local_start, local_end, max_prefetch=max_pref, epoch=cur_epoch):
                yield chunk
                pos += len(chunk)

    def close(self):
        try:
            self._fetch_pool.shutdown()
        except Exception:
            pass
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        with self._cache_lock:
            self._cache.clear()


# ---------------------------------------------------------------------------
# Key Derivation Cache & Helpers (7zAES, RAR5 PBKDF2, RAR4 SHA-1)
# ---------------------------------------------------------------------------

_KEY_CACHE_LOCK = threading.Lock()
_KEY_CACHE = OrderedDict()


def _derive_7z_key(password: str, salt: bytes, num_cycles_power: int) -> bytes:
    cache_key = ("7z", password, salt, num_cycles_power)
    with _KEY_CACHE_LOCK:
        if cache_key in _KEY_CACHE:
            _KEY_CACHE.move_to_end(cache_key)
            return _KEY_CACHE[cache_key]

    pw = password.encode("utf-16-le")
    prefix = salt + pw
    if num_cycles_power == 0x3F:
        key = prefix[:32].ljust(32, b"\x00")
    else:
        total = 1 << num_cycles_power
        h = hashlib.sha256()
        batch = min(4096, total)
        plen = len(prefix)
        step = plen + 8
        buf = bytearray(step * batch)
        for j in range(batch):
            off = j * step
            buf[off:off + plen] = prefix
        pack_into = struct.pack_into
        for base in range(0, total, batch):
            end = min(batch, total - base)
            for j in range(end):
                pack_into("<Q", buf, j * step + plen, base + j)
            if end == batch:
                h.update(buf)
            else:
                h.update(memoryview(buf)[:end * step])
        key = h.digest()

    with _KEY_CACHE_LOCK:
        _KEY_CACHE[cache_key] = key
        if len(_KEY_CACHE) > 32:
            _KEY_CACHE.popitem(last=False)
    return key


def _parse_7z_aes_props(props: bytes):
    if not props:
        raise ArchiveError("UNSUPPORTED_ARCHIVE", "Invalid 7zAES properties (empty).")
    b0 = props[0]
    num_cycles_power = b0 & 0x3F
    has_salt = (b0 >> 7) & 1
    has_iv = (b0 >> 6) & 1
    if has_salt == 0 and has_iv == 0:
        return num_cycles_power, b"", b"\x00" * 16
    if len(props) < 2:
        raise ArchiveError("UNSUPPORTED_ARCHIVE", "Truncated 7zAES properties.")
    b1 = props[1]
    salt_size = has_salt + (b1 >> 4)
    iv_size = has_iv + (b1 & 0x0F)
    if len(props) < 2 + salt_size + iv_size:
        raise ArchiveError("UNSUPPORTED_ARCHIVE", "Truncated 7zAES salt/IV.")
    salt = props[2:2 + salt_size]
    iv_raw = props[2 + salt_size:2 + salt_size + iv_size]
    iv = iv_raw + b"\x00" * (16 - len(iv_raw))
    return num_cycles_power, salt, iv


def _derive_rar5_keys(password: str, salt: bytes, kdf_count: int):
    cache_key = ("rar5", password, salt, kdf_count)
    with _KEY_CACHE_LOCK:
        if cache_key in _KEY_CACHE:
            _KEY_CACHE.move_to_end(cache_key)
            return _KEY_CACHE[cache_key]

    pw = password.encode("utf-8")
    iters = 1 << kdf_count
    aes_key = hashlib.pbkdf2_hmac("sha256", pw, salt, iters, 32)
    psw_raw = hashlib.pbkdf2_hmac("sha256", pw, salt, iters + 32, 32)
    psw_check = bytearray(8)
    for i in range(32):
        psw_check[i % 8] ^= psw_raw[i]
    res = (aes_key, bytes(psw_check))

    with _KEY_CACHE_LOCK:
        _KEY_CACHE[cache_key] = res
        if len(_KEY_CACHE) > 32:
            _KEY_CACHE.popitem(last=False)
    return res


def _derive_rar4_key_iv(password: str, salt: bytes):
    cache_key = ("rar4", password, salt)
    with _KEY_CACHE_LOCK:
        if cache_key in _KEY_CACHE:
            _KEY_CACHE.move_to_end(cache_key)
            return _KEY_CACHE[cache_key]

    raw_pw = password.encode("utf-16-le") + salt
    h = hashlib.sha1()
    iv = bytearray(16)
    rounds = 0x40000
    step = rounds // 16
    for i in range(rounds):
        h.update(raw_pw)
        h.update(bytes((i & 0xFF, (i >> 8) & 0xFF, (i >> 16) & 0xFF)))
        if i % step == 0:
            d = h.copy().digest()
            iv[i // step] = d[19]
    digest = h.digest()
    key = bytearray(16)
    for i in range(4):
        key[i * 4 + 0] = digest[i * 4 + 3]
        key[i * 4 + 1] = digest[i * 4 + 2]
        key[i * 4 + 2] = digest[i * 4 + 1]
        key[i * 4 + 3] = digest[i * 4 + 0]
    res = (bytes(key), bytes(iv))

    with _KEY_CACHE_LOCK:
        _KEY_CACHE[cache_key] = res
        if len(_KEY_CACHE) > 32:
            _KEY_CACHE.popitem(last=False)
    return res


# ---------------------------------------------------------------------------
# 7z Format Parser
# ---------------------------------------------------------------------------

_7Z_CODEC_NAMES = {
    b'\x00': 'Copy',
    b'\x06\xf1\x07\x01': '7zAES',
    b'\x03\x01\x01': 'LZMA',
    b'\x21': 'LZMA2',
    b'\x04\x01\x08': 'Deflate',
    b'\x04\x02\x02': 'BZip2',
    b'\x03\x04\x01': 'PPMd',
    b'\x03\x03\x01\x03': 'BCJ',
    b'\x03\x03\x01\x1b': 'BCJ2',
}


def _7z_read_u64(buf: bytes, pos: int):
    first = buf[pos]
    pos += 1
    mask = 0x80
    value = 0
    for i in range(8):
        if (first & mask) == 0:
            value |= (first & (mask - 1)) << (8 * i)
            return value, pos
        value |= buf[pos] << (8 * i)
        pos += 1
        mask >>= 1
    return value, pos


def _7z_read_bool_vector(buf: bytes, pos: int, count: int):
    out = []
    b = 0
    mask = 0
    for _ in range(count):
        if mask == 0:
            b = buf[pos]
            pos += 1
            mask = 0x80
        out.append((b & mask) != 0)
        mask >>= 1
    return out, pos


def _7z_read_digests(buf: bytes, pos: int, count: int):
    all_def = buf[pos]
    pos += 1
    if all_def:
        defined = [True] * count
    else:
        defined, pos = _7z_read_bool_vector(buf, pos, count)
    crcs = []
    for d in defined:
        if d:
            crcs.append(struct.unpack_from("<I", buf, pos)[0])
            pos += 4
        else:
            crcs.append(None)
    return defined, crcs, pos


def _7z_folder_final_size(folder: dict) -> int:
    bound_out = {bp[1] for bp in folder["bind_pairs"]}
    for out_i in range(folder["total_out"]):
        if out_i not in bound_out and out_i < len(folder["unpack_sizes"]):
            return folder["unpack_sizes"][out_i]
    return folder["unpack_sizes"][-1] if folder["unpack_sizes"] else 0


def _7z_parse_streams_info(buf: bytes, pos: int):
    pack_pos = 0
    pack_sizes = []
    folders = []

    while pos < len(buf):
        nid = buf[pos]
        pos += 1
        if nid == 0x00:
            break
        elif nid == 0x06:  # kPackInfo
            pack_pos, pos = _7z_read_u64(buf, pos)
            num_pack, pos = _7z_read_u64(buf, pos)
            while pos < len(buf):
                pid = buf[pos]
                pos += 1
                if pid == 0x00:
                    break
                elif pid == 0x09:
                    pack_sizes = []
                    for _ in range(num_pack):
                        sz, pos = _7z_read_u64(buf, pos)
                        pack_sizes.append(sz)
                elif pid == 0x0A:
                    _, _, pos = _7z_read_digests(buf, pos, num_pack)
                else:
                    raise ArchiveError("UNSUPPORTED_ARCHIVE", "Unexpected 7z PackInfo ID: 0x{:02x}".format(pid))
        elif nid == 0x07:  # kUnPackInfo
            while pos < len(buf):
                uid = buf[pos]
                pos += 1
                if uid == 0x00:
                    break
                elif uid == 0x0B:  # kFolder
                    num_folders, pos = _7z_read_u64(buf, pos)
                    ext = buf[pos]
                    pos += 1
                    if ext != 0:
                        raise ArchiveError("UNSUPPORTED_ARCHIVE", "External 7z folder info is not supported.")
                    for _ in range(num_folders):
                        num_coders, pos = _7z_read_u64(buf, pos)
                        coders = []
                        total_in = 0
                        total_out = 0
                        for _ in range(num_coders):
                            fl = buf[pos]
                            pos += 1
                            id_sz = fl & 0x0F
                            is_complex = (fl & 0x10) != 0
                            has_attrs = (fl & 0x20) != 0
                            cid = buf[pos:pos + id_sz]
                            pos += id_sz
                            if is_complex:
                                nin, pos = _7z_read_u64(buf, pos)
                                nout, pos = _7z_read_u64(buf, pos)
                            else:
                                nin, nout = 1, 1
                            props = b""
                            if has_attrs:
                                psz, pos = _7z_read_u64(buf, pos)
                                props = buf[pos:pos + psz]
                                pos += psz
                            coders.append({
                                "id": cid,
                                "name": _7Z_CODEC_NAMES.get(cid, cid.hex()),
                                "in_start": total_in,
                                "num_in": nin,
                                "out_start": total_out,
                                "num_out": nout,
                                "props": props,
                            })
                            total_in += nin
                            total_out += nout
                        num_bp = total_out - 1
                        bind_pairs = []
                        for _ in range(num_bp):
                            in_i, pos = _7z_read_u64(buf, pos)
                            out_i, pos = _7z_read_u64(buf, pos)
                            bind_pairs.append((in_i, out_i))
                        num_ps = total_in - num_bp
                        bound_in = {bp[0] for bp in bind_pairs}
                        if num_ps == 1:
                            ps_indices = [i for i in range(total_in) if i not in bound_in]
                        else:
                            ps_indices = []
                            for _ in range(num_ps):
                                idx, pos = _7z_read_u64(buf, pos)
                                ps_indices.append(idx)
                        folders.append({
                            "coders": coders,
                            "total_in": total_in,
                            "total_out": total_out,
                            "bind_pairs": bind_pairs,
                            "packed_streams": ps_indices,
                            "unpack_sizes": [],
                            "has_crc": False,
                            "substream_sizes": [],
                        })
                elif uid == 0x0C:
                    for f in folders:
                        usizes = []
                        for _ in range(f["total_out"]):
                            sz, pos = _7z_read_u64(buf, pos)
                            usizes.append(sz)
                        f["unpack_sizes"] = usizes
                elif uid == 0x0A:
                    defined, crcs, pos = _7z_read_digests(buf, pos, len(folders))
                    for f, d, c in zip(folders, defined, crcs):
                        f["has_crc"] = d
                        f["crc"] = c
                else:
                    raise ArchiveError("UNSUPPORTED_ARCHIVE", "Unexpected 7z UnPackInfo ID: 0x{:02x}".format(uid))
        elif nid == 0x08:  # kSubStreamsInfo
            num_streams = [1] * len(folders)
            while pos < len(buf):
                sid = buf[pos]
                pos += 1
                if sid == 0x00:
                    break
                elif sid == 0x0D:
                    num_streams = []
                    for _ in range(len(folders)):
                        n, pos = _7z_read_u64(buf, pos)
                        num_streams.append(n)
                elif sid == 0x09:
                    for f, n in zip(folders, num_streams):
                        final_sz = _7z_folder_final_size(f)
                        if n == 0:
                            f["substream_sizes"] = []
                            continue
                        subs = []
                        acc = 0
                        for _ in range(n - 1):
                            sz, pos = _7z_read_u64(buf, pos)
                            subs.append(sz)
                            acc += sz
                        subs.append(max(0, final_sz - acc))
                        f["substream_sizes"] = subs
                elif sid == 0x0A:
                    num_digests = sum(
                        n for f, n in zip(folders, num_streams)
                        if not (n == 1 and f["has_crc"])
                    )
                    _, _, pos = _7z_read_digests(buf, pos, num_digests)
                else:
                    raise ArchiveError("UNSUPPORTED_ARCHIVE", "Unexpected 7z SubStreamsInfo ID: 0x{:02x}".format(sid))
            for f, n in zip(folders, num_streams):
                if not f["substream_sizes"] and n == 1:
                    f["substream_sizes"] = [_7z_folder_final_size(f)]
        else:
            raise ArchiveError("UNSUPPORTED_ARCHIVE", "Unexpected 7z StreamsInfo ID: 0x{:02x}".format(nid))

    for f in folders:
        if not f["substream_sizes"]:
            f["substream_sizes"] = [_7z_folder_final_size(f)]

    return {
        "pack_pos": pack_pos,
        "pack_sizes": pack_sizes,
        "folders": folders,
    }, pos


def _7z_order_coders(folder: dict) -> list:
    coders = folder["coders"]
    if len(coders) == 1:
        return [(coders[0], folder["unpack_sizes"][0])]
    out_to_in = {bp[1]: bp[0] for bp in folder["bind_pairs"]}
    in_to_coder = {}
    for ci, c in enumerate(coders):
        for k in range(c["num_in"]):
            in_to_coder[c["in_start"] + k] = ci

    if not folder["packed_streams"]:
        raise ArchiveError("UNSUPPORTED_ARCHIVE", "7z folder has no packed stream.")

    cur_ci = in_to_coder[folder["packed_streams"][0]]
    ordered = []
    visited = set()
    while cur_ci is not None and cur_ci not in visited:
        visited.add(cur_ci)
        c = coders[cur_ci]
        out_idx = c["out_start"]
        out_sz = folder["unpack_sizes"][out_idx]
        ordered.append((c, out_sz))
        nxt_in = out_to_in.get(out_idx)
        cur_ci = in_to_coder.get(nxt_in) if nxt_in is not None else None
    return ordered


def _7z_decode_small_folder(packed_data: bytes, folder: dict, password: str) -> bytes:
    data = packed_data
    used_aes = False
    for coder, out_size in _7z_order_coders(folder):
        cid = coder["id"]
        props = coder["props"]
        if cid == b'\x00':
            data = data[:out_size]
        elif cid == b'\x06\xf1\x07\x01':
            if not password:
                raise ArchiveError("PASSWORD_REQUIRED", "This 7z archive has an encrypted header and requires a password.")
            if not has_aes_backend():
                raise ArchiveError("NO_AES_LIB", "Encrypted 7z archive requires script.module.pycryptodome in Kodi.")
            cycles, salt, iv = _parse_7z_aes_props(props)
            key = _derive_7z_key(password, salt, cycles)
            data = aes_cbc_decrypt(key, iv, data)[:out_size]
            used_aes = True
        elif cid == b'\x03\x01\x01':
            if len(props) < 5:
                raise ArchiveError("UNSUPPORTED_ARCHIVE", "Invalid LZMA properties in 7z header.")
            d = props[0]
            dict_size = struct.unpack_from("<I", props, 1)[0]
            lc = d % 9
            d //= 9
            lp = d % 5
            pb = d // 5
            try:
                dec = lzma.LZMADecompressor(
                    format=lzma.FORMAT_RAW,
                    filters=[{"id": lzma.FILTER_LZMA1, "lc": lc, "lp": lp, "pb": pb, "dict_size": max(dict_size, 4096)}],
                )
                data = dec.decompress(data, max_length=out_size)
            except Exception as e:
                if used_aes:
                    raise ArchiveError("WRONG_PASSWORD", "Incorrect password for encrypted 7z archive.")
                raise ArchiveError("UNSUPPORTED_ARCHIVE", "Failed to decompress 7z LZMA header: {}".format(e))
        elif cid == b'\x21':
            if not props:
                raise ArchiveError("UNSUPPORTED_ARCHIVE", "Invalid LZMA2 properties in 7z header.")
            p = props[0] & 0x3F
            dict_size = 0xFFFFFFFF if p == 40 else (2 | (p & 1)) << (p // 2 + 11)
            try:
                dec = lzma.LZMADecompressor(
                    format=lzma.FORMAT_RAW,
                    filters=[{"id": lzma.FILTER_LZMA2, "dict_size": min(dict_size, 1 << 28)}],
                )
                data = dec.decompress(data, max_length=out_size)
            except Exception as e:
                if used_aes:
                    raise ArchiveError("WRONG_PASSWORD", "Incorrect password for encrypted 7z archive.")
                raise ArchiveError("UNSUPPORTED_ARCHIVE", "Failed to decompress 7z LZMA2 header: {}".format(e))
        elif cid == b'\x04\x01\x08':
            try:
                data = zlib.decompress(data, -15)[:out_size]
            except Exception as e:
                if used_aes:
                    raise ArchiveError("WRONG_PASSWORD", "Incorrect password for encrypted 7z archive.")
                raise ArchiveError("UNSUPPORTED_ARCHIVE", "Failed to decompress 7z Deflate header: {}".format(e))
        else:
            raise ArchiveError("UNSUPPORTED_ARCHIVE", "Unsupported 7z header codec: {}".format(coder["name"]))

    if used_aes and (not data or data[0] != 0x01):
        raise ArchiveError("WRONG_PASSWORD", "Incorrect password for encrypted 7z archive.")
    return data


def _7z_parse_files_info(buf: bytes, pos: int):
    num_files, pos = _7z_read_u64(buf, pos)
    empty_streams = [False] * num_files
    names = ["file_{}".format(i) for i in range(num_files)]

    while pos < len(buf):
        pid = buf[pos]
        pos += 1
        if pid == 0x00:
            break
        psz, pos = _7z_read_u64(buf, pos)
        pdata = buf[pos:pos + psz]
        pos += psz

        if pid == 0x0E:
            empty_streams, _ = _7z_read_bool_vector(pdata, 0, num_files)
        elif pid == 0x11:
            if pdata and pdata[0] == 0:
                raw_names = pdata[1:].decode("utf-16-le", errors="replace")
                split_names = raw_names.split("\x00")
                for i in range(min(num_files, len(split_names))):
                    if split_names[i]:
                        names[i] = split_names[i]
    return num_files, empty_streams, names, pos


def _read_7z_entry_bytes(reader: MultiVolumeVirtualReader, entry: dict,
                         enc_key: bytes, enc_iv: bytes, start: int, length: int) -> bytes:
    if length <= 0 or start >= entry["size"]:
        return b""
    end = min(entry["size"] - 1, start + length - 1)
    f_start = entry["offset_in_folder"] + start
    f_end = entry["offset_in_folder"] + end
    pack_off = entry["folder_pack_offset"]

    if enc_key is None:
        return reader.read_exact(pack_off + f_start, f_end - f_start + 1)

    blk_start = (f_start // 16) * 16
    blk_end = ((f_end // 16) + 1) * 16
    if blk_start == 0:
        iv = enc_iv
        ct = reader.read_exact(pack_off, blk_end)
    else:
        raw = reader.read_exact(pack_off + blk_start - 16, (blk_end - blk_start) + 16)
        iv = raw[:16]
        ct = raw[16:]
    pt = aes_cbc_decrypt(enc_key, iv, ct)
    rel_s = f_start - blk_start
    return pt[rel_s:rel_s + (f_end - f_start + 1)]


def parse_7z_archive(reader: MultiVolumeVirtualReader, password: str = "") -> dict:
    reader.initialize()
    sig_hdr = reader.read_exact(0, 32)
    if len(sig_hdr) < 32 or not sig_hdr.startswith(SIG_7Z):
        raise ArchiveError("UNSUPPORTED_ARCHIVE", "Invalid 7z signature header.")

    start_crc = struct.unpack_from("<I", sig_hdr, 8)[0]
    if (zlib.crc32(sig_hdr[12:32]) & 0xFFFFFFFF) != start_crc:
        raise ArchiveError("UNSUPPORTED_ARCHIVE", "Corrupted 7z start header CRC.")

    next_hdr_off, next_hdr_size, next_hdr_crc = struct.unpack_from("<QQI", sig_hdr, 12)
    expected_total = 32 + next_hdr_off + next_hdr_size
    if expected_total != reader.total_size:
        reader.verify_exact_total_size(expected_total)

    if next_hdr_size == 0 or next_hdr_size > 32 * 1024 * 1024:
        raise ArchiveError("UNSUPPORTED_ARCHIVE", "Invalid 7z header size: {}".format(next_hdr_size))

    hdr_bytes = reader.read_exact(32 + next_hdr_off, next_hdr_size)
    if len(hdr_bytes) != next_hdr_size:
        raise ArchiveError("UNSUPPORTED_ARCHIVE", "Incomplete 7z header (missing Usenet segments?).")
    if (zlib.crc32(hdr_bytes) & 0xFFFFFFFF) != next_hdr_crc:
        raise ArchiveError("UNSUPPORTED_ARCHIVE", "Corrupted 7z end header CRC (missing/corrupted final volume?).")

    pos = 0
    nid = hdr_bytes[pos]
    pos += 1
    header_encrypted = False

    if nid == 0x17:  # kEncodedHeader
        enc_info, _ = _7z_parse_streams_info(hdr_bytes, pos)
        if not enc_info["folders"] or not enc_info["pack_sizes"]:
            raise ArchiveError("UNSUPPORTED_ARCHIVE", "Empty 7z EncodedHeader.")
        efolder = enc_info["folders"][0]
        header_encrypted = any(c["id"] == b'\x06\xf1\x07\x01' for c in efolder["coders"])
        packed_hdr = reader.read_exact(32 + enc_info["pack_pos"], enc_info["pack_sizes"][0])
        hdr_bytes = _7z_decode_small_folder(packed_hdr, efolder, password)
        pos = 0
        nid = hdr_bytes[pos]
        pos += 1

    if nid != 0x01:
        if header_encrypted:
            raise ArchiveError("WRONG_PASSWORD", "Incorrect password for encrypted 7z archive.")
        raise ArchiveError("UNSUPPORTED_ARCHIVE", "Expected 7z kHeader (0x01), got 0x{:02x}".format(nid))

    main_streams = None
    files_info = None
    while pos < len(hdr_bytes):
        sec_id = hdr_bytes[pos]
        pos += 1
        if sec_id == 0x00:
            break
        elif sec_id == 0x02:
            while pos < len(hdr_bytes):
                apid = hdr_bytes[pos]
                pos += 1
                if apid == 0x00:
                    break
                asz, pos = _7z_read_u64(hdr_bytes, pos)
                pos += asz
        elif sec_id == 0x03:
            _, pos = _7z_parse_streams_info(hdr_bytes, pos)
        elif sec_id == 0x04:
            main_streams, pos = _7z_parse_streams_info(hdr_bytes, pos)
        elif sec_id == 0x05:
            files_info = _7z_parse_files_info(hdr_bytes, pos)
            pos = files_info[3]
        else:
            raise ArchiveError("UNSUPPORTED_ARCHIVE", "Unexpected 7z header section: 0x{:02x}".format(sec_id))

    if not main_streams or not files_info:
        raise ArchiveError("NO_VIDEO_IN_ARCHIVE", "No files found inside 7z archive.")

    num_files, empty_streams, names, _ = files_info
    folders = main_streams["folders"]
    pack_sizes = main_streams["pack_sizes"]
    cur_pack_off = 32 + main_streams["pack_pos"]

    substreams = []
    pack_idx = 0
    for f in folders:
        num_ps = len(f["packed_streams"])
        f_pack_sz = sum(pack_sizes[pack_idx:pack_idx + num_ps])
        pack_idx += num_ps
        sub_off = 0
        for ssz in f["substream_sizes"]:
            substreams.append({
                "folder": f,
                "folder_pack_offset": cur_pack_off,
                "folder_pack_size": f_pack_sz,
                "offset_in_folder": sub_off,
                "size": ssz,
            })
            sub_off += ssz
        cur_pack_off += f_pack_sz

    entries = []
    ss_i = 0
    for fi in range(num_files):
        if empty_streams[fi]:
            continue
        if ss_i >= len(substreams):
            break
        ss = substreams[ss_i]
        ss_i += 1
        fname = os.path.basename(names[fi].replace("\\", "/"))
        entries.append({
            "filename": fname,
            "full_name": names[fi],
            "size": ss["size"],
            "folder": ss["folder"],
            "folder_pack_offset": ss["folder_pack_offset"],
            "folder_pack_size": ss["folder_pack_size"],
            "offset_in_folder": ss["offset_in_folder"],
        })

    video_entries = [e for e in entries if _is_video_filename(e["filename"]) and e["size"] > 0]
    if not video_entries:
        video_entries = [e for e in entries if e["size"] > 10 * 1024 * 1024]
    video_entries.sort(key=lambda x: x["size"], reverse=True)

    if not video_entries:
        raise ArchiveError("NO_VIDEO_IN_ARCHIVE", "No video files found inside 7z archive.")

    playable = []
    compressed_codecs = []
    for e in video_entries:
        ordered = _7z_order_coders(e["folder"])
        non_streamable = [c["name"] for c, _ in ordered if c["id"] not in (b'\x00', b'\x06\xf1\x07\x01')]
        if non_streamable:
            compressed_codecs.extend(non_streamable)
            continue

        aes_coder = next((c for c, _ in ordered if c["id"] == b'\x06\xf1\x07\x01'), None)
        enc_key = None
        enc_iv = None
        if aes_coder is not None:
            if not password:
                raise ArchiveError("PASSWORD_REQUIRED", "This 7z archive is encrypted and requires a password.")
            if not has_aes_backend():
                raise ArchiveError("NO_AES_LIB", "Encrypted 7z archive requires script.module.pycryptodome in Kodi.")
            cycles, salt, enc_iv = _parse_7z_aes_props(aes_coder["props"])
            enc_key = _derive_7z_key(password, salt, cycles)

            if not header_encrypted and e["size"] >= 16:
                sample = _read_7z_entry_bytes(reader, e, enc_key, enc_iv, 0, min(64, e["size"]))
                low = e["filename"].lower()
                if low.endswith(".mkv") and not sample.startswith(b'\x1a\x45\xdf\xa3'):
                    raise ArchiveError("WRONG_PASSWORD", "Incorrect password for encrypted 7z archive.")
                if low.endswith(".mp4") and len(sample) >= 8 and sample[4:8] not in (b'ftyp', b'moov', b'mdat', b'free', b'wide'):
                    raise ArchiveError("WRONG_PASSWORD", "Incorrect password for encrypted 7z archive.")

        method_str = "7zAES + Store (AES-256)" if aes_coder is not None else "Store (Uncompressed)"
        playable.append({
            "filename": e["filename"],
            "size": e["size"],
            "encrypted": aes_coder is not None,
            "method": method_str,
            "folder_pack_offset": e["folder_pack_offset"],
            "folder_pack_size": e["folder_pack_size"],
            "offset_in_folder": e["offset_in_folder"],
            "enc_key": enc_key,
            "enc_iv": enc_iv,
        })

    if not playable:
        cname = ", ".join(sorted(set(compressed_codecs))) or "Compressed"
        raise ArchiveError(
            "COMPRESSED_ARCHIVE",
            "This 7z archive uses {} compression. Direct streaming requires uncompressed (Store/Copy) archives.".format(cname),
            method=cname,
        )

    return {
        "archive_type": "7z",
        "entries": playable,
    }


# ---------------------------------------------------------------------------
# RAR5 & RAR4 Format Parsers (Store + Encrypted Store, Single & Multi-Volume)
# ---------------------------------------------------------------------------

def _rar5_read_vint(buf: bytes, pos: int):
    val = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
    raise ArchiveError("UNSUPPORTED_ARCHIVE", "Truncated RAR5 vint.")


def _rar5_parse_volume_headers(vol_head_bytes: bytes, password: str = ""):
    if not vol_head_bytes.startswith(SIG_RAR5):
        raise ArchiveError("UNSUPPORTED_ARCHIVE", "Invalid RAR5 signature.")

    pos = len(SIG_RAR5)
    hdr_enc_key = None
    files = []

    while pos + 7 <= len(vol_head_bytes):
        block_start = pos
        if hdr_enc_key is not None:
            if pos + 32 > len(vol_head_bytes):
                break
            iv = vol_head_bytes[pos:pos + 16]
            pos += 16
            first_blk = aes_cbc_decrypt(hdr_enc_key, iv, vol_head_bytes[pos:pos + 16])
            hcrc = struct.unpack_from("<I", first_blk, 0)[0]
            hsize, hpos_rel = _rar5_read_vint(first_blk, 4)
            total_hdr_plain = hpos_rel + hsize
            total_hdr_enc = ((total_hdr_plain + 15) // 16) * 16
            if pos + total_hdr_enc > len(vol_head_bytes):
                break
            plain_hdr = aes_cbc_decrypt(hdr_enc_key, iv, vol_head_bytes[pos:pos + total_hdr_enc])
            pos += total_hdr_enc
            if (zlib.crc32(plain_hdr[4:total_hdr_plain]) & 0xFFFFFFFF) != hcrc:
                raise ArchiveError("WRONG_PASSWORD", "Incorrect password for encrypted RAR5 archive.")
            hbuf = plain_hdr[hpos_rel:total_hdr_plain]
            data_offset = pos
        else:
            hcrc = struct.unpack_from("<I", vol_head_bytes, pos)[0]
            hsize, p2 = _rar5_read_vint(vol_head_bytes, pos + 4)
            if p2 + hsize > len(vol_head_bytes):
                break
            if (zlib.crc32(vol_head_bytes[pos + 4:p2 + hsize]) & 0xFFFFFFFF) != hcrc:
                break
            hbuf = vol_head_bytes[p2:p2 + hsize]
            data_offset = p2 + hsize

        hp = 0
        htype, hp = _rar5_read_vint(hbuf, hp)
        hflags, hp = _rar5_read_vint(hbuf, hp)
        extra_size = 0
        data_size = 0
        if hflags & 0x0001:
            extra_size, hp = _rar5_read_vint(hbuf, hp)
        if hflags & 0x0002:
            data_size, hp = _rar5_read_vint(hbuf, hp)

        if htype == 4:  # Encryption header (-hp)
            if not password:
                raise ArchiveError("PASSWORD_REQUIRED", "This RAR5 archive has encrypted headers and requires a password.")
            if not has_aes_backend():
                raise ArchiveError("NO_AES_LIB", "Encrypted RAR5 archive requires script.module.pycryptodome in Kodi.")
            _enc_ver, hp = _rar5_read_vint(hbuf, hp)
            enc_flags, hp = _rar5_read_vint(hbuf, hp)
            kdf_count = hbuf[hp]
            hp += 1
            salt = hbuf[hp:hp + 16]
            hp += 16
            key, expected_chk = _derive_rar5_keys(password, salt, kdf_count)
            if enc_flags & 0x0001:
                stored_chk = hbuf[hp:hp + 8]
                if stored_chk != expected_chk:
                    raise ArchiveError("WRONG_PASSWORD", "Incorrect password for encrypted RAR5 archive.")
            hdr_enc_key = key

        elif htype == 2:  # File header
            file_flags, hp = _rar5_read_vint(hbuf, hp)
            unp_size, hp = _rar5_read_vint(hbuf, hp)
            _attrs, hp = _rar5_read_vint(hbuf, hp)
            if file_flags & 0x0002:
                hp += 4
            if file_flags & 0x0004:
                hp += 4
            comp_info, hp = _rar5_read_vint(hbuf, hp)
            _host_os, hp = _rar5_read_vint(hbuf, hp)
            name_len, hp = _rar5_read_vint(hbuf, hp)
            name = hbuf[hp:hp + name_len].decode("utf-8", errors="replace")
            hp += name_len

            file_enc = None
            if extra_size > 0 and hp < len(hbuf):
                extra_end = min(len(hbuf), hp + extra_size)
                ep = hp
                while ep < extra_end:
                    rsize, ep = _rar5_read_vint(hbuf, ep)
                    rec_end = min(extra_end, ep + rsize)
                    rtype, ep2 = _rar5_read_vint(hbuf, ep)
                    if rtype == 0x01:
                        _ever, ep2 = _rar5_read_vint(hbuf, ep2)
                        eflags, ep2 = _rar5_read_vint(hbuf, ep2)
                        ekdf = hbuf[ep2]
                        ep2 += 1
                        esalt = hbuf[ep2:ep2 + 16]
                        ep2 += 16
                        eiv = hbuf[ep2:ep2 + 16]
                        ep2 += 16
                        echk = hbuf[ep2:ep2 + 8] if (eflags & 0x0001) else None
                        file_enc = {"kdf": ekdf, "salt": esalt, "iv": eiv, "check": echk}
                    ep = rec_end

            is_dir = (file_flags & 0x0001) != 0
            method = (comp_info >> 7) & 0x07
            if not is_dir:
                files.append({
                    "filename": os.path.basename(name.replace("\\", "/")),
                    "full_name": name,
                    "unpacked_size": unp_size,
                    "method": method,
                    "data_offset": data_offset,
                    "data_size": data_size,
                    "split_before": (hflags & 0x0008) != 0,
                    "split_after": (hflags & 0x0010) != 0,
                    "file_enc": file_enc,
                })

        elif htype == 5:
            break

        next_pos = data_offset + data_size
        if next_pos <= block_start or next_pos >= len(vol_head_bytes):
            break
        pos = next_pos

    return files


def _rar4_parse_volume_headers(vol_head_bytes: bytes, password: str = ""):
    if not vol_head_bytes.startswith(SIG_RAR4):
        raise ArchiveError("UNSUPPORTED_ARCHIVE", "Invalid RAR4 signature.")

    pos = len(SIG_RAR4)
    files = []

    while pos + 7 <= len(vol_head_bytes):
        _hcrc, htype, hflags, hsize = struct.unpack_from("<HBHH", vol_head_bytes, pos)
        if hsize < 7 or pos + hsize > len(vol_head_bytes):
            break

        if htype == 0x73:
            if hflags & 0x0080:
                raise ArchiveError(
                    "UNSUPPORTED_ARCHIVE",
                    "RAR4 archives with encrypted filenames (-hp) are not supported; RAR5 and 7z encrypted headers are supported."
                )
            pos += hsize
            continue

        elif htype == 0x74:
            if pos + 32 > len(vol_head_bytes):
                break
            pack_low, unp_low, _os, _fcrc, _ftime, _unp_ver, method, name_sz, _attr = struct.unpack_from(
                "<IIBIIBBHI", vol_head_bytes, pos + 7
            )
            p = pos + 32
            pack_high = 0
            unp_high = 0
            if hflags & 0x0100:
                pack_high, unp_high = struct.unpack_from("<II", vol_head_bytes, p)
                p += 8
            raw_name = vol_head_bytes[p:p + name_sz]
            p += name_sz
            if hflags & 0x0200 and b'\x00' in raw_name:
                name = raw_name.split(b'\x00', 1)[0].decode("utf-8", errors="replace")
            else:
                name = raw_name.decode("utf-8", errors="replace")

            salt = None
            if hflags & 0x0400:
                salt = vol_head_bytes[p:p + 8]
                p += 8

            pack_size = (pack_high << 32) | pack_low
            unp_size = (unp_high << 32) | unp_low
            is_dir = ((hflags & 0x00E0) == 0x00E0)
            data_offset = pos + hsize

            if not is_dir:
                files.append({
                    "filename": os.path.basename(name.replace("\\", "/")),
                    "full_name": name,
                    "unpacked_size": unp_size,
                    "method": 0 if method == 0x30 else method,
                    "data_offset": data_offset,
                    "data_size": pack_size,
                    "split_before": (hflags & 0x0001) != 0,
                    "split_after": (hflags & 0x0002) != 0,
                    "rar4_encrypted": (hflags & 0x0004) != 0,
                    "rar4_salt": salt,
                })

            next_pos = data_offset + pack_size
            if next_pos <= pos or next_pos >= len(vol_head_bytes):
                break
            pos = next_pos

        elif htype == 0x7B:
            break
        else:
            add_sz = 0
            if (hflags & 0x8000) and pos + 11 <= len(vol_head_bytes):
                add_sz = struct.unpack_from("<I", vol_head_bytes, pos + 7)[0]
            next_pos = pos + hsize + add_sz
            if next_pos <= pos or next_pos >= len(vol_head_bytes):
                break
            pos = next_pos

    return files


def parse_rar_archive(reader: MultiVolumeVirtualReader, password: str = "", rar_ver: str = "rar5") -> dict:
    reader.initialize()
    parse_fn = _rar5_parse_volume_headers if rar_ver == "rar5" else _rar4_parse_volume_headers

    head0 = reader.read_volume_range(0, 0, min(65536, reader.vol_sizes[0]))
    files0 = parse_fn(head0, password)
    if not files0:
        raise ArchiveError("NO_VIDEO_IN_ARCHIVE", "No files found in {} archive.".format(rar_ver.upper()))

    videos = [f for f in files0 if _is_video_filename(f["filename"]) and f["unpacked_size"] > 0]
    if not videos:
        videos = [f for f in files0 if f["unpacked_size"] > 10 * 1024 * 1024]
    videos.sort(key=lambda x: x["unpacked_size"], reverse=True)
    if not videos:
        raise ArchiveError("NO_VIDEO_IN_ARCHIVE", "No video files found in {} archive.".format(rar_ver.upper()))

    playable = []
    compressed_found = False

    for vf in videos:
        if vf["method"] != 0:
            compressed_found = True
            continue

        enc_key = None
        enc_iv = None
        is_enc = False
        if rar_ver == "rar5" and vf.get("file_enc"):
            if not password:
                raise ArchiveError("PASSWORD_REQUIRED", "This RAR5 archive is encrypted and requires a password.")
            if not has_aes_backend():
                raise ArchiveError("NO_AES_LIB", "Encrypted RAR5 archive requires script.module.pycryptodome in Kodi.")
            fe = vf["file_enc"]
            enc_key, exp_chk = _derive_rar5_keys(password, fe["salt"], fe["kdf"])
            if fe.get("check") and fe["check"] != exp_chk:
                raise ArchiveError("WRONG_PASSWORD", "Incorrect password for encrypted RAR5 archive.")
            enc_iv = fe["iv"]
            is_enc = True
        elif rar_ver == "rar4" and vf.get("rar4_encrypted"):
            if not password:
                raise ArchiveError("PASSWORD_REQUIRED", "This RAR4 archive is encrypted and requires a password.")
            if not has_aes_backend():
                raise ArchiveError("NO_AES_LIB", "Encrypted RAR4 archive requires script.module.pycryptodome in Kodi.")
            if not vf.get("rar4_salt"):
                raise ArchiveError("UNSUPPORTED_ARCHIVE", "Legacy RAR2 encryption without salt is not supported.")
            enc_key, enc_iv = _derive_rar4_key_iv(password, vf["rar4_salt"])
            is_enc = True

        unpacked_size = vf["unpacked_size"]
        expected_packed = ((unpacked_size + 15) // 16) * 16 if is_enc else unpacked_size
        slices = [(0, vf["data_offset"], vf["data_size"], True)]

        if vf["split_after"] and reader.num_volumes > 1:
            def _find_continuation(vidx):
                hb = reader.read_volume_range(vidx, 0, min(65536, reader.vol_sizes[vidx]))
                fs = parse_fn(hb, password)
                for c in fs:
                    if c["full_name"] == vf["full_name"] or c["split_before"]:
                        return c
                return fs[0] if fs else None

            if reader.num_volumes == 2:
                c1 = _find_continuation(1)
                if c1:
                    slices.append((1, c1["data_offset"], c1["data_size"], True))
            else:
                c1 = _find_continuation(1)
                clast = _find_continuation(reader.num_volumes - 1)
                if not c1 or not clast:
                    raise ArchiveError("UNSUPPORTED_ARCHIVE", "Missing continuation volume in multi-volume RAR.")
                slices.append((1, c1["data_offset"], c1["data_size"], True))
                middle_cnt = reader.num_volumes - 3
                assumed_total = vf["data_size"] + c1["data_size"] + (middle_cnt * c1["data_size"]) + clast["data_size"]
                if assumed_total == expected_packed or abs(assumed_total - expected_packed) <= 16:
                    for vi in range(2, reader.num_volumes - 1):
                        slices.append((vi, c1["data_offset"], c1["data_size"], False))
                    slices.append((reader.num_volumes - 1, clast["data_offset"], clast["data_size"], True))
                else:
                    futs = [(vi, reader._executor.submit(_find_continuation, vi)) for vi in range(2, reader.num_volumes - 1)]
                    for vi, fut in futs:
                        ci = fut.result()
                        if ci:
                            slices.append((vi, ci["data_offset"], ci["data_size"], True))
                    slices.append((reader.num_volumes - 1, clast["data_offset"], clast["data_size"], True))

        method_str = "{} Store ({})".format(
            rar_ver.upper(),
            "AES-256" if (is_enc and rar_ver == "rar5") else ("AES-128" if is_enc else "Uncompressed"),
        )
        playable.append({
            "filename": vf["filename"],
            "full_name": vf["full_name"],
            "size": unpacked_size,
            "encrypted": is_enc,
            "method": method_str,
            "slices": slices,
            "enc_key": enc_key,
            "enc_iv": enc_iv,
            "rar_ver": rar_ver,
            "password": password,
        })

    if not playable:
        if compressed_found:
            raise ArchiveError(
                "COMPRESSED_ARCHIVE",
                "This {} archive uses compression (not Store). Direct seekable streaming requires uncompressed RAR archives.".format(rar_ver.upper()),
                method="{} Compressed".format(rar_ver.upper()),
            )
        raise ArchiveError("NO_VIDEO_IN_ARCHIVE", "No playable video files found in RAR archive.")

    return {
        "archive_type": rar_ver,
        "entries": playable,
    }


# ---------------------------------------------------------------------------
# Unified Stream Session for HTTP Proxy (7z / RAR / Split Raw Video)
# ---------------------------------------------------------------------------

class ArchiveStreamSession:
    """Drop-in equivalent of NZBStreamSession serving an archived or split video stream."""

    def __init__(self, token: str, reader: MultiVolumeVirtualReader, archive_type: str,
                 entry: dict, nzb_path: str = "", meta: dict = None):
        self.token = token
        self.reader = reader
        self.archive_type = archive_type
        self.entry = entry
        self.filename = entry["filename"]
        self.total_size = int(entry["size"])
        self.encrypted = bool(entry.get("encrypted", False))
        self.method = entry.get("method", "Store")
        self.nzb_path = nzb_path
        self.meta = meta or {}

        self._slice_lock = threading.Lock()
        self._slices = [list(s) for s in entry.get("slices", [])]
        self._slice_offsets = []
        if self._slices:
            acc = 0
            for s in self._slices:
                self._slice_offsets.append(acc)
                acc += s[2]
            self._packed_total = acc
        else:
            self._packed_total = entry.get("folder_pack_size") or self.total_size

    def ensure_initialized(self):
        self.reader.initialize()

    def _ensure_rar_slice_verified(self, slice_idx: int):
        s = self._slices[slice_idx]
        if s[3]:
            return s[0], s[1], s[2]
        with self._slice_lock:
            s = self._slices[slice_idx]
            if not s[3]:
                vidx = s[0]
                hb = self.reader.read_volume_range(vidx, 0, min(65536, self.reader.vol_sizes[vidx]), prefetch=True)
                parse_fn = _rar5_parse_volume_headers if self.archive_type == "rar5" else _rar4_parse_volume_headers
                fs = parse_fn(hb, self.entry.get("password", ""))
                target = None
                for c in fs:
                    if c["full_name"] == self.entry.get("full_name") or c["split_before"]:
                        target = c
                        break
                if target:
                    s[1] = target["data_offset"]
                    s[2] = target["data_size"]
                s[3] = True
            return s[0], s[1], s[2]

    def _iter_packed_bytes(self, p_start: int, p_end: int):
        if p_start > p_end:
            return
        if self.archive_type == "split_raw":
            for chunk in self.reader.iter_range(p_start, p_end):
                yield chunk
            return

        if self.archive_type == "7z":
            base_off = self.entry["folder_pack_offset"]
            for chunk in self.reader.iter_range(base_off + p_start, base_off + p_end):
                yield chunk
            return

        pos = p_start
        while pos <= p_end and pos < self._packed_total:
            si = bisect.bisect_right(self._slice_offsets, pos) - 1
            s_start = self._slice_offsets[si]
            vidx, data_off, data_sz = self._ensure_rar_slice_verified(si)
            s_end = s_start + data_sz - 1
            local_s = data_off + (pos - s_start)
            local_e = data_off + (min(p_end, s_end) - s_start)
            for chunk in self.reader.iter_volume_range(vidx, local_s, local_e):
                yield chunk
                pos += len(chunk)

    def _read_packed_exact(self, p_start: int, length: int) -> bytes:
        out = bytearray()
        for chunk in self._iter_packed_bytes(p_start, p_start + length - 1):
            out.extend(chunk)
        return bytes(out)

    def iter_range(self, start: int, end: int):
        self.ensure_initialized()
        if start > end or start >= self.total_size:
            return
        end = min(end, self.total_size - 1)

        base_in_stream = self.entry.get("offset_in_folder", 0) if self.archive_type == "7z" else 0
        f_start = base_in_stream + start
        f_end = base_in_stream + end

        enc_key = self.entry.get("enc_key")
        enc_iv = self.entry.get("enc_iv")

        if enc_key is None:
            for chunk in self._iter_packed_bytes(f_start, f_end):
                yield chunk
            return

        blk_start = (f_start // 16) * 16
        blk_end = ((f_end // 16) + 1) * 16 - 1
        skip_front = f_start - blk_start
        remaining_out = f_end - f_start + 1

        if blk_start == 0:
            cur_iv = enc_iv
        else:
            cur_iv = self._read_packed_exact(blk_start - 16, 16)
            if len(cur_iv) != 16:
                return

        decryptor = _StreamingAESCBCDecryptor(enc_key, cur_iv)
        carry = bytearray()
        try:
            for raw_chunk in self._iter_packed_bytes(blk_start, blk_end):
                if remaining_out <= 0:
                    break
                if carry:
                    carry.extend(raw_chunk)
                    buf = bytes(carry)
                    carry.clear()
                else:
                    buf = raw_chunk

                rem = len(buf) % 16
                if rem:
                    carry.extend(buf[-rem:])
                    buf = buf[:-rem]
                if not buf:
                    continue

                ta0 = time.monotonic()
                pt = decryptor.decrypt(buf)
                ta1 = time.monotonic()
                with self.reader._perf_lock:
                    self.reader._perf_aes_s += (ta1 - ta0)
                    self.reader._perf_aes_calls += 1

                if skip_front:
                    if skip_front >= len(pt):
                        skip_front -= len(pt)
                        continue
                    pt = pt[skip_front:]
                    skip_front = 0

                if len(pt) > remaining_out:
                    pt = pt[:remaining_out]
                if pt:
                    yield pt
                    remaining_out -= len(pt)
        finally:
            decryptor.close()

    def close(self):
        self.reader.close()
