import json
import os
import shutil

import xbmc
import xbmcgui
import xbmcvfs

TMDBH_ID = "plugin.video.themoviedb.helper"
PLAYER_FILENAME = "arablite.player.json"
PLAYER_VERSION = "2.2.0"


def _state_path(ctx):
    return os.path.join(ctx.profile_dir, "tmdb_player_state.json")


def _load_state(ctx):
    path = _state_path(ctx)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(ctx, state):
    try:
        with open(_state_path(ctx), "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def _players_dir():
    return xbmcvfs.translatePath(f"special://profile/addon_data/{TMDBH_ID}/players")


def _target_player_path():
    return os.path.join(_players_dir(), PLAYER_FILENAME)


def _bundled_player_path(ctx):
    return os.path.join(ctx.addon_path, "resources", PLAYER_FILENAME)


def is_tmdbh_installed():
    return bool(xbmc.getCondVisibility(f"System.HasAddon({TMDBH_ID})"))


def is_player_installed():
    return os.path.exists(_target_player_path())


def ensure_player_auto(ctx):
    """تثبيت أو تحديث ملف المشغّل تلقائياً عند وجود TMDb Helper ما لم يُزله المستخدم يدوياً."""
    if not is_tmdbh_installed():
        return
    state = _load_state(ctx)
    if state.get("disabled_by_user"):
        return

    src = _bundled_player_path(ctx)
    dst = _target_player_path()
    if not os.path.exists(src):
        return

    if os.path.exists(dst) and state.get("installed_version") == PLAYER_VERSION:
        return

    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        state["installed_version"] = PLAYER_VERSION
        state["disabled_by_user"] = False
        _save_state(ctx, state)
        ctx.log(f"Installed TMDb Helper player: {dst}")
        xbmcgui.Dialog().notification(
            ctx.addon_name,
            "تم ربط ArabLite بمشغّل TMDb Helper تلقائياً",
            xbmcgui.NOTIFICATION_INFO,
            3500,
        )
    except Exception as exc:
        ctx.log(f"Failed to auto-install TMDb Helper player: {exc}", xbmc.LOGWARNING)


def manage_player(ctx):
    if not is_tmdbh_installed():
        xbmcgui.Dialog().ok(
            ctx.addon_name,
            "إضافة TMDb Helper غير مثبّتة على هذا الجهاز.",
        )
        return

    installed = is_player_installed()
    status = "مثبّت ومفعّل" if installed else "غير مثبّت"
    options = [
        "تثبيت / تحديث مشغّل ArabLite في TMDb Helper",
        "إزالة مشغّل ArabLite من TMDb Helper",
    ]
    choice = xbmcgui.Dialog().select(f"مشغّل TMDb Helper (الحالة: {status})", options)
    if choice < 0:
        return

    src = _bundled_player_path(ctx)
    dst = _target_player_path()
    state = _load_state(ctx)

    if choice == 0:
        if not os.path.exists(src):
            xbmcgui.Dialog().ok(ctx.addon_name, "تعذر العثور على ملف المشغّل داخل الإضافة.")
            return
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
            state["installed_version"] = PLAYER_VERSION
            state["disabled_by_user"] = False
            _save_state(ctx, state)
            xbmcgui.Dialog().notification(
                ctx.addon_name,
                "تم تثبيت مشغّل ArabLite في TMDb Helper بنجاح",
                xbmcgui.NOTIFICATION_INFO,
                4000,
            )
        except Exception as exc:
            ctx.log(f"Install TMDb player error: {exc}", xbmc.LOGERROR)
            xbmcgui.Dialog().ok(ctx.addon_name, f"فشل تثبيت المشغّل:\n{exc}")
    elif choice == 1:
        try:
            if os.path.exists(dst):
                os.remove(dst)
            state["disabled_by_user"] = True
            state.pop("installed_version", None)
            _save_state(ctx, state)
            xbmcgui.Dialog().notification(
                ctx.addon_name,
                "تمت إزالة مشغّل ArabLite من TMDb Helper",
                xbmcgui.NOTIFICATION_INFO,
                3500,
            )
        except Exception as exc:
            ctx.log(f"Remove TMDb player error: {exc}", xbmc.LOGERROR)
            xbmcgui.Dialog().ok(ctx.addon_name, f"فشل إزالة المشغّل:\n{exc}")
