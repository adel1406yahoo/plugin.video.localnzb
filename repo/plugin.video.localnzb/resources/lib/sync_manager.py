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
APP_VERSION = "1.5.0"
USER_AGENT = "Kodi-LocalNZB/1.5.0 (https://github.com/adel1406yahoo/plugin.video.localnzb)"
LOG_PREFIX = "[LocalNZB-Sync]"

TRAKT_API = "https://api.trakt.tv"
DEFAULT_TRAKT_CLIENT_ID = "TJTuNQyujiSU37kRD573DANzoxrVqp5Hb65PfP0Gwuo"
DEFAULT_WETRAKR_CLIENT_ID = "05fa38bd287c4f804214ee804a184bef"
DEFAULT_WETRAKR_CLIENT_SECRET = "5942971e2e82f3dda6abe0b32ec275099c7dac641026b537a9c085a63833d25d"
MDBLIST_API = "https://api.mdblist.com"


def _log(msg, level=xbmc.LOGINFO):
    xbmc.log("{} {}".format(LOG_PREFIX, msg), level)


def _addon():
    return xbmcaddon.Addon(ADDON_ID)


def ensure_default_credentials():
    """Populate built-in OAuth Client ID/Secret in Kodi settings if left empty from older upgrades."""
    try:
        a = _addon()
        if not (a.getSetting("wetrakr_client_id") or "").strip():
            a.setSetting("wetrakr_client_id", DEFAULT_WETRAKR_CLIENT_ID)
        if not (a.getSetting("wetrakr_client_secret") or "").strip():
            a.setSetting("wetrakr_client_secret", DEFAULT_WETRAKR_CLIENT_SECRET)
        if not (a.getSetting("trakt_client_id") or "").strip():
            a.setSetting("trakt_client_id", DEFAULT_TRAKT_CLIENT_ID)
    except Exception:
        pass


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


class APIHTTPError(Exception):
    def __init__(self, code: int, reason: str, body: str = "", url: str = ""):
        self.code = code
        self.reason = reason
        self.body = (body or "").strip()
        self.url = url
        detail = " | " + self.body[:220] if self.body else ""
        super().__init__("HTTP {} {}{}".format(code, reason, detail))


