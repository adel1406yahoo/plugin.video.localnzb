from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
import xbmcvfs

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

SOURCE_SLOTS = ("src1", "src2", "src3")


class Ctx:
    """سياق تشغيل جديد لكل استدعاء لضمان التوافق الكامل مع reuselanguageinvoker."""

    def __init__(self):
        self.addon = xbmcaddon.Addon()
        self.addon_id = self.addon.getAddonInfo("id")
        self.addon_name = self.addon.getAddonInfo("name")
        self.addon_path = xbmcvfs.translatePath(self.addon.getAddonInfo("path"))
        self.handle = int(sys.argv[1])
        self.plugin_url = sys.argv[0]
        self.profile_dir = xbmcvfs.translatePath(self.addon.getAddonInfo("profile"))
        self.cache_dir = os.path.join(self.profile_dir, "cache")
        os.makedirs(self.cache_dir, exist_ok=True)
        self.icon = os.path.join(self.addon_path, "resources", "icon.png")
        self.fanart = os.path.join(self.addon_path, "resources", "fanart.png")

    def log(self, msg, level=xbmc.LOGINFO):
        xbmc.log(f"[{self.addon_id}] {msg}", level)

    def build_url(self, params):
        return f"{self.plugin_url}?{urllib.parse.urlencode(params)}"

    def get_bool(self, setting_id, default=True):
        val = self.addon.getSetting(setting_id).strip().lower()
        if val in ("true", "1", "yes"):
            return True
        if val in ("false", "0", "no"):
            return False
        return default

    def get_cache_ttl(self):
        try:
            return max(0, int(float(self.addon.getSetting("cache_minutes")))) * 60
        except Exception:
            return 1800

    def get_sources(self):
        sources = []
        for slot in SOURCE_SLOTS:
            if not self.get_bool(f"{slot}_enabled", slot in ("src1", "src2")):
                continue
            raw_url = self.addon.getSetting(f"{slot}_url").strip()
            if not raw_url:
                continue
            base_url = (
                raw_url[:-14].rstrip("/")
                if raw_url.endswith("/manifest.json")
                else raw_url.rstrip("/")
            )
            name = self.addon.getSetting(f"{slot}_name").strip() or slot.upper()
            sources.append({"key": slot, "name": name, "base_url": base_url})
        return sources

    def resolve_source(self, source_ref):
        sources = self.get_sources()
        if not sources:
            return None
        ref = (source_ref or "").strip().lower()
        for src in sources:
            if src["key"].lower() == ref or src["name"].lower() == ref:
                return src
        return None


def cache_path_for(ctx, url):
    key = hashlib.md5(url.encode("utf-8")).hexdigest()
    return os.path.join(ctx.cache_dir, f"{key}.json")


