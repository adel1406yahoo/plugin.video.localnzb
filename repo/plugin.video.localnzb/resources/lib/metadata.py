# -*- coding: utf-8 -*-
"""Filename parser and TMDB + TheTVDB v4 + TVMaze metadata & poster resolver."""

import json
import os
import re
import urllib.parse
import urllib.request
import xbmc

from resources.lib import db

LOG_PREFIX = "[LocalNZB-Meta]"

_RE_EPISODE = re.compile(r'(?i)(?:^|[.\s_\-])S(\d{1,2})E(\d{1,3})(?:[.\s_\-]|$)')
_RE_EPISODE_ALT = re.compile(r'(?i)(?:^|[.\s_\-])(\d{1,2})x(\d{1,3})(?:[.\s_\-]|$)')
_RE_YEAR = re.compile(r'(?:^|[.\s_\-\(])((?:19|20)\d{2})(?:[.\s_\-\)]|$)')
_RE_TECH_SPLIT = re.compile(
    r'(?i)\b(2160p|1080p|720p|480p|4k|uhd|web-?dl|webrip|hdtv|bluray|bdremux|remux|'
    r'x264|x265|h\.?264|h\.?265|hevc|avc|10bit|8bit|aac|ddp|ac3|eac3|dts|atmos|hdr|dv|'
    r'orbit|nf|amzn|dsnp|shahid|osn|tod|alarabyplus|rotana|tabii|51kw|multiaudios|multisubs|arsub|arasub)\b'
)

TMDB_IMG_POSTER = "https://image.tmdb.org/t/p/w500"
TMDB_IMG_FANART = "https://image.tmdb.org/t/p/w1280"
TVDB_API_BASE = "https://api4.thetvdb.com/v4"


def _log(msg, level=xbmc.LOGINFO):
    xbmc.log("{} {}".format(LOG_PREFIX, msg), level)


def parse_release_name(filename: str) -> dict:
    base = os.path.basename(filename)
    for ext in ('.nzb', '.mkv', '.mp4', '.avi', '.ts', '.m2ts', '.mov'):
        if base.lower().endswith(ext):
            base = base[:-len(ext)]
            break

    media_type = 'movie'
    season = None
    episode = None
    year = None
    title_part = base

    m_ep = _RE_EPISODE.search(base) or _RE_EPISODE_ALT.search(base)
    if m_ep:
        media_type = 'episode'
        season = int(m_ep.group(1))
        episode = int(m_ep.group(2))
        title_part = base[:m_ep.start()]
    else:
        m_yr = _RE_YEAR.search(base)
        if m_yr:
            year = int(m_yr.group(1))
            title_part = base[:m_yr.start()]
        else:
            m_tech = _RE_TECH_SPLIT.search(base)
            if m_tech:
                title_part = base[:m_tech.start()]

    if media_type == 'episode':
        m_yr = _RE_YEAR.search(title_part)
        if m_yr:
            year = int(m_yr.group(1))
            title_part = title_part[:m_yr.start()]

    clean_title = re.sub(r'[._]+', ' ', title_part)
    clean_title = re.sub(r'\s*[-\(\[]\s*$', '', clean_title).strip()
    clean_title = re.sub(r'\s{2,}', ' ', clean_title)

    return {
        'media_type': media_type,
        'title': clean_title or base,
        'year': year,
        'season': season,
        'episode': episode,
    }


def make_cache_key(parsed: dict, lang: str) -> str:
    return "{}|{}|{}|{}".format(
        parsed['media_type'], parsed['title'].lower(), parsed.get('year') or '', lang
    )


