# -*- coding: utf-8 -*-
"""Local NZB Streaming - Kodi Video Plugin by Adel."""

import json
import os
import re
import sys
import urllib.parse
import urllib.request

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
import xbmcvfs

from resources.lib import db, sync_manager
from resources.lib.metadata import (
    parse_release_name,
    resolve_metadata,
    save_manual_match,
    search_candidates,
)
from resources.lib.nntp_pool import NNTPServerPool
from resources.lib.nzb_parser import parse_nzb_vfs
from resources.lib.web_config import open_web_config

ADDON_ID = "plugin.video.localnzb"
ADDON = xbmcaddon.Addon(ADDON_ID)
HANDLE = int(sys.argv[1])
BASE_URL = sys.argv[0]
PROFILE_DIR = xbmcvfs.translatePath(ADDON.getAddonInfo("profile"))
UPLOADS_DIR = os.path.join(PROFILE_DIR, "uploads")
RECENT_FILE = os.path.join(PROFILE_DIR, "recent.json")
ADDON_PATH = ADDON.getAddonInfo("path")
MEDIA_DIR = os.path.join(ADDON_PATH, "resources", "media")


def _media(filename: str) -> str:
    p = os.path.join(MEDIA_DIR, filename)
    return p if os.path.exists(p) else ADDON.getAddonInfo("icon")


def _set_menu_art(li: xbmcgui.ListItem, icon_name: str):
    ic = _media(icon_name)
    li.setArt({"icon": ic, "thumb": ic, "poster": ic, "fanart": ADDON.getAddonInfo("fanart")})


def _build_url(params: dict) -> str:
    return "{}?{}".format(BASE_URL, urllib.parse.urlencode(params))


def _notify(msg: str, heading: str = "Local NZB Streaming", icon=xbmcgui.NOTIFICATION_INFO, ms: int = 4000):
    xbmcgui.Dialog().notification(heading, msg, icon, ms)


def _format_size(num_bytes: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num_bytes < 1024.0:
            return "{:.2f} {}".format(num_bytes, unit)
        num_bytes /= 1024.0
    return "{:.2f} PB".format(num_bytes)


def _format_time(seconds: float) -> str:
    s = int(seconds or 0)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h > 0:
        return "{:d}:{:02d}:{:02d}".format(h, m, sec)
    return "{:02d}:{:02d}".format(m, sec)


def _natural_key(text: str):
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r'(\d+)', text)]