def fetch_json(ctx, url, ttl=0, timeout=15):
    cpath = cache_path_for(ctx, url)
    if ttl > 0 and os.path.exists(cpath):
        try:
            if (time.time() - os.path.getmtime(cpath)) < ttl:
                with open(cpath, "r", encoding="utf-8") as f:
                    return json.load(f)
        except Exception as exc:
            ctx.log(f"Cache read error: {exc}", xbmc.LOGWARNING)

    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
        if ttl > 0:
            try:
                with open(cpath, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
            except Exception as exc:
                ctx.log(f"Cache write error: {exc}", xbmc.LOGWARNING)
        return data
    except (urllib.error.URLError, urllib.error.HTTPError, ValueError, OSError) as exc:
        ctx.log(f"Request failed for {url}: {exc}", xbmc.LOGERROR)
        if os.path.exists(cpath):
            try:
                with open(cpath, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return None


def clear_cache(ctx):
    removed = 0
    if os.path.isdir(ctx.cache_dir):
        for fname in os.listdir(ctx.cache_dir):
            fpath = os.path.join(ctx.cache_dir, fname)
            if os.path.isfile(fpath):
                try:
                    os.remove(fpath)
                    removed += 1
                except Exception:
                    pass
    xbmcgui.Dialog().notification(
        ctx.addon_name, f"تم مسح الكاش ({removed} ملف)", xbmcgui.NOTIFICATION_INFO, 2500
    )
    xbmc.executebuiltin("Container.Refresh")


def parse_year(value):
    if not value:
        return None
    match = re.search(r"(19|20)\d{2}", str(value))
    return int(match.group(0)) if match else None


def parse_rating(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def apply_default_art(ctx, li):
    art = {}
    if os.path.exists(ctx.icon):
        art["icon"] = ctx.icon
        art["thumb"] = ctx.icon
    if os.path.exists(ctx.fanart):
        art["fanart"] = ctx.fanart
    if art:
        li.setArt(art)


def set_listitem_meta(
    ctx, li, item, media_type, show_title="", season=None, episode=None, source_tag=""
):
    title = item.get("name") or item.get("title") or "بدون عنوان"
    display_title = f"[COLOR FFE6B84C][{source_tag}][/COLOR] {title}" if source_tag else title

    if source_tag:
        li.setLabel(display_title)
        li.setLabel2(source_tag)

    poster = item.get("poster") or ""
    background = (
        item.get("background")
        or poster
        or (ctx.fanart if os.path.exists(ctx.fanart) else "")
    )
    logo = item.get("logo") or ""
    thumb = item.get("thumbnail") or poster

    art = {}
    if poster:
        art["poster"] = poster
        art["icon"] = poster
    if thumb:
        art["thumb"] = thumb
    if background:
        art["fanart"] = background
    if logo:
        art["clearlogo"] = logo
    if art:
        li.setArt(art)

    info = li.getVideoInfoTag()
    info.setMediaType(media_type)
    info.setTitle(display_title)
    if source_tag:
        info.setOriginalTitle(title)
        info.setTagLine(f"المصدر: {source_tag}")

    plot = item.get("description") or item.get("overview") or ""
    if source_tag:
        prefix = f"[COLOR FFE6B84C]المصدر: {source_tag}[/COLOR]"
        plot = f"{prefix}\n{plot}" if plot else prefix
    if plot:
        info.setPlot(plot)

    year = parse_year(item.get("releaseInfo") or item.get("year") or item.get("released"))
    if year:
        info.setYear(year)

    rating = parse_rating(item.get("imdbRating"))
    if rating is not None:
        info.setRating(rating)

    genres = item.get("genres") or item.get("genre")
    if isinstance(genres, list) and genres:
        info.setGenres([str(g) for g in genres if g])

    if show_title:
        info.setTvShowTitle(show_title)
    if season is not None:
        info.setSeason(int(season))
    if episode is not None:
        info.setEpisode(int(episode))


def get_manifest(ctx, src):
    data = fetch_json(ctx, f"{src['base_url']}/manifest.json", ttl=21600)
    return data if isinstance(data, dict) else None


def catalog_supports_extra(catalog, extra_name):
    for ex in catalog.get("extra") or []:
        if isinstance(ex, dict) and ex.get("name") == extra_name:
            return True
    return extra_name in (catalog.get("extraSupported") or [])


def catalog_requires_search(catalog):
    for ex in catalog.get("extra") or []:
        if isinstance(ex, dict) and ex.get("name") == "search" and ex.get("isRequired"):
            return True
    return "search" in (catalog.get("extraRequired") or [])


def list_root(ctx):
    sources = ctx.get_sources()
    if not sources:
        xbmcgui.Dialog().ok(
            ctx.addon_name, "يرجى إضافة رابط manifest.json واحد على الأقل في إعدادات الإضافة."
        )
        ctx.addon.openSettings()
        xbmcplugin.endOfDirectory(ctx.handle, succeeded=True, cacheToDisc=False)
        return

    for src in sources:
        li = xbmcgui.ListItem(label=f"[B]{src['name']}[/B]")
        apply_default_art(ctx, li)
        url = ctx.build_url({"action": "source", "source": src["key"]})
        xbmcplugin.addDirectoryItem(ctx.handle, url, li, isFolder=True)

    li_search = xbmcgui.ListItem(label="[B]بحث موحّد (جميع المصادر)[/B]")
    apply_default_art(ctx, li_search)
    xbmcplugin.addDirectoryItem(
        ctx.handle,
        ctx.build_url({"action": "search_prompt", "source": "all"}),
        li_search,
        isFolder=False,
    )

    li_refresh = xbmcgui.ListItem(label="تحديث المكتبات (مسح الكاش)")
    apply_default_art(ctx, li_refresh)
    xbmcplugin.addDirectoryItem(
        ctx.handle, ctx.build_url({"action": "clear_cache"}), li_refresh, isFolder=False
    )

    li_settings = xbmcgui.ListItem(label="إعدادات الإضافة")
    apply_default_art(ctx, li_settings)
    xbmcplugin.addDirectoryItem(
        ctx.handle, ctx.build_url({"action": "settings"}), li_settings, isFolder=False
    )

    xbmcplugin.endOfDirectory(ctx.handle, cacheToDisc=False)


def list_source(ctx, source_ref):
    src = ctx.resolve_source(source_ref)
    if not src:
        xbmcgui.Dialog().notification(
            ctx.addon_name, "المصدر غير مفعّل أو غير موجود", xbmcgui.NOTIFICATION_WARNING, 3000
        )
        xbmcplugin.endOfDirectory(ctx.handle, succeeded=True, cacheToDisc=False)
        return

    manifest = get_manifest(ctx, src)
    if not manifest:
        xbmcgui.Dialog().notification(
            ctx.addon_name, f"تعذر الاتصال بـ {src['name']}", xbmcgui.NOTIFICATION_ERROR, 3500
        )
        xbmcplugin.endOfDirectory(ctx.handle, succeeded=True, cacheToDisc=False)
        return

    catalogs = manifest.get("catalogs") or []
    has_search = False
    type_labels = {"movie": "أفلام", "series": "مسلسلات"}

    for cat in catalogs:
        if catalog_supports_extra(cat, "search"):
            has_search = True
        if catalog_requires_search(cat):
            continue

        cat_type = cat.get("type", "movie")
        cat_id = cat.get("id", "")
        cat_name = cat.get("name") or cat_id
        suffix = type_labels.get(cat_type, cat_type)
        label = f"{cat_name} - {suffix}"

        li = xbmcgui.ListItem(label=label)
        apply_default_art(ctx, li)
        url = ctx.build_url(
            {
                "action": "catalog",
                "source": src["key"],
                "type": cat_type,
                "id": cat_id,
                "skip": "0",
                "can_skip": "1" if catalog_supports_extra(cat, "skip") else "0",
            }
        )
        xbmcplugin.addDirectoryItem(ctx.handle, url, li, isFolder=True)

    if has_search:
        li_search = xbmcgui.ListItem(label=f"[B]بحث في {src['name']}[/B]")
        apply_default_art(ctx, li_search)
        xbmcplugin.addDirectoryItem(
            ctx.handle,
            ctx.build_url({"action": "search_prompt", "source": src["key"]}),
            li_search,
            isFolder=False,
        )

    xbmcplugin.endOfDirectory(ctx.handle, cacheToDisc=False)


def add_meta_items(ctx, entries, default_type, show_source_tag=False):
    for src, item in entries:
        item_id = item.get("id")
        if not item_id:
            continue
        item_type = item.get("type") or default_type
        title = item.get("name") or item.get("title") or "بدون عنوان"
        tag = src["name"] if show_source_tag else ""

        li = xbmcgui.ListItem(label=title)
        if item_type == "series":
            set_listitem_meta(ctx, li, item, "tvshow", source_tag=tag)
            url = ctx.build_url(
                {
                    "action": "series",
                    "source": src["key"],
                    "type": item_type,
                    "id": item_id,
                    "title": title,
                }
            )
            xbmcplugin.addDirectoryItem(ctx.handle, url, li, isFolder=True)
        else:
            set_listitem_meta(ctx, li, item, "movie", source_tag=tag)
            li.setProperty("IsPlayable", "true")
            url = ctx.build_url(
                {
                    "action": "play",
                    "source": src["key"],
                    "type": item_type,
                    "id": item_id,
                    "title": title,
                }
            )
            xbmcplugin.addDirectoryItem(ctx.handle, url, li, isFolder=False)


def list_catalog(ctx, source_ref, cat_type, cat_id, skip=0, can_skip=False):
    src = ctx.resolve_source(source_ref)
    if not src:
        xbmcplugin.endOfDirectory(ctx.handle, succeeded=True, cacheToDisc=False)
        return

    q_type = urllib.parse.quote(cat_type, safe="")
    q_id = urllib.parse.quote(cat_id, safe="")
    if skip > 0:
        api_url = f"{src['base_url']}/catalog/{q_type}/{q_id}/skip={skip}.json"
    else:
        api_url = f"{src['base_url']}/catalog/{q_type}/{q_id}.json"

    data = fetch_json(ctx, api_url, ttl=ctx.get_cache_ttl())
    metas = (data if isinstance(data, dict) else {}).get("metas") or []

    xbmcplugin.setContent(ctx.handle, "tvshows" if cat_type == "series" else "movies")
    xbmcplugin.addSortMethod(ctx.handle, xbmcplugin.SORT_METHOD_UNSORTED)

    add_meta_items(ctx, [(src, m) for m in metas], cat_type, show_source_tag=False)

    if ctx.get_bool("show_next_page", False) and can_skip and metas:
        li_next = xbmcgui.ListItem(label="التالي >>")
        next_url = ctx.build_url(
            {
                "action": "catalog",
                "source": src["key"],
                "type": cat_type,
                "id": cat_id,
                "skip": str(skip + len(metas)),
                "can_skip": "1",
            }
        )
        xbmcplugin.addDirectoryItem(ctx.handle, next_url, li_next, isFolder=True)

    xbmcplugin.endOfDirectory(ctx.handle, cacheToDisc=False)


def search_prompt(ctx, source_ref="all", media_type=""):
    label = "ابحث في جميع المصادر"
    if source_ref != "all":
        src = ctx.resolve_source(source_ref)
        if src:
            label = f"ابحث في {src['name']}"

    query = xbmcgui.Dialog().input(label)
    if not query or not query.strip():
        return

    params = {"action": "search", "source": source_ref, "q": query.strip()}
    if media_type:
        params["media_type"] = media_type
    xbmc.executebuiltin(f"Container.Update({ctx.build_url(params)})")


def is_valid_search_query(query):
    if not query:
        return False
    q = query.strip()
    if not q:
        return False
    # تجاهل متغيرات الثيم غير المُترجمة عندما تكون خانة البحث فارغة في الودجت
    if q.startswith(("$INFO[", "$VAR[", "$PARAM[", "$ESCINFO[", "{")):
        return False
    return True


def search_library(ctx, source_ref="all", query="", media_type=""):
    content_kind = "tvshows" if media_type == "series" else "movies"
    xbmcplugin.setContent(ctx.handle, content_kind)
    xbmcplugin.addSortMethod(ctx.handle, xbmcplugin.SORT_METHOD_UNSORTED)

    if not is_valid_search_query(query):
        xbmcplugin.endOfDirectory(ctx.handle, succeeded=True, cacheToDisc=False)
        return

    if source_ref == "all":
        target_sources = ctx.get_sources()
    else:
        resolved = ctx.resolve_source(source_ref)
        target_sources = [resolved] if resolved else []

    if not target_sources:
        xbmcplugin.endOfDirectory(ctx.handle, succeeded=True, cacheToDisc=False)
        return

    q_search = urllib.parse.quote(query.strip(), safe="")
    tasks = []

    for src in target_sources:
        manifest = get_manifest(ctx, src)
        for cat in (manifest or {}).get("catalogs") or []:
            if not catalog_supports_extra(cat, "search"):
                continue
            cat_type = cat.get("type", "movie")
            if media_type and cat_type in ("movie", "series") and cat_type != media_type:
                continue
            q_type = urllib.parse.quote(cat_type, safe="")
            q_id = urllib.parse.quote(cat.get("id", ""), safe="")
            api_url = f"{src['base_url']}/catalog/{q_type}/{q_id}/search={q_search}.json"
            tasks.append((src, cat_type, api_url))

    def _run_task(task):
        src, cat_type, api_url = task
        data = fetch_json(ctx, api_url, ttl=300, timeout=12)
        metas = (data if isinstance(data, dict) else {}).get("metas") or []
        return src, cat_type, metas

    results = []
    seen = set()

    if tasks:
        with ThreadPoolExecutor(max_workers=min(6, len(tasks))) as pool:
            futures = [pool.submit(_run_task, t) for t in tasks]
            for fut in futures:
                try:
                    src, cat_type, metas = fut.result()
                except Exception as exc:
                    ctx.log(f"Search worker error: {exc}", xbmc.LOGWARNING)
                    continue
                for item in metas:
                    item_type = item.get("type") or cat_type
                    if media_type and item_type != media_type:
                        continue
                    dedup_key = (src["key"], item_type, item.get("id"))
                    if dedup_key in seen:
                        continue
                    seen.add(dedup_key)
                    if not item.get("type"):
                        item["type"] = item_type
                    results.append((src, item))

    show_tag = (source_ref == "all") and ctx.get_bool("tag_source_in_search", True)
    add_meta_items(ctx, results, media_type or "movie", show_source_tag=show_tag)
    xbmcplugin.endOfDirectory(ctx.handle, succeeded=True, cacheToDisc=False)


def render_episodes(ctx, src, meta, episodes, season_num):
    show_title = meta.get("name") or ""
    show_poster = meta.get("poster") or ""
    show_fanart = meta.get("background") or show_poster
    show_logo = meta.get("logo") or ""
    meta_type = meta.get("type") or "series"

    xbmcplugin.setContent(ctx.handle, "episodes")
    xbmcplugin.addSortMethod(ctx.handle, xbmcplugin.SORT_METHOD_UNSORTED)

    def ep_sort_key(v):
        try:
            return int(v.get("episode", 0))
        except (TypeError, ValueError):
            return 0

    for ep in sorted(episodes, key=ep_sort_key):
        ep_id = ep.get("id")
        if not ep_id:
            continue
        try:
            ep_num = int(ep.get("episode", 0))
        except (TypeError, ValueError):
            ep_num = 0

        raw_title = ep.get("title") or ep.get("name") or f"الحلقة {ep_num}"
        label = (
            f"{ep_num}. {raw_title}"
            if ep_num and not str(raw_title).startswith(str(ep_num))
            else raw_title
        )

        ep_item = {
            "name": raw_title,
            "poster": show_poster,
            "thumbnail": ep.get("thumbnail") or show_poster,
            "background": show_fanart,
            "logo": show_logo,
            "overview": ep.get("overview") or meta.get("description") or "",
            "released": ep.get("released") or meta.get("releaseInfo"),
            "genres": meta.get("genres"),
            "imdbRating": meta.get("imdbRating"),
        }

        li = xbmcgui.ListItem(label=label)
        set_listitem_meta(
            ctx,
            li,
            ep_item,
            "episode",
            show_title=show_title,
            season=season_num,
            episode=ep_num,
        )
        li.setProperty("IsPlayable", "true")
        url = ctx.build_url(
            {
                "action": "play",
                "source": src["key"],
                "type": meta_type,
                "id": ep_id,
                "title": label,
            }
        )
        xbmcplugin.addDirectoryItem(ctx.handle, url, li, isFolder=False)

    xbmcplugin.endOfDirectory(ctx.handle, cacheToDisc=False)


def list_series(ctx, source_ref, content_type, item_id, selected_season=None):
    src = ctx.resolve_source(source_ref)
    if not src:
        xbmcplugin.endOfDirectory(ctx.handle, succeeded=True, cacheToDisc=False)
        return

    q_type = urllib.parse.quote(content_type, safe="")
    q_id = urllib.parse.quote(item_id, safe="")
    data = fetch_json(ctx, f"{src['base_url']}/meta/{q_type}/{q_id}.json", ttl=3600, timeout=20)
    meta = (data if isinstance(data, dict) else {}).get("meta") or {}
    videos = meta.get("videos") or []

    if not videos:
        title = meta.get("name") or "تشغيل"
        li = xbmcgui.ListItem(label=title)
        set_listitem_meta(ctx, li, meta, "movie")
        li.setProperty("IsPlayable", "true")
        url = ctx.build_url(
            {
                "action": "play",
                "source": src["key"],
                "type": content_type,
                "id": item_id,
                "title": title,
            }
        )
        xbmcplugin.addDirectoryItem(ctx.handle, url, li, isFolder=False)
        xbmcplugin.endOfDirectory(ctx.handle, cacheToDisc=False)
        return

    seasons = {}
    for v in videos:
        try:
            s_num = int(v.get("season", 1))
        except (TypeError, ValueError):
            s_num = 1
        seasons.setdefault(s_num, []).append(v)

    if selected_season is not None:
        s_key = int(selected_season)
        render_episodes(ctx, src, meta, seasons.get(s_key, []), s_key)
        return

    if len(seasons) == 1 and ctx.get_bool("skip_single_season", True):
        only_season = next(iter(seasons.keys()))
        render_episodes(ctx, src, meta, seasons[only_season], only_season)
        return

    xbmcplugin.setContent(ctx.handle, "seasons")
    xbmcplugin.addSortMethod(ctx.handle, xbmcplugin.SORT_METHOD_UNSORTED)

    for s_num in sorted(seasons.keys()):
        label = "حلقات خاصة" if s_num == 0 else f"الموسم {s_num}"
        li = xbmcgui.ListItem(label=label)
        set_listitem_meta(
            ctx,
            li,
            meta,
            "season",
            show_title=meta.get("name") or "",
            season=s_num,
        )
        url = ctx.build_url(
            {
                "action": "episodes",
                "source": src["key"],
                "type": content_type,
                "id": item_id,
                "season": str(s_num),
            }
        )
        xbmcplugin.addDirectoryItem(ctx.handle, url, li, isFolder=True)

    xbmcplugin.endOfDirectory(ctx.handle, cacheToDisc=False)


def build_kodi_stream_url(stream):
    url = (stream.get("url") or stream.get("externalUrl") or "").strip()
    if not url or not url.startswith(("http://", "https://")):
        return None
    hints = stream.get("behaviorHints") or {}
    req_headers = (hints.get("proxyHeaders") or {}).get("request") or {}
    if isinstance(req_headers, dict) and req_headers:
        header_str = "&".join(
            f"{urllib.parse.quote(str(k))}={urllib.parse.quote(str(v))}"
            for k, v in req_headers.items()
        )
        sep = "&" if "|" in url else "|"
        url = f"{url}{sep}{header_str}"
    return url


def play_stream(ctx, source_ref, content_type, item_id):
    src = ctx.resolve_source(source_ref)
    if not src:
        xbmcgui.Dialog().notification(
            ctx.addon_name, "تعذر تحديد مصدر التشغيل", xbmcgui.NOTIFICATION_ERROR, 3000
        )
        xbmcplugin.setResolvedUrl(ctx.handle, False, xbmcgui.ListItem())
        return

    q_type = urllib.parse.quote(content_type, safe="")
    q_id = urllib.parse.quote(item_id, safe="")
    api_url = f"{src['base_url']}/stream/{q_type}/{q_id}.json"

    data = fetch_json(ctx, api_url, ttl=0, timeout=20)
    raw_streams = (data if isinstance(data, dict) else {}).get("streams") or []
    playable = [s for s in raw_streams if build_kodi_stream_url(s)]

    if not playable:
        ctx.log(
            f"No direct HTTP stream for [{src['name']}] {content_type}/{item_id} "
            f"(raw_count={len(raw_streams)}, keys={[list(s.keys()) for s in raw_streams[:3]]})",
            xbmc.LOGWARNING,
        )
        xbmcgui.Dialog().notification(
            ctx.addon_name,
            "لا توجد روابط تشغيل مباشرة متاحة لهذا العمل",
            xbmcgui.NOTIFICATION_WARNING,
            3500,
        )
        xbmcplugin.setResolvedUrl(ctx.handle, False, xbmcgui.ListItem())
        return

    if len(playable) == 1 and ctx.get_bool("autoplay_single", True):
        chosen = playable[0]
    else:
        labels = []
        for idx, st in enumerate(playable, start=1):
            parts = [
                (st.get("name") or "").strip(),
                (st.get("title") or st.get("description") or "").strip(),
            ]
            text = " | ".join(p.replace("\n", " - ") for p in parts if p)
            labels.append(text or f"مصدر {idx}")

        selected = xbmcgui.Dialog().select(f"اختر الجودة ({src['name']})", labels)
        if selected < 0:
            xbmcplugin.setResolvedUrl(ctx.handle, False, xbmcgui.ListItem())
            return
        chosen = playable[selected]

    final_url = build_kodi_stream_url(chosen)
    if not final_url:
        xbmcplugin.setResolvedUrl(ctx.handle, False, xbmcgui.ListItem())
        return

    play_item = xbmcgui.ListItem(path=final_url)
    subs = [
        sub.get("url")
        for sub in (chosen.get("subtitles") or [])
        if isinstance(sub, dict) and sub.get("url")
    ]
    if subs:
        play_item.setSubtitles(subs)

    xbmcplugin.setResolvedUrl(ctx.handle, True, play_item)


def router():
    ctx = Ctx()
    params = dict(urllib.parse.parse_qsl(sys.argv[2].lstrip("?")))
    action = params.get("action")

    if not action:
        list_root(ctx)
    elif action == "source":
        list_source(ctx, params.get("source", ""))
    elif action == "catalog":
        list_catalog(
            ctx,
            params.get("source", ""),
            params.get("type", "movie"),
            params.get("id", ""),
            skip=int(params.get("skip", "0")),
            can_skip=params.get("can_skip") == "1",
        )
    elif action == "series":
        list_series(
            ctx,
            params.get("source", ""),
            params.get("type", "series"),
            params.get("id", ""),
        )
    elif action == "episodes":
        list_series(
            ctx,
            params.get("source", ""),
            params.get("type", "series"),
            params.get("id", ""),
            selected_season=params.get("season"),
        )
    elif action == "play":
        play_stream(
            ctx,
            params.get("source", ""),
            params.get("type", "movie"),
            params.get("id", ""),
        )
    elif action == "search_prompt":
        search_prompt(
            ctx,
            source_ref=params.get("source", "all"),
            media_type=params.get("media_type", ""),
        )
    elif action == "search":
        search_library(
            ctx,
            source_ref=params.get("source", "all"),
            query=params.get("q") or params.get("query") or "",
            media_type=params.get("media_type", ""),
        )
    elif action == "clear_cache":
        clear_cache(ctx)
    elif action == "settings":
        ctx.addon.openSettings()


if __name__ == "__main__":
    router()