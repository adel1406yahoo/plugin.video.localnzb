# -*- coding: utf-8 -*-
"""Two-way watched & resume sync manager for Trakt.tv, MDBList, and WeTrakr."""

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import xbmc
import xbmcaddon
import xbmcgui

from resources.lib import db

ADDON_ID = "plugin.video.localnzb"
LOG_PREFIX = "[LocalNZB-Sync]"

TRAKT_API = "https://api.trakt.tv"
DEFAULT_TRAKT_CLIENT_ID = "TJTuNQyujiSU37kRD573DANzoxrVqp5Hb65PfP0Gwuo"
MDBLIST_API = "https://api.mdblist.com"


def _log(msg, level=xbmc.LOGINFO):
    xbmc.log("{} {}".format(LOG_PREFIX, msg), level)


def _addon():
    return xbmcaddon.Addon(ADDON_ID)


def get_active_provider() -> str:
    return (_addon().getSetting("sync_provider") or "none").strip().lower()


def get_threshold() -> float:
    try:
        return float(_addon().getSetting("sync_threshold") or 80)
    except ValueError:
        return 80.0


def build_sync_keys(meta: dict) -> list:
    """Generate lookup keys for remote_sync table from metadata IDs."""
    if not meta:
        return []
    is_ep = (meta.get("media_type") == "episode")
    s = meta.get("season")
    e = meta.get("episode")
    suffix = ":S{}E{}".format(int(s), int(e)) if (is_ep and s is not None and e is not None) else ""
    prefix = "ep:" if is_ep else "mv:"
    keys = []
    if meta.get("imdb_id"):
        keys.append("{}imdb:{}{}".format(prefix, meta["imdb_id"], suffix))
    if meta.get("tmdb_id"):
        keys.append("{}tmdb:{}{}".format(prefix, meta["tmdb_id"], suffix))
    if meta.get("tvdb_id"):
        keys.append("{}tvdb:{}{}".format(prefix, meta["tvdb_id"], suffix))
    return keys


