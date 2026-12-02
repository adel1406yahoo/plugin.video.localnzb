# -*- coding: utf-8 -*-
import sys
import os
import posixpath
import base64
import json
import time
from urllib.parse import urlencode, parse_qsl, quote, unquote, urlsplit
from xml.etree import ElementTree as ET
from email.utils import parsedate_to_datetime

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
import xbmcvfs

try:
    import requests
except Exception:
    requests = None

from resources.lib.torbox_api import (
    TorboxAPI,
    TorboxAPIError,
    TYPE_LABELS,
    TYPE_SHORT,
    format_size,
    format_item_state,
    is_item_ready,
    is_item_problematic,
    match_webdav_path_to_cloud_items,
    match_webdav_file_to_cloud,
    search_matches_query,
)
from resources.lib.downloader import (
    is_download_active,
    active_download_label,
    request_cancel_download,
    choose_destination_dir,
    download_entries,
    sanitize_filename,
    join_vfs_path,
    ensure_vfs_dir,
)

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo('id')
ADDON_NAME = ADDON.getAddonInfo('name')
HANDLE = int(sys.argv[1])
BASE_URL = sys.argv[0]
PROFILE_DIR = xbmcvfs.translatePath(ADDON.getAddonInfo('profile'))
RECENTS_FILE = os.path.join(PROFILE_DIR, 'recently_played.json')
ALIASES_FILE = os.path.join(PROFILE_DIR, 'display_aliases.json')
SEARCH_HISTORY_FILE = os.path.join(PROFILE_DIR, 'search_history.json')
CLOUD_CACHE_FILE = os.path.join(PROFILE_DIR, 'cloud_index_cache.json')
WEBDAV_CACHE_FILE = os.path.join(PROFILE_DIR, 'webdav_root_cache.json')
TOMBSTONES_FILE = os.path.join(PROFILE_DIR, 'deleted_tombstones.json')

CLOUD_CACHE_TTL = 600       # 10 minutes for instant search
WEBDAV_CACHE_TTL = 300      # 5 minutes for WebDAV-only search fallback
TOMBSTONE_TTL = 180         # 3 minutes to mask stale TorBox WebDAV/API cache after delete
MAX_SEARCH_HISTORY = 30

USER_AGENT = 'Kodi Torbox Browser/2.1.3'

VIDEO_EXTS = {
    '.mkv', '.mp4', '.avi', '.mov', '.ts', '.m2ts', '.wmv', '.flv', '.webm',
    '.mpg', '.mpeg', '.m4v', '.iso', '.strm', '.mp2', '.mp2v', '.mpv', '.m3u8'
}
AUDIO_EXTS = {'.mp3', '.flac', '.aac', '.m4a', '.wav', '.ogg'}

SORT_LABELS = {
    'az': 'A-Z',
    'za': 'Z-A',
    'newest': 'Newest Added',
    'oldest': 'Oldest Added',
    'largest': 'Largest First',
    'smallest': 'Smallest First',
}

PROPFIND_BODY = """<?xml version="1.0" encoding="utf-8"?>
<d:propfind xmlns:d="DAV:">
  <d:prop>
    <d:displayname/>
    <d:resourcetype/>
    <d:getcontentlength/>
    <d:getcontenttype/>
    <d:getlastmodified/>
  </d:prop>
</d:propfind>"""


def log(msg, level=xbmc.LOGINFO):
    xbmc.log('[%s] %s' % (ADDON_ID, msg), level)


def ensure_profile_dir():
    if not xbmcvfs.exists(PROFILE_DIR):
        xbmcvfs.mkdirs(PROFILE_DIR)


def _read_json(filepath, default):
    ensure_profile_dir()
    if not xbmcvfs.exists(filepath):
        return default
    f = xbmcvfs.File(filepath)
    try:
        raw = f.read()
    finally:
        f.close()
    try:
        return json.loads(raw)
    except Exception:
        return default


def _write_json(filepath, data):
    ensure_profile_dir()
    f = xbmcvfs.File(filepath, 'w')
    try:
        f.write(json.dumps(data, ensure_ascii=False))
    finally:
        f.close()


def get_setting(key, default=''):
    try:
        return ADDON.getSettingString(key)
    except Exception:
        try:
            return ADDON.getSetting(key)
        except Exception:
            return default


def set_setting(key, value):
    try:
        ADDON.setSettingString(key, value)
    except Exception:
        ADDON.setSetting(key, value)


def get_bool(key, default=False):
    try:
        return ADDON.getSettingBool(key)
    except Exception:
        val = get_setting(key, 'true' if default else 'false')
        return str(val).lower() == 'true'


def set_bool(key, value):
    try:
        ADDON.setSettingBool(key, bool(value))
    except Exception:
        set_setting(key, 'true' if value else 'false')


def get_sort_mode():
    mode = (get_setting('sort_mode', 'az') or 'az').strip().lower()
    return mode if mode in SORT_LABELS else 'az'


def set_sort_mode(mode):
    if mode not in SORT_LABELS:
        mode = 'az'
    set_setting('sort_mode', mode)


def get_api_key():
    return (get_setting('torbox_api_key') or '').strip()


def build_url(query):
    return BASE_URL + '?' + urlencode(query)


def ok_dialog(message, title=None):
    xbmcgui.Dialog().ok(title or ADDON_NAME, message)


def notify(message, icon=xbmcgui.NOTIFICATION_INFO, ms=3500):
    xbmcgui.Dialog().notification(ADDON_NAME, message, icon, ms)


def ensure_requests():
    if requests is None:
        ok_dialog('script.module.requests is not installed in Kodi.')
        return False
    return True


def get_creds():
    base = (get_setting('webdav_base') or 'https://webdav.torbox.app').strip().rstrip('/')
    user = (get_setting('webdav_user') or '').strip()
    passwd = get_setting('webdav_pass') or ''
    return base, user, passwd


def auth_ok(show_dialog=True):
    base, user, passwd = get_creds()
    if not base or not user or not passwd:
        if show_dialog:
            ok_dialog('Open Quick Setup inside the add-on and enter your Torbox WebDAV URL, username/email, and password.')
        return False
    return True


def ensure_api_key(prompt_if_missing=True):
    key = get_api_key()
    if key:
        return key
    if not prompt_if_missing:
        return ''
    if xbmcgui.Dialog().yesno(
        ADDON_NAME,
        'This feature uses the Torbox API Key (found at torbox.app/settings).\n\nWould you like to enter your Torbox API Key now?',
    ):
        kb = xbmc.Keyboard('', 'Enter Torbox API Key')
        kb.setHiddenInput(True)
        kb.doModal()
        if kb.isConfirmed():
            entered = kb.getText().strip()
            if entered:
                set_setting('torbox_api_key', entered)
                notify('Torbox API Key saved.')
                return entered
    return ''


def session():
    s = requests.Session()
    s.headers.update({'User-Agent': USER_AGENT, 'Accept': '*/*'})
    return s


def quote_path_preserving_slashes(path):
    path = (path or '/').strip()
    if not path or path == '/':
        return '/'
    parts = [quote(p, safe='') for p in path.strip('/').split('/') if p != '']
    return '/' + '/'.join(parts)


def quote_path_relaxed(path):
    path = (path or '/').strip()
    if not path or path == '/':
        return '/'
    parts = [quote(p, safe="[]()!$'*,;@&=+~-") for p in path.strip('/').split('/') if p != '']
    return '/' + '/'.join(parts)


def join_webdav_url(base, path):
    return base + quote_path_preserving_slashes(path)


def join_webdav_url_relaxed(base, path):
    return base + quote_path_relaxed(path)


def href_to_relative_path(href, current_base):
    if not href:
        return None
    parsed = urlsplit(href)
    path = unquote(parsed.path or href)
    base_path = urlsplit(current_base).path or ''
    base_root = base_path[:-1] if base_path.endswith('/') else base_path
    rel = path[len(base_root):] if base_root and path.startswith(base_root) else path
    if not rel.startswith('/'):
        rel = '/' + rel
    if rel.endswith('/') and rel != '/':
        rel = rel[:-1]
    return rel


def display_name_from_path(path):
    path = (path or '/').rstrip('/')
    name = posixpath.basename(path) if path else '/'
    return unquote(name) if name else '/'


def parse_http_datetime(value):
    if not value:
        return 0
    try:
        return int(parsedate_to_datetime(value).timestamp())
    except Exception:
        return 0


def format_ts(ts):
    try:
        ts_int = int(ts)
        if ts_int <= 0:
            return ''
        return time.strftime('%Y-%m-%d %H:%M', time.localtime(ts_int))
    except Exception:
        return ''


def is_allowed_file(name):
    if get_bool('show_all_files', False):
        return True
    ext = os.path.splitext(name.lower())[1]
    return ext in VIDEO_EXTS or ext in AUDIO_EXTS


def is_video_file(name):
    return os.path.splitext((name or '').lower())[1] in VIDEO_EXTS


def dav_request(path='/', depth='1'):
    base, user, passwd = get_creds()
    url = join_webdav_url(base, path)
    headers = {'Depth': depth, 'Content-Type': 'application/xml; charset=utf-8'}
    s = session()
    return s.request('PROPFIND', url, headers=headers, data=PROPFIND_BODY.encode('utf-8'), auth=(user, passwd), timeout=30)


# ---------------------------------------------------------------------------
# Search History Persistence & Management
# ---------------------------------------------------------------------------
def load_search_history():
    data = _read_json(SEARCH_HISTORY_FILE, [])
    if not isinstance(data, list):
        return []
    rows = []
    for row in data:
        if isinstance(row, str) and row.strip():
            rows.append({'query': row.strip(), 'ts': 0})
        elif isinstance(row, dict) and (row.get('query') or '').strip():
            rows.append({
                'query': str(row.get('query')).strip(),
                'ts': int(row.get('ts') or 0),
            })
    return rows


def save_search_history(rows):
    _write_json(SEARCH_HISTORY_FILE, rows[:MAX_SEARCH_HISTORY])


def record_search_term(term):
    clean = (term or '').strip()
    if not clean:
        return
    clean_low = clean.casefold()
    rows = [r for r in load_search_history() if r['query'].casefold() != clean_low]
    rows.insert(0, {'query': clean, 'ts': int(time.time())})
    save_search_history(rows)


def delete_search_term(term):
    clean_low = (term or '').strip().casefold()
    if not clean_low:
        return 0
    rows = load_search_history()
    kept = [r for r in rows if r['query'].casefold() != clean_low]
    removed = len(rows) - len(kept)
    if removed:
        save_search_history(kept)
    return removed


