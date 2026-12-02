# -*- coding: utf-8 -*-
"""TorBox REST API v1 client for account status, instant search, cloud housekeeping, and playback."""

import posixpath
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

try:
    import requests
except Exception:
    requests = None

API_BASE = 'https://api.torbox.app/v1/api'
USER_AGENT = 'Kodi Torbox Browser/2.1.3'

PLAN_NAMES = {
    0: 'Free',
    1: 'Essential',
    2: 'Pro',
    3: 'Standard',
}

TYPE_LABELS = {
    'torrent': 'Torrent',
    'usenet': 'Usenet',
    'webdl': 'WebDL',
}

TYPE_SHORT = {
    'torrent': 'TOR',
    'usenet': 'NZB',
    'webdl': 'WEB',
}

_RE_ARABIC_DIACRITICS = re.compile(r'[\u064B-\u065F\u0670\u0640]')
_RE_SEPARATORS = re.compile(r'[\._\-/\\:;|]+')
_RE_MULTI_SPACE = re.compile(r'\s+')
_RE_FS_SANITIZE = re.compile(r'[<>:"/\\|?*]+')


def normalize_search_text(text):
    """Normalize English/Arabic text for fast, forgiving substring search."""
    if not text:
        return ''
    s = str(text).casefold()
    s = _RE_ARABIC_DIACRITICS.sub('', s)
    s = s.replace('\u0623', '\u0627').replace('\u0625', '\u0627').replace('\u0622', '\u0627')
    s = s.replace('\u0671', '\u0627')
    s = s.replace('\u0629', '\u0647')
    s = s.replace('\u0649', '\u064a')
    s = _RE_SEPARATORS.sub(' ', s)
    s = _RE_MULTI_SPACE.sub(' ', s).strip()
    return s


def search_matches_query(query, *candidates):
    """Return True if all whitespace-separated tokens of query appear in any candidate."""
    q_norm = normalize_search_text(query)
    if not q_norm:
        return False
    tokens = q_norm.split(' ')
    combined = ' '.join(normalize_search_text(c) for c in candidates if c)
    if not combined:
        return False
    return all(tok in combined for tok in tokens)


def format_size(size):
    try:
        size = int(size)
    except Exception:
        return ''
    if size < 0:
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


