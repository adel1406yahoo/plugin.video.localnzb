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

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo('id')
ADDON_NAME = ADDON.getAddonInfo('name')
HANDLE = int(sys.argv[1])
BASE_URL = sys.argv[0]
PROFILE_DIR = xbmcvfs.translatePath(ADDON.getAddonInfo('profile'))
RECENTS_FILE = os.path.join(PROFILE_DIR, 'recently_played.json')

VIDEO_EXTS = {
    '.mkv', '.mp4', '.avi', '.mov', '.ts', '.m2ts', '.wmv', '.flv', '.webm',
    '.mpg', '.mpeg', '.m4v', '.iso', '.strm', '.mp2', '.mp2v', '.mpv', '.m3u8'
}
AUDIO_EXTS = {'.mp3', '.flac', '.aac', '.m4a', '.wav', '.ogg'}
SORT_LABELS = {
    'az': 'A-Z',
    'za': 'Z-A',
    'newest': 'Newest Added',
    'oldest': 'Oldest Added'
}
PROPFIND_BODY = """<?xml version=\"1.0\" encoding=\"utf-8\"?>
<d:propfind xmlns:d=\"DAV:\">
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


def build_url(query):
    return BASE_URL + '?' + urlencode(query)


def ok_dialog(message, title=None):
    xbmcgui.Dialog().ok(title or ADDON_NAME, message)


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


def session():
    s = requests.Session()
    s.headers.update({'User-Agent': 'Kodi Torbox Browser/2.0.8', 'Accept': '*/*'})
    return s


def quote_path_preserving_slashes(path):
    path = (path or '/').strip()
    if not path or path == '/':
        return '/'
    parts = [quote(p, safe='') for p in path.strip('/').split('/') if p != '']
    return '/' + '/'.join(parts)


def join_webdav_url(base, path):
    return base + quote_path_preserving_slashes(path)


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


def format_size(size):
    try:
        size = int(size)
    except Exception:
        return ''
    units = ['B', 'KB', 'MB', 'GB', 'TB']
    value = float(size)
    idx = 0
    while value >= 1024 and idx < len(units) - 1:
        value /= 1024.0
        idx += 1
    if idx == 0:
        return '%d %s' % (int(value), units[idx])
    return '%.2f %s' % (value, units[idx])


def parse_http_datetime(value):
    if not value:
        return 0
    try:
        return int(parsedate_to_datetime(value).timestamp())
    except Exception:
        return 0


def format_ts(ts):
    try:
        return time.strftime('%Y-%m-%d %H:%M', time.localtime(int(ts)))
    except Exception:
        return ''


def is_allowed_file(name):
    if get_bool('show_all_files', False):
        return True
    ext = os.path.splitext(name.lower())[1]
    return ext in VIDEO_EXTS or ext in AUDIO_EXTS


def dav_request(path='/', depth='1'):
    base, user, passwd = get_creds()
    url = join_webdav_url(base, path)
    headers = {'Depth': depth, 'Content-Type': 'application/xml; charset=utf-8'}
    s = session()
    return s.request('PROPFIND', url, headers=headers, data=PROPFIND_BODY.encode('utf-8'), auth=(user, passwd), timeout=30)


def apply_sort(items):
    mode = get_sort_mode()
    folder_first = get_bool('folder_first', True)

    if mode == 'za':
        items = sorted(items, key=lambda x: x['name'].casefold(), reverse=True)
    elif mode == 'newest':
        items = sorted(items, key=lambda x: (x.get('modified_ts', 0), x['name'].casefold()), reverse=True)
    elif mode == 'oldest':
        items = sorted(items, key=lambda x: (x.get('modified_ts', 0), x['name'].casefold()))
    else:
        items = sorted(items, key=lambda x: x['name'].casefold())

    if folder_first:
        dirs = [x for x in items if x['is_dir']]
        files = [x for x in items if not x['is_dir']]
        items = dirs + files
    return items


def parse_multistatus(xml_text, current_path='/', current_base='https://webdav.torbox.app'):
    ns = {'d': 'DAV:'}
    root = ET.fromstring(xml_text.encode('utf-8') if isinstance(xml_text, str) else xml_text)
    current_norm = (current_path or '/').rstrip('/') or '/'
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
        name = display or display_name_from_path(rel)
        size = prop.findtext('d:getcontentlength', default='', namespaces=ns)
        ctype = prop.findtext('d:getcontenttype', default='', namespaces=ns)
        modified = prop.findtext('d:getlastmodified', default='', namespaces=ns)
        items.append({
            'name': name,
            'path': rel,
            'is_dir': is_dir,
            'size': size,
            'content_type': ctype,
            'modified': modified,
            'modified_ts': parse_http_datetime(modified)
        })

    deduped, seen = [], set()
    for item in items:
        key = (item['path'], item['is_dir'])
        if key not in seen:
            seen.add(key)
            deduped.append(item)
    sorted_items = apply_sort(deduped)
    preview = ' | '.join([('%s%s' % ('[D] ' if x['is_dir'] else '[F] ', x['name'])) for x in sorted_items[:5]])
    log('Sorted mode=%s folder_first=%s preview=%s' % (get_sort_mode(), get_bool('folder_first', True), preview))
    return sorted_items


def add_dir(label, query, icon='DefaultFolder.png', plot=''):
    li = xbmcgui.ListItem(label=label)
    li.setArt({'icon': icon, 'thumb': icon})
    li.setProperty('IsPlayable', 'false')
    try:
        li.setInfo('video', {'title': label, 'plot': plot})
    except Exception:
        pass
    xbmcplugin.addDirectoryItem(HANDLE, build_url(query), li, True)


def add_file(label, file_path, size='', modified='', played_at='', context_items=None):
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
    try:
        info = {'title': label}
        if plot_bits:
            info['plot'] = ' | '.join(plot_bits)
        li.setInfo('video', info)
    except Exception:
        pass
    if context_items:
        try:
            li.addContextMenuItems(context_items)
        except Exception:
            pass
    xbmcplugin.addDirectoryItem(HANDLE, build_url({'action': 'play', 'path': file_path}), li, False)


def end_dir(success=True):
    try:
        xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_UNSORTED)
    except Exception:
        pass
    try:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=success, updateListing=False, cacheToDisc=False)
    except TypeError:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=success)


def load_recently_played():
    ensure_profile_dir()
    if not xbmcvfs.exists(RECENTS_FILE):
        return []
    f = xbmcvfs.File(RECENTS_FILE)
    try:
        raw = f.read()
    finally:
        f.close()
    try:
        data = json.loads(raw)
    except Exception:
        return []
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
            'completed': bool(row.get('completed', False))
        })
    return normalized


def save_recently_played(rows):
    ensure_profile_dir()
    f = xbmcvfs.File(RECENTS_FILE, 'w')
    try:
        f.write(json.dumps(rows, ensure_ascii=False, indent=2))
    finally:
        f.close()


def is_path_completed(path):
    try:
        dbid = xbmc.getInfoLabel('ListItem.DBID')
        if dbid and dbid != '0':
            count = int(xbmc.getInfoLabel('ListItem.PlayCount') or '0')
            if count > 0:
                return True
    except Exception:
        pass
    try:
        query = {
            'jsonrpc': '2.0',
            'id': 1,
            'method': 'Files.GetFileDetails',
            'params': {'file': path, 'media': 'video', 'properties': ['playcount', 'resume']}
        }
        raw = xbmc.executeJSONRPC(json.dumps(query))
        data = json.loads(raw)
        details = ((data or {}).get('result') or {}).get('filedetails') or {}
        if int(details.get('playcount') or 0) > 0:
            return True
        resume = details.get('resume') or {}
        total = float(resume.get('total') or 0)
        position = float(resume.get('position') or 0)
        if total > 0 and position >= total - 120:
            return True
    except Exception:
        pass
    return False


def mark_recent_completed(path):
    rows = load_recently_played()
    changed = False
    for row in rows:
        if row.get('path') == path and not row.get('completed'):
            row['completed'] = True
            changed = True
            break
    if changed:
        save_recently_played(rows)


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
        marker = '✓ ' if row.get('completed') else ''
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
        'Delete selected items'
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


def remember_play(path, label, size=''):
    now = int(time.time())
    rows = load_recently_played()
    filtered = [r for r in rows if r.get('path') != path]
    filtered.insert(0, {'path': path, 'label': label, 'size': size, 'played_ts': now, 'completed': False})
    save_recently_played(filtered[:100])


def render_recently_played():
    xbmcplugin.setPluginCategory(HANDLE, 'Recently Played')
    xbmcplugin.setContent(HANDLE, 'files')
    rows = load_recently_played()
    add_dir('Manage Recently Played', {'action': 'manage_recent'}, icon='DefaultAddonProgram.png', plot='Delete all items, delete completed items, or delete selected items.')
    if not rows:
        end_dir()
        return
    for row in rows:
        label = row.get('label') or display_name_from_path(row.get('path', ''))
        if row.get('completed'):
            label = '[Completed] ' + label
        context_items = [
            ('Delete from Recently Played', 'RunPlugin(%s)' % build_url({'action': 'delete_recent_item', 'path': row.get('path', '')}))
        ]
        if row.get('completed'):
            context_items.append(('Delete completed items', 'RunPlugin(%s)' % build_url({'action': 'manage_recent'})))
        add_file(label, row.get('path', ''), row.get('size', ''), played_at=format_ts(row.get('played_ts', 0)), context_items=context_items)
    end_dir()


def quick_setup():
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
    ok_dialog('Torbox credentials saved.')


def toggle_all_files():
    new_val = not get_bool('show_all_files', False)
    set_bool('show_all_files', new_val)
    ok_dialog('Show all files: ' + ('ON' if new_val else 'OFF'))


def toggle_folder_first():
    new_val = not get_bool('folder_first', True)
    set_bool('folder_first', new_val)
    ok_dialog('Folders first: ' + ('ON' if new_val else 'OFF'))


def choose_sort_mode():
    modes = ['az', 'za', 'newest', 'oldest']
    labels = [SORT_LABELS[m] for m in modes]
    current = get_sort_mode()
    preselect = modes.index(current) if current in modes else 0
    idx = xbmcgui.Dialog().select('Choose sort mode', labels, preselect=preselect)
    if idx < 0:
        return
    set_sort_mode(modes[idx])
    ok_dialog('Sort mode: ' + SORT_LABELS[modes[idx]])


def render_root():
    xbmcplugin.setPluginCategory(HANDLE, 'Torbox')
    xbmcplugin.setContent(HANDLE, 'files')
    show_all = 'ON' if get_bool('show_all_files', False) else 'OFF'
    folder_first = 'ON' if get_bool('folder_first', True) else 'OFF'
    sort_label = SORT_LABELS.get(get_sort_mode(), 'A-Z')
    add_dir('My Library', {'action': 'list', 'path': '/'}, plot='Browse your Torbox WebDAV root folder.')
    add_dir('Recently Played', {'action': 'recent'}, icon='DefaultRecentlyAddedMovies.png', plot='Open the files you played recently from this add-on.')
    add_dir('Sort Mode: ' + sort_label, {'action': 'choose_sort'}, icon='DefaultAddonProgram.png', plot='Choose A-Z, Z-A, Newest Added, or Oldest Added.')
    add_dir('Quick Setup', {'action': 'quicksetup'}, icon='DefaultAddonProgram.png', plot='Enter WebDAV URL, username, and password from inside the add-on.')
    add_dir('Toggle Show All Files: ' + show_all, {'action': 'toggle_all'}, icon='DefaultAddonProgram.png')
    add_dir('Toggle Folders First: ' + folder_first, {'action': 'toggle_folders_first'}, icon='DefaultAddonProgram.png')
    add_dir('Open Kodi Settings', {'action': 'settings'}, icon='DefaultAddonProgram.png', plot='Optional: open the Kodi settings dialog for this add-on.')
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
    except Exception as e:
        log('WebDAV error on %s: %s' % (path, e), xbmc.LOGERROR)
        ok_dialog('Could not open this folder from Torbox WebDAV.')
        end_dir(False)
        return

    if path not in ('', '/'):
        parent = posixpath.dirname(path.rstrip('/')) or '/'
        add_dir('..', {'action': 'list', 'path': parent}, icon='DefaultFolderBack.png')

    for item in items:
        modified_label = format_ts(item.get('modified_ts', 0)) if item.get('modified_ts', 0) else ''
        if item['is_dir']:
            plot = ('Modified: ' + modified_label) if modified_label else ''
            add_dir(item['name'], {'action': 'list', 'path': item['path']}, plot=plot)
        elif is_allowed_file(item['name']):
            add_file(item['name'], item['path'], item.get('size', ''), modified=modified_label)
    end_dir()


def play_item(file_path):
    if not auth_ok(True):
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    base, user, passwd = get_creds()
    direct = join_webdav_url(base, file_path)
    basic = base64.b64encode((user + ':' + passwd).encode('utf-8')).decode('ascii')
    ua = 'Kodi Torbox Browser/2.0.8'
    play_url = direct + '|Authorization=' + quote('Basic ' + basic, safe='') + '&User-Agent=' + quote(ua, safe='')
    remember_play(file_path, display_name_from_path(file_path))
    li = xbmcgui.ListItem(path=play_url)
    li.setProperty('IsPlayable', 'true')
    try:
        li.getVideoInfoTag().setTitle(display_name_from_path(file_path))
    except Exception:
        pass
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
        play_item(path)
    elif action == 'settings':
        open_settings()
    elif action == 'quicksetup':
        quick_setup()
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