def clear_search_history_all():
    save_search_history([])


def manage_search_history():
    rows = load_search_history()
    if not rows:
        ok_dialog('Search history is empty.')
        return
    idx = xbmcgui.Dialog().select(
        'Manage Search History',
        ['Delete selected searches', 'Clear all search history'],
    )
    if idx < 0:
        return
    if idx == 0:
        labels = [
            '%s%s' % (r['query'], ('  [%s]' % format_ts(r['ts'])) if r.get('ts') else '')
            for r in rows
        ]
        selected = xbmcgui.Dialog().multiselect('Delete selected searches', labels)
        if not selected:
            return
        kept = [r for i, r in enumerate(rows) if i not in selected]
        removed = len(rows) - len(kept)
        if removed:
            save_search_history(kept)
            notify('Removed %d search item(s).' % removed)
            xbmc.executebuiltin('Container.Refresh')
    elif idx == 1:
        if xbmcgui.Dialog().yesno(ADDON_NAME, 'Clear all %d saved search item(s)?' % len(rows)):
            clear_search_history_all()
            notify('Search history cleared.')
            xbmc.executebuiltin('Container.Refresh')


# ---------------------------------------------------------------------------
# Deleted Tombstones & Instant Search Index Cache
# ---------------------------------------------------------------------------
def _load_tombstones():
    now = time.time()
    raw = _read_json(TOMBSTONES_FILE, {})
    if not isinstance(raw, dict):
        return {'paths': {}, 'ids': {}, 'names': {}}
    cleaned = {'paths': {}, 'ids': {}, 'names': {}}
    changed = False
    for bucket in ('paths', 'ids', 'names'):
        src = raw.get(bucket) or {}
        if not isinstance(src, dict):
            continue
        for k, exp in src.items():
            try:
                if float(exp) > now:
                    cleaned[bucket][k] = float(exp)
                else:
                    changed = True
            except Exception:
                changed = True
    if changed:
        _write_json(TOMBSTONES_FILE, cleaned)
    return cleaned


def record_deleted_tombstone(dav_path='', ctype='', item_id='', name=''):
    ts = _load_tombstones()
    exp = time.time() + TOMBSTONE_TTL
    if dav_path:
        norm_p = (dav_path or '').rstrip('/').casefold()
        if norm_p:
            ts['paths'][norm_p] = exp
    if ctype and item_id not in (None, ''):
        ts['ids']['%s:%s' % (ctype, str(item_id))] = exp
    if name:
        ts['names'][str(name).strip().casefold()] = exp
    _write_json(TOMBSTONES_FILE, ts)
    evict_from_local_caches(dav_path=dav_path, ctype=ctype, item_id=item_id, name=name)


def filter_tombstoned_dav_items(items):
    ts = _load_tombstones()
    if not ts['paths'] and not ts['names']:
        return items
    kept = []
    for it in items:
        p = (it.get('path') or '').rstrip('/').casefold()
        n = (it.get('name') or '').strip().casefold()
        if p in ts['paths'] or n in ts['names']:
            continue
        kept.append(it)
    return kept


def filter_tombstoned_cloud_items(items):
    ts = _load_tombstones()
    if not ts['ids']:
        return items
    kept = []
    for it in items:
        key = '%s:%s' % (it.get('_type', ''), str(it.get('id', '')))
        if key in ts['ids']:
            continue
        kept.append(it)
    return kept


def evict_from_local_caches(dav_path='', ctype='', item_id='', name=''):
    cc = _read_json(CLOUD_CACHE_FILE, None)
    if isinstance(cc, dict) and isinstance(cc.get('items'), list):
        orig_len = len(cc['items'])
        new_items = []
        for it in cc['items']:
            if ctype and item_id not in (None, '') and it.get('_type') == ctype and str(it.get('id')) == str(item_id):
                continue
            if name and (it.get('name') or '').strip().casefold() == name.strip().casefold():
                continue
            new_items.append(it)
        if len(new_items) != orig_len:
            cc['items'] = new_items
            _write_json(CLOUD_CACHE_FILE, cc)

    wc = _read_json(WEBDAV_CACHE_FILE, None)
    if isinstance(wc, dict) and isinstance(wc.get('items'), list):
        norm_p = (dav_path or '').rstrip('/').casefold()
        norm_n = (name or '').strip().casefold()
        new_w = [
            it for it in wc['items']
            if (not norm_p or (it.get('path') or '').rstrip('/').casefold() != norm_p)
            and (not norm_n or (it.get('name') or '').strip().casefold() != norm_n)
        ]
        if len(new_w) != len(wc['items']):
            wc['items'] = new_w
            _write_json(WEBDAV_CACHE_FILE, wc)


def invalidate_all_caches():
    for fp in (CLOUD_CACHE_FILE, WEBDAV_CACHE_FILE):
        try:
            if xbmcvfs.exists(fp):
                xbmcvfs.delete(fp)
        except Exception:
            pass


def get_cloud_items_cached(api_key, force_refresh=False):
    now = time.time()
    if not force_refresh:
        cached = _read_json(CLOUD_CACHE_FILE, None)
        if isinstance(cached, dict) and isinstance(cached.get('items'), list):
            age = now - float(cached.get('ts') or 0)
            if age < CLOUD_CACHE_TTL and cached.get('items'):
                return filter_tombstoned_cloud_items(cached['items']), True

    t0 = time.monotonic()
    items, errors = TorboxAPI(api_key).list_all_cloud(bypass_cache=force_refresh)
    items = filter_tombstoned_cloud_items(items)
    if items or not errors:
        _write_json(CLOUD_CACHE_FILE, {'ts': now, 'items': items})
    log('Cloud index fetched: %d item(s) in %.2fs (bypass_cache=%s)' % (len(items), time.monotonic() - t0, force_refresh))
    return items, False


# ---------------------------------------------------------------------------
# Display Aliases (Local Rename Fallback)
# ---------------------------------------------------------------------------
def load_aliases():
    data = _read_json(ALIASES_FILE, {})
    return data if isinstance(data, dict) else {}


def save_aliases(data):
    _write_json(ALIASES_FILE, data)


def set_alias(path_key, new_name):
    aliases = load_aliases()
    aliases[path_key] = new_name.strip()
    save_aliases(aliases)


def remove_alias(path_key):
    aliases = load_aliases()
    if path_key in aliases:
        del aliases[path_key]
        save_aliases(aliases)
        return True
    return False


# ---------------------------------------------------------------------------
# WebDAV Parsing & Sorting
# ---------------------------------------------------------------------------
def _size_int(item):
    try:
        return int(item.get('size') or 0)
    except Exception:
        return 0


def apply_sort(items, mode=None):
    mode = mode or get_sort_mode()
    folder_first = get_bool('folder_first', True)

    if mode == 'za':
        items = sorted(items, key=lambda x: x['display_name'].casefold(), reverse=True)
    elif mode == 'newest':
        items = sorted(items, key=lambda x: (x.get('modified_ts', 0), x['display_name'].casefold()), reverse=True)
    elif mode == 'oldest':
        items = sorted(items, key=lambda x: (x.get('modified_ts', 0), x['display_name'].casefold()))
    elif mode == 'largest':
        items = sorted(items, key=lambda x: (_size_int(x), x['display_name'].casefold()), reverse=True)
    elif mode == 'smallest':
        items = sorted(items, key=lambda x: (_size_int(x), x['display_name'].casefold()))
    else:
        items = sorted(items, key=lambda x: x['display_name'].casefold())

    if folder_first:
        dirs = [x for x in items if x['is_dir']]
        files = [x for x in items if not x['is_dir']]
        items = dirs + files
    return items


def parse_multistatus(xml_text, current_path='/', current_base='https://webdav.torbox.app', aliases=None):
    ns = {'d': 'DAV:'}
    root = ET.fromstring(xml_text.encode('utf-8') if isinstance(xml_text, str) else xml_text)
    current_norm = (current_path or '/').rstrip('/') or '/'
    aliases = aliases if aliases is not None else load_aliases()
    items = []
    for response in root.findall('d:response', ns):
        href = response.findtext('d:href', default='', namespaces=ns)
        rel = href_to_relative_path(href, current_base)
        if not rel:
            continue
        if rel == current_norm or rel.rstrip('/') == current_norm.rstrip('/'):
            continue
        propstat = response.find('d:propstat', ns)
        if propstat is None:
            continue
        prop = propstat.find('d:prop', ns)
        if prop is None:
            continue
        rtype = prop.find('d:resourcetype', ns)
        is_dir = rtype is not None and rtype.find('d:collection', ns) is not None
        display = prop.findtext('d:displayname', default='', namespaces=ns)
        raw_name = display or display_name_from_path(rel)
        alias_name = aliases.get(rel, '')
        size = prop.findtext('d:getcontentlength', default='', namespaces=ns)
        ctype = prop.findtext('d:getcontenttype', default='', namespaces=ns)
        modified = prop.findtext('d:getlastmodified', default='', namespaces=ns)
        items.append({
            'name': raw_name,
            'display_name': alias_name or raw_name,
            'has_alias': bool(alias_name),
            'path': rel,
            'is_dir': is_dir,
            'size': size,
            'content_type': ctype,
            'modified': modified,
            'modified_ts': parse_http_datetime(modified),
        })

    deduped, seen = [], set()
    for item in items:
        key = (item['path'], item['is_dir'])
        if key not in seen:
            seen.add(key)
            deduped.append(item)
    deduped = filter_tombstoned_dav_items(deduped)
    return apply_sort(deduped)


# ---------------------------------------------------------------------------
# Directory Item Helpers (Kodi 20/21/22 InfoTagVideo)
# ---------------------------------------------------------------------------
def _apply_video_info(li, title, plot=''):
    try:
        tag = li.getVideoInfoTag()
        if title:
            tag.setTitle(title)
        if plot:
            tag.setPlot(plot)
        return
    except Exception:
        pass
    try:
        info = {'title': title}
        if plot:
            info['plot'] = plot
        li.setInfo('video', info)
    except Exception:
        pass


def add_dir(label, query, icon='DefaultFolder.png', plot='', context_items=None, is_folder=True):
    li = xbmcgui.ListItem(label=label)
    li.setArt({'icon': icon, 'thumb': icon})
    li.setProperty('IsPlayable', 'false')
    _apply_video_info(li, label, plot)
    if context_items:
        try:
            li.addContextMenuItems(context_items)
        except Exception:
            pass
    xbmcplugin.addDirectoryItem(HANDLE, build_url(query), li, is_folder)


