# -*- coding: utf-8 -*-
"""Local HTTP streaming proxy with Range support, segment caching & parallel prefetch."""

import hashlib
import json
import mimetypes
import re
import socket
import sys
import threading
import time
import urllib.parse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from resources.lib.priority_pool import PriorityFetchPool
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import xbmc
import xbmcaddon

from resources.lib.nntp_pool import MultiServerPool
from resources.lib.yenc import decode_yenc
from resources.lib.archive_stream import (
    _AES_BACKEND,
    ArchiveError,
    ArchiveStreamSession,
    MultiVolumeVirtualReader,
    detect_magic,
    parse_7z_archive,
    parse_rar_archive,
)

ADDON_ID = "plugin.video.localnzb"
LOG_PREFIX = "[LocalNZB-Proxy]"

_RE_RANGE = re.compile(r'bytes=(\d*)-(\d*)')


def _log(msg, level=xbmc.LOGINFO):
    xbmc.log("{} {}".format(LOG_PREFIX, msg), level)


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def process_request(self, request, client_address):
        try:
            request.settimeout(60)
            request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass
        super().process_request(request, client_address)

    def handle_error(self, request, client_address):
        exc_type, exc_val, _ = sys.exc_info()
        if exc_type and issubclass(exc_type, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, OSError)):
            return
        _log("HTTP server error from {}: {}".format(client_address, exc_val), xbmc.LOGWARNING)


