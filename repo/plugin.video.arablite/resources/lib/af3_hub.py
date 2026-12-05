import json
import os
import shutil
import time
import uuid

import xbmc
import xbmcgui
import xbmcplugin
import xbmcvfs

AF3_SKIN_ID = "skin.arctic.fuse.3"
SKINVARS_ID = "script.skinvariables"
HUBS_FILENAME = "skinvariables-shortcut-hubs.json"
ARABLITE_PREFIX = "plugin://plugin.video.arablite/"

CATALOG_AR_LABELS = {
    "latest_arabic_movies": "أحدث الأفلام العربية",
    "latest arabic movies": "أحدث الأفلام العربية",
    "latest_arabic_series": "أحدث المسلسلات العربية",
    "latest arabic series": "أحدث المسلسلات العربية",
    "egyptian_movies": "أفلام مصرية",
    "egyptian movies": "أفلام مصرية",
    "egyptian_series": "مسلسلات مصرية",
    "egyptian series": "مسلسلات مصرية",
    "gulf_movies": "أفلام خليجية",
    "gulf movies": "أفلام خليجية",
    "gulf_series": "مسلسلات خليجية",
    "gulf series": "مسلسلات خليجية",
    "syrian_series": "مسلسلات سورية وشامية",
    "levant_series": "مسلسلات شامية",
    "arabic_movies": "أفلام عربية",
    "arabic movies": "أفلام عربية",
    "arabic_series": "مسلسلات عربية",
    "arabic series": "مسلسلات عربية",
    "turkish_movies": "أحدث الأفلام التركية",
    "turkish movies": "أحدث الأفلام التركية",
    "turkish_series": "مسلسلات تركية",
    "turkish series": "مسلسلات تركية",
    "ramadan_series": "مسلسلات رمضان",
    "ramadan": "مسلسلات رمضان",
    "classic_arabic_movies": "أفلام عربية كلاسيكية",
    "arabic_plays": "مسرحيات عربية",
    "plays": "مسرحيات",
    "dubbed_movies": "أفلام مدبلجة",
    "dubbed_series": "مسلسلات مدبلجة",
    "anime": "أنمي",
}

ICON_CHOICES = [
    ("أيقونة حرف A (متناسقة مع شريط AF3)", "special://skin/extras/icons/a.png"),
    ("أيقونة ArabLite", "special://home/addons/plugin.video.arablite/resources/icon.png"),
    ("أيقونة أفلام (AF3)", "special://skin/extras/icons/film.png"),
    ("أيقونة مسلسلات (AF3)", "special://skin/extras/icons/tv.png"),
    ("أيقونة نجوم/أشكال (AF3)", "special://skin/extras/icons/shapes.png"),
]

STYLE_CHOICES = [
    ("Poster — بوستر طولي للكل (الأفضل للبوسترات العربية)", "poster_all"),
    ("مختلط — Poster للأفلام + Card للمسلسلات", "mixed_poster_card"),
    ("Card — بطاقات للكل", "card_all"),
    ("Landscape — عرضي للكل", "landscape_all"),
    ("Square — مربع للكل", "square_all"),
]


def _make_guid():
    return f"guid-{uuid.uuid4().hex[:8]}"


def _read_json(path):
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=True)


def _state_path(ctx):
    return os.path.join(ctx.profile_dir, "af3_hub_state.json")


def _backup_root(ctx):
    bdir = os.path.join(ctx.profile_dir, "af3_backups")
    os.makedirs(bdir, exist_ok=True)
    return bdir


def _load_state(ctx):
    data = _read_json(_state_path(ctx))
    return data if isinstance(data, dict) else {"managed_hubs": {}}


def _save_state(ctx, state):
    _write_json(_state_path(ctx), state)