def parse_iso_datetime(value):
    if not value or not isinstance(value, str):
        return None
    txt = value.strip()
    if not txt:
        return None
    if txt.endswith('Z'):
        txt = txt[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    for fmt in ('%Y-%m-%dT%H:%M:%S.%f%z', '%Y-%m-%dT%H:%M:%S%z', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M:%S'):
        try:
            dt = datetime.strptime(txt, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            continue
    return None


def parse_iso_ts(value):
    dt = parse_iso_datetime(value)
    return int(dt.timestamp()) if dt else 0


def format_remaining(iso_str):
    dt = parse_iso_datetime(iso_str)
    if not dt:
        return 'N/A', None
    now = datetime.now(timezone.utc)
    delta = dt - now
    total_sec = int(delta.total_seconds())
    date_label = dt.strftime('%Y-%m-%d %H:%M UTC')
    if total_sec <= 0:
        return 'Expired (%s)' % date_label, 0
    days = total_sec // 86400
    hours = (total_sec % 86400) // 3600
    mins = (total_sec % 3600) // 60
    if days > 0:
        rem = '%d day(s), %d hour(s) remaining' % (days, hours)
    elif hours > 0:
        rem = '%d hour(s), %d min(s) remaining' % (hours, mins)
    else:
        rem = '%d min(s) remaining' % max(1, mins)
    return '%s  (%s)' % (rem, date_label), total_sec


def plan_label(user_data):
    if not isinstance(user_data, dict):
        return 'Unknown'
    pname = user_data.get('plan_name')
    if pname:
        return str(pname)
    raw = user_data.get('plan')
    if isinstance(raw, str) and not raw.isdigit():
        return raw
    try:
        pid = int(raw)
        return PLAN_NAMES.get(pid, 'Plan #%d' % pid)
    except Exception:
        return 'Unknown'


class TorboxAPIError(Exception):
    pass


class TorboxAPI(object):
    def __init__(self, api_key, timeout=20):
        self.api_key = (api_key or '').strip()
        self.timeout = timeout

    def _headers(self):
        return {
            'Authorization': 'Bearer ' + self.api_key,
            'User-Agent': USER_AGENT,
            'Accept': 'application/json',
        }

    def _request(self, method, endpoint, params=None, json_body=None):
        if requests is None:
            raise TorboxAPIError('script.module.requests is not installed.')
        if not self.api_key:
            raise TorboxAPIError('TorBox API key is not configured.')
        url = API_BASE + endpoint
        try:
            r = requests.request(
                method,
                url,
                headers=self._headers(),
                params=params,
                json=json_body,
                timeout=self.timeout,
            )
        except Exception as e:
            raise TorboxAPIError('Network error: %s' % e)
        if r.status_code == 401:
            raise TorboxAPIError('Invalid TorBox API key (HTTP 401).')
        if r.status_code == 403:
            raise TorboxAPIError('Access denied by TorBox API (HTTP 403).')
        try:
            payload = r.json()
        except Exception:
            if r.status_code >= 400:
                raise TorboxAPIError('TorBox API HTTP %s' % r.status_code)
            raise TorboxAPIError('Invalid JSON response from TorBox API.')
        if not isinstance(payload, dict):
            raise TorboxAPIError('Unexpected response format from TorBox API.')
        if not payload.get('success', False):
            detail = payload.get('detail') or payload.get('error') or ('HTTP %s' % r.status_code)
            raise TorboxAPIError(str(detail))
        return payload

    def get_user_me(self):
        payload = self._request('GET', '/user/me', params={'settings': 'true'})
        return payload.get('data') or {}

    def _list_endpoint(self, item_type, endpoint, bypass_cache=False):
        params = {'bypass_cache': 'true'} if bypass_cache else None
        payload = self._request('GET', endpoint, params=params)
        raw_items = payload.get('data') or []
        if not isinstance(raw_items, list):
            return []
        result = []
        for row in raw_items:
            if not isinstance(row, dict):
                continue
            item = dict(row)
            item['_type'] = item_type
            item['_size'] = int(row.get('size') or 0)
            item['_created_ts'] = parse_iso_ts(row.get('created_at') or row.get('updated_at') or '')
            item['_files'] = row.get('files') if isinstance(row.get('files'), list) else []
            result.append(item)
        return result

    def list_torrents(self, bypass_cache=False):
        return self._list_endpoint('torrent', '/torrents/mylist', bypass_cache=bypass_cache)

    def list_usenet(self, bypass_cache=False):
        return self._list_endpoint('usenet', '/usenet/mylist', bypass_cache=bypass_cache)

    def list_webdl(self, bypass_cache=False):
        return self._list_endpoint('webdl', '/webdl/mylist', bypass_cache=bypass_cache)

    def list_all_cloud(self, bypass_cache=False):
        """Fetch Torrents, Usenet, and WebDL in parallel for low latency."""
        tasks = [
            ('Torrents', self.list_torrents),
            ('Usenet', self.list_usenet),
            ('WebDL', self.list_webdl),
        ]
        all_items = []
        errors = []
        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = [(label, pool.submit(fn, bypass_cache)) for label, fn in tasks]
            for label, fut in futs:
                try:
                    all_items.extend(fut.result())
                except TorboxAPIError as e:
                    errors.append('%s: %s' % (label, e))
                except Exception as e:
                    errors.append('%s: %s' % (label, e))
        return all_items, errors

    def control_item(self, item_type, item_id, operation):
        iid = int(item_id)
        if item_type == 'torrent':
            return self._request(
                'POST',
                '/torrents/controltorrent',
                json_body={'torrent_id': iid, 'operation': operation},
            )
        if item_type == 'usenet':
            return self._request(
                'POST',
                '/usenet/controlusenetdownload',
                json_body={'usenet_id': iid, 'operation': operation},
            )
        if item_type == 'webdl':
            return self._request(
                'POST',
                '/webdl/controlwebdownload',
                json_body={'webdl_id': iid, 'operation': operation},
            )
        raise TorboxAPIError('Unsupported cloud item type: %s' % item_type)

    def delete_item(self, item_type, item_id):
        return self.control_item(item_type, item_id, 'delete')

    def request_dl_link(self, item_type, item_id, file_id=None, zip_link=False):
        params = {
            'token': self.api_key,
            'zip_link': 'true' if zip_link else 'false',
        }
        if item_type == 'torrent':
            endpoint = '/torrents/requestdl'
            params['torrent_id'] = int(item_id)
        elif item_type == 'usenet':
            endpoint = '/usenet/requestdl'
            params['usenet_id'] = int(item_id)
        elif item_type == 'webdl':
            endpoint = '/webdl/requestdl'
            params['web_id'] = int(item_id)
        else:
            raise TorboxAPIError('Unsupported cloud item type: %s' % item_type)
        if file_id is not None and str(file_id) != '':
            params['file_id'] = int(file_id)
        payload = self._request('GET', endpoint, params=params)
        url = payload.get('data')
        if not url or not isinstance(url, str):
            raise TorboxAPIError('TorBox did not return a download URL.')
        return url

    def build_account_status_text(self, webdav_base='', webdav_user=''):
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_user = pool.submit(self.get_user_me)
            f_cloud = pool.submit(self.list_all_cloud, True)
            user = f_user.result()
            items, list_errors = f_cloud.result()

        tor_items = [x for x in items if x['_type'] == 'torrent']
        nzb_items = [x for x in items if x['_type'] == 'usenet']
        web_items = [x for x in items if x['_type'] == 'webdl']

        total_cloud_bytes = sum(x['_size'] for x in items)
        tor_bytes = sum(x['_size'] for x in tor_items)
        nzb_bytes = sum(x['_size'] for x in nzb_items)
        web_bytes = sum(x['_size'] for x in web_items)

        ready_count = sum(1 for x in items if is_item_ready(x))
        active_count = sum(1 for x in items if bool(x.get('active')) and not is_item_ready(x))
        problem_count = sum(1 for x in items if is_item_problematic(x))

        rem_text, _ = format_remaining(user.get('premium_expires_at'))
        is_sub = user.get('is_subscribed')
        sub_label = 'Active' if is_sub else ('Inactive' if is_sub is False else 'Unknown')

        lines = [
            '=== TORBOX ACCOUNT STATUS ===',
            'Email: %s' % (user.get('email') or 'N/A'),
            'Plan: %s' % plan_label(user),
            'Subscription: %s' % sub_label,
            'Time Remaining: %s' % rem_text,
        ]
        if user.get('cooldown_until'):
            cd_txt, cd_sec = format_remaining(user.get('cooldown_until'))
            if cd_sec and cd_sec > 0:
                lines.append('Cooldown Until: %s' % cd_txt)

        lines.extend([
            '',
            '=== CLOUD STORAGE SUMMARY ===',
            'Total Cloud Data Size: %s  (%d item(s))' % (format_size(total_cloud_bytes) or '0 B', len(items)),
            '  - Torrents: %d item(s)  |  %s' % (len(tor_items), format_size(tor_bytes) or '0 B'),
            '  - Usenet:   %d item(s)  |  %s' % (len(nzb_items), format_size(nzb_bytes) or '0 B'),
            '  - WebDL:    %d item(s)  |  %s' % (len(web_items), format_size(web_bytes) or '0 B'),
            'Status Breakdown: %d ready/cached | %d active/downloading | %d stalled/inactive' % (
                ready_count, active_count, problem_count
            ),
        ])

        total_dl = user.get('total_bytes_downloaded') or user.get('total_downloaded')
        total_ul = user.get('total_bytes_uploaded')
        tor_dl = user.get('torrents_downloaded')
        nzb_dl = user.get('usenet_downloads_downloaded')
        web_dl = user.get('web_downloads_downloaded')

        stat_lines = []
        if total_dl is not None:
            stat_lines.append('Lifetime Downloaded: %s' % (format_size(total_dl) or str(total_dl)))
        if total_ul is not None:
            stat_lines.append('Lifetime Uploaded: %s' % (format_size(total_ul) or str(total_ul)))
        if tor_dl is not None or nzb_dl is not None or web_dl is not None:
            stat_lines.append('Completed Jobs: Torrents=%s | Usenet=%s | WebDL=%s' % (
                tor_dl if tor_dl is not None else '-',
                nzb_dl if nzb_dl is not None else '-',
                web_dl if web_dl is not None else '-',
            ))
        if stat_lines:
            lines.append('')
            lines.append('=== ACCOUNT USAGE ===')
            lines.extend(stat_lines)

        if webdav_base or webdav_user:
            lines.append('')
            lines.append('=== WEBDAV CONFIGURATION ===')
            lines.append('Server: %s' % (webdav_base or 'Not set'))
            lines.append('User: %s' % (webdav_user or 'Not set'))

        if list_errors:
            lines.append('')
            lines.append('=== WARNINGS ===')
            lines.extend(list_errors)

        return '\n'.join(lines)


def is_item_ready(item):
    state = str(item.get('download_state') or '').lower()
    if item.get('download_finished') or item.get('download_present') or item.get('cached'):
        return True
    return state in ('cached', 'completed', 'uploading', 'seeding', 'uploading (no peers)')


def is_item_problematic(item):
    if is_item_ready(item):
        return False
    state = str(item.get('download_state') or '').lower()
    if any(k in state for k in ('stall', 'error', 'fail', 'dead', 'missing', 'paused', 'inactive', 'expired')):
        return True
    if not item.get('active', True):
        return True
    return False


def format_item_state(item):
    raw = str(item.get('download_state') or '').strip()
    progress = item.get('progress')
    if is_item_ready(item):
        if raw.lower() in ('cached', 'completed'):
            return 'Ready'
        return raw.capitalize() if raw else 'Ready'
    try:
        pct = float(progress) * 100.0 if float(progress) <= 1.0 else float(progress)
    except Exception:
        pct = None
    if raw and pct is not None and 0 < pct < 100:
        return '%s %.0f%%' % (raw, pct)
    return raw or 'Unknown'


def _norm_name(text):
    return (text or '').strip().strip('/').casefold()


def _sanitized_variants(text):
    raw = _norm_name(text)
    if not raw:
        return set()
    return {
        raw,
        _RE_FS_SANITIZE.sub('_', raw).strip(),
        _RE_FS_SANITIZE.sub('', raw).strip(),
        normalize_search_text(raw),
    }


def match_webdav_path_to_cloud_items(webdav_path, items, is_dir=False, size_bytes=None):
    """Find TorBox cloud items matching a WebDAV folder or file path."""
    clean = (webdav_path or '').strip('/')
    if not clean:
        return []
    parts = [p for p in clean.split('/') if p]
    base = parts[-1]
    base_variants = _sanitized_variants(base)
    part_variants = set()
    for p in parts:
        part_variants.update(_sanitized_variants(p))

    try:
        sz_int = int(size_bytes) if size_bytes not in (None, '') else None
    except Exception:
        sz_int = None

    exact_matches = []
    file_matches = []

    for item in items:
        item_vars = _sanitized_variants(item.get('name'))
        if item_vars & (base_variants | part_variants):
            exact_matches.append(item)
            continue

        matched_file = False
        for f in item.get('_files') or []:
            raw_fp = (f.get('name') or '').replace('\\', '/').strip('/')
            f_segs = [s for s in raw_fp.split('/') if s]
            top_dir = f_segs[0] if len(f_segs) > 1 else ''
            fbase = f_segs[-1] if f_segs else ''
            fshort = f.get('short_name') or ''

            f_vars = set()
            for cand in (raw_fp, top_dir, fbase, fshort):
                if cand:
                    f_vars.update(_sanitized_variants(cand))

            if (f_vars & base_variants) or (clean.casefold() and raw_fp.casefold().endswith(clean.casefold())):
                if sz_int is not None and f.get('size'):
                    try:
                        if int(f.get('size')) == sz_int:
                            exact_matches.append(item)
                            matched_file = True
                            break
                    except Exception:
                        pass
                file_matches.append(item)
                matched_file = True
                break
        if matched_file:
            continue

    return exact_matches if exact_matches else file_matches


def match_webdav_file_to_cloud(webdav_path, items, size_bytes=None):
    """Find the best matching (cloud_item, file_dict) for a WebDAV/Recently Played file path."""
    clean = (webdav_path or '').replace('\\', '/').strip('/')
    if not clean:
        return None, None
    parts = [p for p in clean.split('/') if p]
    target_file = parts[-1]
    target_parent = parts[-2] if len(parts) >= 2 else ''

    file_vars = _sanitized_variants(target_file)
    parent_vars = _sanitized_variants(target_parent) if target_parent else set()

    try:
        sz_int = int(size_bytes) if size_bytes not in (None, '') else None
    except Exception:
        sz_int = None

    best_score = -1
    best_pair = (None, None)

    for item in items:
        item_vars = _sanitized_variants(item.get('name'))
        parent_matches_item = bool(parent_vars and (item_vars & parent_vars))

        for f in item.get('_files') or []:
            raw_fp = (f.get('name') or '').replace('\\', '/').strip('/')
            f_segs = [s for s in raw_fp.split('/') if s]
            f_base = f_segs[-1] if f_segs else ''
            f_short = f.get('short_name') or ''
            f_parent = f_segs[-2] if len(f_segs) >= 2 else ''

            cand_file_vars = _sanitized_variants(f_base) | _sanitized_variants(f_short)
            if not (cand_file_vars & file_vars):
                continue

            score = 10
            if raw_fp.casefold() == clean.casefold() or raw_fp.casefold().endswith('/' + clean.casefold()):
                score += 50
            if parent_matches_item or (parent_vars and (_sanitized_variants(f_parent) & parent_vars)):
                score += 20
            if sz_int is not None and f.get('size'):
                try:
                    if int(f.get('size')) == sz_int:
                        score += 30
                except Exception:
                    pass
            if is_item_ready(item):
                score += 5

            if score > best_score:
                best_score = score
                best_pair = (item, f)

    return best_pair