def add_file(label, file_path, size='', modified='', played_at='', context_items=None, play_query=None):
    size_text = format_size(size)
    display_label = label + ('  [%s]' % size_text if size_text else '')
    li = xbmcgui.ListItem(label=display_label)
    li.setProperty('IsPlayable', 'true')
    if size_text:
        try:
            li.setLabel2(size_text)
        except Exception:
            pass
    plot_bits = []
    if size_text:
        plot_bits.append('Size: ' + size_text)
    if modified:
        plot_bits.append('Added/Modified: ' + modified)
    if played_at:
        plot_bits.append('Last played: ' + played_at)
    _apply_video_info(li, label, ' | '.join(plot_bits))
    if context_items:
        try:
            li.addContextMenuItems(context_items)
        except Exception:
            pass
    query = play_query or {'action': 'play', 'path': file_path, 'size': str(size or '')}
    xbmcplugin.addDirectoryItem(HANDLE, build_url(query), li, False)


def end_dir(success=True):
    try:
        xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_UNSORTED)
    except Exception:
        pass
    try:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=success, updateListing=False, cacheToDisc=False)
    except TypeError:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=success)


# ---------------------------------------------------------------------------
# Recently Played (supports both WebDAV and Cloud/Search playback)
# ---------------------------------------------------------------------------
def load_recently_played():
    data = _read_json(RECENTS_FILE, [])
    if not isinstance(data, list):
        return []
    normalized = []
    for row in data:
        if not isinstance(row, dict):
            continue
        normalized.append({
            'path': row.get('path', ''),
            'label': row.get('label', ''),
            'size': row.get('size', ''),
            'played_ts': row.get('played_ts', 0),
            'completed': bool(row.get('completed', False)),
            'source': row.get('source', 'webdav'),
            'ctype': row.get('ctype', ''),
            'item_id': row.get('item_id', ''),
            'file_id': row.get('file_id', ''),
        })
    return normalized


def save_recently_played(rows):
    _write_json(RECENTS_FILE, rows)


def clear_recently_played():
    save_recently_played([])


def remove_recent_path(path):
    rows = load_recently_played()
    kept = [r for r in rows if r.get('path') != path]
    removed = len(rows) - len(kept)
    if removed:
        save_recently_played(kept)
    return removed


def clear_completed_recently_played():
    rows = load_recently_played()
    kept = [r for r in rows if not r.get('completed')]
    removed = len(rows) - len(kept)
    if removed:
        save_recently_played(kept)
    return removed


def select_recently_played_to_delete():
    rows = load_recently_played()
    if not rows:
        ok_dialog('Recently Played is empty.')
        return 0
    labels = []
    for row in rows:
        marker = '[Done] ' if row.get('completed') else ''
        played = format_ts(row.get('played_ts', 0))
        labels.append('%s%s%s' % (marker, row.get('label') or display_name_from_path(row.get('path', '')), ('  [%s]' % played) if played else ''))
    indexes = xbmcgui.Dialog().multiselect('Delete selected items', labels)
    if indexes is None:
        return 0
    kept = [row for i, row in enumerate(rows) if i not in indexes]
    removed = len(rows) - len(kept)
    if removed:
        save_recently_played(kept)
    return removed


def manage_recently_played():
    options = [
        'Delete all',
        'Delete completed items',
        'Delete selected items',
    ]
    idx = xbmcgui.Dialog().select('Manage Recently Played', options)
    if idx < 0:
        return
    if idx == 0:
        if xbmcgui.Dialog().yesno(ADDON_NAME, 'Delete the entire Recently Played list?'):
            clear_recently_played()
            xbmc.executebuiltin('Container.Refresh')
    elif idx == 1:
        removed = clear_completed_recently_played()
        ok_dialog('Removed %d completed item(s).' % removed)
        xbmc.executebuiltin('Container.Refresh')
    elif idx == 2:
        removed = select_recently_played_to_delete()
        if removed:
            ok_dialog('Removed %d selected item(s).' % removed)
            xbmc.executebuiltin('Container.Refresh')


def remember_play(path, label, size='', source='webdav', ctype='', item_id='', file_id=''):
    now = int(time.time())
    rows = load_recently_played()
    filtered = [r for r in rows if r.get('path') != path]
    filtered.insert(0, {
        'path': path,
        'label': label,
        'size': str(size or ''),
        'played_ts': now,
        'completed': False,
        'source': source,
        'ctype': str(ctype or ''),
        'item_id': str(item_id or ''),
        'file_id': str(file_id or ''),
    })
    save_recently_played(filtered[:100])


def render_recently_played():
    xbmcplugin.setPluginCategory(HANDLE, 'Recently Played')
    xbmcplugin.setContent(HANDLE, 'files')
    rows = load_recently_played()
    add_dir('Manage Recently Played', {'action': 'manage_recent'}, icon='DefaultAddonProgram.png', plot='Delete all items, delete completed items, or delete selected items.', is_folder=False)
    if not rows:
        end_dir()
        return
    for row in rows:
        label = row.get('label') or display_name_from_path(row.get('path', ''))
        if row.get('completed'):
            label = '[Completed] ' + label
        rpath = row.get('path', '')
        rsize = str(row.get('size') or '')

        if row.get('source') == 'cloud' and row.get('ctype') and row.get('item_id'):
            play_q = {
                'action': 'cloud_play',
                'ctype': row['ctype'],
                'id': row['item_id'],
                'fid': row.get('file_id', ''),
                'name': row.get('label') or label,
                'size': rsize,
            }
            context_items = [
                ('Download to Local Storage', 'RunPlugin(%s)' % build_url({
                    'action': 'cloud_download_file',
                    'ctype': row['ctype'],
                    'id': row['item_id'],
                    'fid': row.get('file_id', ''),
                    'name': row.get('label') or label,
                    'size': rsize,
                })),
                ('Delete from Recently Played', 'RunPlugin(%s)' % build_url({'action': 'delete_recent_item', 'path': rpath})),
            ]
        else:
            play_q = None
            context_items = [
                ('Download to Local Storage', 'RunPlugin(%s)' % build_url({'action': 'download_dav', 'path': rpath, 'is_dir': '0', 'size': rsize})),
                ('Delete from Recently Played', 'RunPlugin(%s)' % build_url({'action': 'delete_recent_item', 'path': rpath})),
            ]
        if row.get('completed'):
            context_items.append(('Delete completed items', 'RunPlugin(%s)' % build_url({'action': 'manage_recent'})))
        add_file(label, rpath, rsize, played_at=format_ts(row.get('played_ts', 0)), context_items=context_items, play_query=play_q)
    end_dir()


# ---------------------------------------------------------------------------
# Quick Setup & Settings Helpers
# ---------------------------------------------------------------------------
def _setup_webdav_creds():
    base, user, passwd = get_creds()
    kb = xbmc.Keyboard(base or 'https://webdav.torbox.app', 'Torbox WebDAV base URL')
    kb.doModal()
    if not kb.isConfirmed():
        return
    base = kb.getText().strip().rstrip('/')
    kb = xbmc.Keyboard(user, 'Torbox email / username')
    kb.doModal()
    if not kb.isConfirmed():
        return
    user = kb.getText().strip()
    kb = xbmc.Keyboard(passwd, 'Torbox password')
    kb.setHiddenInput(True)
    kb.doModal()
    if not kb.isConfirmed():
        return
    passwd = kb.getText()
    set_setting('webdav_base', base)
    set_setting('webdav_user', user)
    set_setting('webdav_pass', passwd)
    invalidate_all_caches()
    notify('Torbox WebDAV credentials saved.')


def _setup_api_key():
    current = get_api_key()
    kb = xbmc.Keyboard(current, 'Torbox API Key (from torbox.app/settings)')
    kb.setHiddenInput(True)
    kb.doModal()
    if not kb.isConfirmed():
        return
    set_setting('torbox_api_key', kb.getText().strip())
    invalidate_all_caches()
    notify('Torbox API Key saved.')


def _setup_download_dir():
    chosen = xbmcgui.Dialog().browse(3, 'Select Default Download Folder', 'files')
    if chosen:
        set_setting('download_dir', chosen.strip())
        notify('Default download folder saved.')


def _test_connections():
    if not ensure_requests():
        return
    lines = []
    base, user, passwd = get_creds()
    if base and user and passwd:
        try:
            r = dav_request('/', '0')
            if r.status_code in (200, 207):
                lines.append('WebDAV: OK (HTTP %s)' % r.status_code)
            else:
                lines.append('WebDAV: Failed (HTTP %s)' % r.status_code)
        except Exception as e:
            lines.append('WebDAV: Error (%s)' % e)
    else:
        lines.append('WebDAV: Not configured')

    api_key = get_api_key()
    if api_key:
        try:
            u = TorboxAPI(api_key).get_user_me()
            lines.append('Torbox API: OK (%s)' % (u.get('email') or 'Connected'))
        except Exception as e:
            lines.append('Torbox API: Error (%s)' % e)
    else:
        lines.append('Torbox API: Not configured (recommended for Instant Search, Account Status & Cloud Delete)')

    ok_dialog('\n'.join(lines), title='Connection Test')


def quick_setup():
    dl_dir = get_setting('download_dir') or 'Not set'
    api_state = 'Configured' if get_api_key() else 'Not set'
    _, user, _ = get_creds()
    dav_state = user if user else 'Not set'

    options = [
        '1. Set WebDAV Credentials (%s)' % dav_state,
        '2. Set Torbox API Key (%s)' % api_state,
        '3. Set Default Download Folder (%s)' % dl_dir,
        '4. Test WebDAV & API Connections',
        '5. Refresh Local Search Cache',
        '6. Open Full Kodi Settings',
    ]
    idx = xbmcgui.Dialog().select('Quick Setup', options)
    if idx == 0:
        _setup_webdav_creds()
    elif idx == 1:
        _setup_api_key()
    elif idx == 2:
        _setup_download_dir()
    elif idx == 3:
        _test_connections()
    elif idx == 4:
        refresh_local_cache()
    elif idx == 5:
        open_settings()


def refresh_local_cache():
    invalidate_all_caches()
    api_key = get_api_key()
    if api_key and ensure_requests():
        pbg = xbmcgui.DialogProgressBG()
        pbg.create(ADDON_NAME, 'Refreshing Torbox cloud index...')
        try:
            items, _ = get_cloud_items_cached(api_key, force_refresh=True)
            notify('Cache refreshed (%d cloud items).' % len(items))
        except Exception as e:
            notify('Refresh failed: %s' % e, xbmcgui.NOTIFICATION_WARNING)
        finally:
            pbg.close()
    else:
        notify('Local search cache cleared.')
    xbmc.executebuiltin('Container.Refresh')