def _http_get_json(url: str, headers: dict = None, timeout: int = 8):
    hdrs = {'User-Agent': 'Kodi-LocalNZB/1.3.2'}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def _http_post_json(url: str, payload: dict, timeout: int = 8):
    body = json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(
        url,
        data=body,
        headers={'User-Agent': 'Kodi-LocalNZB/1.3.2', 'Content-Type': 'application/json'},
        method='POST',
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


# --- TheTVDB v4 Helpers ---

def _get_tvdb_token(tvdb_api_key: str) -> str:
    if not tvdb_api_key:
        return ''
    cache_key = "_tvdb_jwt|{}".format(tvdb_api_key[:16])
    cached = db.get_cached_meta(cache_key, max_age_sec=86400 * 20)
    if cached and cached.get('token'):
        return cached['token']

    try:
        resp = _http_post_json(TVDB_API_BASE + "/login", {"apikey": tvdb_api_key})
        token = (resp.get('data') or {}).get('token') or ''
        if token:
            db.set_cached_meta(cache_key, {'token': token})
        return token
    except Exception as e:
        _log("TVDB login failed: {}".format(e), xbmc.LOGWARNING)
        return ''


def _tvdb_get(path: str, tvdb_api_key: str) -> dict:
    token = _get_tvdb_token(tvdb_api_key)
    if not token:
        return {}
    url = TVDB_API_BASE + path
    return _http_get_json(url, headers={'Authorization': 'Bearer ' + token})


def _parse_tvdb_search_item(item: dict, lang: str = 'ar-SA') -> dict:
    tvdb_id = str(item.get('tvdb_id') or item.get('id') or '').replace('series-', '')
    is_ar = lang.lower().startswith('ar')
    translations = item.get('translations') or {}
    overviews = item.get('overviews') or {}

    title = (translations.get('ara') if is_ar else None) or item.get('name') or ''
    plot = (overviews.get('ara') if is_ar else None) or item.get('overview') or ''
    poster = item.get('image_url') or ''
    if poster and not poster.startswith('http'):
        poster = 'https://artworks.thetvdb.com' + poster

    yr_str = str(item.get('year') or item.get('first_air_time') or '')
    out_year = int(yr_str[:4]) if len(yr_str) >= 4 and yr_str[:4].isdigit() else 0

    imdb_id = ''
    tmdb_id = ''
    for rid in (item.get('remote_ids') or []):
        src = (rid.get('sourceName') or '').lower()
        val = str(rid.get('id') or '')
        if 'imdb' in src and val.startswith('tt'):
            imdb_id = val
        elif 'themoviedb' in src or 'tmdb' in src:
            tmdb_id = val

    return {
        'media_type': 'episode',
        'title': title,
        'year': out_year,
        'tmdb_id': tmdb_id,
        'tvdb_id': tvdb_id,
        'imdb_id': imdb_id,
        'poster': poster,
        'fanart': '',
        'plot': plot,
    }


def _lookup_tvdb_by_id(tvdb_id: str, tvdb_api_key: str, lang: str = 'ar-SA') -> dict:
    try:
        resp = _tvdb_get("/series/{}/extended".format(tvdb_id), tvdb_api_key)
        data = resp.get('data') or {}
        if not data:
            return {}
        poster = data.get('image') or ''
        fanart = ''
        for art in (data.get('artworks') or []):
            if art.get('type') == 3 and art.get('image'):
                fanart = art['image']
                break
        imdb_id = ''
        tmdb_id = ''
        for rid in (data.get('remoteIds') or []):
            src = (rid.get('sourceName') or '').lower()
            val = str(rid.get('id') or '')
            if 'imdb' in src and val.startswith('tt'):
                imdb_id = val
            elif 'themoviedb' in src or 'tmdb' in src:
                tmdb_id = val
        fa = str(data.get('firstAired') or '')
        out_year = int(fa[:4]) if len(fa) >= 4 and fa[:4].isdigit() else 0
        return {
            'media_type': 'episode',
            'title': data.get('name') or str(tvdb_id),
            'year': out_year,
            'tmdb_id': tmdb_id,
            'tvdb_id': str(data.get('id') or tvdb_id),
            'imdb_id': imdb_id,
            'poster': poster,
            'fanart': fanart,
            'plot': data.get('overview') or '',
        }
    except Exception as e:
        _log("TVDB ID lookup failed for {}: {}".format(tvdb_id, e), xbmc.LOGWARNING)
        return {}


def _lookup_tvdb(parsed: dict, tvdb_api_key: str, lang: str = 'ar-SA') -> dict:
    if not tvdb_api_key or parsed['media_type'] != 'episode':
        return {}
    try:
        q = urllib.parse.urlencode({'query': parsed['title'], 'type': 'series'})
        resp = _tvdb_get("/search?" + q, tvdb_api_key)
        items = resp.get('data') or []
        if not items:
            return {}
        return _parse_tvdb_search_item(items[0], lang=lang)
    except Exception as e:
        _log("TVDB search failed for '{}': {}".format(parsed['title'], e), xbmc.LOGWARNING)
        return {}


# --- TMDB Helpers ---

def _pick_best_image(images: list, base_url: str) -> str:
    if not images:
        return ''
    lang_rank = {'ar': 0, None: 1, '': 1, 'en': 2}
    ranked = sorted(
        images,
        key=lambda im: (
            lang_rank.get(im.get('iso_639_1'), 3),
            -(im.get('vote_average') or 0),
            -(im.get('vote_count') or 0),
        )
    )
    fp = ranked[0].get('file_path')
    return (base_url + fp) if fp else ''


def _fetch_tmdb_images(endpoint: str, tmdb_id: str, api_key: str):
    try:
        url = "https://api.themoviedb.org/3/{}/{}/images?api_key={}".format(
            endpoint, tmdb_id, urllib.parse.quote(api_key)
        )
        data = _http_get_json(url)
        poster = _pick_best_image(data.get('posters') or [], TMDB_IMG_POSTER)
        fanart = _pick_best_image(data.get('backdrops') or [], TMDB_IMG_FANART)
        return poster, fanart
    except Exception:
        return '', ''


def _build_tmdb_entry(endpoint: str, item: dict, api_key: str,
                      fallback_title: str = '', fallback_year: int = 0) -> dict:
    is_tv = (endpoint == 'tv')
    tmdb_id = str(item.get('id', ''))
    poster = (TMDB_IMG_POSTER + item['poster_path']) if item.get('poster_path') else ''
    fanart = (TMDB_IMG_FANART + item['backdrop_path']) if item.get('backdrop_path') else ''
    plot = item.get('overview') or ''
    display_title = item.get('name' if is_tv else 'title') or fallback_title
    date_str = item.get('first_air_date' if is_tv else 'release_date') or ''
    out_year = int(date_str[:4]) if len(date_str) >= 4 and date_str[:4].isdigit() else (fallback_year or 0)

    if tmdb_id and (not poster or not fanart):
        img_poster, img_fanart = _fetch_tmdb_images(endpoint, tmdb_id, api_key)
        if not poster and img_poster:
            poster = img_poster
        if not fanart and img_fanart:
            fanart = img_fanart

    tvdb_id = ''
    imdb_id = ''
    if tmdb_id:
        try:
            ext_url = "https://api.themoviedb.org/3/{}/{}/external_ids?api_key={}".format(
                endpoint, tmdb_id, urllib.parse.quote(api_key)
            )
            ext = _http_get_json(ext_url)
            if ext.get('tvdb_id'):
                tvdb_id = str(ext['tvdb_id'])
            if ext.get('imdb_id'):
                imdb_id = str(ext['imdb_id'])
        except Exception:
            pass

    return {
        'media_type': 'episode' if is_tv else 'movie',
        'title': display_title,
        'year': out_year,
        'tmdb_id': tmdb_id,
        'tvdb_id': tvdb_id,
        'imdb_id': imdb_id,
        'poster': poster,
        'fanart': fanart,
        'plot': plot,
    }


def _tmdb_search_once(endpoint: str, query: str, api_key: str, lang: str, year=None) -> list:
    params = {'api_key': api_key, 'query': query, 'language': lang}
    if year:
        params['first_air_date_year' if endpoint == 'tv' else 'year'] = str(year)
    url = "https://api.themoviedb.org/3/search/{}?{}".format(endpoint, urllib.parse.urlencode(params))
    data = _http_get_json(url)
    return data.get('results') or []


def _lookup_tmdb(parsed: dict, api_key: str, lang: str = 'ar-SA') -> dict:
    title = parsed['title']
    media_type = parsed['media_type']
    year = parsed.get('year')
    endpoint = 'tv' if media_type == 'episode' else 'movie'

    results = _tmdb_search_once(endpoint, title, api_key, lang, year)
    if not results and year:
        results = _tmdb_search_once(endpoint, title, api_key, lang, None)
    if not results and lang != 'en-US':
        results = _tmdb_search_once(endpoint, title, api_key, 'en-US', None)

    if not results:
        alt = title.replace('&', 'and')
        alt = re.sub(r'(?i)\b(district|series|season)\b', '', alt).strip()
        alt = re.sub(r'\s{2,}', ' ', alt)
        if alt and alt.lower() != title.lower():
            results = _tmdb_search_once(endpoint, alt, api_key, lang, None)
            if not results and lang != 'en-US':
                results = _tmdb_search_once(endpoint, alt, api_key, 'en-US', None)

    if not results:
        return {}

    return _build_tmdb_entry(endpoint, results[0], api_key, title, year or 0)


def _lookup_tvmaze(parsed: dict) -> dict:
    if parsed['media_type'] != 'episode':
        return {}
    url = "https://api.tvmaze.com/singlesearch/shows?q={}".format(urllib.parse.quote(parsed['title']))
    try:
        data = _http_get_json(url)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}

    externals = data.get('externals') or {}
    image = data.get('image') or {}
    premiered = data.get('premiered') or ''
    out_year = int(premiered[:4]) if len(premiered) >= 4 and premiered[:4].isdigit() else (parsed.get('year') or 0)
    summary = re.sub(r'<[^>]+>', '', data.get('summary') or '').strip()

    return {
        'media_type': 'episode',
        'title': data.get('name') or parsed['title'],
        'year': out_year,
        'tmdb_id': '',
        'tvdb_id': str(externals.get('thetvdb') or ''),
        'imdb_id': str(externals.get('imdb') or ''),
        'poster': image.get('original') or image.get('medium') or '',
        'fanart': '',
        'plot': summary,
    }