def _http_json(url: str, method: str = "GET", headers: dict = None, payload: dict = None, timeout: int = 12):
    hdrs = {"User-Agent": "Kodi-LocalNZB/1.4.0", "Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
        return json.loads(raw) if raw else {}


def _trakt_headers() -> dict:
    a = _addon()
    cid = a.getSetting("trakt_client_id").strip() or DEFAULT_TRAKT_CLIENT_ID
    token = a.getSetting("trakt_access_token").strip()
    h = {
        "trakt-api-version": "2",
        "trakt-api-key": cid,
    }
    if token:
        h["Authorization"] = "Bearer " + token
    return h


def _trakt_payload(meta: dict, progress: float = None) -> dict:
    ids = {}
    if meta.get("imdb_id"):
        ids["imdb"] = str(meta["imdb_id"])
    if meta.get("tmdb_id") and str(meta["tmdb_id"]).isdigit():
        ids["tmdb"] = int(meta["tmdb_id"])
    if meta.get("tvdb_id") and str(meta["tvdb_id"]).isdigit():
        ids["tvdb"] = int(meta["tvdb_id"])
    if not ids:
        return {}

    body = {}
    if meta.get("media_type") == "episode" and meta.get("season") is not None and meta.get("episode") is not None:
        body["show"] = {"ids": ids}
        body["episode"] = {"season": int(meta["season"]), "number": int(meta["episode"])}
    else:
        body["movie"] = {"ids": ids}

    if progress is not None:
        body["progress"] = round(max(0.0, min(100.0, float(progress))), 2)
    return body


def _mdblist_payload(meta: dict, progress: float = None) -> dict:
    ids = {}
    if meta.get("imdb_id"):
        ids["imdb"] = str(meta["imdb_id"])
    if meta.get("tmdb_id") and str(meta["tmdb_id"]).isdigit():
        ids["tmdb"] = int(meta["tmdb_id"])
    if meta.get("tvdb_id") and str(meta["tvdb_id"]).isdigit():
        ids["tvdb"] = int(meta["tvdb_id"])
    if not ids:
        return {}

    body = {}
    if meta.get("media_type") == "episode" and meta.get("season") is not None and meta.get("episode") is not None:
        body["show"] = {"ids": ids}
        body["episode"] = {"season": int(meta["season"]), "number": int(meta["episode"])}
    else:
        body["movie"] = {"ids": ids}
    if progress is not None:
        body["progress"] = round(max(0.0, min(100.0, float(progress))), 2)
    return body


def _wetrakr_headers() -> dict:
    key = _addon().getSetting("wetrakr_api_key").strip()
    return {"Authorization": "Bearer " + key} if key else {}


def _wetrakr_base() -> str:
    return (_addon().getSetting("wetrakr_api_url").strip() or "https://api.wetrakr.com").rstrip("/")


# --- Push (Scrobble & Watched) ---

def _push_scrobble(action: str, meta: dict, progress: float):
    """action: 'start' | 'pause' | 'stop'"""
    provider = get_active_provider()
    if provider == "none" or not meta:
        return

    pct = round(max(0.0, min(100.0, float(progress or 0))), 2)
    threshold = get_threshold()
    keys = build_sync_keys(meta)

    try:
        if provider == "trakt":
            if not _addon().getSetting("trakt_access_token").strip():
                return
            payload = _trakt_payload(meta, pct)
            if not payload:
                return
            _http_json("{}/scrobble/{}".format(TRAKT_API, action), method="POST",
                       headers=_trakt_headers(), payload=payload)

        elif provider == "mdblist":
            apikey = _addon().getSetting("mdblist_api_key").strip()
            if not apikey:
                return
            payload = _mdblist_payload(meta, pct)
            if not payload:
                return
            _http_json("{}/scrobble/{}?apikey={}".format(MDBLIST_API, action, urllib.parse.quote(apikey)),
                       method="POST", payload=payload)

        elif provider == "wetrakr":
            if not _addon().getSetting("wetrakr_api_key").strip():
                return
            payload = _trakt_payload(meta, pct)
            if not payload:
                return
            _http_json("{}/scrobble/{}".format(_wetrakr_base(), action), method="POST",
                       headers=_wetrakr_headers(), payload=payload)

        if keys:
            is_watched = 1 if (action == "stop" and pct >= threshold) else 0
            db.upsert_remote_sync(provider, keys, watched=is_watched, progress=0.0 if is_watched else pct)
        _log("Scrobble {} OK ({}) -> {}%".format(action, provider, pct))
    except Exception as e:
        _log("Scrobble {} failed ({}): {}".format(action, provider, e), xbmc.LOGWARNING)


def scrobble_async(action: str, meta: dict, progress: float):
    if get_active_provider() == "none" or not meta:
        return
    threading.Thread(target=_push_scrobble, args=(action, meta, progress), daemon=True).start()


def _push_watched(meta: dict, watched: bool):
    provider = get_active_provider()
    if provider == "none" or not meta:
        return
    keys = build_sync_keys(meta)
    ids = {}
    if meta.get("imdb_id"):
        ids["imdb"] = str(meta["imdb_id"])
    if meta.get("tmdb_id") and str(meta["tmdb_id"]).isdigit():
        ids["tmdb"] = int(meta["tmdb_id"])
    if meta.get("tvdb_id") and str(meta["tvdb_id"]).isdigit():
        ids["tvdb"] = int(meta["tvdb_id"])
    if not ids:
        return

    is_ep = (meta.get("media_type") == "episode" and meta.get("season") is not None and meta.get("episode") is not None)
    if is_ep:
        hist_payload = {
            "shows": [{
                "ids": ids,
                "seasons": [{"number": int(meta["season"]), "episodes": [{"number": int(meta["episode"])}]}]
            }]
        }
    else:
        hist_payload = {"movies": [{"ids": ids}]}

    try:
        if provider == "trakt":
            if not _addon().getSetting("trakt_access_token").strip():
                return
            ep = "/sync/history" if watched else "/sync/history/remove"
            _http_json(TRAKT_API + ep, method="POST", headers=_trakt_headers(), payload=hist_payload)

        elif provider == "mdblist":
            apikey = _addon().getSetting("mdblist_api_key").strip()
            if not apikey:
                return
            ep = "/sync/watched" if watched else "/sync/watched/remove"
            _http_json("{}{}?apikey={}".format(MDBLIST_API, ep, urllib.parse.quote(apikey)),
                       method="POST", payload=hist_payload)

        elif provider == "wetrakr":
            if not _addon().getSetting("wetrakr_api_key").strip():
                return
            ep = "/sync/history" if watched else "/sync/history/remove"
            _http_json(_wetrakr_base() + ep, method="POST", headers=_wetrakr_headers(), payload=hist_payload)

        if keys:
            db.upsert_remote_sync(provider, keys, watched=1 if watched else 0, progress=0.0)
        _log("Mark watched={} OK ({})".format(watched, provider))
    except Exception as e:
        _log("Mark watched failed ({}): {}".format(provider, e), xbmc.LOGWARNING)


def mark_watched_async(meta: dict, watched: bool):
    if get_active_provider() == "none" or not meta:
        return
    threading.Thread(target=_push_watched, args=(meta, watched), daemon=True).start()


# --- Pull (Download Watched & Resume State from Remote Service) ---

def _extract_id_keys(prefix: str, ids: dict, suffix: str = "") -> list:
    out = []
    if not isinstance(ids, dict):
        return out
    if ids.get("imdb"):
        out.append("{}imdb:{}{}".format(prefix, ids["imdb"], suffix))
    if ids.get("tmdb"):
        out.append("{}tmdb:{}{}".format(prefix, ids["tmdb"], suffix))
    if ids.get("tvdb"):
        out.append("{}tvdb:{}{}".format(prefix, ids["tvdb"], suffix))
    return out


def pull_all_from_provider() -> tuple:
    """Pull watched movies/episodes and playback progress into local remote_sync table."""
    provider = get_active_provider()
    if provider == "none":
        return False, "Sync provider is disabled."

    rows = []
    try:
        if provider == "trakt":
            if not _addon().getSetting("trakt_access_token").strip():
                return False, "Trakt is not authorized yet."
            hdrs = _trakt_headers()
            # 1. Watched movies
            for m in (_http_json(TRAKT_API + "/sync/watched/movies", headers=hdrs) or []):
                ids = (m.get("movie") or {}).get("ids") or {}
                for k in _extract_id_keys("mv:", ids):
                    rows.append((k, 1, 0.0))
            # 2. Watched shows
            for sh in (_http_json(TRAKT_API + "/sync/watched/shows", headers=hdrs) or []):
                ids = (sh.get("show") or {}).get("ids") or {}
                for sea in (sh.get("seasons") or []):
                    snum = sea.get("number")
                    for ep in (sea.get("episodes") or []):
                        enum = ep.get("number")
                        if snum is not None and enum is not None:
                            for k in _extract_id_keys("ep:", ids, ":S{}E{}".format(int(snum), int(enum))):
                                rows.append((k, 1, 0.0))
            # 3. Playback resume points
            for pb in (_http_json(TRAKT_API + "/sync/playback", headers=hdrs) or []):
                prog = float(pb.get("progress") or 0)
                if prog < 2.0:
                    continue
                if pb.get("type") == "movie":
                    ids = (pb.get("movie") or {}).get("ids") or {}
                    for k in _extract_id_keys("mv:", ids):
                        rows.append((k, 0, prog))
                elif pb.get("type") == "episode":
                    ids = (pb.get("show") or {}).get("ids") or {}
                    ep = pb.get("episode") or {}
                    if ep.get("season") is not None and ep.get("number") is not None:
                        for k in _extract_id_keys("ep:", ids, ":S{}E{}".format(int(ep["season"]), int(ep["number"]))):
                            rows.append((k, 0, prog))

        elif provider == "mdblist":
            apikey = _addon().getSetting("mdblist_api_key").strip()
            if not apikey:
                return False, "MDBList API Key is empty."
            data = _http_json("{}/sync/watched?apikey={}".format(MDBLIST_API, urllib.parse.quote(apikey))) or {}
            for m in (data.get("movies") or []):
                ids = m.get("movie") or m.get("ids") or m
                for k in _extract_id_keys("mv:", ids):
                    rows.append((k, 1, 0.0))
            for ep in (data.get("episodes") or []):
                ids = ep.get("show") or ep.get("ids") or ep
                snum = ep.get("season")
                enum = ep.get("episode") or ep.get("number")
                if snum is not None and enum is not None:
                    for k in _extract_id_keys("ep:", ids, ":S{}E{}".format(int(snum), int(enum))):
                        rows.append((k, 1, 0.0))

        elif provider == "wetrakr":
            if not _addon().getSetting("wetrakr_api_key").strip():
                return False, "WeTrakr API Key is empty."
            hdrs = _wetrakr_headers()
            base = _wetrakr_base()
            for m in (_http_json(base + "/sync/watched/movies", headers=hdrs) or []):
                ids = (m.get("movie") or m).get("ids") or m
                for k in _extract_id_keys("mv:", ids):
                    rows.append((k, 1, 0.0))
            for sh in (_http_json(base + "/sync/watched/shows", headers=hdrs) or []):
                ids = (sh.get("show") or sh).get("ids") or sh
                for sea in (sh.get("seasons") or []):
                    snum = sea.get("number")
                    for ep in (sea.get("episodes") or []):
                        enum = ep.get("number")
                        if snum is not None and enum is not None:
                            for k in _extract_id_keys("ep:", ids, ":S{}E{}".format(int(snum), int(enum))):
                                rows.append((k, 1, 0.0))

        db.replace_remote_sync(provider, rows)
        _log("Synced {} entries from {}".format(len(rows), provider))
        return True, "Synced {} records from {}.".format(len(rows), provider.upper())
    except Exception as e:
        _log("Pull sync failed ({}): {}".format(provider, e), xbmc.LOGWARNING)
        return False, "Sync failed ({}): {}".format(provider, e)


def get_remote_state(meta: dict) -> dict:
    provider = get_active_provider()
    if provider == "none" or not meta:
        return {}
    keys = build_sync_keys(meta)
    return db.get_remote_sync_for_keys(provider, keys)


# --- Trakt Device OAuth Flow ---

def authorize_trakt_dialog():
    a = _addon()
    cid = a.getSetting("trakt_client_id").strip() or DEFAULT_TRAKT_CLIENT_ID
    csec = a.getSetting("trakt_client_secret").strip()
    # Client Secret is optional for Trakt PKCE apps

    try:
        code_resp = _http_json(
            TRAKT_API + "/oauth/device/code",
            method="POST",
            payload={"client_id": cid},
        )
    except Exception as e:
        xbmcgui.Dialog().ok("Trakt Authorization", "Failed to start Trakt login: {}".format(e))
        return

    device_code = code_resp.get("device_code")
    user_code = code_resp.get("user_code")
    verify_url = code_resp.get("verification_url", "https://trakt.tv/activate")
    interval = int(code_resp.get("interval") or 5)
    expires_in = int(code_resp.get("expires_in") or 600)

    pdiag = xbmcgui.DialogProgress()
    pdiag.create(
        "Authorize Trakt.tv",
        "1. Open: [B]{}[/B]\n2. Enter Code: [B][COLOR FF38BDF8]{}[/COLOR][/B]\nWaiting for approval...".format(
            verify_url, user_code
        )
    )

    start_ts = time.time()
    monitor = xbmc.Monitor()
    authorized = False

    while not monitor.abortRequested() and (time.time() - start_ts) < expires_in:
        if pdiag.iscanceled():
            break
        pct = int(((time.time() - start_ts) / expires_in) * 100)
        pdiag.update(pct)
        if monitor.waitForAbort(interval):
            break
        try:
            tok = _http_json(
                TRAKT_API + "/oauth/device/token",
                method="POST",
                payload=({"code": device_code, "client_id": cid, "client_secret": csec} if csec else {"code": device_code, "client_id": cid}),
            )
            if tok.get("access_token"):
                a.setSetting("trakt_access_token", tok["access_token"])
                if tok.get("refresh_token"):
                    a.setSetting("trakt_refresh_token", tok["refresh_token"])
                authorized = True
                break
        except urllib.error.HTTPError as he:
            if he.code == 400:
                continue  # Pending user approval
            break
        except Exception:
            break

    pdiag.close()
    if authorized:
        xbmcgui.Dialog().notification("Local NZB Streaming", "Trakt Authorized! Syncing...", xbmcgui.NOTIFICATION_INFO, 4000)
        ok, msg = pull_all_from_provider()
        xbmcgui.Dialog().notification("Local NZB Streaming", msg, xbmcgui.NOTIFICATION_INFO if ok else xbmcgui.NOTIFICATION_WARNING, 4000)
    else:
        xbmcgui.Dialog().notification("Local NZB Streaming", "Trakt authorization cancelled or expired.", xbmcgui.NOTIFICATION_WARNING, 4000)


class QRDeviceAuthDialog(xbmcgui.WindowDialog):
    """Centered Kodi dialog displaying QR Code + Device Code for Trakt / MDBList / WeTrakr."""

    def __init__(self, service_name: str, verify_url: str, user_code: str, qr_path: str):
        super().__init__()
        self.cancelled = False
        cx, cy = 640, 360
        w, h = 640, 540
        x, y = cx - w // 2, cy - h // 2

        bg_path = self._ensure_bg()
        self.addControl(xbmcgui.ControlImage(x, y, w, h, bg_path))

        self.addControl(xbmcgui.ControlLabel(
            x + 20, y + 18, w - 40, 40,
            "[B]Authorize {}[/B]".format(service_name),
            font="font14", textColor="0xFF38BDF8", alignment=2
        ))

        qr_size = 260
        self.addControl(xbmcgui.ControlImage(
            cx - qr_size // 2, y + 66, qr_size, qr_size, qr_path
        ))

        self.addControl(xbmcgui.ControlLabel(
            x + 20, y + 338, w - 40, 32,
            "Open: [B]{}[/B]".format(verify_url),
            font="font12", textColor="0xFFE2E8F0", alignment=2
        ))

        self.addControl(xbmcgui.ControlLabel(
            x + 20, y + 376, w - 40, 42,
            "Code: [B][COLOR FF38BDF8]{}[/COLOR][/B]".format(user_code),
            font="font14", textColor="0xFFFFFFFF", alignment=2
        ))

        self.status_lbl = xbmcgui.ControlLabel(
            x + 20, y + 426, w - 40, 30,
            "Scan QR with your phone & enter code. Waiting...",
            font="font12", textColor="0xFF94A3B8", alignment=2
        )
        self.addControl(self.status_lbl)

        self.btn_cancel = xbmcgui.ControlButton(
            cx - 90, y + 470, 180, 44,
            "Cancel", alignment=6
        )
        self.addControl(self.btn_cancel)
        self.setFocus(self.btn_cancel)

    def _ensure_bg(self) -> str:
        import os, xbmcvfs
        profile_dir = xbmcvfs.translatePath(xbmcaddon.Addon(ADDON_ID).getAddonInfo("profile"))
        os.makedirs(profile_dir, exist_ok=True)
        bg_file = os.path.join(profile_dir, "qr_bg.png")
        if not os.path.exists(bg_file):
            try:
                from PIL import Image
                img = Image.new("RGBA", (64, 64), (15, 23, 42, 240))
                img.save(bg_file, "PNG")
            except Exception:
                return ""
        return bg_file

    def onControl(self, control):
        if control == self.btn_cancel:
            self.cancelled = True
            self.close()

    def onAction(self, action):
        if action.getId() in (9, 10, 13, 92):
            self.cancelled = True
            self.close()


def _make_qr_png(url: str, filename: str) -> str:
    import os, xbmcvfs
    profile_dir = xbmcvfs.translatePath(xbmcaddon.Addon(ADDON_ID).getAddonInfo("profile"))
    os.makedirs(profile_dir, exist_ok=True)
    out_path = os.path.join(profile_dir, filename)
    try:
        import qrcode
        qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=10, border=3)
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        img.save(out_path)
        return out_path
    except Exception:
        return "https://api.qrserver.com/v1/create-qr-code/?size=400x400&data=" + urllib.parse.quote(url)


