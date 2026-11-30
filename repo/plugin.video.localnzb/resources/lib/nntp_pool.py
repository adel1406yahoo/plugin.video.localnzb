# -*- coding: utf-8 -*-
"""Thread-safe NNTP/NNTPS connection pool for fast Usenet BODY fetching."""

import queue
import socket
import threading
import ssl
import xbmc

LOG_PREFIX = "[LocalNZB-NNTP]"


def _log(msg, level=xbmc.LOGINFO):
    xbmc.log("{} {}".format(LOG_PREFIX, msg), level)


class NNTPConnection:
    def __init__(self, host, port, use_ssl, user, password, timeout=15):
        self.host = host
        self.port = int(port)
        self.use_ssl = bool(use_ssl)
        self.user = user
        self.password = password
        self.timeout = int(timeout)
        self.sock = None
        self.rfile = None

    def connect(self):
        self.close()
        raw_sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        raw_sock.settimeout(self.timeout)
        if self.use_ssl:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            self.sock = ctx.wrap_socket(raw_sock, server_hostname=self.host)
        else:
            self.sock = raw_sock
        self.rfile = self.sock.makefile('rb', buffering=65536)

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
        line = self.rfile.readline()
        if not line:
            raise ConnectionError("NNTP connection closed by peer")
        return line

    def fetch_body(self, msgid: str) -> bytes:
        if not msgid.startswith('<'):
            msgid = '<' + msgid + '>'
        self._send("BODY {}".format(msgid))
        resp = self._readline()
        if resp.startswith(b'430'):
            return None
        if not resp.startswith(b'222'):
            raise IOError("NNTP BODY error for {}: {!r}".format(msgid, resp))

        chunks = []
        while True:
            line = self._readline()
            if line == b'.\r\n' or line == b'.\n':
                break
            chunks.append(line)
        return b''.join(chunks)

    def close(self):
        try:
            if self.rfile:
                self.rfile.close()
        except Exception:
            pass
        try:
            if self.sock:
                self.sock.close()
        except Exception:
            pass
        self.rfile = None
        self.sock = None


class NNTPServerPool:
    def __init__(self, host, port, use_ssl, user, password, max_conns=8, timeout=15):
        self.host = host
        self.port = int(port)
        self.use_ssl = bool(use_ssl)
        self.user = user
        self.password = password
        self.max_conns = max(1, int(max_conns))
        self.timeout = int(timeout)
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
                    self.user, self.password, self.timeout
                )
                with self._lock:
                    self._active_conns.add(conn)
                conn.connect()
                return conn
            conn = self._pool.get(timeout=self.timeout + 5)
            if conn is None or self._closed:
                raise ConnectionError("NNTP pool closed")
            return conn

    def _release(self, conn: NNTPConnection, broken=False):
        if broken:
            conn.close()
            try:
                conn.connect()
                self._pool.put(conn)
            except Exception:
                self._created = max(0, self._created - 1)
        else:
            try:
                self._pool.put_nowait(conn)
            except queue.Full:
                conn.close()

    def fetch_body(self, msgid: str) -> bytes:
        last_err = None
        for attempt in range(2):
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
            self.user, self.password, self.timeout
        )
        try:
            conn.connect()
            return True, "Connected successfully to {}:{}".format(self.host, self.port)
        except Exception as e:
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