def toggle_all_files():
    new_val = not get_bool('show_all_files', False)
    set_bool('show_all_files', new_val)
    notify('Show all files: ' + ('ON' if new_val else 'OFF'))
    xbmc.executebuiltin('Container.Refresh')


def toggle_folder_first():
    new_val = not get_bool('folder_first', True)
    set_bool('folder_first', new_val)
    notify('Folders first: ' + ('ON' if new_val else 'OFF'))
    xbmc.executebuiltin('Container.Refresh')


def choose_sort_mode():
    modes = ['az', 'za', 'newest', 'oldest', 'largest', 'smallest']
    labels = [SORT_LABELS[m] for m in modes]
    current = get_sort_mode()
    preselect = modes.index(current) if current in modes else 0
    idx = xbmcgui.Dialog().select('Choose sort mode', labels, preselect=preselect)
    if idx < 0:
        return
    set_sort_mode(modes[idx])
    notify('Sort mode: ' + SORT_LABELS[modes[idx]])
    xbmc.executebuiltin('Container.Refresh')


# ---------------------------------------------------------------------------
# Account Status
# ---------------------------------------------------------------------------
def show_account_status():
    if not ensure_requests():
        return
    api_key = ensure_api_key(prompt_if_missing=True)
    if not api_key:
        return
    pbg = xbmcgui.DialogProgressBG()
    pbg.create(ADDON_NAME, 'Fetching Torbox account & cloud status...')
    try:
        base, user, _ = get_creds()
        txt = TorboxAPI(api_key).build_account_status_text(webdav_base=base, webdav_user=user)
    except TorboxAPIError as e:
        ok_dialog('Could not load Account Status:\n\n%s' % e)
        return
    except Exception as e:
        log('Account status error: %s' % e, xbmc.LOGERROR)
        ok_dialog('Unexpected error while fetching Account Status.')
        return
    finally:
        pbg.close()
    xbmcgui.Dialog().textviewer('Torbox Account Status', txt)


# ---------------------------------------------------------------------------
# WebDAV Context Actions: Download, Delete, Rename/Alias, .strm, Info
# ---------------------------------------------------------------------------
def _build_dav_download_candidates(file_path, size_bytes, base, auth_tuple, api_key, cloud_items_cache=None):
    """Build ordered download candidates: TorBox API CDN link first, then relaxed & strict WebDAV."""
    candidates = []
    if api_key:
        def _resolve_api_link(_path=file_path, _sz=size_bytes, _key=api_key, _cache=cloud_items_cache):
            items = _cache
            if items is None:
                items, _ = get_cloud_items_cached(_key, force_refresh=False)
            citem, cfile = match_webdav_file_to_cloud(_path, items, size_bytes=_sz)
            if not citem or not cfile:
                items, _ = get_cloud_items_cached(_key, force_refresh=True)
                citem, cfile = match_webdav_file_to_cloud(_path, items, size_bytes=_sz)
            if not citem or not cfile:
                return None
            return TorboxAPI(_key).request_dl_link(citem['_type'], citem['id'], file_id=cfile.get('id'))
        candidates.append((_resolve_api_link, None))

    if base:
        candidates.append((join_webdav_url_relaxed(base, file_path), auth_tuple))
        candidates.append((join_webdav_url(base, file_path), auth_tuple))
    return candidates


def _collect_webdav_files_recursive(folder_path, base_rel='', max_depth=5, api_key='', cloud_items=None):
    base, user, passwd = get_creds()
    auth_tuple = (user, passwd)
    entries = []
    stack = [(folder_path, base_rel, 0)]
    visited = set()
    while stack:
        cur_path, cur_rel, depth = stack.pop(0)
        if cur_path in visited or depth > max_depth:
            continue
        visited.add(cur_path)
        r = dav_request(cur_path, '1')
        r.raise_for_status()
        items = parse_multistatus(r.text, cur_path, base, aliases={})
        for it in items:
            if it['is_dir']:
                sub_rel = posixpath.join(cur_rel, sanitize_filename(it['name'])) if cur_rel else sanitize_filename(it['name'])
                stack.append((it['path'], sub_rel, depth + 1))
            else:
                sz = _size_int(it)
                entries.append({
                    'name': it['name'],
                    'rel_dir': cur_rel,
                    'candidates': _build_dav_download_candidates(it['path'], sz, base, auth_tuple, api_key, cloud_items_cache=cloud_items),
                    'size': sz,
                })
    return entries


def download_webdav_item(path, is_dir=False, size=''):
    if not ensure_requests() or not auth_ok(True):
        return
    dest_dir = choose_destination_dir(
        ADDON_NAME,
        get_setting('download_dir'),
        get_bool('download_subfolder_prompt', True),
        set_default_cb=lambda d: set_setting('download_dir', d),
    )
    if not dest_dir:
        return

    base, user, passwd = get_creds()
    auth_tuple = (user, passwd)
    api_key = get_api_key()
    cloud_items = None
    if api_key:
        try:
            cloud_items, _ = get_cloud_items_cached(api_key, force_refresh=False)
        except Exception:
            cloud_items = None

    if is_dir:
        pbg = xbmcgui.DialogProgressBG()
        pbg.create(ADDON_NAME, 'Scanning folder for files...')
        try:
            folder_name = sanitize_filename(display_name_from_path(path))
            entries = _collect_webdav_files_recursive(path, base_rel=folder_name, api_key=api_key, cloud_items=cloud_items)
        except Exception as e:
            log('Folder scan failed for %s: %s' % (path, e), xbmc.LOGERROR)
            ok_dialog('Could not scan folder for download:\n%s' % e)
            return
        finally:
            pbg.close()

        if not entries:
            ok_dialog('No files found inside this folder.')
            return
        total_sz = sum(int(e.get('size') or 0) for e in entries)
        if not xbmcgui.Dialog().yesno(
            ADDON_NAME,
            'Download %d file(s) (%s) to:\n%s' % (len(entries), format_size(total_sz) or 'Unknown size', dest_dir),
        ):
            return
    else:
        sz_int = int(size) if str(size).isdigit() else 0
        entries = [{
            'name': display_name_from_path(path),
            'rel_dir': '',
            'candidates': _build_dav_download_candidates(path, sz_int, base, auth_tuple, api_key, cloud_items_cache=cloud_items),
            'size': sz_int,
        }]

    download_entries(
        entries,
        dest_dir,
        ADDON_NAME,
        auth=auth_tuple,
        background=get_bool('download_background', True),
        log_fn=log,
    )


def delete_webdav_item(path, is_dir=False, size=''):
    if not ensure_requests():
        return
    name = display_name_from_path(path)
    api_key = get_api_key()

    if api_key:
        pbg = xbmcgui.DialogProgressBG()
        pbg.create(ADDON_NAME, 'Locating item in Torbox cloud...')
        try:
            api = TorboxAPI(api_key)
            all_items, _ = get_cloud_items_cached(api_key, force_refresh=False)
            matches = match_webdav_path_to_cloud_items(path, all_items, is_dir=is_dir, size_bytes=size)
            if not matches:
                all_items, _ = get_cloud_items_cached(api_key, force_refresh=True)
                matches = match_webdav_path_to_cloud_items(path, all_items, is_dir=is_dir, size_bytes=size)
        except TorboxAPIError as e:
            ok_dialog('Torbox API error:\n\n%s' % e)
            return
        finally:
            pbg.close()

        if matches:
            chosen = matches[0]
            if len(matches) > 1:
                labels = [
                    '[%s | %s] %s' % (
                        TYPE_SHORT.get(m['_type'], m['_type']),
                        format_size(m['_size']) or '?',
                        m.get('name') or 'Item',
                    )
                    for m in matches
                ]
                idx = xbmcgui.Dialog().select('Multiple cloud items matched — select one to delete', labels)
                if idx < 0:
                    return
                chosen = matches[idx]

            fcount = len(chosen.get('_files') or [])
            extra_warn = ''
            if not is_dir and fcount > 1:
                extra_warn = '\n\nNote: Torbox deletes the entire cloud item (%d files inside this %s).' % (
                    fcount, TYPE_LABELS.get(chosen['_type'], chosen['_type'])
                )
            msg = 'Delete from Torbox Cloud?\n\n[%s] %s\nSize: %s%s' % (
                TYPE_LABELS.get(chosen['_type'], chosen['_type']),
                chosen.get('name') or name,
                format_size(chosen['_size']) or 'Unknown',
                extra_warn,
            )
            if not xbmcgui.Dialog().yesno(ADDON_NAME, msg):
                return
            try:
                api.delete_item(chosen['_type'], chosen['id'])
                log('API DELETE OK: type=%s id=%s path=%s' % (chosen['_type'], chosen['id'], path))
                remove_alias(path)
                record_deleted_tombstone(
                    dav_path=path,
                    ctype=chosen['_type'],
                    item_id=chosen['id'],
                    name=chosen.get('name') or name,
                )
                notify('Deleted from Torbox Cloud.')
                xbmc.sleep(250)
                xbmc.executebuiltin('Container.Refresh')
                return
            except TorboxAPIError as e:
                log('API DELETE FAILED: type=%s id=%s err=%s' % (chosen['_type'], chosen['id'], e), xbmc.LOGERROR)
                ok_dialog('Could not delete from Torbox Cloud:\n\n%s' % e)
                return

    if auth_ok(False):
        if not xbmcgui.Dialog().yesno(ADDON_NAME, 'Delete "%s" via WebDAV?' % name):
            return
        try:
            base, user, passwd = get_creds()
            url = join_webdav_url(base, path)
            r = session().request('DELETE', url, auth=(user, passwd), timeout=30)
            log('WebDAV DELETE %s -> HTTP %s' % (path, r.status_code))
            if r.status_code in (200, 202, 204):
                remove_alias(path)
                record_deleted_tombstone(dav_path=path, name=name)
                notify('Deleted: ' + name)
                xbmc.sleep(250)
                xbmc.executebuiltin('Container.Refresh')
                return
        except Exception as e:
            log('WebDAV DELETE error on %s: %s' % (path, e), xbmc.LOGERROR)

    if not api_key:
        if xbmcgui.Dialog().yesno(
            ADDON_NAME,
            'Torbox WebDAV does not allow direct deletion.\n\nAdd your Torbox API Key (from torbox.app/settings) to delete items directly from Torbox Cloud. Enter API Key now?',
        ):
            _setup_api_key()
    else:
        ok_dialog(
            'Could not match "%s" automatically to a Torbox cloud item.\n\nUse "Cloud Manager (Housekeeping)" from the main menu to delete it directly.' % name
        )