# --- Manual Match (TMDB + TVDB) ---

def search_candidates(query: str, default_media_type: str, tmdb_api_key: str = '',
                      tvdb_api_key: str = '', lang: str = 'ar-SA') -> list:
    """Search TMDB and/or TVDB by title or direct ID (e.g. tvdb:331447, tv:300551, 300551)."""
    q = (query or '').strip()
    if not q:
        return []

    candidates = []

    # Direct TVDB ID: tvdb:331447
    m_tvdb = re.match(r'(?i)^tvdb:(\d+)$', q)
    if m_tvdb and tvdb_api_key:
        entry = _lookup_tvdb_by_id(m_tvdb.group(1), tvdb_api_key, lang=lang)
        if entry:
            candidates.append({
                'source': 'tvdb',
                'endpoint': 'tv',
                'id': entry['tvdb_id'],
                'title': entry['title'],
                'orig_title': '',
                'year': str(entry['year']) if entry.get('year') else '',
                'resolved': entry,
            })
        return candidates

    # Direct TMDB ID: 300551 or tv:300551 or movie:550
    m_id = re.match(r'(?i)^(?:(tv|movie):)?(\d+)$', q)
    if m_id and tmdb_api_key:
        explicit_type = m_id.group(1)
        tid = m_id.group(2)
        endpoints = [explicit_type.lower()] if explicit_type else (
            ['tv', 'movie'] if default_media_type == 'episode' else ['movie', 'tv']
        )
        for ep in endpoints:
            try:
                url = "https://api.themoviedb.org/3/{}/{}?api_key={}&language={}".format(
                    ep, tid, urllib.parse.quote(tmdb_api_key), urllib.parse.quote(lang)
                )
                item = _http_get_json(url)
                if item and item.get('id'):
                    date_str = item.get('first_air_date' if ep == 'tv' else 'release_date') or ''
                    candidates.append({
                        'source': 'tmdb',
                        'endpoint': ep,
                        'id': str(item['id']),
                        'title': item.get('name' if ep == 'tv' else 'title') or tid,
                        'orig_title': item.get('original_name' if ep == 'tv' else 'original_title') or '',
                        'year': date_str[:4] if len(date_str) >= 4 else '',
                        'raw': item,
                    })
            except Exception:
                pass
        return candidates

    # Text search on TVDB first for TV episodes if TVDB key is configured
    if tvdb_api_key:
        try:
            qs = urllib.parse.urlencode({'query': q, 'type': 'series'})
            resp = _tvdb_get("/search?" + qs, tvdb_api_key)
            for item in (resp.get('data') or [])[:8]:
                parsed_item = _parse_tvdb_search_item(item, lang=lang)
                candidates.append({
                    'source': 'tvdb',
                    'endpoint': 'tv',
                    'id': parsed_item['tvdb_id'],
                    'title': parsed_item['title'],
                    'orig_title': item.get('name') or '',
                    'year': str(parsed_item['year']) if parsed_item.get('year') else '',
                    'resolved': parsed_item,
                })
        except Exception as e:
            _log("TVDB manual search error: {}".format(e), xbmc.LOGWARNING)

    # Text search on TMDB
    if tmdb_api_key:
        try:
            params = {'api_key': tmdb_api_key, 'query': q, 'language': lang}
            url = "https://api.themoviedb.org/3/search/multi?{}".format(urllib.parse.urlencode(params))
            data = _http_get_json(url)
            for item in (data.get('results') or []):
                mtype = item.get('media_type')
                if mtype not in ('tv', 'movie'):
                    continue
                date_str = item.get('first_air_date' if mtype == 'tv' else 'release_date') or ''
                candidates.append({
                    'source': 'tmdb',
                    'endpoint': mtype,
                    'id': str(item.get('id', '')),
                    'title': item.get('name' if mtype == 'tv' else 'title') or '',
                    'orig_title': item.get('original_name' if mtype == 'tv' else 'original_title') or '',
                    'year': date_str[:4] if len(date_str) >= 4 else '',
                    'raw': item,
                })
                if len(candidates) >= 18:
                    break
        except Exception as e:
            _log("TMDB manual search error: {}".format(e), xbmc.LOGWARNING)

    return candidates


