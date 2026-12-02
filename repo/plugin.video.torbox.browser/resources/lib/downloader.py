# -*- coding: utf-8 -*-
"""Chunked local/VFS downloader for TorBox Browser (single files and folders)."""

import os
import re
import time

import xbmc
import xbmcgui
import xbmcvfs

try:
    import requests
except Exception:
    requests = None

USER_AGENT = 'Kodi Torbox Browser/2.1.3'
CHUNK_SIZE = 256 * 1024
WIN_HOME_ID = 10000
PROP_ACTIVE = 'torbox_browser.dl_active'
PROP_CANCEL = 'torbox_browser.dl_cancel'
PROP_LABEL = 'torbox_browser.dl_label'

_RE_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _home_win():
    return xbmcgui.Window(WIN_HOME_ID)


def is_download_active():
    return _home_win().getProperty(PROP_ACTIVE) == 'true'


def active_download_label():
    return _home_win().getProperty(PROP_LABEL) or ''


def request_cancel_download():
    _home_win().setProperty(PROP_CANCEL, 'true')


def _is_cancel_requested(monitor, fg_dialog=None):
    if monitor.abortRequested():
        return True
    if _home_win().getProperty(PROP_CANCEL) == 'true':
        return True
    if fg_dialog is not None:
        try:
            if fg_dialog.iscanceled():
                return True
        except Exception:
            pass
    return False


def sanitize_filename(name):
    cleaned = _RE_BAD_CHARS.sub('_', (name or 'download').strip())
    cleaned = cleaned.rstrip('. ')
    return cleaned or 'download'


def join_vfs_path(base_dir, *parts):
    """Join paths cleanly for both local filesystems and Kodi VFS paths (smb://, nfs://)."""
    base = (base_dir or '').strip()
    is_uri = '://' in base
    if not is_uri:
        res = base
        for p in parts:
            if p:
                res = os.path.join(res, p)
        return res
    res = base.rstrip('/')
    for p in parts:
        p_clean = (p or '').strip('/')
        if p_clean:
            res = res + '/' + p_clean
    return res


def ensure_vfs_dir(path):
    if not path:
        return False
    norm = path if path.endswith(('/', '\\')) else (path + ('/' if '://' in path else os.sep))
    if not xbmcvfs.exists(norm):
        return bool(xbmcvfs.mkdirs(norm))
    return True


def _format_speed(bps):
    if bps <= 0:
        return '0.0 MB/s'
    mb_s = bps / (1024.0 * 1024.0)
    if mb_s >= 1.0:
        return '%.2f MB/s' % mb_s
    return '%.0f KB/s' % (bps / 1024.0)


def _format_size(num):
    try:
        val = float(int(num))
    except Exception:
        return ''
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if val < 1024.0 or unit == 'TB':
            return ('%d %s' % (int(val), unit)) if unit == 'B' else ('%.2f %s' % (val, unit))
        val /= 1024.0
    return ''


def _friendly_error(exc):
    txt = str(exc or '').strip()
    low = txt.lower()
    if '404' in low and 'not found' in low:
        return 'HTTP 404 Not Found — file may have been deleted, expired, or moved in TorBox.'
    if '401' in low:
        return 'HTTP 401 Unauthorized — check your TorBox credentials / API key.'
    if '403' in low:
        return 'HTTP 403 Forbidden — TorBox denied access to this download link.'
    if 'timed out' in low or 'timeout' in low:
        return 'Connection timed out while downloading.'
    if len(txt) > 180:
        return txt[:177] + '...'
    return txt or 'Unknown error'


def choose_destination_dir(addon_name, default_dir, ask_subfolder, set_default_cb=None):
    """Resolve target directory with optional sub-folder browse or creation."""
    dlg = xbmcgui.Dialog()
    base_dir = (default_dir or '').strip()

    if not base_dir:
        chosen = dlg.browse(3, 'Select Download Folder', 'files')
        if not chosen:
            return None
        base_dir = chosen.strip()
        if set_default_cb and dlg.yesno(addon_name, 'Save this folder as your default download location?\n\n' + base_dir):
            set_default_cb(base_dir)
        return base_dir

    if not ask_subfolder:
        return base_dir

    options = [
        'Download directly here (%s)' % base_dir,
        'Browse to a sub-folder...',
        'Create a new sub-folder...',
        'Choose a different folder...',
    ]
    idx = dlg.select('Download Location', options)
    if idx < 0:
        return None
    if idx == 0:
        return base_dir
    if idx == 1:
        start_dir = base_dir if base_dir.endswith(('/', '\\')) else (base_dir + ('/' if '://' in base_dir else os.sep))
        sub = dlg.browse(0, 'Select Sub-folder', 'files', '', False, False, start_dir)
        return sub.strip() if sub else None
    if idx == 2:
        kb = xbmc.Keyboard('', 'New sub-folder name')
        kb.doModal()
        if not kb.isConfirmed():
            return None
        folder_name = sanitize_filename(kb.getText())
        if not folder_name:
            return None
        new_dir = join_vfs_path(base_dir, folder_name)
        ensure_vfs_dir(new_dir)
        return new_dir
    chosen = dlg.browse(3, 'Select Download Folder', 'files')
    return chosen.strip() if chosen else None