def rename_webdav_item(path, is_dir=False):
    aliases = load_aliases()
    orig_name = display_name_from_path(path)
    current_label = aliases.get(path) or orig_name

    kb = xbmc.Keyboard(current_label, 'New name for: ' + orig_name)
    kb.doModal()
    if not kb.isConfirmed():
        return
    new_name = kb.getText().strip()
    if not new_name or new_name == current_label:
        return

    moved_on_server = False
    if ensure_requests() and auth_ok(False):
        try:
            base, user, passwd = get_creds()
            parent = posixpath.dirname(path.rstrip('/')) or '/'
            dest_rel = posixpath.join(parent, new_name)
            src_url = join_webdav_url(base, path)
            dst_url = join_webdav_url(base, dest_rel)
            r = session().request(
                'MOVE',
                src_url,
                headers={'Destination': dst_url, 'Overwrite': 'F'},
                auth=(user, passwd),
                timeout=20,
            )
            if r.status_code in (201, 204):
                moved_on_server = True
            else:
                log('WebDAV MOVE %s -> HTTP %s' % (path, r.status_code))
        except Exception as e:
            log('WebDAV MOVE failed: %s' % e)

    if moved_on_server:
        remove_alias(path)
        invalidate_all_caches()
        notify('Renamed on server: ' + new_name)
        xbmc.executebuiltin('Container.Refresh')
        return

    if xbmcgui.Dialog().yesno(
        ADDON_NAME,
        'Torbox does not currently support server-side renaming via WebDAV/API.\n\nSave "%s" as a local display alias inside Torbox Browser instead?' % new_name,
    ):
        set_alias(path, new_name)
        notify('Display alias saved.')
        xbmc.executebuiltin('Container.Refresh')


def reset_alias_item(path):
    if remove_alias(path):
        notify('Display name restored.')
        xbmc.executebuiltin('Container.Refresh')


def export_strm(target_url, title_name):
    strm_dir = (get_setting('strm_dir') or '').strip()
    if not strm_dir:
        chosen = xbmcgui.Dialog().browse(3, 'Select Folder for .strm File', 'files')
        if not chosen:
            return
        strm_dir = chosen.strip()
        if xbmcgui.Dialog().yesno(ADDON_NAME, 'Save this folder as your default .strm export folder?\n\n' + strm_dir):
            set_setting('strm_dir', strm_dir)

    stem = os.path.splitext(sanitize_filename(title_name))[0]
    dest_path = join_vfs_path(strm_dir, stem + '.strm')
    ensure_vfs_dir(strm_dir)
    f = xbmcvfs.File(dest_path, 'w')
    try:
        f.write(target_url)
    finally:
        f.close()
    notify('Saved .strm: ' + stem + '.strm')


def show_dav_item_info(path, is_dir=False, size='', modified=''):
    aliases = load_aliases()
    orig = display_name_from_path(path)
    alias = aliases.get(path)
    lines = [
        'Name: %s' % orig,
    ]
    if alias:
        lines.append('Display Alias: %s' % alias)
    lines.extend([
        'Type: %s' % ('Folder' if is_dir else 'File'),
        'Path: %s' % path,
        'Size: %s' % (format_size(size) or 'N/A'),
        'Modified: %s' % (modified or 'N/A'),
    ])
    xbmcgui.Dialog().textviewer('Item Details', '\n'.join(lines))


# ---------------------------------------------------------------------------
# Instant Library Search + Saved Search History
# ---------------------------------------------------------------------------
def render_search_menu():
    """Search Hub showing [New Search...] + saved search history + cleanup."""
    xbmcplugin.setPluginCategory(HANDLE, 'Search Library')
    xbmcplugin.setContent(HANDLE, 'files')

    add_dir(
        '[New Search...]',
        {'action': 'search_new'},
        icon='DefaultAddonsSearch.png',
        plot='Type a new keyword (Arabic or English) to search your Torbox library instantly.',
        is_folder=False,
    )

    history = load_search_history()
    for row in history:
        q = row['query']
        ts_str = format_ts(row.get('ts', 0))
        plot = ('Last searched: ' + ts_str) if ts_str else 'Saved search'
        ctx = [
            ('Edit & Search Again', 'RunPlugin(%s)' % build_url({'action': 'search_new', 'prefill': q})),
            ('Delete from Search History', 'RunPlugin(%s)' % build_url({'action': 'delete_search_item', 'query': q})),
            ('Manage / Clear Search History', 'RunPlugin(%s)' % build_url({'action': 'manage_search_history'})),
        ]
        add_dir(
            q,
            {'action': 'search_results', 'query': q},
            icon='DefaultAddonsSearch.png',
            plot=plot,
            context_items=ctx,
            is_folder=True,
        )

    if history:
        add_dir(
            '[Manage / Clear Search History]',
            {'action': 'manage_search_history'},
            icon='DefaultAddonProgram.png',
            plot='Delete selected search items or clear the entire search history.',
            is_folder=False,
        )
    end_dir()


def prompt_new_search(prefill=''):
    """Open keyboard, save query to history, and navigate to search_results cleanly."""
    kb = xbmc.Keyboard(prefill or '', 'Search Torbox Library')
    kb.doModal()
    if not kb.isConfirmed():
        return
    term = kb.getText().strip()
    if not term:
        return
    record_search_term(term)
    results_url = build_url({'action': 'search_results', 'query': term})
    xbmc.executebuiltin('Container.Update(%s)' % results_url)


def render_search_results(query='', force_refresh=False):
    """Display instant search results for a concrete query (safe for Kodi Back navigation)."""
    if not ensure_requests():
        end_dir(False)
        return

    term = (query or '').strip()
    if not term:
        render_search_menu()
        return

    record_search_term(term)
    api_key = get_api_key()
    t0 = time.monotonic()

    if api_key:
        try:
            items, from_cache = get_cloud_items_cached(api_key, force_refresh=force_refresh)
        except TorboxAPIError as e:
            ok_dialog('Search failed:\n\n%s' % e)
            end_dir(False)
            return

        matches = []
        for it in items:
            candidates = [it.get('name') or '']
            for f in it.get('_files') or []:
                if f.get('short_name'):
                    candidates.append(f['short_name'])
                if f.get('name'):
                    candidates.append(f['name'])
            if search_matches_query(term, *candidates):
                matches.append(it)

        elapsed = time.monotonic() - t0
        log('Instant API search "%s": %d/%d matches in %.3fs (cached=%s)' % (term, len(matches), len(items), elapsed, from_cache))
        if not matches:
            notify('No matches found for: ' + term, xbmcgui.NOTIFICATION_WARNING)
        _render_cloud_entries(
            _sort_cloud_items(matches, 'newest'),
            'Search: %s (%d)' % (term, len(matches)),
            show_refresh_item=True,
            refresh_query={'action': 'refresh_cache'},
        )
        return

    if not auth_ok(True):
        end_dir(False)
        return

    now = time.time()
    root_items = None
    if not force_refresh:
        wc = _read_json(WEBDAV_CACHE_FILE, None)
        if isinstance(wc, dict) and isinstance(wc.get('items'), list):
            if now - float(wc.get('ts') or 0) < WEBDAV_CACHE_TTL:
                root_items = filter_tombstoned_dav_items(wc['items'])

    if root_items is None:
        try:
            base, _, _ = get_creds()
            r = dav_request('/', '1')
            r.raise_for_status()
            root_items = parse_multistatus(r.text, '/', base)
            _write_json(WEBDAV_CACHE_FILE, {'ts': now, 'items': root_items})
        except Exception as e:
            log('WebDAV root search error: %s' % e, xbmc.LOGERROR)
            ok_dialog('Could not search Torbox WebDAV root.')
            end_dir(False)
            return

    matches = [
        it for it in root_items
        if search_matches_query(term, it.get('name', ''), it.get('display_name', ''))
    ]
    log('WebDAV root search "%s": %d/%d matches in %.3fs' % (term, len(matches), len(root_items), time.monotonic() - t0))

    xbmcplugin.setPluginCategory(HANDLE, 'Search: %s (%d)' % (term, len(matches)))
    xbmcplugin.setContent(HANDLE, 'files')
    add_dir('[Refresh Results from Torbox]', {'action': 'refresh_cache'}, icon='DefaultAddonProgram.png', plot='Bypass local cache and refresh from Torbox.', is_folder=False)
    if not matches:
        notify('No matches found for: ' + term, xbmcgui.NOTIFICATION_WARNING)
    for item in apply_sort(matches):
        _render_dav_item(item)
    end_dir()


# ---------------------------------------------------------------------------
# Cloud Manager (Housekeeping Hub via TorBox API)
# ---------------------------------------------------------------------------
def render_cloud_manager():
    if not ensure_requests():
        end_dir(False)
        return
    api_key = ensure_api_key(prompt_if_missing=True)
    if not api_key:
        end_dir(False)
        return

    xbmcplugin.setPluginCategory(HANDLE, 'Cloud Manager (Housekeeping)')
    xbmcplugin.setContent(HANDLE, 'files')
    add_dir('All Cloud Items — Largest First', {'action': 'cloud_list', 'ctype': 'all', 'csort': 'largest'}, icon='DefaultFolder.png', plot='Find your biggest files/folders to free up cloud space.')
    add_dir('All Cloud Items — Oldest First', {'action': 'cloud_list', 'ctype': 'all', 'csort': 'oldest'}, icon='DefaultFolder.png', plot='Find your oldest cloud items first.')
    add_dir('All Cloud Items — Newest First', {'action': 'cloud_list', 'ctype': 'all', 'csort': 'newest'}, icon='DefaultFolder.png', plot='View recently added cloud items.')
    add_dir('Torrents Only', {'action': 'cloud_list', 'ctype': 'torrent', 'csort': 'newest'}, icon='DefaultFolder.png', plot='Browse, control, download, or delete TorBox torrents.')
    add_dir('Usenet Only', {'action': 'cloud_list', 'ctype': 'usenet', 'csort': 'newest'}, icon='DefaultFolder.png', plot='Browse, download, or delete TorBox Usenet items.')
    add_dir('Web Downloads Only', {'action': 'cloud_list', 'ctype': 'webdl', 'csort': 'newest'}, icon='DefaultFolder.png', plot='Browse, download, or delete TorBox Web downloads.')
    add_dir('Instant Cloud Search & History', {'action': 'search_menu'}, icon='DefaultAddonsSearch.png', plot='Instant search with saved search history across all Torrents, Usenet, and WebDL items.')
    add_dir('Bulk Delete (Multi-Select)', {'action': 'cloud_bulk_delete'}, icon='DefaultAddonProgram.png', plot='Select multiple cloud items and delete them all at once.', is_folder=False)
    add_dir('Quick Cleanup (Stalled / Inactive / Failed)', {'action': 'cloud_quick_cleanup'}, icon='DefaultAddonProgram.png', plot='Find and remove stalled, failed, or inactive cloud items.', is_folder=False)
    add_dir('Refresh Cloud Cache', {'action': 'refresh_cache'}, icon='DefaultAddonProgram.png', plot='Force-refresh the local cloud index cache from Torbox.', is_folder=False)
    add_dir('Account Status & Storage Summary', {'action': 'account_status'}, icon='DefaultAddonService.png', plot='View plan, time remaining, and total cloud data size.', is_folder=False)
    end_dir()