def authorize_provider_qr(provider: str = None):
    """Unified QR Code + Device Code authorization for Trakt, MDBList, and WeTrakr."""
    provider = (provider or get_active_provider()).lower()
    a = _addon()

    if provider == "trakt":
        cid = a.getSetting("trakt_client_id").strip() or DEFAULT_TRAKT_CLIENT_ID
        csec = a.getSetting("trakt_client_secret").strip()
        code_url = TRAKT_API + "/oauth/device/code"
        token_url = TRAKT_API + "/oauth/device/token"
        code_payload = {"client_id": cid}
        default_verify = "https://trakt.tv/activate"
        svc_name = "Trakt.tv"
    elif provider == "mdblist":
        cid = a.getSetting("mdblist_client_id").strip() if a.getSetting("mdblist_client_id") else ""
        if not cid:
            xbmcgui.Dialog().ok("MDBList Authorization", "MDBList QR login requires an MDBList OAuth Client ID in Settings, or you can paste your MDBList API Key directly.")
            return
        code_url = MDBLIST_API + "/oauth/device/code"
        token_url = MDBLIST_API + "/oauth/device/token"
        code_payload = {"client_id": cid}
        default_verify = "https://mdblist.com/oauth/device"
        svc_name = "MDBList"
    elif provider == "wetrakr":
        cid = a.getSetting("wetrakr_client_id").strip() if a.getSetting("wetrakr_client_id") else ""
        base = _wetrakr_base()
        code_url = base + "/oauth/device/code"
        token_url = base + "/oauth/device/token"
        code_payload = {"client_id": cid} if cid else {}
        default_verify = "https://wetrakr.com/activate"
        svc_name = "WeTrakr"
    else:
        return

    try:
        code_resp = _http_json(code_url, method="POST", payload=code_payload)
    except Exception as e:
        xbmcgui.Dialog().ok("{} Authorization".format(svc_name), "Failed to request device code: {}".format(e))
        return

    device_code = code_resp.get("device_code")
    user_code = code_resp.get("user_code")
    verify_url = code_resp.get("verification_uri_complete") or code_resp.get("verification_url") or code_resp.get("verification_uri") or default_verify
    interval = int(code_resp.get("interval") or 5)
    expires_in = int(code_resp.get("expires_in") or 600)

    if not device_code or not user_code:
        xbmcgui.Dialog().ok("{} Authorization".format(svc_name), "Invalid device code response from server.")
        return

    qr_path = _make_qr_png(verify_url, "qr_auth_{}.png".format(provider))
    stop_event = threading.Event()
    dlg_box = [QRDeviceAuthDialog(svc_name, verify_url, user_code, qr_path)]
    result = {"ok": False}

    def _poll():
        start_ts = time.time()
        mon = xbmc.Monitor()
        while not stop_event.is_set() and not mon.abortRequested() and (time.time() - start_ts) < expires_in:
            if stop_event.wait(timeout=interval):
                break
            if mon.abortRequested():
                break
            d_cur = dlg_box[0]
            if stop_event.is_set() or (d_cur and d_cur.cancelled):
                break
            try:
                if provider == "trakt":
                    t_payload = {"code": device_code, "client_id": cid}
                    if csec:
                        t_payload["client_secret"] = csec
                else:
                    t_payload = {"device_code": device_code, "code": device_code, "grant_type": "urn:ietf:params:oauth:grant-type:device_code"}
                    if cid:
                        t_payload["client_id"] = cid
                tok = _http_json(token_url, method="POST", payload=t_payload)
                access = tok.get("access_token") or tok.get("api_key") or tok.get("token")
                if access:
                    if provider == "trakt":
                        a.setSetting("trakt_access_token", access)
                        if tok.get("refresh_token"):
                            a.setSetting("trakt_refresh_token", tok["refresh_token"])
                    elif provider == "mdblist":
                        a.setSetting("mdblist_api_key", access)
                    elif provider == "wetrakr":
                        a.setSetting("wetrakr_api_key", access)
                    result["ok"] = True
                    stop_event.set()
                    if dlg_box[0]:
                        dlg_box[0].close()
                    return
            except urllib.error.HTTPError as he:
                if he.code in (400, 428):
                    continue
                break
            except Exception:
                continue

    t = threading.Thread(target=_poll, daemon=True)
    t.start()
    dlg_box[0].doModal()
    stop_event.set()
    d_old = dlg_box[0]
    dlg_box[0] = None
    del d_old

    if result["ok"]:
        xbmcgui.Dialog().notification("Local NZB Streaming", "{} Authorized! Syncing...".format(svc_name), xbmcgui.NOTIFICATION_INFO, 4000)
        ok, msg = pull_all_from_provider()
        xbmcgui.Dialog().notification("Local NZB Streaming", msg, xbmcgui.NOTIFICATION_INFO if ok else xbmcgui.NOTIFICATION_WARNING, 4000)
        xbmc.executebuiltin("Container.Refresh")
    else:
        xbmcgui.Dialog().notification("Local NZB Streaming", "{} authorization cancelled or expired.".format(svc_name), xbmcgui.NOTIFICATION_WARNING, 4000)