def _http_json_ex(url: str, method: str = "GET", headers: dict = None, payload: dict = None,
                  timeout: int = 15, form_encoded: bool = False) -> tuple:
    """Perform HTTP JSON request and return (parsed_body, lowercased_response_headers)."""
    hdrs = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    data = None
    if payload is not None:
        if form_encoded:
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
            data = urllib.parse.urlencode(payload).encode("utf-8")
        else:
            hdrs["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_hdrs = {k.lower(): v for k, v in resp.headers.items()}
            raw = resp.read().decode("utf-8", errors="replace").strip()
            parsed = json.loads(raw) if raw else {}
            return parsed, resp_hdrs
    except urllib.error.HTTPError as he:
        err_body = ""
        try:
            err_body = he.read().decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        raise APIHTTPError(he.code, he.reason, err_body, url)


def _http_json(url: str, method: str = "GET", headers: dict = None, payload: dict = None,
               timeout: int = 15, form_encoded: bool = False):
    parsed, _ = _http_json_ex(url, method=method, headers=headers, payload=payload,
                              timeout=timeout, form_encoded=form_encoded)
    return parsed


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


def _meta_ids(meta: dict) -> dict:
    ids = {}
    if meta.get("tmdb_id") and str(meta["tmdb_id"]).isdigit():
        ids["tmdb"] = int(meta["tmdb_id"])
    if meta.get("imdb_id"):
        ids["imdb"] = str(meta["imdb_id"])
    if meta.get("tvdb_id") and str(meta["tvdb_id"]).isdigit():
        ids["tvdb"] = int(meta["tvdb_id"])
    return ids


def _trakt_payload(meta: dict, progress: float = None) -> dict:
    ids = _meta_ids(meta)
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


def _wetrakr_scrobble_payload(meta: dict, progress: float) -> dict:
    ids = _meta_ids(meta)
    if not ids:
        return {}

    body = {
        "progress": round(max(0.0, min(100.0, float(progress))), 2),
        "app_version": APP_VERSION,
    }
    if meta.get("media_type") == "episode" and meta.get("season") is not None and meta.get("episode") is not None:
        show_obj = {"ids": ids}
        if meta.get("title"):
            show_obj["title"] = str(meta["title"])
        if meta.get("year") and str(meta["year"]).isdigit():
            show_obj["year"] = int(meta["year"])
        body["show"] = show_obj
        body["episode"] = {"season": int(meta["season"]), "number": int(meta["episode"])}
    else:
        mv_obj = {"ids": ids}
        if meta.get("title"):
            mv_obj["title"] = str(meta["title"])
        if meta.get("year") and str(meta["year"]).isdigit():
            mv_obj["year"] = int(meta["year"])
        body["movie"] = mv_obj
    return body


def _mdblist_payload(meta: dict, progress: float = None) -> dict:
    return _trakt_payload(meta, progress)


def _wetrakr_client_id() -> str:
    a = _addon()
    cid = (a.getSetting("wetrakr_client_id") or "").strip()
    if not cid:
        cid = DEFAULT_WETRAKR_CLIENT_ID
        try:
            a.setSetting("wetrakr_client_id", cid)
        except Exception:
            pass
    return cid


def _wetrakr_client_secret() -> str:
    a = _addon()
    csec = (a.getSetting("wetrakr_client_secret") or "").strip()
    if not csec:
        csec = DEFAULT_WETRAKR_CLIENT_SECRET
        try:
            a.setSetting("wetrakr_client_secret", csec)
        except Exception:
            pass
    return csec


def _wetrakr_headers(include_auth: bool = True) -> dict:
    cid = _wetrakr_client_id()
    key = (_addon().getSetting("wetrakr_api_key") or "").strip()
    h = {
        "wetrakr-api-key": cid,
        "wetrakr-api-version": "1",
    }
    if include_auth and key:
        h["Authorization"] = "Bearer " + key
    return h


def _wetrakr_base() -> str:
    return (_addon().getSetting("wetrakr_api_url").strip() or "https://api.wetrakr.com").rstrip("/")


def _refresh_token(provider: str) -> bool:
    """Refresh expired OAuth access token for Trakt or WeTrakr."""
    a = _addon()
    try:
        if provider == "trakt":
            rtok = a.getSetting("trakt_refresh_token").strip()
            if not rtok:
                return False
            cid = a.getSetting("trakt_client_id").strip() or DEFAULT_TRAKT_CLIENT_ID
            csec = a.getSetting("trakt_client_secret").strip()
            payload = {
                "refresh_token": rtok,
                "client_id": cid,
                "redirect_uri": "urn:ietf:wg:oauth:2.0:oob",
                "grant_type": "refresh_token",
            }
            if csec:
                payload["client_secret"] = csec
            tok = _http_json(TRAKT_API + "/oauth/token", method="POST", payload=payload)
            if tok.get("access_token"):
                a.setSetting("trakt_access_token", tok["access_token"])
                if tok.get("refresh_token"):
                    a.setSetting("trakt_refresh_token", tok["refresh_token"])
                _log("Refreshed Trakt access token")
                return True
        elif provider == "wetrakr":
            rtok = a.getSetting("wetrakr_refresh_token").strip()
            if not rtok:
                return False
            payload = {
                "refresh_token": rtok,
                "client_id": _wetrakr_client_id(),
                "client_secret": _wetrakr_client_secret(),
                "grant_type": "refresh_token",
            }
            hdrs = _wetrakr_headers(include_auth=False)
            try:
                tok = _http_json(_wetrakr_base() + "/oauth/token", method="POST", headers=hdrs, payload=payload)
            except APIHTTPError as e1:
                if e1.code == 400:
                    tok = _http_json(_wetrakr_base() + "/oauth/token", method="POST",
                                     headers=hdrs, payload=payload, form_encoded=True)
                else:
                    raise
            access = tok.get("access_token") or tok.get("token")
            if access:
                a.setSetting("wetrakr_api_key", access)
                if tok.get("refresh_token"):
                    a.setSetting("wetrakr_refresh_token", tok["refresh_token"])
                _log("Refreshed WeTrakr access token")
                return True
    except Exception as e:
        _log("Token refresh failed ({}): {}".format(provider, e), xbmc.LOGWARNING)
    return False


def _authed_json_ex(provider: str, url: str, method: str = "GET", payload: dict = None, timeout: int = 15) -> tuple:
    def _do():
        hdrs = _trakt_headers() if provider == "trakt" else _wetrakr_headers(include_auth=True)
        return _http_json_ex(url, method=method, headers=hdrs, payload=payload, timeout=timeout)

    try:
        return _do()
    except APIHTTPError as he:
        _log("API error ({}) {} -> {}".format(provider, url, he), xbmc.LOGWARNING)
        if he.code == 401 and _refresh_token(provider):
            return _do()
        raise


def _authed_json(provider: str, url: str, method: str = "GET", payload: dict = None, timeout: int = 15):
    data, _ = _authed_json_ex(provider, url, method=method, payload=payload, timeout=timeout)
    return data


# --- Push (Scrobble & Watched) ---

def _push_scrobble(action: str, meta: dict, progress: float):
    """action: 'start' | 'pause' | 'stop' (event-driven only; never called on a timer)."""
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
            _authed_json("trakt", "{}/scrobble/{}".format(TRAKT_API, action), method="POST", payload=payload)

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
            payload = _wetrakr_scrobble_payload(meta, pct)
            if not payload:
                return
            min_prog = max(50, min(100, int(round(threshold))))
            if action in ("start", "stop"):
                ep = "{}/scrobble/{}?min_progress={}".format(_wetrakr_base(), action, min_prog)
            else:
                ep = "{}/scrobble/{}".format(_wetrakr_base(), action)
            _authed_json("wetrakr", ep, method="POST", payload=payload)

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
    ids = _meta_ids(meta)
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
            _authed_json("trakt", TRAKT_API + ep, method="POST", payload=hist_payload)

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
            if is_ep:
                wt_payload = {
                    "shows": [{
                        "ids": ids,
                        "status": "watched",
                        "seasons": [{
                            "number": int(meta["season"]),
                            "episodes": [{"number": int(meta["episode"]), "status": "watched"}],
                        }],
                    }]
                }
            else:
                wt_payload = {"movies": [{"ids": ids, "status": "watched"}]}
            if watched:
                wt_payload["allow_rewatch"] = False
                ep = "/sync/tracking"
            else:
                ep = "/sync/tracking/remove/all"
            _authed_json("wetrakr", _wetrakr_base() + ep, method="POST", payload=wt_payload)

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


def _wetrakr_fetch_compact(path: str, limit: int = 5000, max_pages: int = 50) -> list:
    """Walk WeTrakr compact list using X-Pagination-Next cursor (official Public API)."""
    base = _wetrakr_base()
    all_items = []
    cursor = None
    seen_cursors = set()
    for _ in range(max_pages):
        qs = {"compact": "true", "limit": str(limit)}
        if cursor:
            qs["after"] = cursor
        url = "{}{}?{}".format(base, path, urllib.parse.urlencode(qs))
        data, hdrs = _authed_json_ex("wetrakr", url, timeout=20)
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            items = data.get("items") or data.get("data") or []
        else:
            items = []
        if items:
            all_items.extend(items)
        nxt = (hdrs.get("x-pagination-next") or "").strip()
        if not nxt or nxt in seen_cursors or not items:
            break
        seen_cursors.add(nxt)
        cursor = nxt
    return all_items


def _wetrakr_fetch_paged(path: str, limit: int = 100, max_pages: int = 10) -> list:
    """Walk standard paginated WeTrakr list using page + X-Pagination-Page-Count."""
    base = _wetrakr_base()
    all_items = []
    for page in range(1, max_pages + 1):
        url = "{}{}?{}".format(base, path, urllib.parse.urlencode({"page": str(page), "limit": str(limit)}))
        data, hdrs = _authed_json_ex("wetrakr", url, timeout=15)
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            items = data.get("items") or data.get("data") or []
        else:
            items = []
        if items:
            all_items.extend(items)
        try:
            page_count = int(hdrs.get("x-pagination-page-count") or 1)
        except ValueError:
            page_count = 1
        if page >= page_count or len(items) < limit:
            break
    return all_items


def _wetrakr_activity_signature(act: dict) -> str:
    """Extract only tracking/playback timestamps from /sync/last_activities."""
    if not isinstance(act, dict):
        return ""
    mv = act.get("movies") or {}
    ep = act.get("episodes") or {}
    sh = act.get("shows") or {}
    sig_obj = {
        "mv_w": mv.get("last_tracking_watched_at") or "",
        "mv_r": mv.get("last_tracking_removed_at") or "",
        "mv_p": mv.get("last_playback_at") or "",
        "ep_w": ep.get("last_tracking_watched_at") or "",
        "ep_r": ep.get("last_tracking_removed_at") or "",
        "ep_p": ep.get("last_playback_at") or "",
        "sh_w": sh.get("last_tracking_watched_at") or "",
        "sh_r": sh.get("last_tracking_removed_at") or "",
    }
    return json.dumps(sig_obj, sort_keys=True)


def _parse_wetrakr_episode_row(item: dict) -> tuple:
    """Extract (show_ids_dict, season_int, episode_int) from a WeTrakr episode row (compact or full)."""
    if not isinstance(item, dict):
        return {}, None, None
    ep_obj = item.get("episode") if isinstance(item.get("episode"), dict) else item
    show_ids = (
        item.get("show_ids")
        or ep_obj.get("show_ids")
        or (item.get("show") or {}).get("ids")
        or (ep_obj.get("show") or {}).get("ids")
        or {}
    )
    snum = ep_obj.get("season_number")
    if snum is None:
        snum = ep_obj.get("season")
    if snum is None:
        snum = item.get("season_number")
    enum = ep_obj.get("number")
    if enum is None:
        enum = ep_obj.get("episode_number")
    if enum is None:
        enum = item.get("number")
    if snum is not None and enum is not None:
        try:
            return show_ids, int(snum), int(enum)
        except (TypeError, ValueError):
            return show_ids, None, None
    return show_ids, None, None


def pull_all_from_provider(force: bool = False) -> tuple:
    """Pull watched movies/episodes and playback progress into local remote_sync table."""
    provider = get_active_provider()
    if provider == "none":
        return False, "Sync provider is disabled."

    rows = []
    try:
        if provider == "trakt":
            if not _addon().getSetting("trakt_access_token").strip():
                return False, "Trakt is not authorized yet."
            # 1. Watched movies
            for m in (_authed_json("trakt", TRAKT_API + "/sync/watched/movies") or []):
                ids = (m.get("movie") or {}).get("ids") or {}
                for k in _extract_id_keys("mv:", ids):
                    rows.append((k, 1, 0.0))
            # 2. Watched shows
            for sh in (_authed_json("trakt", TRAKT_API + "/sync/watched/shows") or []):
                ids = (sh.get("show") or {}).get("ids") or {}
                for sea in (sh.get("seasons") or []):
                    snum = sea.get("number")
                    for ep in (sea.get("episodes") or []):
                        enum = ep.get("number")
                        if snum is not None and enum is not None:
                            for k in _extract_id_keys("ep:", ids, ":S{}E{}".format(int(snum), int(enum))):
                                rows.append((k, 1, 0.0))
            # 3. Playback resume points
            for pb in (_authed_json("trakt", TRAKT_API + "/sync/playback") or []):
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
                return False, "WeTrakr is not authorized yet."
            base = _wetrakr_base()

            # Step 1: Check /sync/last_activities first (required by WeTrakr Public API guidelines)
            act = _authed_json("wetrakr", base + "/sync/last_activities") or {}
            cur_sig = _wetrakr_activity_signature(act)
            prev_sig = db.get_sync_state("wetrakr_last_activities")
            inited = db.get_sync_state("wetrakr_initialized") == "1"

            if not force and inited and cur_sig and cur_sig == prev_sig:
                _log("WeTrakr up to date (no changes in last_activities)")
                return True, "WeTrakr is already up to date."

            # Step 2: Playing / Resume points (added before watched so watched status stays preserved)
            playing_mv_cnt = 0
            playing_ep_cnt = 0
            try:
                for item in _wetrakr_fetch_paged("/sync/tracking/playing/movies", limit=100):
                    pb = item.get("playback") or {}
                    prog = float(pb.get("progress_percent") or item.get("progress_percent") or item.get("progress") or 0)
                    if prog < 2.0:
                        continue
                    ids = item.get("ids") or (item.get("movie") or {}).get("ids") or {}
                    keys = _extract_id_keys("mv:", ids)
                    if keys:
                        playing_mv_cnt += 1
                        for k in keys:
                            rows.append((k, 0, prog))
            except Exception as e:
                _log("WeTrakr playing/movies skipped: {}".format(e))

            try:
                for item in _wetrakr_fetch_paged("/sync/tracking/playing/episodes", limit=100):
                    pb = item.get("playback") or {}
                    prog = float(pb.get("progress_percent") or item.get("progress_percent") or item.get("progress") or 0)
                    if prog < 2.0:
                        continue
                    show_ids, snum, enum = _parse_wetrakr_episode_row(item)
                    if show_ids and snum is not None and enum is not None:
                        keys = _extract_id_keys("ep:", show_ids, ":S{}E{}".format(snum, enum))
                        if keys:
                            playing_ep_cnt += 1
                            for k in keys:
                                rows.append((k, 0, prog))
            except Exception as e:
                _log("WeTrakr playing/episodes skipped: {}".format(e))

            # Step 3: Watched movies (compact mode with cursor pagination)
            watched_mv_items = _wetrakr_fetch_compact("/sync/tracking/watched/movies", limit=5000)
            watched_mv_cnt = 0
            for m in watched_mv_items:
                ids = (m.get("ids") if isinstance(m, dict) else None) or ((m.get("movie") or {}).get("ids") if isinstance(m, dict) else None) or {}
                keys = _extract_id_keys("mv:", ids)
                if keys:
                    watched_mv_cnt += 1
                    for k in keys:
                        rows.append((k, 1, 0.0))

            # Step 4: Watched episodes (compact mode; fallback to watch history compact if show_ids absent)
            watched_ep_items = _wetrakr_fetch_compact("/sync/tracking/watched/episodes", limit=5000)
            watched_ep_cnt = 0
            for item in watched_ep_items:
                show_ids, snum, enum = _parse_wetrakr_episode_row(item)
                if show_ids and snum is not None and enum is not None:
                    keys = _extract_id_keys("ep:", show_ids, ":S{}E{}".format(snum, enum))
                    if keys:
                        watched_ep_cnt += 1
                        for k in keys:
                            rows.append((k, 1, 0.0))

            if watched_ep_items and watched_ep_cnt == 0:
                _log("WeTrakr watched/episodes compact lacked show_ids; falling back to watched/history/episodes")
                hist_ep_items = _wetrakr_fetch_compact("/sync/tracking/watched/history/episodes", limit=5000)
                seen_eps = set()
                for item in hist_ep_items:
                    show_ids, snum, enum = _parse_wetrakr_episode_row(item)
                    if show_ids and snum is not None and enum is not None:
                        keys = _extract_id_keys("ep:", show_ids, ":S{}E{}".format(snum, enum))
                        if keys and keys[0] not in seen_eps:
                            seen_eps.add(keys[0])
                            watched_ep_cnt += 1
                            for k in keys:
                                rows.append((k, 1, 0.0))

            db.replace_remote_sync("wetrakr", rows)
            db.set_sync_state("wetrakr_last_activities", cur_sig)
            db.set_sync_state("wetrakr_initialized", "1")
            _log("Synced WeTrakr: {} movies, {} episodes, {} playing ({} index keys)".format(
                watched_mv_cnt, watched_ep_cnt, playing_mv_cnt + playing_ep_cnt, len(rows)
            ))
            return True, "Synced {} movies & {} episodes from WETRAKR.".format(watched_mv_cnt, watched_ep_cnt)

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
        except APIHTTPError as he:
            if he.code == 400:
                continue
            break
        except Exception:
            break

    pdiag.close()
    if authorized:
        xbmcgui.Dialog().notification("Local NZB Streaming", "Trakt Authorized! Syncing...", xbmcgui.NOTIFICATION_INFO, 4000)
        ok, msg = pull_all_from_provider(force=True)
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
    ensure_default_credentials()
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
        cid = _wetrakr_client_id()
        csec = _wetrakr_client_secret()
        base = _wetrakr_base()
        code_url = base + "/oauth/device/code"
        token_url = base + "/oauth/device/token"
        code_payload = {"client_id": cid}
        default_verify = "https://wetrakr.com/activate"
        svc_name = "WeTrakr"
    else:
        return

    req_hdrs = _wetrakr_headers(include_auth=False) if provider == "wetrakr" else None
    try:
        code_resp = _http_json(code_url, method="POST", headers=req_hdrs, payload=code_payload)
    except APIHTTPError as he:
        _log("{} device code failed: {}".format(svc_name, he), xbmc.LOGWARNING)
        xbmcgui.Dialog().ok("{} Authorization".format(svc_name), "Failed to request device code: {}".format(he))
        return
    except Exception as e:
        _log("{} device code error: {}".format(svc_name, e), xbmc.LOGWARNING)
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
                elif provider == "wetrakr":
                    t_payload = {
                        "code": device_code,
                        "device_code": device_code,
                        "client_id": cid,
                        "client_secret": csec,
                        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    }
                else:
                    t_payload = {"device_code": device_code, "code": device_code, "grant_type": "urn:ietf:params:oauth:grant-type:device_code"}
                    if cid:
                        t_payload["client_id"] = cid
                tok = _http_json(token_url, method="POST", headers=req_hdrs, payload=t_payload)
                access = tok.get("access_token") or tok.get("api_key") or tok.get("token")
                if access:
                    _log("{} device auth OK | keys={} | token_type={}".format(
                        svc_name, sorted(list(tok.keys())), tok.get("token_type", "")
                    ))
                    if provider == "trakt":
                        a.setSetting("trakt_access_token", access)
                        if tok.get("refresh_token"):
                            a.setSetting("trakt_refresh_token", tok["refresh_token"])
                    elif provider == "mdblist":
                        a.setSetting("mdblist_api_key", access)
                    elif provider == "wetrakr":
                        a.setSetting("wetrakr_api_key", access)
                        if tok.get("refresh_token"):
                            a.setSetting("wetrakr_refresh_token", tok["refresh_token"])
                    result["ok"] = True
                    stop_event.set()
                    if dlg_box[0]:
                        dlg_box[0].close()
                    return
            except APIHTTPError as he:
                if he.code in (400, 428):
                    continue
                _log("{} token poll failed: {}".format(svc_name, he), xbmc.LOGWARNING)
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
        ok, msg = pull_all_from_provider(force=True)
        xbmcgui.Dialog().notification("Local NZB Streaming", msg, xbmcgui.NOTIFICATION_INFO if ok else xbmcgui.NOTIFICATION_WARNING, 4000)
        xbmc.executebuiltin("Container.Refresh")
    else:
        xbmcgui.Dialog().notification("Local NZB Streaming", "{} authorization cancelled or expired.".format(svc_name), xbmcgui.NOTIFICATION_WARNING, 4000)