def _sort_cloud_items(items, csort):
    if csort == 'largest':
        return sorted(items, key=lambda x: (x.get('_size', 0), (x.get('name') or '').casefold()), reverse=True)
    if csort == 'smallest':
        return sorted(items, key=lambda x: (x.get('_size', 0), (x.get('name') or '').casefold()))
    if csort == 'oldest':
        return sorted(items, key=lambda x: (x.get('_created_ts', 0), (x.get('name') or '').casefold()))
    if csort == 'az':
        return sorted(items, key=lambda x: (x.get('name') or '').casefold())
    return sorted(items, key=lambda x: (x.get('_created_ts', 0), (x.get('name') or '').casefold()), reverse=True)


def _render_cloud_entries(items, category_title, show_refresh_item=False, refresh_query=None):
    xbmcplugin.setPluginCategory(HANDLE, category_title)
    xbmcplugin.setContent(HANDLE, 'files')
    if show_refresh_item and refresh_query:
        add_dir(
            '[Refresh Results from Torbox]',
            refresh_query,
            icon='DefaultAddonProgram.png',
            plot='Bypass local cache and fetch latest cloud list from Torbox.',
            is_folder=False,
        )
    for it in items:
        ctype = it['_type']
        iid = str(it.get('id'))
        name = it.get('name') or ('Item #' + iid)
        sz_txt = format_size(it.get('_size', 0))
        st_txt = format_item_state(it)
        dt_txt = format_ts(it.get('_created_ts', 0))
        tag = TYPE_SHORT.get(ctype, ctype.upper())
        fcount = len(it.get('_files') or [])
        fc_txt = (' | %d files' % fcount) if fcount > 1 else ''
        label = '[%s | %s%s] %s' % (tag, sz_txt or '?', fc_txt, name)
        plot_bits = [
            'Type: ' + TYPE_LABELS.get(ctype, ctype),
            'Size: ' + (sz_txt or 'Unknown'),
            'Status: ' + st_txt,
        ]
        if dt_txt:
            plot_bits.append('Added: ' + dt_txt)
        if fcount:
            plot_bits.append('Files: %d' % fcount)

        ctx = [
            ('Play Main Video', 'RunPlugin(%s)' % build_url({'action': 'cloud_play_main', 'ctype': ctype, 'id': iid, 'name': name})),
            ('Delete from Torbox Cloud', 'RunPlugin(%s)' % build_url({'action': 'cloud_delete', 'ctype': ctype, 'id': iid, 'name': name, 'size': str(it.get('_size', 0))})),
            ('Download to Local Storage', 'RunPlugin(%s)' % build_url({'action': 'cloud_download_item', 'ctype': ctype, 'id': iid, 'name': name})),
        ]
        if ctype in ('torrent', 'usenet'):
            ctx.append(('Pause Item', 'RunPlugin(%s)' % build_url({'action': 'cloud_control', 'ctype': ctype, 'id': iid, 'op': 'pause'})))
            ctx.append(('Resume Item', 'RunPlugin(%s)' % build_url({'action': 'cloud_control', 'ctype': ctype, 'id': iid, 'op': 'resume'})))
        if ctype == 'torrent':
            ctx.append(('Reannounce Torrent', 'RunPlugin(%s)' % build_url({'action': 'cloud_control', 'ctype': ctype, 'id': iid, 'op': 'reannounce'})))
        ctx.append(('Item Details', 'RunPlugin(%s)' % build_url({'action': 'cloud_info', 'ctype': ctype, 'id': iid})))
        ctx.append(('Refresh Cloud Cache', 'RunPlugin(%s)' % build_url({'action': 'refresh_cache'})))

        add_dir(
            label,
            {'action': 'cloud_files', 'ctype': ctype, 'id': iid},
            icon='DefaultFolder.png',
            plot=' | '.join(plot_bits),
            context_items=ctx,
        )
    end_dir()


def render_cloud_list(ctype='all', csort='newest'):
    if not ensure_requests():
        end_dir(False)
        return
    api_key = ensure_api_key(prompt_if_missing=True)
    if not api_key:
        end_dir(False)
        return

    try:
        items, _ = get_cloud_items_cached(api_key, force_refresh=False)
        if ctype == 'torrent':
            items = [x for x in items if x.get('_type') == 'torrent']
            title = 'Torbox Torrents'
        elif ctype == 'usenet':
            items = [x for x in items if x.get('_type') == 'usenet']
            title = 'Torbox Usenet'
        elif ctype == 'webdl':
            items = [x for x in items if x.get('_type') == 'webdl']
            title = 'Torbox Web Downloads'
        else:
            title = 'Torbox Cloud'
    except TorboxAPIError as e:
        ok_dialog('Could not load Torbox cloud list:\n\n%s' % e)
        end_dir(False)
        return

    items = _sort_cloud_items(items, csort)
    _render_cloud_entries(items, '%s (%d)' % (title, len(items)))


def _fetch_single_cloud_item(api_key, ctype, item_id):
    items, _ = get_cloud_items_cached(api_key, force_refresh=False)
    for row in items:
        if row.get('_type') == ctype and str(row.get('id')) == str(item_id):
            return row
    items, _ = get_cloud_items_cached(api_key, force_refresh=True)
    for row in items:
        if row.get('_type') == ctype and str(row.get('id')) == str(item_id):
            return row
    return None


def render_cloud_files(ctype, item_id):
    if not ensure_requests():
        end_dir(False)
        return
    api_key = ensure_api_key(prompt_if_missing=True)
    if not api_key:
        end_dir(False)
        return
    try:
        item = _fetch_single_cloud_item(api_key, ctype, item_id)
    except TorboxAPIError as e:
        ok_dialog('Error loading files:\n\n%s' % e)
        end_dir(False)
        return
    if not item:
        ok_dialog('Cloud item was not found (it may have been deleted).')
        end_dir(False)
        return

    files = item.get('_files') or []
    xbmcplugin.setPluginCategory(HANDLE, item.get('name') or 'Cloud Files')
    xbmcplugin.setContent(HANDLE, 'files')

    for f in sorted(files, key=lambda x: (x.get('short_name') or x.get('name') or '').casefold()):
        fid = str(f.get('id'))
        fname = f.get('short_name') or posixpath.basename((f.get('name') or '').replace('\\', '/')) or ('File #' + fid)
        fsize = str(f.get('size') or '')
        if not is_allowed_file(fname):
            continue
        play_q = {'action': 'cloud_play', 'ctype': ctype, 'id': str(item_id), 'fid': fid, 'name': fname, 'size': fsize}
        ctx = [
            ('Download to Local Storage', 'RunPlugin(%s)' % build_url({'action': 'cloud_download_file', 'ctype': ctype, 'id': str(item_id), 'fid': fid, 'name': fname, 'size': fsize})),
            ('Save as .strm File', 'RunPlugin(%s)' % build_url({'action': 'export_strm_cloud', 'ctype': ctype, 'id': str(item_id), 'fid': fid, 'name': fname})),
            ('Delete Parent Item from Cloud', 'RunPlugin(%s)' % build_url({'action': 'cloud_delete', 'ctype': ctype, 'id': str(item_id), 'name': item.get('name') or fname, 'size': str(item.get('_size', 0))})),
        ]
        add_file(fname, fname, size=fsize, context_items=ctx, play_query=play_q)
    end_dir()


def play_cloud_file(ctype, item_id, file_id, name, size=''):
    if not ensure_requests():
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    api_key = ensure_api_key(prompt_if_missing=True)
    if not api_key:
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    try:
        dl_url = TorboxAPI(api_key).request_dl_link(ctype, item_id, file_id=file_id)
    except TorboxAPIError as e:
        ok_dialog('Could not get stream URL:\n\n%s' % e)
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    remember_play(
        'cloud://%s/%s/%s' % (ctype, item_id, file_id),
        name or 'Torbox Stream',
        size=size,
        source='cloud',
        ctype=ctype,
        item_id=item_id,
        file_id=file_id,
    )
    li = xbmcgui.ListItem(path=dl_url)
    li.setProperty('IsPlayable', 'true')
    _apply_video_info(li, name or 'Torbox Stream')
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def play_cloud_main_video(ctype, item_id, item_name=''):
    if not ensure_requests():
        return
    api_key = ensure_api_key(prompt_if_missing=True)
    if not api_key:
        return
    try:
        item = _fetch_single_cloud_item(api_key, ctype, item_id)
        if not item:
            ok_dialog('Cloud item not found.')
            return
        files = item.get('_files') or []
        vid_files = [f for f in files if is_video_file(f.get('short_name') or f.get('name') or '')]
        candidates = vid_files if vid_files else files
        if not candidates:
            ok_dialog('No playable files inside this cloud item.')
            return
        best = max(candidates, key=lambda f: int(f.get('size') or 0))
        fid = str(best.get('id') or '')
        fsize = str(best.get('size') or '')
        fname = best.get('short_name') or posixpath.basename((best.get('name') or '').replace('\\', '/')) or item_name
        dl_url = TorboxAPI(api_key).request_dl_link(ctype, item_id, file_id=fid)
    except TorboxAPIError as e:
        ok_dialog('Could not start playback:\n\n%s' % e)
        return

    remember_play(
        'cloud://%s/%s/%s' % (ctype, item_id, fid),
        fname,
        size=fsize,
        source='cloud',
        ctype=ctype,
        item_id=item_id,
        file_id=fid,
    )
    li = xbmcgui.ListItem(label=fname, path=dl_url)
    li.setProperty('IsPlayable', 'true')
    _apply_video_info(li, fname)
    xbmc.Player().play(dl_url, li)


