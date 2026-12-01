# -*- coding: utf-8 -*-
"""SQLite storage for Resume/Watched state, Favorite Folders, Metadata Cache, and Remote Sync."""

import json
import os
import sqlite3
import time

import xbmcaddon
import xbmcvfs

ADDON_ID = "plugin.video.localnzb"


def _db_path() -> str:
    profile = xbmcvfs.translatePath(xbmcaddon.Addon(ADDON_ID).getAddonInfo("profile"))
    os.makedirs(profile, exist_ok=True)
    return os.path.join(profile, "localnzb.db")


def _connect():
    conn = sqlite3.connect(_db_path(), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS playback_state (
            path TEXT PRIMARY KEY,
            filename TEXT,
            position REAL DEFAULT 0,
            duration REAL DEFAULT 0,
            watched INTEGER DEFAULT 0,
            updated_at INTEGER DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS favorites (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            path TEXT UNIQUE NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS meta_cache (
            cache_key TEXT PRIMARY KEY,
            data TEXT NOT NULL,
            updated_at INTEGER DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS remote_sync (
            sync_key TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            watched INTEGER DEFAULT 0,
            progress REAL DEFAULT 0,
            updated_at INTEGER DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sync_state (
            state_key TEXT PRIMARY KEY,
            state_val TEXT NOT NULL,
            updated_at INTEGER DEFAULT 0
        )
    """)
    conn.commit()
    return conn


def save_playback(path: str, filename: str, position: float, duration: float, watched: int = 0):
    if not path:
        return
    conn = _connect()
    try:
        conn.execute(
            """INSERT INTO playback_state (path, filename, position, duration, watched, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(path) DO UPDATE SET
                   filename=excluded.filename,
                   position=excluded.position,
                   duration=excluded.duration,
                   watched=excluded.watched,
                   updated_at=excluded.updated_at""",
            (path, filename or "", float(position or 0), float(duration or 0), int(watched), int(time.time()))
        )
        conn.commit()
    finally:
        conn.close()


def get_playback(path: str) -> dict:
    if not path:
        return {}
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM playback_state WHERE path = ?", (path,)).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def get_playback_map(paths: list) -> dict:
    if not paths:
        return {}
    conn = _connect()
    try:
        placeholders = ",".join("?" for _ in paths)
        rows = conn.execute(
            "SELECT * FROM playback_state WHERE path IN ({})".format(placeholders), paths
        ).fetchall()
        return {r["path"]: dict(r) for r in rows}
    finally:
        conn.close()


def set_watched(path: str, watched: bool):
    if not path:
        return
    existing = get_playback(path)
    save_playback(
        path=path,
        filename=existing.get("filename", os.path.basename(path)),
        position=0.0,
        duration=existing.get("duration", 0.0),
        watched=1 if watched else 0,
    )


def clear_resume(path: str):
    if not path:
        return
    existing = get_playback(path)
    if existing:
        save_playback(
            path=path,
            filename=existing.get("filename", ""),
            position=0.0,
            duration=existing.get("duration", 0.0),
            watched=existing.get("watched", 0),
        )


# --- Remote Sync Cache (Trakt / MDBList / WeTrakr) ---

def replace_remote_sync(provider: str, rows: list):
    """rows: list of (sync_key, watched_int, progress_float)"""
    conn = _connect()
    now = int(time.time())
    try:
        conn.execute("DELETE FROM remote_sync WHERE provider = ?", (provider,))
        conn.executemany(
            """INSERT OR REPLACE INTO remote_sync (sync_key, provider, watched, progress, updated_at)
               VALUES (?, ?, ?, ?, ?)""",
            [(k, provider, int(w), float(p), now) for (k, w, p) in rows]
        )
        conn.commit()
    finally:
        conn.close()


def upsert_remote_sync(provider: str, sync_keys: list, watched: int, progress: float):
    if not sync_keys or not provider:
        return
    conn = _connect()
    now = int(time.time())
    try:
        conn.executemany(
            """INSERT OR REPLACE INTO remote_sync (sync_key, provider, watched, progress, updated_at)
               VALUES (?, ?, ?, ?, ?)""",
            [(k, provider, int(watched), float(progress), now) for k in sync_keys]
        )
        conn.commit()
    finally:
        conn.close()


def get_remote_sync_for_keys(provider: str, sync_keys: list) -> dict:
    if not provider or provider == "none" or not sync_keys:
        return {}
    conn = _connect()
    try:
        placeholders = ",".join("?" for _ in sync_keys)
        rows = conn.execute(
            "SELECT * FROM remote_sync WHERE provider = ? AND sync_key IN ({})".format(placeholders),
            [provider] + list(sync_keys)
        ).fetchall()
        if not rows:
            return {}
        # Prefer watched=1, otherwise highest progress
        best = dict(rows[0])
        for r in rows[1:]:
            d = dict(r)
            if d["watched"] and not best["watched"]:
                best = d
            elif d["progress"] > best["progress"]:
                best = d
        return best
    finally:
        conn.close()


# --- Favorite Folders ---

def list_favorites() -> list:
    conn = _connect()
    try:
        rows = conn.execute("SELECT id, name, path FROM favorites ORDER BY LOWER(name)").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def add_favorite(name: str, path: str):
    if not path:
        return
    name = (name or "").strip() or os.path.basename(path.rstrip("/\\")) or path
    conn = _connect()
    try:
        conn.execute(
            """INSERT INTO favorites (name, path) VALUES (?, ?)
               ON CONFLICT(path) DO UPDATE SET name=excluded.name""",
            (name, path)
        )
        conn.commit()
    finally:
        conn.close()


def rename_favorite(fav_id: int, new_name: str):
    if not new_name.strip():
        return
    conn = _connect()
    try:
        conn.execute("UPDATE favorites SET name = ? WHERE id = ?", (new_name.strip(), int(fav_id)))
        conn.commit()
    finally:
        conn.close()


def remove_favorite(fav_id: int):
    conn = _connect()
    try:
        conn.execute("DELETE FROM favorites WHERE id = ?", (int(fav_id),))
        conn.commit()
    finally:
        conn.close()


# --- Metadata Cache ---

def get_cached_meta(cache_key: str, max_age_sec: int = 86400 * 30):
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT data, updated_at FROM meta_cache WHERE cache_key = ?", (cache_key,)
        ).fetchone()
        if not row:
            return None
        if int(time.time()) - int(row["updated_at"]) > max_age_sec:
            return None
        return json.loads(row["data"])
    except Exception:
        return None
    finally:
        conn.close()


def set_cached_meta(cache_key: str, meta: dict):
    conn = _connect()
    try:
        conn.execute(
            """INSERT INTO meta_cache (cache_key, data, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(cache_key) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at""",
            (cache_key, json.dumps(meta, ensure_ascii=False), int(time.time()))
        )
        conn.commit()
    finally:
        conn.close()


def get_sync_state(state_key: str, default: str = "") -> str:
    conn = _connect()
    try:
        row = conn.execute("SELECT state_val FROM sync_state WHERE state_key = ?", (state_key,)).fetchone()
        return row["state_val"] if row else default
    finally:
        conn.close()


def set_sync_state(state_key: str, state_val: str):
    conn = _connect()
    try:
        conn.execute(
            """INSERT INTO sync_state (state_key, state_val, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(state_key) DO UPDATE SET state_val=excluded.state_val, updated_at=excluded.updated_at""",
            (state_key, str(state_val), int(time.time()))
        )
        conn.commit()
    finally:
        conn.close()