def resolve_conflict_path(dest_path, addon_name, batch_policy=None):
    """Handle existing destination file. Returns (final_path, action_taken)."""
    if not xbmcvfs.exists(dest_path):
        return dest_path, 'write'

    if batch_policy == 'skip':
        return None, 'skip'
    if batch_policy == 'overwrite':
        return dest_path, 'write'

    fname = os.path.basename(dest_path.replace('\\', '/'))
    idx = xbmcgui.Dialog().select(
        'File already exists: %s' % fname,
        ['Overwrite', 'Skip', 'Save with a new name (auto-rename)'],
    )
    if idx < 0 or idx == 1:
        return None, 'skip'
    if idx == 0:
        return dest_path, 'write'

    base, ext = os.path.splitext(dest_path)
    n = 1
    while True:
        cand = '%s (%d)%s' % (base, n, ext)
        if not xbmcvfs.exists(cand):
            return cand, 'write'
        n += 1


def _open_first_working_response(sess, candidates, log_fn=None, fname=''):
    """Try each (url_or_callable, auth_or_None) candidate until one returns HTTP 2xx."""
    last_exc = None
    seen_urls = set()
    for cand_url, cand_auth in candidates:
        try:
            url = cand_url() if callable(cand_url) else cand_url
        except Exception as e:
            last_exc = e
            if log_fn:
                log_fn('Download candidate resolver failed for %s: %s' % (fname, e), xbmc.LOGWARNING)
            continue
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        resp = None
        try:
            resp = sess.get(url, auth=cand_auth, stream=True, timeout=(20, 60))
            if resp.status_code >= 400:
                status = resp.status_code
                reason = resp.reason or 'HTTP Error'
                try:
                    resp.raise_for_status()
                except Exception as he:
                    last_exc = he
                try:
                    resp.close()
                except Exception:
                    pass
                if log_fn:
                    log_fn('Download candidate HTTP %s (%s) for %s -> trying fallback if available' % (status, reason, fname), xbmc.LOGWARNING)
                continue
            return resp
        except Exception as e:
            last_exc = e
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
            if log_fn:
                log_fn('Download candidate error for %s: %s' % (fname, e), xbmc.LOGWARNING)
            continue
    if last_exc is not None:
        raise last_exc
    raise RuntimeError('No valid download URL available.')