def cloud_download_single(ctype, item_id, file_id, name, size=''):
    if not ensure_requests():
        return
    api_key = ensure_api_key(prompt_if_missing=True)
    if not api_key:
        return
    dest_dir = choose_destination_dir(
        ADDON_NAME,
        get_setting('download_dir'),
        get_bool('download_subfolder_prompt', True),
        set_default_cb=lambda d: set_setting('download_dir', d),
    )
    if not dest_dir:
        return
    api = TorboxAPI(api_key)
    entries = [{
        'name': name or ('file_' + str(file_id)),
        'rel_dir': '',
        'url': lambda: api.request_dl_link(ctype, item_id, file_id=file_id),
        'size': int(size) if str(size).isdigit() else 0,
    }]
    download_entries(
        entries,
        dest_dir,
        ADDON_NAME,
        auth=None,
        background=get_bool('download_background', True),
        log_fn=log,
    )


def cloud_download_item(ctype, item_id, item_name=''):
    if not ensure_requests():
        return
    api_key = ensure_api_key(prompt_if_missing=True)
    if not api_key:
        return
    api = TorboxAPI(api_key)
    try:
        item = _fetch_single_cloud_item(api_key, ctype, item_id)
    except TorboxAPIError as e:
        ok_dialog('Could not load item files:\n\n%s' % e)
        return
    if not item:
        ok_dialog('Cloud item not found.')
        return
    files = item.get('_files') or []
    if not files:
        ok_dialog('No files available to download inside this cloud item.')
        return
    dest_dir = choose_destination_dir(
        ADDON_NAME,
        get_setting('download_dir'),
        get_bool('download_subfolder_prompt', True),
        set_default_cb=lambda d: set_setting('download_dir', d),
    )
    if not dest_dir:
        return

    folder_rel = sanitize_filename(item.get('name') or item_name or ('torbox_' + str(item_id))) if len(files) > 1 else ''
    entries = []
    for f in files:
        fid = f.get('id')
        fname = f.get('short_name') or posixpath.basename((f.get('name') or '').replace('\\', '/')) or ('file_' + str(fid))
        entries.append({
            'name': fname,
            'rel_dir': folder_rel,
            'url': (lambda _fid=fid: api.request_dl_link(ctype, item_id, file_id=_fid)),
            'size': int(f.get('size') or 0),
        })
    download_entries(
        entries,
        dest_dir,
        ADDON_NAME,
        auth=None,
        background=get_bool('download_background', True),
        log_fn=log,
    )


def cloud_delete_action(ctype, item_id, name='', size=''):
    if not ensure_requests():
        return
    api_key = ensure_api_key(prompt_if_missing=True)
    if not api_key:
        return
    sz_txt = format_size(size)
    msg = 'Permanently delete from Torbox Cloud?\n\n[%s] %s%s' % (
        TYPE_LABELS.get(ctype, ctype),
        name or ('Item #' + str(item_id)),
        ('\nSize: ' + sz_txt) if sz_txt else '',
    )
    if not xbmcgui.Dialog().yesno(ADDON_NAME, msg):
        return
    try:
        TorboxAPI(api_key).delete_item(ctype, item_id)
        log('Cloud DELETE OK: type=%s id=%s name=%s' % (ctype, item_id, name))
        record_deleted_tombstone(ctype=ctype, item_id=item_id, name=name)
        notify('Deleted from Torbox Cloud.')
        xbmc.sleep(250)
        xbmc.executebuiltin('Container.Refresh')
    except TorboxAPIError as e:
        log('Cloud DELETE FAILED: type=%s id=%s err=%s' % (ctype, item_id, e), xbmc.LOGERROR)
        ok_dialog('Delete failed:\n\n%s' % e)


def cloud_control_action(ctype, item_id, operation):
    if not ensure_requests():
        return
    api_key = ensure_api_key(prompt_if_missing=True)
    if not api_key:
        return
    try:
        TorboxAPI(api_key).control_item(ctype, item_id, operation)
        invalidate_all_caches()
        notify('Operation "%s" succeeded.' % operation)
        xbmc.executebuiltin('Container.Refresh')
    except TorboxAPIError as e:
        ok_dialog('Operation "%s" failed:\n\n%s' % (operation, e))


def cloud_info_action(ctype, item_id):
    if not ensure_requests():
        return
    api_key = ensure_api_key(prompt_if_missing=True)
    if not api_key:
        return
    try:
        item = _fetch_single_cloud_item(api_key, ctype, item_id)
    except TorboxAPIError as e:
        ok_dialog('Could not load item details:\n\n%s' % e)
        return
    if not item:
        ok_dialog('Cloud item not found.')
        return
    lines = [
        'Name: %s' % (item.get('name') or 'N/A'),
        'Type: %s' % TYPE_LABELS.get(ctype, ctype),
        'ID: %s' % item.get('id'),
        'Size: %s' % (format_size(item.get('_size', 0)) or 'N/A'),
        'Status: %s' % format_item_state(item),
        'Active: %s' % ('Yes' if item.get('active') else 'No'),
        'Cached: %s' % ('Yes' if item.get('cached') else 'No'),
        'Added: %s' % (format_ts(item.get('_created_ts', 0)) or 'N/A'),
    ]
    if item.get('hash'):
        lines.append('Hash: %s' % item.get('hash'))
    if item.get('ratio') is not None:
        lines.append('Ratio: %s' % item.get('ratio'))
    if item.get('seeds') is not None or item.get('peers') is not None:
        lines.append('Seeds / Peers: %s / %s' % (item.get('seeds', 0), item.get('peers', 0)))
    files = item.get('_files') or []
    lines.append('')
    lines.append('=== FILES (%d) ===' % len(files))
    for f in files[:60]:
        fn = f.get('short_name') or f.get('name') or 'file'
        lines.append('- %s  [%s]' % (fn, format_size(f.get('size', 0)) or '?'))
    if len(files) > 60:
        lines.append('... and %d more file(s)' % (len(files) - 60))
    xbmcgui.Dialog().textviewer('Cloud Item Details', '\n'.join(lines))


def cloud_bulk_delete(only_problematic=False):
    if not ensure_requests():
        return
    api_key = ensure_api_key(prompt_if_missing=True)
    if not api_key:
        return

    api = TorboxAPI(api_key)
    pbg = xbmcgui.DialogProgressBG()
    pbg.create(ADDON_NAME, 'Loading Torbox cloud items...')
    try:
        items, _ = get_cloud_items_cached(api_key, force_refresh=True)
    except TorboxAPIError as e:
        ok_dialog('Could not load cloud items:\n\n%s' % e)
        return
    finally:
        pbg.close()

    if only_problematic:
        items = [x for x in items if is_item_problematic(x)]
        if not items:
            ok_dialog('No stalled, failed, or inactive items found in your Torbox cloud.')
            return
        items = _sort_cloud_items(items, 'largest')
        heading = 'Quick Cleanup — Select items to delete (%d found)' % len(items)
    else:
        if not items:
            ok_dialog('Your Torbox cloud is empty.')
            return
        sort_idx = xbmcgui.Dialog().select('Sort list for Bulk Delete', ['Largest First', 'Oldest First', 'Newest First', 'A-Z'])
        if sort_idx < 0:
            return
        csort = ['largest', 'oldest', 'newest', 'az'][sort_idx]
        items = _sort_cloud_items(items, csort)
        heading = 'Bulk Delete — Select items to delete (%d total)' % len(items)

    labels = [
        '[%s | %s | %s] %s' % (
            TYPE_SHORT.get(x['_type'], x['_type']),
            format_size(x['_size']) or '?',
            format_item_state(x),
            x.get('name') or ('Item #' + str(x.get('id'))),
        )
        for x in items
    ]
    selected = xbmcgui.Dialog().multiselect(heading, labels)
    if not selected:
        return

    chosen = [items[i] for i in selected]
    total_sz = sum(x.get('_size', 0) for x in chosen)
    if not xbmcgui.Dialog().yesno(
        ADDON_NAME,
        'Permanently delete %d selected item(s) (%s) from Torbox Cloud?' % (len(chosen), format_size(total_sz) or '0 B'),
    ):
        return

    ok_cnt = 0
    err_cnt = 0
    pbg2 = xbmcgui.DialogProgressBG()
    pbg2.create(ADDON_NAME, 'Deleting selected cloud items...')
    try:
        for idx, it in enumerate(chosen, 1):
            pbg2.update(int(idx * 100 / len(chosen)), ADDON_NAME, 'Deleting %d/%d...' % (idx, len(chosen)))
            try:
                api.delete_item(it['_type'], it['id'])
                record_deleted_tombstone(ctype=it['_type'], item_id=it['id'], name=it.get('name') or '')
                ok_cnt += 1
            except Exception as e:
                err_cnt += 1
                log('Bulk delete failed for %s (%s): %s' % (it.get('id'), it['_type'], e), xbmc.LOGERROR)
    finally:
        pbg2.close()

    if err_cnt == 0:
        notify('Deleted %d cloud item(s) (%s freed).' % (ok_cnt, format_size(total_sz) or '0 B'))
    else:
        ok_dialog('Bulk delete finished.\n\nDeleted: %d\nFailed: %d' % (ok_cnt, err_cnt))
    xbmc.sleep(250)
    xbmc.executebuiltin('Container.Refresh')


# ---------------------------------------------------------------------------
# Root & WebDAV Folder Views
# ---------------------------------------------------------------------------
def _render_dav_item(item):
    modified_label = format_ts(item.get('modified_ts', 0)) if item.get('modified_ts', 0) else ''
    is_dir_str = '1' if item['is_dir'] else '0'
    display_label = item['display_name']
    if item.get('has_alias'):
        display_label = display_label + ' *'

    ctx = [
        ('Download to Local Storage', 'RunPlugin(%s)' % build_url({'action': 'download_dav', 'path': item['path'], 'is_dir': is_dir_str, 'size': str(item.get('size') or '')})),
        ('Delete from Torbox Cloud', 'RunPlugin(%s)' % build_url({'action': 'delete_dav', 'path': item['path'], 'is_dir': is_dir_str, 'size': str(item.get('size') or '')})),
        ('Rename / Set Display Alias', 'RunPlugin(%s)' % build_url({'action': 'rename_dav', 'path': item['path'], 'is_dir': is_dir_str})),
    ]
    if item.get('has_alias'):
        ctx.append(('Reset Display Name', 'RunPlugin(%s)' % build_url({'action': 'reset_alias', 'path': item['path']})))
    if not item['is_dir']:
        ctx.append(('Save as .strm File', 'RunPlugin(%s)' % build_url({'action': 'export_strm_dav', 'path': item['path']})))
    ctx.append(('Item Details', 'RunPlugin(%s)' % build_url({'action': 'info_dav', 'path': item['path'], 'is_dir': is_dir_str, 'size': str(item.get('size') or ''), 'modified': modified_label})))
    ctx.append(('Change Sort Mode', 'RunPlugin(%s)' % build_url({'action': 'choose_sort'})))

    if item['is_dir']:
        plot = ('Modified: ' + modified_label) if modified_label else ''
        add_dir(display_label, {'action': 'list', 'path': item['path']}, plot=plot, context_items=ctx)
    elif is_allowed_file(item['name']):
        add_file(display_label, item['path'], item.get('size', ''), modified=modified_label, context_items=ctx)


