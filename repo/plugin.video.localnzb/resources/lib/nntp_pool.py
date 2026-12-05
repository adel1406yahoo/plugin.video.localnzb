# -*- coding: utf-8 -*-
"""Thread-safe NNTP/NNTPS connection pool with zero-reallocation 64KB chunked BODY fetching."""

import queue
import socket
import ssl
import threading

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

LOG_PREFIX = "[LocalNZB-NNTP]"


def _log(msg, level=xbmc.LOGINFO):
    xbmc.log("{} {}".format(LOG_PREFIX, msg), level)


def _build_ssl_context():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        # Prefer ChaCha20-Poly1305 (NEON-accelerated on 32-bit ARM without AES-CE)
        ctx.set_ciphers("ECDHE+CHACHA20:ECDHE+AESGCM:DEFAULT:@SECLEVEL=1")
    except Exception:
        pass
    return ctx


class NNTPConnection:
    def __init__(self, host, port, use_ssl, user, password, timeout=15, ssl_ctx=None):
        self.host = host
        self.port = int(port)
        self.use_ssl = bool(use_ssl)
        self.user = user
        self.password = password
        self.timeout = int(timeout)
        self._ssl_ctx = ssl_ctx
        self.sock = None
        self._leftover = b""

    def connect(self):
        self.close()
        raw_sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        raw_sock.settimeout(self.timeout)
        try:
            raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            raw_sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            raw_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 524288)
        except Exception:
            pass
        if self.use_ssl:
            ctx = self._ssl_ctx or _build_ssl_context()
            self.sock = ctx.wrap_socket(raw_sock, server_hostname=self.host)
        else:
            self.sock = raw_sock
        self._leftover = b""

        welcome = self._readline()
        if not welcome.startswith((b'200', b'201')):
            raise ConnectionError("Unexpected NNTP greeting: {!r}".format(welcome))

        if self.user:
            self._send("AUTHINFO USER {}".format(self.user))
            resp = self._readline()
            if resp.startswith(b'381'):
                self._send("AUTHINFO PASS {}".format(self.password))
                resp = self._readline()
            if not resp.startswith(b'281'):
                raise PermissionError("NNTP auth failed: {!r}".format(resp))

    def _send(self, cmd: str):
        self.sock.sendall((cmd + "\r\n").encode('utf-8'))

    def _readline(self) -> bytes:
        buf = self._leftover
        while True:
            nl = buf.find(b'\n')
            if nl != -1:
                line = buf[:nl + 1]
                self._leftover = buf[nl + 1:]
                return line
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("NNTP connection closed by peer")
            buf += chunk

    def fetch_body(self, msgid: str) -> bytes:
        if not msgid.startswith('<'):
            msgid = '<' + msgid + '>'
        self._send("BODY {}".format(msgid))
        resp = self._readline()
        if resp.startswith(b'430'):
            return None
        if not resp.startswith(b'222'):
            raise IOError("NNTP BODY error for {}: {!r}".format(msgid, resp))

        # Zero-reallocation 64KB chunked read: scan ONLY the latest chunk + 4-byte overlap
        chunks = []
        tail = b""
        chunk = self._leftover
        self._leftover = b""

        while True:
            if chunk:
                if not chunks:
                    if chunk.startswith(b'.\r\n'):
                        self._leftover = chunk[3:]
                        return b''
                    if chunk.startswith(b'.\n'):
                        self._leftover = chunk[2:]
                        return b''

                window = tail + chunk
                idx = window.find(b'\r\n.\r\n')
                if idx != -1:
                    cut = idx - len(tail)
                    if cut >= 0:
                        chunks.append(chunk[:cut + 2])
                        self._leftover = chunk[cut + 5:]
                    else:
                        # Terminator started inside previous chunk's tail
                        full = b"".join(chunks) + chunk
                        full_idx = full.rfind(b'\r\n.\r\n')
                        self._leftover = full[full_idx + 5:]
                        return full[:full_idx + 2]
                    return b"".join(chunks)

                # Rare LF-only fallback only if \r is absent
                if b'\r' not in window:
                    idx_lf = window.find(b'\n.\n')
                    if idx_lf != -1:
                        cut = idx_lf - len(tail)
                        if cut >= 0:
                            chunks.append(chunk[:cut + 1])
                            self._leftover = chunk[cut + 3:]
                        else:
                            full = b"".join(chunks) + chunk
                            full_idx = full.rfind(b'\n.\n')
                            self._leftover = full[full_idx + 3:]
                            return full[:full_idx + 1]
                        return b"".join(chunks)

                chunks.append(chunk)
                tail = window[-4:]

            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("NNTP connection closed by peer during BODY")

    def close(self):
        try:
            if self.sock:
                self.sock.close()
        except Exception:
            pass
        self.sock = None
        self._leftover = b""