def download_entries(entries, dest_dir, addon_name, auth=None, background=True, log_fn=None):
    """
    Download one or more entries into dest_dir.
    Each entry is a dict:
      {'name': 'filename.mkv', 'rel_dir': 'optional/sub', 'url': 'https://...', 'size': int_or_0}
      or optionally {'candidates': [(url_or_fn, auth_or_None), ...], ...}
    """
    if requests is None:
        xbmcgui.Dialog().ok(addon_name, 'script.module.requests is not installed in Kodi.')
        return False

    if not entries:
        xbmcgui.Dialog().ok(addon_name, 'No downloadable files found.')
        return False

    if is_download_active():
        xbmcgui.Dialog().notification(
            addon_name,
            'A download is already in progress. Cancel it first from the main menu.',
            xbmcgui.NOTIFICATION_WARNING,
            4000,
        )
        return False

    ensure_vfs_dir(dest_dir)
    monitor = xbmc.Monitor()
    win = _home_win()
    win.setProperty(PROP_ACTIVE, 'true')
    win.clearProperty(PROP_CANCEL)

    total_files = len(entries)
    pbg = xbmcgui.DialogProgressBG() if background else None
    pfg = xbmcgui.DialogProgress() if not background else None

    if pbg is not None:
        pbg.create(addon_name, 'Starting download...')
    if pfg is not None:
        pfg.create(addon_name, 'Starting download...')

    completed = 0
    skipped = 0
    failed = 0
    canceled = False
    last_error = ''
    batch_policy = None

    if total_files > 1:
        any_exists = False
        for ent in entries:
            target_dir = join_vfs_path(dest_dir, ent.get('rel_dir', '')) if ent.get('rel_dir') else dest_dir
            tpath = join_vfs_path(target_dir, sanitize_filename(ent['name']))
            if xbmcvfs.exists(tpath):
                any_exists = True
                break
        if any_exists:
            choice = xbmcgui.Dialog().select(
                'Some files already exist in destination',
                ['Skip existing files', 'Overwrite existing files', 'Ask for each file'],
            )
            if choice < 0:
                if pbg:
                    pbg.close()
                if pfg:
                    pfg.close()
                win.clearProperty(PROP_ACTIVE)
                return False
            if choice == 0:
                batch_policy = 'skip'
            elif choice == 1:
                batch_policy = 'overwrite'

    sess = requests.Session()
    sess.headers.update({'User-Agent': USER_AGENT, 'Accept': '*/*'})

    try:
        for idx, ent in enumerate(entries, 1):
            if _is_cancel_requested(monitor, pfg):
                canceled = True
                break

            fname = sanitize_filename(ent.get('name') or 'file_%d' % idx)
            rel_dir = ent.get('rel_dir') or ''
            target_dir = join_vfs_path(dest_dir, rel_dir) if rel_dir else dest_dir
            ensure_vfs_dir(target_dir)
            dest_path = join_vfs_path(target_dir, fname)

            final_path, act = resolve_conflict_path(dest_path, addon_name, batch_policy=batch_policy)
            if act == 'skip' or not final_path:
                skipped += 1
                continue

            candidates = ent.get('candidates')
            if not candidates:
                candidates = [(ent.get('url'), auth)]

            win.setProperty(PROP_LABEL, '[%d/%d] %s' % (idx, total_files, fname))
            header_txt = '%s (%d/%d)' % (addon_name, idx, total_files) if total_files > 1 else addon_name

            out_file = None
            resp = None
            partial_path = final_path + '.part'
            try:
                resp = _open_first_working_response(sess, candidates, log_fn=log_fn, fname=fname)
                total_bytes = int(resp.headers.get('Content-Length') or ent.get('size') or 0)
                out_file = xbmcvfs.File(partial_path, 'wb')
                downloaded = 0
                t_start = time.monotonic()
                t_last = 0.0

                for chunk in resp.iter_content(chunk_size=CHUNK_SIZE):
                    if _is_cancel_requested(monitor, pfg):
                        canceled = True
                        break
                    if not chunk:
                        continue
                    written = out_file.write(chunk)
                    if not written:
                        raise IOError('Cannot write to destination folder: %s' % target_dir)
                    downloaded += len(chunk)
                    now = time.monotonic()
                    if now - t_last >= 0.45:
                        t_last = now
                        elapsed = max(0.05, now - t_start)
                        speed_txt = _format_speed(downloaded / elapsed)
                        if total_bytes > 0:
                            pct = min(99, int((downloaded * 100) / total_bytes))
                            msg = '%s — %s / %s (%s)' % (fname, _format_size(downloaded), _format_size(total_bytes), speed_txt)
                        else:
                            pct = min(99, int((idx - 1) * 100 / max(1, total_files)))
                            msg = '%s — %s (%s)' % (fname, _format_size(downloaded), speed_txt)
                        if pbg is not None:
                            pbg.update(pct, header_txt, msg)
                        if pfg is not None:
                            pfg.update(pct, msg)

                out_file.close()
                out_file = None

                if canceled:
                    try:
                        xbmcvfs.delete(partial_path)
                    except Exception:
                        pass
                    break

                if downloaded == 0 and total_bytes > 0:
                    raise IOError('Received 0 bytes from server.')

                if xbmcvfs.exists(final_path):
                    xbmcvfs.delete(final_path)
                if not xbmcvfs.rename(partial_path, final_path):
                    if not xbmcvfs.copy(partial_path, final_path):
                        raise IOError('Failed to save file to destination folder: %s' % target_dir)
                    xbmcvfs.delete(partial_path)

                elapsed_all = max(0.05, time.monotonic() - t_start)
                completed += 1
                if log_fn:
                    log_fn(
                        'Download completed: %s (%s at %s) -> %s' % (
                            fname, _format_size(downloaded), _format_speed(downloaded / elapsed_all), final_path
                        ),
                        xbmc.LOGINFO,
                    )
                if pbg is not None:
                    pbg.update(int(idx * 100 / total_files), header_txt, 'Completed: ' + fname)
                if pfg is not None:
                    pfg.update(int(idx * 100 / total_files), 'Completed: ' + fname)
            except Exception as e:
                failed += 1
                last_error = _friendly_error(e)
                if log_fn:
                    log_fn('Download failed for %s: %s' % (fname, e), xbmc.LOGERROR)
                if out_file is not None:
                    try:
                        out_file.close()
                    except Exception:
                        pass
                try:
                    if xbmcvfs.exists(partial_path):
                        xbmcvfs.delete(partial_path)
                except Exception:
                    pass
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
    finally:
        if pbg is not None:
            try:
                pbg.close()
            except Exception:
                pass
        if pfg is not None:
            try:
                pfg.close()
            except Exception:
                pass
        win.clearProperty(PROP_ACTIVE)
        win.clearProperty(PROP_CANCEL)
        win.clearProperty(PROP_LABEL)

    if canceled:
        xbmcgui.Dialog().notification(addon_name, 'Download canceled (%d saved).' % completed, xbmcgui.NOTIFICATION_WARNING, 4000)
        return False
    if failed == 0:
        summary = 'Downloaded %d file(s)' % completed
        if skipped:
            summary += ' (%d skipped)' % skipped
        xbmcgui.Dialog().notification(addon_name, summary, xbmcgui.NOTIFICATION_INFO, 4500)
        return True
    err_detail = ('\n\nReason: ' + last_error) if last_error else ''
    xbmcgui.Dialog().ok(
        addon_name,
        'Download finished with errors.\n\nCompleted: %d\nSkipped: %d\nFailed: %d%s' % (completed, skipped, failed, err_detail),
    )
    return completed > 0