def save_manual_match(filename: str, candidate: dict, tmdb_api_key: str = '',
                      tvdb_api_key: str = '', lang: str = 'ar-SA') -> dict:
    parsed = parse_release_name(filename)

    if candidate.get('source') == 'tvdb':
        meta = dict(candidate['resolved'])
        if tvdb_api_key and meta.get('tvdb_id') and (not meta.get('fanart') or not meta.get('poster')):
            full = _lookup_tvdb_by_id(meta['tvdb_id'], tvdb_api_key, lang=lang)
            if full:
                if full.get('poster'):
                    meta['poster'] = full['poster']
                if full.get('fanart'):
                    meta['fanart'] = full['fanart']
                if full.get('imdb_id') and not meta.get('imdb_id'):
                    meta['imdb_id'] = full['imdb_id']
                if full.get('tmdb_id') and not meta.get('tmdb_id'):
                    meta['tmdb_id'] = full['tmdb_id']
    else:
        meta = _build_tmdb_entry(
            candidate['endpoint'], candidate['raw'], tmdb_api_key,
            parsed['title'], parsed.get('year') or 0
        )

    if parsed['media_type'] == 'episode':
        meta['media_type'] = 'episode'

    cache_key = make_cache_key(parsed, lang)
    db.set_cached_meta(cache_key, meta)

    out = dict(meta)
    out['season'] = parsed.get('season')
    out['episode'] = parsed.get('episode')
    out['_checked'] = True
    return out