def _load_recent() -> list:
    if not os.path.exists(RECENT_FILE):
        return []
    try:
        with open(RECENT_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return []

    entries = []
    for item in raw:
        if isinstance(item, str):
            entries.append({"path": item, "filename": os.path.basename(item.rstrip('/\\')), "meta": {}})
        elif isinstance(item, dict) and item.get("path"):
            entries.append(item)
    return entries


def _write_recent(entries: list):
    os.makedirs(PROFILE_DIR, exist_ok=True)
    try:
        with open(RECENT_FILE, "w", encoding="utf-8") as f:
            json.dump(entries, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _save_recent(path: str, filename: str, meta: dict):
    limit = int(ADDON.getSetting("recent_limit") or 20)
    entries = [e for e in _load_recent() if e.get("path") != path]
    entries.insert(0, {
        "path": path,
        "filename": filename,
        "meta": meta or {},
    })
    entries = entries[:limit]
    _write_recent(entries)


def _get_metadata_for_file(filename: str, force_refresh: bool = False, cache_only: bool = False) -> dict:
    if ADDON.getSetting("meta_enabled").lower() != "true":
        return {}
    api_key = ADDON.getSetting("tmdb_api_key").strip()
    tvdb_key = ADDON.getSetting("tvdb_api_key").strip()
    lang = ADDON.getSetting("meta_language").strip() or "ar-SA"
    return resolve_metadata(
        filename, api_key=api_key, tvdb_api_key=tvdb_key, lang=lang,
        force_refresh=force_refresh, cache_only=cache_only
    )


def _merge_pb_and_remote(pb_state: dict, meta: dict) -> dict:
    merged = dict(pb_state or {})
    remote = sync_manager.get_remote_state(meta)
    if remote:
        if remote.get("watched"):
            merged["watched"] = 1
        elif not merged.get("watched") and remote.get("progress", 0) >= 2.0:
            if not merged.get("position") and merged.get("duration", 0) > 0:
                merged["position"] = (remote["progress"] / 100.0) * merged["duration"]
            merged["remote_progress"] = remote["progress"]
    return merged


def _apply_meta_to_listitem(li: xbmcgui.ListItem, filename: str, meta: dict, pb_state: dict = None):
    addon_icon = ADDON.getAddonInfo("icon")
    addon_fanart = ADDON.getAddonInfo("fanart")
    poster = (meta or {}).get("poster") or addon_icon
    fanart = (meta or {}).get("fanart") or addon_fanart

    li.setArt({
        "poster": poster,
        "thumb": poster,
        "icon": poster,
        "fanart": fanart,
    })

    info = li.getVideoInfoTag()
    if meta:
        mtype = meta.get("media_type") or "movie"
        info.setMediaType(mtype)
        if mtype == "episode":
            info.setTvShowTitle(meta.get("title") or filename)
            info.setTitle(filename)
            if meta.get("season") is not None:
                info.setSeason(int(meta["season"]))
            if meta.get("episode") is not None:
                info.setEpisode(int(meta["episode"]))
        else:
            info.setTitle(filename)

        if meta.get("year"):
            info.setYear(int(meta["year"]))
        if meta.get("plot"):
            info.setPlot(meta["plot"])

        uids = {}
        if meta.get("imdb_id"):
            uids["imdb"] = str(meta["imdb_id"])
            info.setIMDBNumber(str(meta["imdb_id"]))
        if meta.get("tmdb_id"):
            uids["tmdb"] = str(meta["tmdb_id"])
        if meta.get("tvdb_id"):
            uids["tvdb"] = str(meta["tvdb_id"])
        if uids:
            default_uid = "imdb" if "imdb" in uids else ("tmdb" if "tmdb" in uids else list(uids.keys())[0])
            info.setUniqueIDs(uids, default_uid)
    else:
        info.setTitle(filename)

    eff = _merge_pb_and_remote(pb_state, meta)
    if eff.get("watched"):
        info.setPlaycount(1)
    elif eff.get("position", 0) > 15 and eff.get("duration", 0) > 0:
        info.setResumePoint(float(eff["position"]), float(eff["duration"]))
    elif eff.get("remote_progress", 0) >= 2.0:
        info.setResumePoint(float(eff["remote_progress"]), 100.0)


def show_main_menu():
    xbmcplugin.setPluginCategory(HANDLE, "Local NZB Streaming")
    xbmcplugin.setContent(HANDLE, "files")

    provider = sync_manager.get_active_provider()

    items = [
        ("Browse Any Location (Local / USB / Network)", {"action": "browse_any"}, False, None, "browse.png"),
        ("Favorite Folders", {"action": "favorites"}, True, None, "favorites.png"),
        ("Browse Default NZB Folder", {"action": "browse_folder", "path": ADDON.getSetting("default_folder")}, True, None, "folder.png"),
        ("Uploaded NZB Files", {"action": "browse_folder", "path": UPLOADS_DIR, "is_uploads": "1"}, True, None, "uploads.png"),
        ("Recent NZB Files", {"action": "recent"}, True, [
            ("Clear All Recent History", "RunPlugin({})".format(_build_url({"action": "clear_recent"}))),
        ], "recent.png"),
        ("Configure & Upload via Phone / PC (QR Code)", {"action": "web_config"}, False, None, "qr_web.png"),
    ]

    if provider in ("trakt", "mdblist", "wetrakr"):
        items.append(("Authorize {} (QR Code)".format(provider.upper()), {"action": "auth_sync"}, False, None, "authorize.png"))
    if provider != "none":
        items.append(("Sync Now ({})".format(provider.upper()), {"action": "sync_now"}, False, None, "sync.png"))

    items.extend([
        ("Test Usenet Connection", {"action": "test_nntp"}, False, None, "test_net.png"),
        ("Settings", {"action": "settings"}, False, None, "settings.png"),
    ])

    for label, params, is_folder, ctx, icon_name in items:
        li = xbmcgui.ListItem(label=label)
        _set_menu_art(li, icon_name)
        if ctx:
            li.addContextMenuItems(ctx)
        xbmcplugin.addDirectoryItem(HANDLE, _build_url(params), li, isFolder=is_folder)

    xbmcplugin.endOfDirectory(HANDLE)


def show_favorites():
    xbmcplugin.setPluginCategory(HANDLE, "Favorite Folders")
    xbmcplugin.setContent(HANDLE, "files")

    li_add = xbmcgui.ListItem(label="+ Add Favorite Folder")
    _set_menu_art(li_add, "add_folder.png")
    xbmcplugin.addDirectoryItem(HANDLE, _build_url({"action": "add_favorite"}), li_add, isFolder=False)

    for fav in db.list_favorites():
        li = xbmcgui.ListItem(label=fav["name"])
        _set_menu_art(li, "favorites.png")
        ctx = [
            ("Rename Folder", "RunPlugin({})".format(_build_url({"action": "rename_favorite", "id": fav["id"], "name": fav["name"]}))),
            ("Remove Favorite Folder", "RunPlugin({})".format(_build_url({"action": "remove_favorite", "id": fav["id"]}))),
        ]
        li.addContextMenuItems(ctx)
        xbmcplugin.addDirectoryItem(
            HANDLE,
            _build_url({"action": "browse_folder", "path": fav["path"]}),
            li,
            isFolder=True,
        )

    xbmcplugin.endOfDirectory(HANDLE)


def add_favorite_dialog():
    dlg = xbmcgui.Dialog()
    folder = dlg.browse(0, "Select NZB Folder to Add", "files")
    if not folder:
        return
    default_name = os.path.basename(folder.rstrip("/\\")) or folder
    name = dlg.input("Folder Name", defaultt=default_name)
    if name:
        db.add_favorite(name, folder)
        _notify("Added to Favorite Folders: " + name)
        xbmc.executebuiltin("Container.Refresh")


def rename_favorite_dialog(fav_id: str, old_name: str):
    name = xbmcgui.Dialog().input("Rename Favorite Folder", defaultt=old_name)
    if name and fav_id.isdigit():
        db.rename_favorite(int(fav_id), name)
        xbmc.executebuiltin("Container.Refresh")


def remove_favorite_action(fav_id: str):
    if fav_id.isdigit():
        db.remove_favorite(int(fav_id))
        _notify("Removed from Favorite Folders.")
        xbmc.executebuiltin("Container.Refresh")


def browse_any_nzb():
    dlg = xbmcgui.Dialog()
    nzb_path = dlg.browse(1, "Select NZB File", "files", ".nzb")
    if nzb_path and nzb_path.lower().endswith(".nzb"):
        play_nzb(nzb_path, is_resolved=False)


def browse_folder(folder_path: str, is_uploads: bool = False):
    if is_uploads:
        os.makedirs(UPLOADS_DIR, exist_ok=True)
        folder_path = UPLOADS_DIR

    if not folder_path:
        _notify("Please set a Default NZB Folder in Settings first.", icon=xbmcgui.NOTIFICATION_WARNING)
        ADDON.openSettings()
        return

    if not folder_path.endswith(('/', '\\')):
        folder_path += '/'

    xbmcplugin.setPluginCategory(HANDLE, folder_path)
    show_posters = (
        ADDON.getSetting("meta_enabled").lower() == "true" and
        ADDON.getSetting("folder_posters").lower() == "true"
    )
    xbmcplugin.setContent(HANDLE, "movies" if show_posters else "videos")

    dirs, files = xbmcvfs.listdir(folder_path)
    dirs.sort(key=_natural_key)
    nzb_files = sorted([f for f in files if f.lower().endswith(".nzb")], key=_natural_key)

    for d in dirs:
        full = folder_path + d + '/'
        li = xbmcgui.ListItem(label="[{}]".format(d))
        _set_menu_art(li, "folder.png")
        li.addContextMenuItems([
            ("Add to Favorite Folders", "RunPlugin({})".format(_build_url({"action": "quick_add_fav", "path": full, "name": d}))),
        ])
        xbmcplugin.addDirectoryItem(
            HANDLE,
            _build_url({"action": "browse_folder", "path": full}),
            li,
            isFolder=True,
        )

    full_paths = [folder_path + fn for fn in nzb_files]
    pb_map = db.get_playback_map(full_paths)
    live_lookups = 0

    for fn, full in zip(nzb_files, full_paths):
        meta = {}
        if show_posters:
            meta = _get_metadata_for_file(fn, cache_only=True)
            if not meta and live_lookups < 10:
                meta = _get_metadata_for_file(fn, cache_only=False)
                live_lookups += 1

        pb = pb_map.get(full)
        eff = _merge_pb_and_remote(pb, meta)
        li = xbmcgui.ListItem(label=fn[:-4])
        li.setProperty("IsPlayable", "true")
        _apply_meta_to_listitem(li, fn[:-4], meta, pb)

        ctx = []
        if eff.get("watched"):
            ctx.append(("Mark as Unwatched", "RunPlugin({})".format(_build_url({"action": "set_watched", "path": full, "filename": fn, "val": "0"}))))
        else:
            ctx.append(("Mark as Watched", "RunPlugin({})".format(_build_url({"action": "set_watched", "path": full, "filename": fn, "val": "1"}))))
        if pb and pb.get("position", 0) > 0:
            ctx.append(("Clear Resume Point", "RunPlugin({})".format(_build_url({"action": "clear_resume", "path": full}))))
        ctx.append(("Fix Match (TMDB / TVDB)", "RunPlugin({})".format(_build_url({"action": "fix_match", "filename": fn, "path": full}))))
        ctx.append(("Refresh Metadata (TMDB/TVDB)", "RunPlugin({})".format(_build_url({"action": "refresh_file_meta", "filename": fn}))))
        if is_uploads:
            ctx.append(("Delete Uploaded File", "RunPlugin({})".format(_build_url({"action": "delete_upload", "path": full}))))
        li.addContextMenuItems(ctx)

        xbmcplugin.addDirectoryItem(
            HANDLE,
            _build_url({"action": "play_nzb", "path": full}),
            li,
            isFolder=False,
        )

    xbmcplugin.endOfDirectory(HANDLE)


def show_recent():
    xbmcplugin.setPluginCategory(HANDLE, "Recent NZB Files")
    xbmcplugin.setContent(HANDLE, "movies")

    entries = _load_recent()
    pb_map = db.get_playback_map([e["path"] for e in entries])
    updated = False
    meta_enabled = ADDON.getSetting("meta_enabled").lower() == "true"

    for entry in entries:
        path = entry["path"]
        filename = entry.get("filename") or os.path.basename(path.rstrip('/\\'))
        meta = entry.get("meta") or {}

        if meta_enabled and not meta.get("poster") and not meta.get("_checked"):
            meta = _get_metadata_for_file(filename)
            meta["_checked"] = True
            entry["meta"] = meta
            updated = True

        pb = pb_map.get(path)
        eff = _merge_pb_and_remote(pb, meta)
        li = xbmcgui.ListItem(label=filename)
        li.setProperty("IsPlayable", "true")
        _apply_meta_to_listitem(li, filename, meta, pb)

        ctx = [
            ("Remove from Recent List", "RunPlugin({})".format(_build_url({"action": "remove_recent", "path": path}))),
        ]
        if eff.get("watched"):
            ctx.append(("Mark as Unwatched", "RunPlugin({})".format(_build_url({"action": "set_watched", "path": path, "filename": filename, "val": "0"}))))
        else:
            ctx.append(("Mark as Watched", "RunPlugin({})".format(_build_url({"action": "set_watched", "path": path, "filename": filename, "val": "1"}))))
        if pb and pb.get("position", 0) > 0:
            ctx.append(("Clear Resume Point", "RunPlugin({})".format(_build_url({"action": "clear_resume", "path": path}))))
        ctx.append(("Fix Match (TMDB / TVDB)", "RunPlugin({})".format(_build_url({"action": "fix_match", "filename": filename, "path": path}))))
        ctx.append(("Refresh Metadata (TMDB/TVDB)", "RunPlugin({})".format(_build_url({"action": "refresh_meta", "path": path}))))
        ctx.append(("Clear All Recent History", "RunPlugin({})".format(_build_url({"action": "clear_recent"}))))
        li.addContextMenuItems(ctx)

        xbmcplugin.addDirectoryItem(
            HANDLE,
            _build_url({"action": "play_nzb", "path": path}),
            li,
            isFolder=False,
        )

    if updated:
        _write_recent(entries)

    xbmcplugin.endOfDirectory(HANDLE)


def remove_recent(path: str):
    entries = [e for e in _load_recent() if e.get("path") != path]
    _write_recent(entries)
    _notify("Removed from Recent NZB Files.")
    xbmc.executebuiltin("Container.Refresh")


def clear_recent():
    if xbmcgui.Dialog().yesno("Local NZB Streaming", "Clear all items from Recent NZB Files?"):
        _write_recent([])
        _notify("Recent NZB history cleared.")
        xbmc.executebuiltin("Container.Refresh")


def refresh_meta(path: str):
    entries = _load_recent()
    for entry in entries:
        if entry.get("path") == path:
            filename = entry.get("filename") or os.path.basename(path.rstrip('/\\'))
            meta = _get_metadata_for_file(filename, force_refresh=True)
            meta["_checked"] = True
            entry["meta"] = meta
            break
    _write_recent(entries)
    _notify("Metadata refreshed.")
    xbmc.executebuiltin("Container.Refresh")


def fix_match_dialog(filename: str, path: str = ""):
    tmdb_key = ADDON.getSetting("tmdb_api_key").strip()
    tvdb_key = ADDON.getSetting("tvdb_api_key").strip()
    if not tmdb_key and not tvdb_key:
        _notify("Please enter a TMDB or TVDB API Key in Settings first.", icon=xbmcgui.NOTIFICATION_WARNING)
        return

    lang = ADDON.getSetting("meta_language").strip() or "ar-SA"
    parsed = parse_release_name(filename)
    dlg = xbmcgui.Dialog()

    query = dlg.input("Search TMDB/TVDB (Title, ID, or tvdb:331447)", defaultt=parsed["title"])
    if not query:
        return

    candidates = search_candidates(
        query, parsed["media_type"],
        tmdb_api_key=tmdb_key, tvdb_api_key=tvdb_key, lang=lang
    )
    if not candidates:
        _notify("No matches found for: " + query, icon=xbmcgui.NOTIFICATION_WARNING)
        return

    labels = []
    for c in candidates:
        if c["source"] == "tvdb":
            tag = "[TVDB]"
        else:
            tag = "[TMDB TV]" if c["endpoint"] == "tv" else "[TMDB Movie]"
        yr = " ({})".format(c["year"]) if c["year"] else ""
        orig = " — {}".format(c["orig_title"]) if c["orig_title"] and c["orig_title"] != c["title"] else ""
        labels.append("{} {}{}{} [ID: {}]".format(tag, c["title"], yr, orig, c["id"]))

    idx = dlg.select("Select Correct Match", labels)
    if idx < 0:
        return

    chosen = candidates[idx]
    new_meta = save_manual_match(
        filename, chosen, tmdb_api_key=tmdb_key, tvdb_api_key=tvdb_key, lang=lang
    )

    entries = _load_recent()
    changed = False
    target_title_low = parsed["title"].lower()
    for entry in entries:
        efn = entry.get("filename") or os.path.basename(entry.get("path", "").rstrip('/\\'))
        ep = parse_release_name(efn)
        if entry.get("path") == path or ep["title"].lower() == target_title_low:
            m_copy = dict(new_meta)
            m_copy["season"] = ep.get("season")
            m_copy["episode"] = ep.get("episode")
            entry["meta"] = m_copy
            changed = True
    if changed:
        _write_recent(entries)

    _notify("Matched: {}".format(new_meta.get("title", "")))
    xbmc.executebuiltin("Container.Refresh")


def _queue_next_episodes(nzb_path: str, current_filename: str, current_meta: dict):
    if ADDON.getSetting("auto_queue_next").lower() != "true":
        return
    parsed = parse_release_name(current_filename)
    if parsed.get("media_type") != "episode" or parsed.get("episode") is None:
        return

    if '/' in nzb_path:
        parent = nzb_path.rsplit('/', 1)[0] + '/'
        curr_base = nzb_path.rsplit('/', 1)[1]
    elif '\\' in nzb_path:
        parent = nzb_path.rsplit('\\', 1)[0] + '\\'
        curr_base = nzb_path.rsplit('\\', 1)[1]
    else:
        return

    try:
        _, files = xbmcvfs.listdir(parent)
    except Exception:
        return

    nzbs = sorted([f for f in files if f.lower().endswith(".nzb")], key=_natural_key)
    if curr_base not in nzbs:
        return

    curr_idx = nzbs.index(curr_base)
    upcoming = []
    for fn in nzbs[curr_idx + 1:]:
        p2 = parse_release_name(fn)
        if p2.get("media_type") == "episode" and p2.get("title", "").lower() == parsed.get("title", "").lower():
            upcoming.append((fn, parent + fn))
        if len(upcoming) >= 10:
            break

    if not upcoming:
        return

    pl = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
    for fn, full_path in upcoming:
        li = xbmcgui.ListItem(label=fn[:-4])
        li.setProperty("IsPlayable", "true")
        _apply_meta_to_listitem(li, fn[:-4], current_meta)
        pl.add(_build_url({"action": "play_nzb", "path": full_path, "from_playlist": "1"}), li)


def test_nntp_connection():
    host = ADDON.getSetting("nntp_host").strip()
    if not host:
        _notify("Primary Usenet Host is empty!", icon=xbmcgui.NOTIFICATION_ERROR)
        return
    pool = NNTPServerPool(
        host=host,
        port=int(ADDON.getSetting("nntp_port") or 563),
        use_ssl=ADDON.getSetting("nntp_ssl").lower() == 'true',
        user=ADDON.getSetting("nntp_user").strip(),
        password=ADDON.getSetting("nntp_pass"),
        max_conns=1,
        timeout=int(ADDON.getSetting("socket_timeout") or 15),
    )
    ok, msg = pool.test()
    icon = xbmcgui.NOTIFICATION_INFO if ok else xbmcgui.NOTIFICATION_ERROR
    _notify(msg, heading="Usenet Test", icon=icon, ms=5000)


def _proxy_post(endpoint: str, payload_dict: dict, timeout: int = 15) -> dict:
    port = int(ADDON.getSetting("proxy_port") or 47325)
    url = "http://127.0.0.1:{}{}".format(port, endpoint)
    payload = json.dumps(payload_dict).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _register_with_proxy(file_info: dict, nzb_path: str, meta: dict) -> str:
    port = int(ADDON.getSetting("proxy_port") or 47325)
    payload_dict = dict(file_info)
    payload_dict["nzb_path"] = nzb_path
    payload_dict["meta"] = meta or {}
    data = _proxy_post("/register", payload_dict, timeout=15)
    token = data["token"]
    safe_name = urllib.parse.quote(file_info["filename"])
    return "http://127.0.0.1:{}/stream/{}/{}".format(port, token, safe_name)


def _is_obfuscated_name(filename: str) -> bool:
    stem = os.path.splitext(os.path.basename(filename or ""))[0]
    if not stem:
        return True
    if " " not in stem and "." not in stem and "_" not in stem and "-" not in stem and len(stem) >= 16:
        return True
    return False


def _resolve_best_metadata(stream_filename: str, nzb_path: str) -> dict:
    nzb_base = os.path.basename((nzb_path or "").replace("\\", "/"))
    meta = None
    if stream_filename and not _is_obfuscated_name(stream_filename):
        meta = _get_metadata_for_file(stream_filename)
    if not meta and nzb_base:
        meta = _get_metadata_for_file(nzb_base)
    if meta:
        meta["_checked"] = True
    return meta or {}


def _play_archive_or_probe(parsed: dict, nzb_path: str, is_resolved: bool, from_playlist: bool):
    """Handle multi-volume 7z/RAR/split archives and obfuscated files via the local proxy."""
    port = int(ADDON.getSetting("proxy_port") or 47325)
    auto_largest = ADDON.getSetting("auto_select_largest").lower() == "true"
    archive_sets = parsed.get("archive_sets") or []
    unknown_files = parsed.get("unknown_files") or []
    password = parsed.get("password") or ""
    nzb_base = os.path.basename((nzb_path or "").replace("\\", "/"))
    meta = _resolve_best_metadata("", nzb_path)

    if archive_sets:
        if len(archive_sets) == 1 or auto_largest:
            chosen_set = archive_sets[0]
        else:
            labels = [
                "{} ({} parts, {})".format(s["name"], s["volume_count"], _format_size(s["estimated_size"]))
                for s in archive_sets
            ]
            idx = xbmcgui.Dialog().select("Select Archive to Stream", labels)
            if idx < 0:
                if is_resolved:
                    xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
                return
            chosen_set = archive_sets[idx]

        _notify(
            "Opening {} archive ({} parts)...".format(
                chosen_set["archive_type"].upper(), chosen_set["volume_count"]
            ),
            ms=3000,
        )
        endpoint = "/register_archive"
        req_base = {
            "name": chosen_set["name"],
            "volumes": chosen_set["volumes"],
            "nzb_path": nzb_path,
            "meta": meta,
            "file_index": 0,
        }
    elif unknown_files:
        _notify("Probing obfuscated NZB file...", ms=2500)
        endpoint = "/register_probe"
        req_base = {
            "file_info": unknown_files[0],
            "fallback_name": nzb_base,
            "nzb_path": nzb_path,
            "meta": meta,
        }
    else:
        xbmc.log("[LocalNZB] No playable video or supported archive found in: {}".format(nzb_path), xbmc.LOGWARNING)
        _notify("No playable video or supported archive found in NZB.", icon=xbmcgui.NOTIFICATION_WARNING)
        if is_resolved:
            xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return

    res = None
    for attempt in range(3):
        req_payload = dict(req_base)
        req_payload["password"] = password
        try:
            res = _proxy_post(endpoint, req_payload, timeout=180)
        except Exception as e:
            xbmc.log("[LocalNZB] Archive proxy error for {}: {}".format(nzb_path, e), xbmc.LOGERROR)
            _notify("Local proxy error: {}".format(e), icon=xbmcgui.NOTIFICATION_ERROR)
            if is_resolved:
                xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
            return

        if res.get("ok"):
            break

        err_code = res.get("error_code") or ""
        err_msg = res.get("message") or "Unknown archive error."
        xbmc.log("[LocalNZB] Archive rejected [{}] ({}): {}".format(err_code, nzb_path, err_msg), xbmc.LOGWARNING)

        if err_code in ("PASSWORD_REQUIRED", "WRONG_PASSWORD") and attempt < 2:
            heading = "Wrong Password — Retry" if err_code == "WRONG_PASSWORD" else "Enter Archive Password"
            entered = xbmcgui.Dialog().input(heading, type=xbmcgui.INPUT_ALPHANUM)
            if not entered:
                if is_resolved:
                    xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
                return
            password = entered.strip()
            continue

        if err_code == "COMPRESSED_ARCHIVE":
            method = res.get("method") or "Compressed"
            xbmcgui.Dialog().ok(
                "Local NZB Streaming — Compressed Archive",
                "This archive uses [B]{}[/B] compression (not Store/Copy).\n\n"
                "Compressed archives cannot be seek-streamed directly at normal speed without full extraction. "
                "Please choose an uncompressed (Store / direct MKV) NZB or download it via SABnzbd.".format(method)
            )
        elif err_code == "NO_AES_LIB":
            xbmcgui.Dialog().ok(
                "Local NZB Streaming — Missing AES Module",
                "This archive is encrypted and requires [B]script.module.pycryptodome[/B] in Kodi to decrypt on the fly."
            )
        else:
            xbmcgui.Dialog().ok("Local NZB Streaming", err_msg)

        if is_resolved:
            xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return

    if not res or not res.get("ok"):
        if is_resolved:
            xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return

    vfiles = res.get("video_files") or []
    if len(vfiles) > 1 and not auto_largest and endpoint == "/register_archive":
        labels = ["{} ({})".format(v["filename"], _format_size(v["size"])) for v in vfiles]
        idx = xbmcgui.Dialog().select("Select Video Inside Archive", labels)
        if idx < 0:
            if is_resolved:
                xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
            return
        if idx != 0:
            req_payload = dict(req_base)
            req_payload["password"] = password
            req_payload["file_index"] = idx
            res = _proxy_post(endpoint, req_payload, timeout=30)
            if not res.get("ok"):
                _notify(res.get("message", "Archive error"), icon=xbmcgui.NOTIFICATION_ERROR)
                if is_resolved:
                    xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
                return

    selected_name = res.get("selected_filename") or nzb_base
    token = res["token"]
    arc_type = (res.get("archive_type") or "").upper()
    is_enc = bool(res.get("encrypted"))
    method_label = res.get("method") or "Store"

    better_meta = _resolve_best_metadata(selected_name, nzb_path)
    if better_meta and better_meta != meta:
        meta = better_meta
        try:
            if endpoint == "/register_archive":
                req_upd = dict(req_base)
                req_upd["password"] = password
                req_upd["meta"] = meta
                _proxy_post(endpoint, req_upd, timeout=10)
        except Exception:
            pass

    if is_enc:
        _notify(
            "{} ({}) — slight startup delay, normal playback speed.".format(arc_type, method_label),
            ms=4500,
        )
    elif arc_type in ("7Z", "RAR5", "RAR4"):
        _notify(
            "{} (Uncompressed Store) — streaming at full speed.".format(arc_type),
            ms=3500,
        )

    safe_name = urllib.parse.quote(selected_name)
    stream_url = "http://127.0.0.1:{}/stream/{}/{}".format(port, token, safe_name)

    display_name = selected_name if not _is_obfuscated_name(selected_name) else nzb_base
    _save_recent(nzb_path, display_name, meta)
    pb = db.get_playback(nzb_path) if ADDON.getSetting("save_resume").lower() == "true" else {}

    li = xbmcgui.ListItem(label=display_name, path=stream_url)
    _apply_meta_to_listitem(li, display_name, meta, None if is_resolved else pb)
    li.getVideoInfoTag().setFilenameAndPath(stream_url)

    if is_resolved:
        xbmcplugin.setResolvedUrl(HANDLE, True, li)
    else:
        if pb and not pb.get("watched") and pb.get("position", 0) > 15:
            if xbmcgui.Dialog().yesno(
                "Local NZB Streaming",
                "Resume from {}?".format(_format_time(pb["position"]))
            ):
                li.setProperty("StartOffset", str(pb["position"]))
        xbmc.Player().play(stream_url, li)

    if not from_playlist:
        _queue_next_episodes(nzb_path, display_name, meta)


def play_nzb(nzb_path: str, is_resolved: bool = False, from_playlist: bool = False):
    if not ADDON.getSetting("nntp_host").strip():
        _notify("Please configure your Usenet server in Settings first.", icon=xbmcgui.NOTIFICATION_ERROR)
        ADDON.openSettings()
        if is_resolved:
            xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return

    try:
        parsed = parse_nzb_vfs(nzb_path)
    except Exception as e:
        xbmc.log("[LocalNZB] Failed to parse NZB {}: {}".format(nzb_path, e), xbmc.LOGERROR)
        _notify("Failed to parse NZB: {}".format(e), icon=xbmcgui.NOTIFICATION_ERROR)
        if is_resolved:
            xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return

    video_files = parsed["video_files"]
    if not video_files:
        _play_archive_or_probe(parsed, nzb_path, is_resolved=is_resolved, from_playlist=from_playlist)
        return

    auto_largest = ADDON.getSetting("auto_select_largest").lower() == "true"
    if len(video_files) == 1 or auto_largest:
        chosen = video_files[0]
    else:
        labels = ["{} ({})".format(f["filename"], _format_size(f["estimated_size"])) for f in video_files]
        idx = xbmcgui.Dialog().select("Select Video File to Stream", labels)
        if idx < 0:
            if is_resolved:
                xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
            return
        chosen = video_files[idx]

    meta = _resolve_best_metadata(chosen["filename"], nzb_path)

    try:
        stream_url = _register_with_proxy(chosen, nzb_path, meta)
    except Exception as e:
        xbmc.log("[LocalNZB] Local proxy error for {}: {}".format(nzb_path, e), xbmc.LOGERROR)
        _notify("Local proxy error: {}".format(e), icon=xbmcgui.NOTIFICATION_ERROR)
        if is_resolved:
            xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return

    _save_recent(nzb_path, chosen["filename"], meta)

    pb = db.get_playback(nzb_path) if ADDON.getSetting("save_resume").lower() == "true" else {}

    li = xbmcgui.ListItem(label=chosen["filename"], path=stream_url)
    # When is_resolved=True, Kodi has already prompted "Resume / Play from beginning" on the list item;
    # passing pb_state=None prevents overriding the user's "Play from beginning" choice.
    _apply_meta_to_listitem(li, chosen["filename"], meta, None if is_resolved else pb)
    li.getVideoInfoTag().setFilenameAndPath(stream_url)

    if is_resolved:
        xbmcplugin.setResolvedUrl(HANDLE, True, li)
    else:
        if pb and not pb.get("watched") and pb.get("position", 0) > 15:
            if xbmcgui.Dialog().yesno(
                "Local NZB Streaming",
                "Resume from {}?".format(_format_time(pb["position"]))
            ):
                li.setProperty("StartOffset", str(pb["position"]))
        xbmc.Player().play(stream_url, li)

    if not from_playlist:
        _queue_next_episodes(nzb_path, chosen["filename"], meta)


def router(paramstring: str):
    params = dict(urllib.parse.parse_qsl(paramstring))
    action = params.get("action")

    if not action:
        show_main_menu()
    elif action == "browse_any":
        browse_any_nzb()
    elif action == "favorites":
        show_favorites()
    elif action == "add_favorite":
        add_favorite_dialog()
    elif action == "quick_add_fav":
        db.add_favorite(params.get("name", ""), params.get("path", ""))
        _notify("Added to Favorite Folders.")
    elif action == "rename_favorite":
        rename_favorite_dialog(params.get("id", ""), params.get("name", ""))
    elif action == "remove_favorite":
        remove_favorite_action(params.get("id", ""))
    elif action == "browse_folder":
        browse_folder(params.get("path", ""), is_uploads=(params.get("is_uploads") == "1"))
    elif action == "recent":
        show_recent()
    elif action == "remove_recent":
        remove_recent(params.get("path", ""))
    elif action == "clear_recent":
        clear_recent()
    elif action == "refresh_meta":
        refresh_meta(params.get("path", ""))
    elif action == "refresh_file_meta":
        _get_metadata_for_file(params.get("filename", ""), force_refresh=True)
        _notify("Metadata refreshed.")
        xbmc.executebuiltin("Container.Refresh")
    elif action == "fix_match":
        fix_match_dialog(params.get("filename", ""), params.get("path", ""))
    elif action == "set_watched":
        p = params.get("path", "")
        fn = params.get("filename", "") or os.path.basename(p.rstrip('/\\'))
        val = (params.get("val") == "1")
        db.set_watched(p, val)
        meta = _get_metadata_for_file(fn, cache_only=True)
        if meta:
            sync_manager.mark_watched_async(meta, val)
        xbmc.executebuiltin("Container.Refresh")
    elif action == "clear_resume":
        db.clear_resume(params.get("path", ""))
        _notify("Resume point cleared.")
        xbmc.executebuiltin("Container.Refresh")
    elif action == "delete_upload":
        p = params.get("path", "")
        if p and os.path.exists(p):
            try:
                os.remove(p)
                _notify("Deleted uploaded NZB.")
            except Exception:
                pass
        xbmc.executebuiltin("Container.Refresh")
    elif action == "auth_sync":
        sync_manager.authorize_provider_qr()
    elif action == "sync_now":
        ok, msg = sync_manager.pull_all_from_provider(force=True)
        _notify(msg, icon=xbmcgui.NOTIFICATION_INFO if ok else xbmcgui.NOTIFICATION_WARNING)
        xbmc.executebuiltin("Container.Refresh")
    elif action == "web_config":
        play_path = open_web_config()
        if play_path:
            play_nzb(play_path, is_resolved=False)
    elif action == "test_nntp":
        test_nntp_connection()
    elif action == "settings":
        ADDON.openSettings()
    elif action == "play_nzb":
        play_nzb(
            params.get("path", ""),
            is_resolved=True,
            from_playlist=(params.get("from_playlist") == "1"),
        )


if __name__ == "__main__":
    router(sys.argv[2][1:] if len(sys.argv) > 2 else "")