def _find_skin_defaults_hubs():
    candidates = [
        xbmcvfs.translatePath(f"special://home/addons/{AF3_SKIN_ID}/shortcuts/{HUBS_FILENAME}"),
        xbmcvfs.translatePath(f"special://xbmc/addons/{AF3_SKIN_ID}/shortcuts/{HUBS_FILENAME}"),
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return ""


def _find_shortcuts_dir():
    base = xbmcvfs.translatePath(f"special://profile/addon_data/{SKINVARS_ID}")
    candidates = [
        os.path.join(base, "nodes", AF3_SKIN_ID),
        os.path.join(base, AF3_SKIN_ID),
    ]

    for path in candidates:
        if os.path.exists(os.path.join(path, HUBS_FILENAME)):
            return path
    for path in candidates:
        if os.path.isdir(path):
            for fname in os.listdir(path):
                if fname.startswith("skinvariables-shortcut-") and fname.endswith(".json"):
                    return path

    if os.path.isdir(base):
        for root, _, files in os.walk(base):
            if HUBS_FILENAME in files and AF3_SKIN_ID in root:
                return root

    os.makedirs(candidates[0], exist_ok=True)
    return candidates[0]


def _load_hubs(shortcuts_dir):
    user_path = os.path.join(shortcuts_dir, HUBS_FILENAME)
    hubs = _read_json(user_path)
    if isinstance(hubs, list) and hubs:
        return hubs, user_path

    default_path = _find_skin_defaults_hubs()
    defaults = _read_json(default_path)
    if isinstance(defaults, list) and defaults:
        for h in defaults:
            if isinstance(h, dict) and not h.get("guid"):
                h["guid"] = _make_guid()
        return defaults, user_path

    return None, user_path


def _widgets_path(shortcuts_dir, window_id):
    return os.path.join(shortcuts_dir, f"skinvariables-shortcut-{window_id}widgets.json")


def _is_disabled(hub):
    return str(hub.get("disabled", "")).strip().lower() == "true"


def _widgets_info(shortcuts_dir, window_id):
    items = _read_json(_widgets_path(shortcuts_dir, window_id))
    if not isinstance(items, list):
        return [], 0, 0
    arablite_count = sum(
        1
        for it in items
        if isinstance(it, dict) and str(it.get("path", "")).startswith(ARABLITE_PREFIX)
    )
    return items, len(items), arablite_count


def _backup_files(ctx, shortcuts_dir, file_paths):
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dest_dir = os.path.join(_backup_root(ctx), stamp)
    os.makedirs(dest_dir, exist_ok=True)
    meta = {"shortcuts_dir": shortcuts_dir, "files": [], "timestamp": stamp}

    for fpath in file_paths:
        if fpath and os.path.exists(fpath):
            fname = os.path.basename(fpath)
            shutil.copy2(fpath, os.path.join(dest_dir, fname))
            meta["files"].append(fname)

    _write_json(os.path.join(dest_dir, "_meta.json"), meta)
    _write_json(os.path.join(_backup_root(ctx), "latest.json"), {"backup_dir": dest_dir, **meta})

    try:
        dirs = sorted(
            [
                d
                for d in os.listdir(_backup_root(ctx))
                if os.path.isdir(os.path.join(_backup_root(ctx), d))
            ],
            reverse=True,
        )
        for old in dirs[5:]:
            shutil.rmtree(os.path.join(_backup_root(ctx), old), ignore_errors=True)
    except Exception:
        pass


def _rebuild_af3(ctx, message):
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    xbmc.executebuiltin(f"Skin.SetString(Shortcuts.RebuildDateTime,{now_str})")
    xbmc.executebuiltin(f"RunScript({SKINVARS_ID},action=buildtemplate,force=True)")
    xbmcgui.Dialog().notification(
        ctx.addon_name, message, xbmcgui.NOTIFICATION_INFO, 4500
    )


def _check_environment(ctx):
    if not xbmc.getCondVisibility(f"System.HasAddon({AF3_SKIN_ID})"):
        xbmcgui.Dialog().ok(
            ctx.addon_name,
            "ثيم Arctic Fuse 3 غير مثبّت على هذا الجهاز.",
        )
        return False

    if not xbmc.getCondVisibility(f"System.HasAddon({SKINVARS_ID})"):
        xbmcgui.Dialog().ok(
            ctx.addon_name,
            "إضافة script.skinvariables المطلوبة لبناء قوالب Arctic Fuse 3 غير مثبّتة.",
        )
        return False

    current_skin = xbmc.getSkinDir()
    if current_skin != AF3_SKIN_ID:
        proceed = xbmcgui.Dialog().yesno(
            ctx.addon_name,
            f"الثيم النشط حالياً هو ({current_skin}) وليس Arctic Fuse 3.\n"
            "هل تريد المتابعة وتعديل ملفات Arctic Fuse 3 على أي حال؟",
        )
        if not proceed:
            return False

    return True


def _friendly_catalog_label(cat_id, cat_name):
    for candidate in (cat_id, cat_name):
        key = str(candidate or "").strip().lower()
        if key in CATALOG_AR_LABELS:
            return CATALOG_AR_LABELS[key]
    return str(cat_name or cat_id or "قسم").strip()


def _detect_arablite_windows(ctx, shortcuts_dir, hubs):
    state = _load_state(ctx)
    managed = set(state.get("managed_hubs", {}).keys())
    detected = set()

    for hub in hubs:
        win = str(hub.get("window", ""))
        if not win:
            continue
        _, _, arab_cnt = _widgets_info(shortcuts_dir, win)
        if win in managed or arab_cnt > 0:
            detected.add(win)
    return detected


def list_af3_menu(ctx, apply_default_art):
    items = [
        (
            "[B]إضافة / تعديل Hub في Arctic Fuse 3[/B]",
            "af3_add_hub",
        ),
        (
            "[B]إزالة Hub الخاص بـ ArabLite من Arctic Fuse 3[/B]",
            "af3_remove_hub",
        ),
        (
            "استعادة آخر نسخة احتياطية لإعدادات Hub",
            "af3_restore_backup",
        ),
    ]

    for label, action in items:
        li = xbmcgui.ListItem(label=label)
        apply_default_art(ctx, li)
        xbmcplugin.addDirectoryItem(
            ctx.handle, ctx.build_url({"action": action}), li, isFolder=False
        )

    xbmcplugin.endOfDirectory(ctx.handle, cacheToDisc=False)


def add_or_update_hub(ctx, load_all_catalogs):
    if not _check_environment(ctx):
        return

    sources = ctx.get_sources()
    if not sources:
        xbmcgui.Dialog().ok(
            ctx.addon_name,
            "يرجى إضافة رابط manifest.json واحد على الأقل في إعدادات الإضافة أولاً.",
        )
        ctx.addon.openSettings()
        return

    shortcuts_dir = _find_shortcuts_dir()
    hubs, hubs_path = _load_hubs(shortcuts_dir)
    if not hubs:
        xbmcgui.Dialog().ok(
            ctx.addon_name,
            "تعذر العثور على ملف Hubs الخاص بثيم Arctic Fuse 3.",
        )
        return

    arablite_wins = _detect_arablite_windows(ctx, shortcuts_dir, hubs)

    slot_entries = []
    for idx, hub in enumerate(hubs):
        win = str(hub.get("window", ""))
        slot = str(hub.get("slot", ""))
        raw_label = str(hub.get("label", ""))
        if raw_label.startswith("$LOCALIZE"):
            raw_label = f"خانة {slot or win}"
        disabled = _is_disabled(hub)
        _, total_w, arab_w = _widgets_info(shortcuts_dir, win)

        if win in arablite_wins:
            priority = 0
            status = f"[COLOR FFE6B84C]حالي — ArabLite ({arab_w} ودجت)[/COLOR]"
        elif disabled:
            priority = 1
            status = "[COLOR FF7ED957]متاح (معطّل)[/COLOR]"
        elif total_w == 0 and win not in ("1101", "1102", "1108"):
            priority = 2
            status = "متاح (فارغ)"
        else:
            priority = 3
            status = f"[COLOR FFFF7B7B]مستخدم حالياً ({total_w} ودجت)[/COLOR]"

        slot_entries.append((priority, idx, win, raw_label, disabled, total_w, arab_w, status))

    slot_entries.sort(key=lambda x: (x[0], x[1]))
    slot_labels = [f"{e[3]} (Hub {e[2]}) — {e[7]}" for e in slot_entries]
    chosen_slot_idx = xbmcgui.Dialog().select("1/4 اختر خانة الـ Hub في AF3", slot_labels)
    if chosen_slot_idx < 0:
        return

    chosen_entry = slot_entries[chosen_slot_idx]
    _, hub_idx, win_id, current_label, was_disabled, total_w, _, _ = chosen_entry

    if chosen_entry[0] == 3:
        confirm_overwrite = xbmcgui.Dialog().yesno(
            ctx.addon_name,
            f"الخانة ({current_label} - Hub {win_id}) مستخدمة حالياً وتحتوي على {total_w} ودجت.\n"
            "هل تريد استبدالها بـ Hub خاص بـ ArabLite؟ (سيتم حفظ نسخة احتياطية تلقائياً)",
        )
        if not confirm_overwrite:
            return

    default_name = current_label if win_id in arablite_wins else "المحتوى العربي"
    hub_name = xbmcgui.Dialog().input("2/4 اكتب اسم الـ Hub", default_name)
    if not hub_name or not hub_name.strip():
        return
    hub_name = hub_name.strip()

    icon_choice = xbmcgui.Dialog().select(
        "اختر أيقونة الـ Hub في القائمة الجانبية",
        [item[0] for item in ICON_CHOICES],
    )
    if icon_choice < 0:
        return
    hub_icon = ICON_CHOICES[icon_choice][1]

    progress = xbmcgui.DialogProgress()
    progress.create(ctx.addon_name, "جاري جلب أقسام المصادر المفعّلة...")
    catalog_entries = load_all_catalogs(ctx)
    progress.close()

    if not catalog_entries:
        xbmcgui.Dialog().ok(
            ctx.addon_name,
            "تعذر جلب أي أقسام من المصادر المفعّلة. تأكد من صحة روابط manifest.json والاتصال بالإنترنت.",
        )
        return

    existing_widgets, _, _ = _widgets_info(shortcuts_dir, win_id)
    existing_by_path = {
        str(w.get("path", "")): w for w in existing_widgets if isinstance(w, dict)
    }

    type_ar = {"movie": "أفلام", "series": "مسلسلات"}
    multi_labels = []
    preselect = []

    for i, entry in enumerate(catalog_entries):
        src = entry["source"]
        cat_type = entry["type"]
        cat_id = entry["id"]
        cat_name = entry["name"]
        ar_name = _friendly_catalog_label(cat_id, cat_name)
        suffix = type_ar.get(cat_type, cat_type)

        if ar_name != cat_name:
            display = f"[{src['name']}] {ar_name} ({cat_name}) — {suffix}"
        else:
            display = f"[{src['name']}] {ar_name} — {suffix}"

        multi_labels.append(display)
        if entry["plugin_url"] in existing_by_path:
            preselect.append(i)

    selected_indices = xbmcgui.Dialog().multiselect(
        "3/4 اختر الأقسام التي تريد إظهارها كودجت داخل الـ Hub",
        multi_labels,
        preselect=preselect,
    )
    if selected_indices is None:
        return
    if not selected_indices:
        xbmcgui.Dialog().notification(
            ctx.addon_name, "يجب اختيار قسم واحد على الأقل", xbmcgui.NOTIFICATION_WARNING, 3000
        )
        return

    style_idx = xbmcgui.Dialog().select(
        "4/4 اختر نمط عرض الودجت في الـ Hub",
        [s[0] for s in STYLE_CHOICES],
    )
    if style_idx < 0:
        return
    style_mode = STYLE_CHOICES[style_idx][1]

    widget_icon = "special://home/addons/plugin.video.arablite/resources/icon.png"
    new_widgets = []
    used_labels = set()

    for idx in selected_indices:
        entry = catalog_entries[idx]
        path = entry["plugin_url"]
        cat_type = entry["type"]
        old_w = existing_by_path.get(path)

        if old_w and old_w.get("label"):
            w_label = old_w["label"]
        else:
            w_label = _friendly_catalog_label(entry["id"], entry["name"])
            if w_label in used_labels:
                w_label = f"{w_label} ({entry['source']['name']})"
        used_labels.add(w_label)

        if style_mode == "poster_all":
            w_style = "Poster"
        elif style_mode == "mixed_poster_card":
            w_style = "Card" if cat_type == "series" else "Poster"
        elif style_mode == "card_all":
            w_style = "Card"
        elif style_mode == "landscape_all":
            w_style = "Landscape"
        else:
            w_style = "Square"

        new_widgets.append(
            {
                "label": w_label,
                "path": path,
                "icon": widget_icon,
                "target": "videos",
                "guid": (old_w or {}).get("guid") or _make_guid(),
                "widget_style": w_style,
            }
        )

    w_path = _widgets_path(shortcuts_dir, win_id)
    _backup_files(ctx, shortcuts_dir, [hubs_path, w_path])

    state = _load_state(ctx)
    managed = state.setdefault("managed_hubs", {})
    if win_id not in managed:
        managed[win_id] = {
            "original_hub": dict(hubs[hub_idx]),
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    hub_obj = hubs[hub_idx]
    hub_obj["label"] = hub_name
    hub_obj["icon"] = hub_icon
    hub_obj["path"] = ""
    hub_obj["target"] = ""
    hub_obj["disabled"] = ""
    if not hub_obj.get("guid"):
        hub_obj["guid"] = _make_guid()

    if was_disabled:
        moved = hubs.pop(hub_idx)
        insert_pos = len(hubs)
        for pos, h in enumerate(hubs):
            if str(h.get("window", "")) == "1108" or _is_disabled(h):
                insert_pos = pos
                break
        hubs.insert(insert_pos, moved)

    _write_json(hubs_path, hubs)
    _write_json(w_path, new_widgets)
    _save_state(ctx, state)

    _rebuild_af3(
        ctx,
        f"تم إعداد Hub ({hub_name}) بـ {len(new_widgets)} ودجت — جاري تحديث واجهة AF3",
    )


def remove_hub(ctx):
    if not _check_environment(ctx):
        return

    shortcuts_dir = _find_shortcuts_dir()
    hubs, hubs_path = _load_hubs(shortcuts_dir)
    if not hubs:
        xbmcgui.Dialog().ok(ctx.addon_name, "لم يتم العثور على ملف Hubs الخاص بثيم Arctic Fuse 3.")
        return

    arablite_wins = _detect_arablite_windows(ctx, shortcuts_dir, hubs)
    candidates = []
    for idx, hub in enumerate(hubs):
        win = str(hub.get("window", ""))
        if win in arablite_wins:
            items, total_w, arab_w = _widgets_info(shortcuts_dir, win)
            if not _is_disabled(hub) or arab_w > 0:
                candidates.append((idx, hub, win, items, total_w, arab_w))

    if not candidates:
        xbmcgui.Dialog().notification(
            ctx.addon_name,
            "لا يوجد Hub مرتبط بإضافة ArabLite حالياً",
            xbmcgui.NOTIFICATION_INFO,
            3500,
        )
        return

    if len(candidates) == 1:
        selected = candidates[0]
    else:
        labels = [
            f"{c[1].get('label', c[2])} (Hub {c[2]}) — {c[5]} ودجت من ArabLite"
            for c in candidates
        ]
        pick = xbmcgui.Dialog().select("اختر الـ Hub المراد إزالته", labels)
        if pick < 0:
            return
        selected = candidates[pick]

    _, hub, win_id, existing_items, total_w, arab_w = selected
    hub_label = hub.get("label") or f"Hub {win_id}"
    w_path = _widgets_path(shortcuts_dir, win_id)

    has_other_widgets = total_w > arab_w
    remove_whole_hub = True

    if has_other_widgets:
        mode = xbmcgui.Dialog().select(
            f"الـ Hub ({hub_label}) يحتوي أيضاً على ودجت لإضافات أخرى:",
            [
                "إزالة ودجت ArabLite فقط والإبقاء على الـ Hub",
                "إزالة الـ Hub بالكامل وتعطيله",
            ],
        )
        if mode < 0:
            return
        remove_whole_hub = mode == 1
    else:
        confirmed = xbmcgui.Dialog().yesno(
            ctx.addon_name,
            f"هل تريد إزالة الـ Hub ({hub_label} - Hub {win_id}) وتعطيله من ثيم Arctic Fuse 3؟",
        )
        if not confirmed:
            return

    _backup_files(ctx, shortcuts_dir, [hubs_path, w_path])

    state = _load_state(ctx)
    managed = state.get("managed_hubs", {})

    if not remove_whole_hub:
        kept = [
            it
            for it in existing_items
            if not (isinstance(it, dict) and str(it.get("path", "")).startswith(ARABLITE_PREFIX))
        ]
        _write_json(w_path, kept)
        managed.pop(win_id, None)
        _save_state(ctx, state)
        _rebuild_af3(ctx, f"تمت إزالة ودجت ArabLite من ({hub_label}) — جاري تحديث AF3")
        return

    defaults = _read_json(_find_skin_defaults_hubs()) or []
    default_match = next(
        (d for d in defaults if isinstance(d, dict) and str(d.get("window", "")) == win_id),
        None,
    )
    saved_orig = (managed.get(win_id) or {}).get("original_hub")

    if default_match:
        hub["label"] = default_match.get("label", "$LOCALIZE[636]")
        hub["icon"] = default_match.get("icon", "special://skin/extras/icons/shapes.png")
    elif isinstance(saved_orig, dict):
        hub["label"] = saved_orig.get("label", "$LOCALIZE[636]")
        hub["icon"] = saved_orig.get("icon", "special://skin/extras/icons/shapes.png")
    else:
        hub["label"] = "$LOCALIZE[636]"
        hub["icon"] = "special://skin/extras/icons/shapes.png"

    hub["path"] = ""
    hub["target"] = ""
    hub["disabled"] = "True"

    _write_json(hubs_path, hubs)
    _write_json(w_path, [])

    managed.pop(win_id, None)
    _save_state(ctx, state)

    _rebuild_af3(ctx, f"تمت إزالة Hub ({hub_label}) بنجاح — جاري تحديث واجهة AF3")


def restore_last_backup(ctx):
    if not _check_environment(ctx):
        return

    latest = _read_json(os.path.join(_backup_root(ctx), "latest.json"))
    if not isinstance(latest, dict):
        xbmcgui.Dialog().notification(
            ctx.addon_name, "لا توجد نسخة احتياطية محفوظة بعد", xbmcgui.NOTIFICATION_INFO, 3000
        )
        return

    backup_dir = latest.get("backup_dir") or ""
    shortcuts_dir = latest.get("shortcuts_dir") or _find_shortcuts_dir()
    files = latest.get("files") or []
    stamp = latest.get("timestamp") or ""

    if not backup_dir or not os.path.isdir(backup_dir) or not files:
        xbmcgui.Dialog().notification(
            ctx.addon_name, "تعذر العثور على ملفات النسخة الاحتياطية", xbmcgui.NOTIFICATION_WARNING, 3000
        )
        return

    confirmed = xbmcgui.Dialog().yesno(
        ctx.addon_name,
        f"هل تريد استعادة آخر نسخة احتياطية ({stamp}) لإعدادات Hub في Arctic Fuse 3؟",
    )
    if not confirmed:
        return

    os.makedirs(shortcuts_dir, exist_ok=True)
    for fname in files:
        src = os.path.join(backup_dir, fname)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(shortcuts_dir, fname))

    _rebuild_af3(ctx, "تمت استعادة النسخة الاحتياطية — جاري تحديث واجهة AF3")