def resolve_metadata(filename: str, api_key: str = '', tvdb_api_key: str = '',
                     lang: str = 'ar-SA', force_refresh: bool = False,
                     cache_only: bool = False) -> dict:
    parsed = parse_release_name(filename)
    cache_key = make_cache_key(parsed, lang)

    if not force_refresh:
        cached = db.get_cached_meta(cache_key)
        if cached is not None:
            merged = dict(cached)
            merged['season'] = parsed.get('season')
            merged['episode'] = parsed.get('episode')
            return merged

    if cache_only:
        return {}

    meta = {
        'media_type': parsed['media_type'],
        'title': parsed['title'],
        'year': parsed.get('year') or 0,
        'tmdb_id': '',
        'tvdb_id': '',
        'imdb_id': '',
        'poster': '',
        'fanart': '',
        'plot': '',
    }

    matched = False
    if api_key:
        try:
            res = _lookup_tmdb(parsed, api_key, lang)
            if res:
                meta.update(res)
                matched = True
        except Exception as e:
            _log("TMDB lookup failed for '{}': {}".format(parsed['title'], e), xbmc.LOGWARNING)

    # Direct TVDB v4 fallback or artwork enrichment for TV series
    if tvdb_api_key and parsed['media_type'] == 'episode' and (not matched or not meta.get('poster')):
        tvdb_res = _lookup_tvdb(parsed, tvdb_api_key, lang=lang)
        if tvdb_res:
            if not matched:
                meta.update(tvdb_res)
                matched = True
            else:
                if not meta.get('poster') and tvdb_res.get('poster'):
                    meta['poster'] = tvdb_res['poster']
                if not meta.get('fanart') and tvdb_res.get('fanart'):
                    meta['fanart'] = tvdb_res['fanart']
                if not meta.get('tvdb_id') and tvdb_res.get('tvdb_id'):
                    meta['tvdb_id'] = tvdb_res['tvdb_id']
                if not meta.get('imdb_id') and tvdb_res.get('imdb_id'):
                    meta['imdb_id'] = tvdb_res['imdb_id']
                if not meta.get('plot') and tvdb_res.get('plot'):
                    meta['plot'] = tvdb_res['plot']

    if not matched and parsed['media_type'] == 'episode':
        res = _lookup_tvmaze(parsed)
        if res:
            meta.update(res)

    db.set_cached_meta(cache_key, meta)
    out = dict(meta)
    out['season'] = parsed.get('season')
    out['episode'] = parsed.get('episode')
    return out