class NNTPServerPool:
    def __init__(self, host, port, use_ssl, user, password, max_conns=8, timeout=15):
        self.host = host
        self.port = int(port)
        self.use_ssl = bool(use_ssl)
        self.user = user
        self.password = password
        self.max_conns = max(1, int(max_conns))
        self.timeout = int(timeout)
        self._ssl_ctx = _build_ssl_context() if self.use_ssl else None
        self._pool = queue.LifoQueue(maxsize=self.max_conns)
        self._created = 0
        self._closed = False
        self._active_conns = set()
        self._lock = threading.Lock()

    def _acquire(self) -> NNTPConnection:
        if self._closed:
            raise ConnectionError("NNTP pool closed")
        try:
            conn = self._pool.get_nowait()
            if conn is None or self._closed:
                raise ConnectionError("NNTP pool closed")
            return conn
        except queue.Empty:
            with self._lock:
                if self._closed:
                    raise ConnectionError("NNTP pool closed")
                if self._created < self.max_conns:
                    self._created += 1
                    create_new = True
                else:
                    create_new = False
            if create_new:
                conn = NNTPConnection(
                    self.host, self.port, self.use_ssl,
                    self.user, self.password, self.timeout,
                    ssl_ctx=self._ssl_ctx,
                )
                with self._lock:
                    self._active_conns.add(conn)
                try:
                    conn.connect()
                except Exception:
                    conn.close()
                    with self._lock:
                        self._active_conns.discard(conn)
                        self._created = max(0, self._created - 1)
                    raise
                return conn
            conn = self._pool.get(timeout=self.timeout + 5)
            if conn is None or self._closed:
                raise ConnectionError("NNTP pool closed")
            return conn

    def _release(self, conn: NNTPConnection, broken=False):
        if broken:
            conn.close()
            with self._lock:
                self._active_conns.discard(conn)
                self._created = max(0, self._created - 1)
        else:
            if self._closed:
                conn.close()
                return
            try:
                self._pool.put_nowait(conn)
            except queue.Full:
                conn.close()
                with self._lock:
                    self._active_conns.discard(conn)
                    self._created = max(0, self._created - 1)

    def fetch_body(self, msgid: str) -> bytes:
        last_err = None
        for _ in range(2):
            conn = self._acquire()
            try:
                data = conn.fetch_body(msgid)
                self._release(conn, broken=False)
                return data
            except Exception as e:
                last_err = e
                self._release(conn, broken=True)
        raise last_err

    def test(self):
        conn = NNTPConnection(
            self.host, self.port, self.use_ssl,
            self.user, self.password, self.timeout,
            ssl_ctx=self._ssl_ctx,
        )
        try:
            conn.connect()
            cipher_str = ""
            if self.use_ssl and hasattr(conn.sock, "cipher"):
                try:
                    c = conn.sock.cipher()
                    if c:
                        cipher_str = " cipher={}".format(c[0])
                except Exception:
                    pass
            msg = "Connected successfully to {}:{} (SSL={}{})".format(
                self.host, self.port, self.use_ssl, cipher_str
            )
            _log("Connection test OK: {}".format(msg))
            return True, msg
        except Exception as e:
            _log("Connection test FAILED ({}:{}, SSL={}): {}".format(
                self.host, self.port, self.use_ssl, e
            ), xbmc.LOGWARNING)
            return False, str(e)
        finally:
            conn.close()

    def close_all(self):
        self._closed = True
        with self._lock:
            for conn in list(self._active_conns):
                try:
                    conn.close()
                except Exception:
                    pass
            self._active_conns.clear()
        while True:
            try:
                conn = self._pool.get_nowait()
                if conn:
                    conn.close()
            except queue.Empty:
                break
        for _ in range(self.max_conns):
            try:
                self._pool.put_nowait(None)
            except queue.Full:
                break
        self._created = 0


class MultiServerPool:
    def __init__(self, primary_cfg: dict, backup_cfg: dict = None):
        self.primary = None
        self.backup = None
        if primary_cfg and primary_cfg.get('host'):
            self.primary = NNTPServerPool(**primary_cfg)
        if backup_cfg and backup_cfg.get('host'):
            self.backup = NNTPServerPool(**backup_cfg)

    def fetch_body(self, msgid: str) -> bytes:
        if not self.primary:
            raise RuntimeError("Primary Usenet server is not configured.")
        data = self.primary.fetch_body(msgid)
        if data is not None:
            return data
        if self.backup:
            data = self.backup.fetch_body(msgid)
            if data is not None:
                return data
        raise FileNotFoundError("Article not found on Usenet: {}".format(msgid))

    def close_all(self):
        if self.primary:
            self.primary.close_all()
        if self.backup:
            self.backup.close_all()