class NZBStreamSession:
    def __init__(self, token: str, file_info: dict, pool: MultiServerPool,
                 prefetch_count: int = 16, cache_size: int = 32,
                 preloaded_seg0=None):
        self.token = token
        self.filename = file_info['filename']
        self.nzb_path = file_info.get('nzb_path', '')
        self.meta = file_info.get('meta') or {}
        self.segments = file_info['segments']
        self.pool = pool
        self.prefetch_count = max(1, int(prefetch_count))
        self.cache_size = max(24, int(cache_size), self.prefetch_count + 16)
        self._preloaded_seg0 = preloaded_seg0

        self.total_size = None
        self.seg_size = None
        self._init_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._cache = OrderedDict()
        self._last_stream_seg = 0
        self._fetch_pool = PriorityFetchPool(max_workers=min(48, max(8, self.prefetch_count + 4)))

    def start_background_warmup(self):
        """Pre-warm stream init + head/tail segments immediately after /register."""
        threading.Thread(target=self._safe_warmup, daemon=True).start()

    def _safe_warmup(self):
        try:
            self.ensure_initialized()
        except Exception:
            pass

    def ensure_initialized(self):
        if self.total_size is not None:
            return
        with self._init_lock:
            if self.total_size is not None:
                return
            nseg = len(self.segments)
            last_idx = nseg - 1

            # Kick off parallel head + tail warmup immediately so MKV Cues / MP4 moov
            # and initial playback frames are already downloading concurrently.
            fut_tail = None
            if nseg > 1:
                fut_tail = self._fetch_pool.submit(
                    last_idx, lambda i=last_idx: self._load_segment_with_meta(i),
                    priority=2, is_prefetch=False,
                )
            if nseg > 3:
                prev_tail = last_idx - 1
                self._fetch_pool.submit(
                    prev_tail, lambda i=prev_tail: self._load_segment(i),
                    priority=10, is_prefetch=True,
                )
            if nseg > 2:
                self._fetch_pool.submit(
                    1, lambda: self._load_segment(1),
                    priority=3, is_prefetch=True,
                )

            if self._preloaded_seg0 is not None:
                first_data, meta = self._preloaded_seg0
                self._preloaded_seg0 = None
                self._put_cache(0, first_data)
            else:
                fut0 = self._fetch_pool.submit(
                    0, lambda: self._load_segment_with_meta(0),
                    priority=0, is_prefetch=False,
                )
                first_data, meta = fut0.result()

            if meta.get('size'):
                self.total_size = int(meta['size'])
            if meta.get('begin') and meta.get('end'):
                self.seg_size = int(meta['end']) - int(meta['begin']) + 1
            else:
                self.seg_size = len(first_data)

            if nseg == 1:
                self.total_size = len(first_data)
                self.seg_size = len(first_data)
            elif not self.total_size:
                last_data, last_meta = fut_tail.result()
                if last_meta.get('end'):
                    self.total_size = int(last_meta['end'])
                else:
                    self.total_size = self.seg_size * last_idx + len(last_data)

            # Warm up first few sequential playback segments in background
            warm_end = min(nseg, min(self.prefetch_count, 8) + 1)
            for wi in range(2, warm_end):
                self._schedule_one_prefetch(wi, priority=15 + wi)

            _log("Initialized stream '{}' | total_size={} bytes | seg_size={} | segments={}".format(
                self.filename, self.total_size, self.seg_size, nseg
            ))

    def _fetch_and_decode(self, idx: int):
        msgid = self.segments[idx]['msgid']
        raw = self.pool.fetch_body(msgid)
        data, meta = decode_yenc(raw)
        return data, meta

    def _put_cache(self, idx: int, data: bytes):
        with self._cache_lock:
            self._cache[idx] = data
            self._cache.move_to_end(idx)
            while len(self._cache) > self.cache_size:
                self._cache.popitem(last=False)

    def _load_segment_with_meta(self, idx: int):
        data, meta = self._fetch_and_decode(idx)
        self._put_cache(idx, data)
        return data, meta

    def _load_segment(self, idx: int) -> bytes:
        with self._cache_lock:
            if idx in self._cache:
                self._cache.move_to_end(idx)
                return self._cache[idx]
        data, _ = self._fetch_and_decode(idx)
        self._put_cache(idx, data)
        return data

    def _schedule_one_prefetch(self, idx: int, priority: int, epoch: int = None):
        with self._cache_lock:
            if idx in self._cache:
                return
        self._fetch_pool.submit(
            idx, lambda i=idx: self._load_segment(i),
            priority=priority, is_prefetch=True, epoch=epoch,
        )

    def _schedule_prefetch(self, start_idx: int, max_end_seg: int = None, epoch: int = None):
        limit = min(len(self.segments), start_idx + self.prefetch_count)
        if max_end_seg is not None:
            limit = min(limit, max_end_seg + 1)
        for dist, i in enumerate(range(start_idx, limit), start=1):
            self._schedule_one_prefetch(i, priority=dist, epoch=epoch)

    def get_segment(self, idx: int, max_end_seg: int = None, epoch: int = None) -> bytes:
        with self._cache_lock:
            cached = self._cache.get(idx)
            if cached is not None:
                self._cache.move_to_end(idx)

        # Demand read jumps straight to priority=0 before scheduling lookahead
        if cached is not None:
            self._schedule_prefetch(idx + 1, max_end_seg=max_end_seg, epoch=epoch)
            return cached

        fut = self._fetch_pool.submit(
            idx, lambda i=idx: self._load_segment(i),
            priority=0, is_prefetch=False, epoch=epoch,
        )
        self._schedule_prefetch(idx + 1, max_end_seg=max_end_seg, epoch=epoch)
        res = fut.result()
        return res[0] if isinstance(res, tuple) else res

    def iter_range(self, start: int, end: int):
        self.ensure_initialized()
        if start > end or start >= self.total_size:
            return
        end = min(end, self.total_size - 1)
        req_len = end - start + 1
        start_seg = start // self.seg_size
        end_seg = end // self.seg_size
        probe_thresh = min(2 * 1024 * 1024, max(1024, self.total_size // 4))
        is_small_probe = (req_len <= probe_thresh)

        # Detect a real seek (not a small metadata/tail probe) and drop stale prefetches
        if not is_small_probe:
            prev = self._last_stream_seg
            if prev is not None and (start_seg < prev - 1 or start_seg > prev + 4):
                self._fetch_pool.bump_epoch()
            self._last_stream_seg = start_seg

        cur_epoch = self._fetch_pool.epoch
        max_prefetch_seg = end_seg if is_small_probe else None
        pos = start

        while pos <= end:
            seg_idx = pos // self.seg_size
            if seg_idx >= len(self.segments):
                break
            if not is_small_probe:
                self._last_stream_seg = seg_idx
            seg_offset = pos - (seg_idx * self.seg_size)
            seg_data = self.get_segment(seg_idx, max_end_seg=max_prefetch_seg, epoch=cur_epoch)
            if seg_offset >= len(seg_data):
                break
            take = min(len(seg_data) - seg_offset, end - pos + 1)
            yield seg_data[seg_offset:seg_offset + take]
            pos += take

    def close(self):
        try:
            self._fetch_pool.shutdown()
        except Exception:
            pass
        with self._cache_lock:
            self._cache.clear()


class ProxyState:
    def __init__(self):
        self.lock = threading.Lock()
        self.sessions = OrderedDict()
        self.pool = None
        self.prefetch_segments = 16
        self.cache_segments = 32
        self._cfg_fingerprint = None
        self.reload_settings(force=True)

    def reload_settings(self, force: bool = False) -> bool:
        addon = xbmcaddon.Addon(ADDON_ID)
        timeout = int(addon.getSetting("socket_timeout") or 15)
        raw_conns = max(1, int(addon.getSetting("nntp_connections") or 16))
        raw_prefetch = max(1, int(addon.getSetting("prefetch_segments") or 16))
        raw_cache = max(4, int(addon.getSetting("cache_segments") or 32))

        # Auto-tune protection: prevent legacy prefetch=4 from leaving 12+ connections idle
        eff_prefetch = max(raw_prefetch, min(raw_conns, 24))
        eff_cache = max(raw_cache, eff_prefetch + 16, 32)

        primary_cfg = {
            'host': addon.getSetting("nntp_host").strip(),
            'port': int(addon.getSetting("nntp_port") or 563),
            'use_ssl': addon.getSetting("nntp_ssl").lower() == 'true',
            'user': addon.getSetting("nntp_user").strip(),
            'password': addon.getSetting("nntp_pass"),
            'max_conns': raw_conns,
            'timeout': timeout,
        }

        backup_cfg = None
        if addon.getSetting("backup_enabled").lower() == 'true':
            b_host = addon.getSetting("backup_host").strip()
            if b_host:
                backup_cfg = {
                    'host': b_host,
                    'port': int(addon.getSetting("backup_port") or 563),
                    'use_ssl': addon.getSetting("backup_ssl").lower() == 'true',
                    'user': addon.getSetting("backup_user").strip(),
                    'password': addon.getSetting("backup_pass"),
                    'max_conns': int(addon.getSetting("backup_connections") or 4),
                    'timeout': timeout,
                }

        fp = (
            tuple(sorted(primary_cfg.items())),
            tuple(sorted(backup_cfg.items())) if backup_cfg else None,
            eff_prefetch,
            eff_cache,
        )

        with self.lock:
            if not force and self._cfg_fingerprint == fp and self.pool is not None:
                return False
            self._cfg_fingerprint = fp
            self.prefetch_segments = eff_prefetch
            self.cache_segments = eff_cache
            if self.pool:
                self.pool.close_all()
            self.pool = MultiServerPool(primary_cfg, backup_cfg)
            for s in self.sessions.values():
                s.close()
            self.sessions.clear()

        tune_note = " (auto-tuned from {})".format(raw_prefetch) if eff_prefetch != raw_prefetch else ""
        _log("Config active: host={}:{} ssl={} conns={} prefetch={}{} cache={}".format(
            primary_cfg.get('host') or 'none',
            primary_cfg.get('port'),
            primary_cfg.get('use_ssl'),
            primary_cfg.get('max_conns'),
            eff_prefetch,
            tune_note,
            eff_cache,
        ))
        return True

    def register_file(self, file_info: dict, preloaded_seg0=None) -> str:
        raw_key = (file_info['filename'] + str(len(file_info['segments'])) +
                   file_info['segments'][0]['msgid']).encode('utf-8', errors='ignore')
        token = hashlib.md5(raw_key).hexdigest()
        created = None
        with self.lock:
            if token not in self.sessions:
                if len(self.sessions) >= 5:
                    _, old = self.sessions.popitem(last=False)
                    old.close()
                sess = NZBStreamSession(
                    token=token,
                    file_info=file_info,
                    pool=self.pool,
                    prefetch_count=self.prefetch_segments,
                    cache_size=self.cache_segments,
                    preloaded_seg0=preloaded_seg0,
                )
                self.sessions[token] = sess
                created = sess
            else:
                if file_info.get('nzb_path'):
                    self.sessions[token].nzb_path = file_info['nzb_path']
                if file_info.get('meta'):
                    self.sessions[token].meta = file_info['meta']
                self.sessions.move_to_end(token)
        if created is not None:
            created.start_background_warmup()
        return token

    def register_archive(self, archive_req: dict) -> dict:
        """Inspect and register a multi-volume 7z / RAR / split archive set."""
        volumes = archive_req.get("volumes") or []
        if not volumes:
            raise ArchiveError("NO_VIDEO_IN_ARCHIVE", "Empty archive volume list.")
        password = archive_req.get("password") or ""
        nzb_path = archive_req.get("nzb_path") or ""
        meta = archive_req.get("meta") or {}
        file_index = int(archive_req.get("file_index") or 0)
        set_name = archive_req.get("name") or volumes[0].get("filename") or "archive"

        first_id = volumes[0]["segments"][0]["msgid"] if volumes[0].get("segments") else ""
        last_id = volumes[-1]["segments"][-1]["msgid"] if volumes[-1].get("segments") else ""
        base_key = "{}|{}|{}|{}|{}".format(set_name, len(volumes), first_id, last_id, password)
        tok_raw = "{}|idx={}".format(base_key, file_index).encode("utf-8", errors="ignore")
        token = hashlib.md5(tok_raw).hexdigest()

        with self.lock:
            existing = self.sessions.get(token)
            if existing and isinstance(existing, ArchiveStreamSession):
                if nzb_path:
                    existing.nzb_path = nzb_path
                if meta:
                    existing.meta = meta
                self.sessions.move_to_end(token)
                return {
                    "ok": True,
                    "token": token,
                    "archive_type": existing.archive_type,
                    "encrypted": existing.encrypted,
                    "method": existing.method,
                    "selected_filename": existing.filename,
                    "selected_size": existing.total_size,
                    "video_files": [{"index": file_index, "filename": existing.filename, "size": existing.total_size}],
                }

        reader = MultiVolumeVirtualReader(
            volumes=volumes,
            pool=self.pool,
            prefetch_count=self.prefetch_segments,
            cache_size=max(16, self.cache_segments),
        )
        try:
            reader.initialize()
            head_bytes = reader.read_volume_range(0, 0, min(1024, reader.vol_sizes[0]))
            magic = detect_magic(head_bytes)
            _log("Archive '{}' ({} vol) detected magic={}".format(set_name, len(volumes), magic))

            if magic == "7z":
                parsed = parse_7z_archive(reader, password=password)
                arc_type = "7z"
                entries = parsed["entries"]
            elif magic in ("rar5", "rar4"):
                parsed = parse_rar_archive(reader, password=password, rar_ver=magic)
                arc_type = magic
                entries = parsed["entries"]
            elif magic in ("mkv", "mp4", "avi", "ts", "m2ts"):
                ext = "." + magic
                vname = set_name if set_name.lower().endswith(ext) else (set_name + ext)
                arc_type = "split_raw"
                entries = [{
                    "filename": vname,
                    "size": reader.total_size,
                    "encrypted": False,
                    "method": "Split Raw Video",
                }]
            else:
                raise ArchiveError(
                    "UNSUPPORTED_ARCHIVE",
                    "Unrecognized archive/file format inside NZB (magic={}).".format(head_bytes[:8].hex())
                )

            if file_index < 0 or file_index >= len(entries):
                file_index = 0
            chosen = entries[file_index]
            sess = ArchiveStreamSession(
                token=token,
                reader=reader,
                archive_type=arc_type,
                entry=chosen,
                nzb_path=nzb_path,
                meta=meta,
            )
            with self.lock:
                if len(self.sessions) >= 5:
                    _, old = self.sessions.popitem(last=False)
                    old.close()
                self.sessions[token] = sess
                self.sessions.move_to_end(token)

            _log("Registered archive session '{}' | type={} | method={} | size={} bytes".format(
                chosen["filename"], arc_type, chosen.get("method", ""), chosen["size"]
            ))
            return {
                "ok": True,
                "token": token,
                "archive_type": arc_type,
                "encrypted": bool(chosen.get("encrypted", False)),
                "method": chosen.get("method", "Store"),
                "selected_filename": chosen["filename"],
                "selected_size": chosen["size"],
                "video_files": [
                    {"index": i, "filename": e["filename"], "size": e["size"]}
                    for i, e in enumerate(entries)
                ],
            }
        except Exception:
            reader.close()
            raise

    def register_probe(self, probe_req: dict) -> dict:
        """Probe an obfuscated file (no recognized extension) via Magic Bytes."""
        file_info = probe_req.get("file_info") or {}
        if not file_info.get("segments"):
            raise ArchiveError("NO_VIDEO_IN_ARCHIVE", "No segments in probed file.")
        nzb_path = probe_req.get("nzb_path") or ""
        meta = probe_req.get("meta") or {}
        password = probe_req.get("password") or ""
        fallback_name = probe_req.get("fallback_name") or file_info.get("filename") or "video"

        raw = self.pool.fetch_body(file_info["segments"][0]["msgid"])
        head_data, head_meta = decode_yenc(raw)
        magic = detect_magic(head_data[:1024])
        _log("Probed obfuscated file '{}' -> magic={}".format(file_info.get("filename", ""), magic))

        if magic in ("7z", "rar5", "rar4"):
            return self.register_archive({
                "name": fallback_name,
                "volumes": [file_info],
                "password": password,
                "nzb_path": nzb_path,
                "meta": meta,
            })

        if magic in ("mkv", "mp4", "avi", "ts", "m2ts"):
            ext = "." + magic
            base = fallback_name[:-4] if fallback_name.lower().endswith(".nzb") else fallback_name
            vname = base if base.lower().endswith(ext) else (base + ext)
            fcopy = dict(file_info)
            fcopy["filename"] = vname
            fcopy["nzb_path"] = nzb_path
            fcopy["meta"] = meta
            token = self.register_file(fcopy, preloaded_seg0=(head_data, head_meta))
            return {
                "ok": True,
                "token": token,
                "archive_type": "direct_obfuscated",
                "encrypted": False,
                "method": "Direct Video (Obfuscated Name)",
                "selected_filename": vname,
                "selected_size": fcopy.get("estimated_size", 0),
                "video_files": [{"index": 0, "filename": vname, "size": fcopy.get("estimated_size", 0)}],
            }

        raise ArchiveError(
            "UNSUPPORTED_ARCHIVE",
            "Could not identify video or supported archive format in obfuscated NZB."
        )

    def get_session(self, token: str):
        with self.lock:
            return self.sessions.get(token)

    def shutdown(self):
        with self.lock:
            for s in self.sessions.values():
                s.close()
            self.sessions.clear()
            if self.pool:
                self.pool.close_all()


def _make_handler(state: ProxyState):
    class NZBRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            super().setup()
            self.close_connection = True

        def end_headers(self):
            self.send_header("Connection", "close")
            super().end_headers()

        def log_message(self, fmt, *args):
            pass

        def _send_json(self, code: int, obj: dict):
            resp = json.dumps(obj).encode('utf-8')
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def do_POST(self):
            if self.path == "/register":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    body = self.rfile.read(length)
                    file_info = json.loads(body.decode('utf-8'))
                    token = state.register_file(file_info)
                    self._send_json(200, {"token": token})
                except Exception as e:
                    _log("Register error: {}".format(e), xbmc.LOGERROR)
                    self.send_error(500, str(e))
                return

            if self.path in ("/register_archive", "/register_probe"):
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    body = self.rfile.read(length)
                    req_obj = json.loads(body.decode('utf-8'))
                    if self.path == "/register_archive":
                        res = state.register_archive(req_obj)
                    else:
                        res = state.register_probe(req_obj)
                    self._send_json(200, res)
                except ArchiveError as ae:
                    _log("Archive error [{}]: {}".format(ae.code, ae.message), xbmc.LOGWARNING)
                    self._send_json(200, {
                        "ok": False,
                        "error_code": ae.code,
                        "method": ae.method,
                        "message": ae.message,
                    })
                except Exception as e:
                    _log("Archive register error: {}".format(e), xbmc.LOGERROR)
                    self._send_json(200, {
                        "ok": False,
                        "error_code": "PROXY_ERROR",
                        "message": str(e),
                    })
                return

            self.send_error(404)

        def do_HEAD(self):
            self._handle_stream(head_only=True)

        def do_GET(self):
            if self.path == "/health":
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"OK")
                return
            self._handle_stream(head_only=False)

        def _handle_stream(self, head_only=False):
            parsed = urllib.parse.urlparse(self.path)
            parts = [p for p in parsed.path.split('/') if p]
            if len(parts) < 2 or parts[0] != 'stream':
                self.send_error(404)
                return

            token = parts[1]
            session = state.get_session(token)
            if not session:
                self.send_error(404, "Stream session not found")
                return

            try:
                session.ensure_initialized()
            except Exception as e:
                _log("Stream init failed: {}".format(e), xbmc.LOGERROR)
                self.send_error(502, "Usenet error: {}".format(e))
                return

            total = session.total_size
            ctype, _ = mimetypes.guess_type(session.filename)
            if not ctype:
                ctype = "video/x-matroska" if session.filename.lower().endswith('.mkv') else "application/octet-stream"

            range_header = self.headers.get("Range")
            if range_header:
                m = _RE_RANGE.search(range_header)
                if m:
                    s_str, e_str = m.group(1), m.group(2)
                    if s_str:
                        start = int(s_str)
                        end = int(e_str) if e_str else total - 1
                    else:
                        suffix = int(e_str)
                        start = max(0, total - suffix)
                        end = total - 1
                    end = min(end, total - 1)
                    if start >= total or start > end:
                        self.send_response(416)
                        self.send_header("Content-Range", "bytes */{}".format(total))
                        self.end_headers()
                        return

                    content_len = end - start + 1
                    self.send_response(206)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", "bytes {}-{}/{}".format(start, end, total))
                    self.send_header("Content-Length", str(content_len))
                    self.end_headers()
                else:
                    start, end = 0, total - 1
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(total))
                    self.end_headers()
            else:
                start, end = 0, total - 1
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(total))
                self.end_headers()

            if head_only:
                return

            # Disable socket timeout while streaming so long Kodi pauses never cut off the response
            try:
                self.request.settimeout(None)
            except Exception:
                pass

            try:
                perf_t0 = time.monotonic()
                perf_bytes = 0
                perf_write_s = 0.0
                perf_writes = 0
                for chunk in session.iter_range(start, end):
                    tw0 = time.monotonic()
                    self.wfile.write(chunk)
                    tw1 = time.monotonic()
                    perf_bytes += len(chunk)
                    perf_write_s += (tw1 - tw0)
                    perf_writes += 1
                    dt = tw1 - perf_t0
                    if dt >= 5.0 and perf_bytes > 1048576:
                        mb_s = (perf_bytes / 1048576.0) / dt
                        mbps = mb_s * 8.0
                        w_ms = (perf_write_s * 1000.0) / max(1, perf_writes)
                        reader = getattr(session, "reader", None)
                        if reader is not None and hasattr(reader, "pop_perf_stats"):
                            segs, nntp_s, yenc_s, aes_s, aes_n = reader.pop_perf_stats()
                            n_ms = (nntp_s * 1000.0) / max(1, segs)
                            y_ms = (yenc_s * 1000.0) / max(1, segs)
                            a_ms = (aes_s * 1000.0) / max(1, aes_n)
                            _log("[Perf] {:.2f} MB/s ({:.1f} Mbps) | segs={} | avg: nntp={:.0f}ms yenc={:.1f}ms aes={:.1f}ms write={:.1f}ms".format(
                                mb_s, mbps, segs, n_ms, y_ms, a_ms, w_ms
                            ))
                        else:
                            _log("[Perf] {:.2f} MB/s ({:.1f} Mbps) | write={:.1f}ms".format(
                                mb_s, mbps, w_ms
                            ))
                        perf_t0 = tw1
                        perf_bytes = 0
                        perf_write_s = 0.0
                        perf_writes = 0
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            except Exception as e:
                _log("Stream write error: {}".format(e), xbmc.LOGWARNING)

    return NZBRequestHandler


class LocalNZBProxyServer:
    def __init__(self, port: int):
        self.port = int(port)
        self.state = ProxyState()
        self.server = None
        self.thread = None

    def start(self):
        self.server = QuietThreadingHTTPServer(("127.0.0.1", self.port), _make_handler(self.state))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        _log("Local NZB HTTP Proxy started on http://127.0.0.1:{} | AES={}".format(self.port, _AES_BACKEND or "none"))

    def reload(self):
        if self.state.reload_settings(force=False):
            _log("Proxy settings reloaded")

    def stop(self):
        if self.server:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                pass
        self.state.shutdown()
        _log("Local NZB HTTP Proxy stopped")
