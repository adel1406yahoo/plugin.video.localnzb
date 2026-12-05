# -*- coding: utf-8 -*-
"""Background service for Local NZB Streaming (HTTP Proxy + Resume/Watched + Cloud Sync)."""

import re
import threading
import time

import xbmc
import xbmcaddon

from resources.lib import db, sync_manager
from resources.lib.stream_proxy import LocalNZBProxyServer

ADDON_ID = "plugin.video.localnzb"
_RE_STREAM_TOKEN = re.compile(r'http://127\.0\.0\.1:\d+/stream/([a-f0-9]+)/')


class NZBPlaybackMonitor(xbmc.Player):
    def __init__(self, get_proxy_fn):
        super().__init__()
        self._get_proxy = get_proxy_fn
        self.active_path = None
        self.active_filename = None
        self.active_meta = None
        self.last_pos = 0.0
        self.last_dur = 0.0
        self._last_save = 0.0

    def _is_resume_enabled(self) -> bool:
        try:
            return xbmcaddon.Addon(ADDON_ID).getSetting("save_resume").lower() == "true"
        except Exception:
            return True

    def _pct(self) -> float:
        if self.last_dur <= 0:
            return 0.0
        return (self.last_pos / self.last_dur) * 100.0

    def onAVStarted(self):
        self.active_path = None
        self.active_filename = None
        self.active_meta = None
        self.last_pos = 0.0
        self.last_dur = 0.0
        try:
            playing = self.getPlayingFile()
        except Exception:
            return
        m = _RE_STREAM_TOKEN.search(playing or "")
        if not m:
            return
        token = m.group(1)
        proxy = self._get_proxy()
        if not proxy:
            return
        session = proxy.state.get_session(token)
        if session and session.nzb_path:
            self.active_path = session.nzb_path
            self.active_filename = session.filename
            self.active_meta = session.meta or {}
            try:
                self.last_pos = float(self.getTime() or 0)
                self.last_dur = float(self.getTotalTime() or 0)
            except Exception:
                self.last_dur = 0.0
            sync_manager.scrobble_async("start", self.active_meta, self._pct())

    def tick(self):
        if not self.active_path:
            return
        if not self.isPlayingVideo():
            return
        try:
            self.last_pos = float(self.getTime() or 0)
            dur = float(self.getTotalTime() or 0)
            if dur > 0:
                self.last_dur = dur
        except Exception:
            return
        now = time.time()
        if now - self._last_save >= 5.0 and self.last_dur > 60:
            self._last_save = now
            self._commit(ended=False, push_cloud=False)

    def _commit(self, ended: bool = False, push_cloud: bool = True, is_stop: bool = False):
        if not self.active_path:
            return
        pos = self.last_pos
        dur = self.last_dur
        if dur <= 0:
            return
        pct = 100.0 if ended else (pos / dur) * 100.0
        threshold = sync_manager.get_threshold()

        if self._is_resume_enabled():
            if ended or pct >= threshold:
                db.save_playback(self.active_path, self.active_filename, 0.0, dur, watched=1)
            elif pos >= 15.0 and pct >= 2.0:
                db.save_playback(self.active_path, self.active_filename, pos, dur, watched=0)

        if push_cloud and self.active_meta:
            action = "stop" if (is_stop or ended or pct >= threshold) else "pause"
            if ended or pct >= 2.0:
                sync_manager.scrobble_async(action, self.active_meta, pct)

    def onPlayBackPaused(self):
        if self.active_path:
            try:
                self.last_pos = float(self.getTime() or self.last_pos)
            except Exception:
                pass
            self._commit(ended=False, push_cloud=True, is_stop=False)

    def onPlayBackResumed(self):
        if self.active_path and self.active_meta:
            try:
                self.last_pos = float(self.getTime() or self.last_pos)
            except Exception:
                pass
            sync_manager.scrobble_async("start", self.active_meta, self._pct())

    def onPlayBackStopped(self):
        if self.active_path:
            self._commit(ended=False, push_cloud=True, is_stop=True)
            self.active_path = None
            self.active_meta = None

    def onPlayBackEnded(self):
        if self.active_path:
            self._commit(ended=True, push_cloud=True, is_stop=True)
            self.active_path = None
            self.active_meta = None


class NZBServiceMonitor(xbmc.Monitor):
    def __init__(self):
        super().__init__()
        self.proxy = None
        self.current_port = None
        sync_manager.ensure_default_credentials()
        self._start_proxy()
        self.player = NZBPlaybackMonitor(lambda: self.proxy)
        self._last_cloud_sync = 0.0
        self._settings_dirty_at = 0.0
        self._settings_lock = threading.Lock()

    def _get_port(self):
        addon = xbmcaddon.Addon(ADDON_ID)
        try:
            return int(addon.getSetting("proxy_port") or 47325)
        except ValueError:
            return 47325

    def _start_proxy(self):
        self.current_port = self._get_port()
        try:
            self.proxy = LocalNZBProxyServer(self.current_port)
            self.proxy.start()
        except Exception as e:
            xbmc.log("[LocalNZB-Service] Failed to start proxy on port {}: {}".format(
                self.current_port, e), xbmc.LOGERROR)

    def _maybe_background_sync(self):
        if sync_manager.get_active_provider() == "none":
            return
        now = time.time()
        if now - self._last_cloud_sync >= 1800:  # Every 30 minutes
            self._last_cloud_sync = now
            threading.Thread(target=sync_manager.pull_all_from_provider, kwargs={"force": False}, daemon=True).start()

    def onSettingsChanged(self):
        with self._settings_lock:
            self._settings_dirty_at = time.monotonic()

    def _maybe_apply_settings(self):
        with self._settings_lock:
            dirty_at = self._settings_dirty_at
            if dirty_at <= 0.0 or (time.monotonic() - dirty_at) < 0.75:
                return
            self._settings_dirty_at = 0.0

        new_port = self._get_port()
        if new_port != self.current_port:
            if self.proxy:
                self.proxy.stop()
            self._start_proxy()
        elif self.proxy:
            self.proxy.reload()

    def run(self):
        while not self.abortRequested():
            self._maybe_apply_settings()
            self.player.tick()
            self._maybe_background_sync()
            if self.waitForAbort(0.5):
                break
        if self.proxy:
            self.proxy.stop()


if __name__ == "__main__":
    monitor = NZBServiceMonitor()
    monitor.run()