def render_root():
    xbmcplugin.setPluginCategory(HANDLE, 'Torbox')
    xbmcplugin.setContent(HANDLE, 'files')
    show_all = 'ON' if get_bool('show_all_files', False) else 'OFF'
    folder_first = 'ON' if get_bool('folder_first', True) else 'OFF'
    sort_label = SORT_LABELS.get(get_sort_mode(), 'A-Z')

    if is_download_active():
        add_dir(
            '[Cancel Active Download] ' + active_download_label(),
            {'action': 'cancel_download'},
            icon='DefaultAddonProgram.png',
            plot='Cancel the currently running background download.',
            is_folder=False,
        )

    add_dir('My Library (WebDAV)', {'action': 'list', 'path': '/'}, plot='Browse, play, download, or manage your Torbox WebDAV root folder.')
    add_dir('Cloud Manager (Housekeeping)', {'action': 'cloud_manager'}, icon='DefaultAddonService.png', plot='View cloud items by size/age, bulk delete, cleanup stalled items, pause/resume torrents.')
    add_dir('Account Status & Cloud Info', {'action': 'account_status'}, icon='DefaultAddonService.png', plot='Check Torbox plan, remaining subscription time, and total cloud data size.', is_folder=False)
    add_dir('Search Library (Instant)', {'action': 'search_menu'}, icon='DefaultAddonsSearch.png', plot='Instant search with saved search history across your entire Torbox library.')
    add_dir('Recently Played', {'action': 'recent'}, icon='DefaultRecentlyAddedMovies.png', plot='Open the files you played recently from this add-on.')
    add_dir('Sort Mode: ' + sort_label, {'action': 'choose_sort'}, icon='DefaultAddonProgram.png', plot='Choose A-Z, Z-A, Newest Added, Oldest Added, Largest First, or Smallest First.', is_folder=False)
    add_dir('Quick Setup', {'action': 'quicksetup'}, icon='DefaultAddonProgram.png', plot='Configure WebDAV credentials, Torbox API Key, and Default Download Folder.', is_folder=False)
    add_dir('Toggle Show All Files: ' + show_all, {'action': 'toggle_all'}, icon='DefaultAddonProgram.png', is_folder=False)
    add_dir('Toggle Folders First: ' + folder_first, {'action': 'toggle_folders_first'}, icon='DefaultAddonProgram.png', is_folder=False)
    add_dir('Open Kodi Settings', {'action': 'settings'}, icon='DefaultAddonProgram.png', plot='Open the Kodi settings dialog for this add-on.', is_folder=False)
    end_dir()


def render_list(path):
    xbmcplugin.setPluginCategory(HANDLE, 'Torbox WebDAV')
    xbmcplugin.setContent(HANDLE, 'files')
    if not ensure_requests() or not auth_ok(True):
        end_dir(False)
        return
    try:
        base, _, _ = get_creds()
        r = dav_request(path, '1')
        log('PROPFIND %s -> HTTP %s' % (path, r.status_code))
        if r.status_code == 401:
            ok_dialog('WebDAV login failed. Check your Torbox credentials in Quick Setup.')
            end_dir(False)
            return
        r.raise_for_status()
        items = parse_multistatus(r.text, path, base)
        if path in ('', '/'):
            _write_json(WEBDAV_CACHE_FILE, {'ts': time.time(), 'items': items})
    except Exception as e:
        log('WebDAV error on %s: %s' % (path, e), xbmc.LOGERROR)
        ok_dialog('Could not open this folder from Torbox WebDAV.')
        end_dir(False)
        return

    if path not in ('', '/'):
        parent = posixpath.dirname(path.rstrip('/')) or '/'
        add_dir('..', {'action': 'list', 'path': parent}, icon='DefaultFolderBack.png')

    for item in items:
        _render_dav_item(item)
    end_dir()


def play_item(file_path, size=''):
    if not auth_ok(True):
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    base, user, passwd = get_creds()
    direct = join_webdav_url(base, file_path)
    basic = base64.b64encode((user + ':' + passwd).encode('utf-8')).decode('ascii')
    play_url = direct + '|Authorization=' + quote('Basic ' + basic, safe='') + '&User-Agent=' + quote(USER_AGENT, safe='')
    remember_play(file_path, display_name_from_path(file_path), size=size, source='webdav')
    li = xbmcgui.ListItem(path=play_url)
    li.setProperty('IsPlayable', 'true')
    _apply_video_info(li, display_name_from_path(file_path))
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def open_settings():
    try:
        ADDON.openSettings()
        xbmc.sleep(300)
    except Exception as e:
        log('openSettings failed: %s' % e, xbmc.LOGERROR)
        ok_dialog('Kodi could not open the settings dialog for this add-on. Use Quick Setup inside the add-on instead.')


def router(paramstring):
    params = dict(parse_qsl(paramstring[1:])) if paramstring else {}
    action = params.get('action')
    path = params.get('path', '/')

    if action == 'list':
        render_list(path)
    elif action == 'play':
        play_item(path, size=params.get('size', ''))
    elif action == 'settings':
        open_settings()
    elif action == 'quicksetup':
        quick_setup()
    elif action == 'refresh_cache':
        refresh_local_cache()
    elif action == 'toggle_all':
        toggle_all_files()
    elif action == 'toggle_folders_first':
        toggle_folder_first()
    elif action == 'choose_sort':
        choose_sort_mode()
    elif action == 'recent':
        render_recently_played()
    elif action == 'manage_recent':
        manage_recently_played()
    elif action == 'delete_recent_item':
        removed = remove_recent_path(path)
        if removed:
            xbmc.executebuiltin('Container.Refresh')
    elif action == 'account_status':
        show_account_status()
    elif action == 'search_menu':
        render_search_menu()
    elif action == 'search_new':
        prompt_new_search(prefill=params.get('prefill', ''))
    elif action == 'search_results':
        render_search_results(query=params.get('query', ''), force_refresh=(params.get('refresh') == '1'))
    elif action in ('search_dav', 'cloud_search'):
        if params.get('query'):
            render_search_results(query=params.get('query', ''), force_refresh=(params.get('refresh') == '1'))
        else:
            render_search_menu()
    elif action == 'delete_search_item':
        if delete_search_term(params.get('query', '')):
            notify('Removed from search history.')
            xbmc.executebuiltin('Container.Refresh')
    elif action == 'manage_search_history':
        manage_search_history()
    elif action == 'clear_search_history':
        if xbmcgui.Dialog().yesno(ADDON_NAME, 'Clear the entire search history?'):
            clear_search_history_all()
            notify('Search history cleared.')
            xbmc.executebuiltin('Container.Refresh')
    elif action == 'download_dav':
        download_webdav_item(path, is_dir=(params.get('is_dir') == '1'), size=params.get('size', ''))
    elif action == 'delete_dav':
        delete_webdav_item(path, is_dir=(params.get('is_dir') == '1'), size=params.get('size', ''))
    elif action == 'rename_dav':
        rename_webdav_item(path, is_dir=(params.get('is_dir') == '1'))
    elif action == 'reset_alias':
        reset_alias_item(path)
    elif action == 'info_dav':
        show_dav_item_info(path, is_dir=(params.get('is_dir') == '1'), size=params.get('size', ''), modified=params.get('modified', ''))
    elif action == 'export_strm_dav':
        export_strm(build_url({'action': 'play', 'path': path}), display_name_from_path(path))
    elif action == 'export_strm_cloud':
        q = {'action': 'cloud_play', 'ctype': params.get('ctype', ''), 'id': params.get('id', ''), 'fid': params.get('fid', ''), 'name': params.get('name', '')}
        export_strm(build_url(q), params.get('name') or 'torbox_stream')
    elif action == 'cancel_download':
        request_cancel_download()
        notify('Canceling download...')
        xbmc.executebuiltin('Container.Refresh')
    elif action == 'cloud_manager':
        render_cloud_manager()
    elif action == 'cloud_list':
        render_cloud_list(ctype=params.get('ctype', 'all'), csort=params.get('csort', 'newest'))
    elif action == 'cloud_files':
        render_cloud_files(ctype=params.get('ctype', ''), item_id=params.get('id', ''))
    elif action == 'cloud_play':
        play_cloud_file(params.get('ctype', ''), params.get('id', ''), params.get('fid', ''), params.get('name', ''), params.get('size', ''))
    elif action == 'cloud_play_main':
        play_cloud_main_video(params.get('ctype', ''), params.get('id', ''), params.get('name', ''))
    elif action == 'cloud_download_file':
        cloud_download_single(params.get('ctype', ''), params.get('id', ''), params.get('fid', ''), params.get('name', ''), params.get('size', ''))
    elif action == 'cloud_download_item':
        cloud_download_item(params.get('ctype', ''), params.get('id', ''), params.get('name', ''))
    elif action == 'cloud_delete':
        cloud_delete_action(params.get('ctype', ''), params.get('id', ''), params.get('name', ''), params.get('size', ''))
    elif action == 'cloud_control':
        cloud_control_action(params.get('ctype', ''), params.get('id', ''), params.get('op', ''))
    elif action == 'cloud_info':
        cloud_info_action(params.get('ctype', ''), params.get('id', ''))
    elif action == 'cloud_bulk_delete':
        cloud_bulk_delete(only_problematic=False)
    elif action == 'cloud_quick_cleanup':
        cloud_bulk_delete(only_problematic=True)
    else:
        render_root()


if __name__ == '__main__':
    try:
        router(sys.argv[2])
    except Exception as exc:
        log('FATAL: %s' % exc, xbmc.LOGERROR)
        ok_dialog('Unexpected error in Torbox Browser.')
        try:
            end_dir(False)
        except Exception:
            pass
