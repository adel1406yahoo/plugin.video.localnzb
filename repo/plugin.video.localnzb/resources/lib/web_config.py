# -*- coding: utf-8 -*-
"""Temporary LAN Web UI (Settings + Sync + Upload & Play NZB + Favorite Folders) & QR Dialog."""

import html
import os
import re
import socket
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

from resources.lib import db
from resources.lib.nntp_pool import NNTPServerPool

ADDON_ID = "plugin.video.localnzb"
LOG_PREFIX = "[LocalNZB-WebConfig]"


class QuietWebServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc_type, _, _ = sys.exc_info()
        if exc_type and issubclass(exc_type, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, OSError)):
            return
        super().handle_error(request, client_address)


def _get_lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except Exception:
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except Exception:
            ip = "127.0.0.1"
    finally:
        s.close()
    return ip


def _uploads_dir() -> str:
    profile = xbmcvfs.translatePath(xbmcaddon.Addon(ADDON_ID).getAddonInfo("profile"))
    up = os.path.join(profile, "uploads")
    os.makedirs(up, exist_ok=True)
    return up


def _generate_qr_image(url: str, out_path: str) -> str:
    try:
        import qrcode
        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=10,
            border=3,
        )
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        img.save(out_path)
        return out_path
    except Exception as e:
        xbmc.log("{} Local QR generation failed ({}), using fallback".format(LOG_PREFIX, e), xbmc.LOGWARNING)
        return "https://api.qrserver.com/v1/create-qr-code/?size=400x400&data=" + urllib.parse.quote(url)


def _parse_multipart(content_type: str, body: bytes):
    m = re.search(r'boundary=([^;\s]+)', content_type or '')
    if not m:
        return {}, {}
    boundary = m.group(1).strip('"').encode('utf-8')
    delimiter = b'--' + boundary
    fields = {}
    files = {}

    for part in body.split(delimiter):
        if not part or part in (b'--', b'--\r\n', b'\r\n'):
            continue
        if part.startswith(b'\r\n'):
            part = part[2:]
        if part.endswith(b'\r\n'):
            part = part[:-2]
        if part == b'--':
            continue

        sep = part.find(b'\r\n\r\n')
        if sep == -1:
            continue
        header_block = part[:sep].decode('utf-8', errors='replace')
        payload = part[sep + 4:]

        name_m = re.search(r'name="([^"]+)"', header_block)
        if not name_m:
            continue
        field_name = name_m.group(1)
        fn_m = re.search(r'filename="([^"]*)"', header_block)
        if fn_m:
            files[field_name] = (os.path.basename(fn_m.group(1)), payload)
        else:
            fields[field_name] = payload.decode('utf-8', errors='replace')

    return fields, files


def _render_html(addon, status_msg="", status_ok=True) -> bytes:
    def g(key, default=""):
        val = addon.getSetting(key)
        return html.escape(val if val != "" else str(default))

    def chk(key):
        return "checked" if addon.getSetting(key).lower() == "true" else ""

    lang_val = addon.getSetting("meta_language") or "ar-SA"
    sel_ar = "selected" if lang_val == "ar-SA" else ""
    sel_en = "selected" if lang_val == "en-US" else ""

    sp = (addon.getSetting("sync_provider") or "none").lower()
    sp_none = "selected" if sp == "none" else ""
    sp_trakt = "selected" if sp == "trakt" else ""
    sp_mdb = "selected" if sp == "mdblist" else ""
    sp_wt = "selected" if sp == "wetrakr" else ""

    banner = ""
    if status_msg:
        cls = "ok" if status_ok else "err"
        banner = '<div class="banner {}">{}</div>'.format(cls, html.escape(status_msg))

    favs = db.list_favorites()
    fav_rows = ""
    for f in favs:
        fav_rows += (
            '<div class="fav-item">'
            '<div><strong>{}</strong><div class="path-sub">{}</div></div>'
            '<form method="POST" action="/fav_delete" style="margin:0">'
            '<input type="hidden" name="id" value="{}">'
            '<button type="submit" class="btn-mini btn-del">حذف</button>'
            '</form></div>'
        ).format(html.escape(f["name"]), html.escape(f["path"]), f["id"])
    if not fav_rows:
        fav_rows = '<div class="muted">لا توجد مجلدات مفضلة بعد.</div>'

    up_dir = _uploads_dir()
    up_files = sorted([x for x in os.listdir(up_dir) if x.lower().endswith(".nzb")], key=str.lower)
    up_rows = ""
    for fn in up_files[:15]:
        up_rows += (
            '<div class="fav-item">'
            '<div class="path-sub" style="color:#e2e8f0">{}</div>'
            '<div style="display:flex;gap:6px">'
            '<form method="POST" action="/play_uploaded" style="margin:0">'
            '<input type="hidden" name="filename" value="{}">'
            '<button type="submit" class="btn-mini btn-play">تشغيل</button></form>'
            '<form method="POST" action="/delete_uploaded" style="margin:0">'
            '<input type="hidden" name="filename" value="{}">'
            '<button type="submit" class="btn-mini btn-del">حذف</button></form>'
            '</div></div>'
        ).format(html.escape(fn), html.escape(fn), html.escape(fn))

    page = f"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Local NZB Streaming - لوحة التحكم</title>
<style>
  :root {{ --bg:#0f172a; --card:#1e293b; --border:#334155; --accent:#38bdf8; --text:#f1f5f9; --muted:#94a3b8; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:16px; background:var(--bg); color:var(--text); font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }}
  .wrap {{ max-width:720px; margin:0 auto; }}
  h1 {{ font-size:1.4rem; margin:0 0 6px; color:var(--accent); text-align:center; }}
  .sub {{ text-align:center; color:var(--muted); font-size:0.9rem; margin-bottom:18px; }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:12px; padding:16px; margin-bottom:16px; }}
  .card h2 {{ font-size:1.05rem; margin:0 0 12px; color:#7dd3fc; border-bottom:1px solid var(--border); padding-bottom:8px; }}
  .row {{ margin-bottom:12px; }}
  label {{ display:block; font-size:0.88rem; color:#cbd5e1; margin-bottom:4px; }}
  input[type=text], input[type=password], input[type=number], input[type=file], select {{
    width:100%; padding:10px 12px; border-radius:8px; border:1px solid #475569;
    background:#0f172a; color:#fff; font-size:0.95rem; direction:ltr; text-align:left;
  }}
  .grid2 {{ display:grid; grid-template-columns:1fr 1fr; gap:10px; }}
  .chk {{ display:flex; align-items:center; gap:8px; cursor:pointer; }}
  .chk input {{ width:18px; height:18px; }}
  .actions {{ display:flex; gap:10px; flex-wrap:wrap; margin-top:10px; }}
  button {{
    flex:1; min-width:130px; padding:11px 16px; border:none; border-radius:10px;
    font-size:0.98rem; font-weight:600; cursor:pointer;
  }}
  .btn-save {{ background:#0284c7; color:#fff; }}
  .btn-save:hover {{ background:#0369a1; }}
  .btn-play-main {{ background:#059669; color:#fff; }}
  .btn-play-main:hover {{ background:#047857; }}
  .btn-test {{ background:#334155; color:#e2e8f0; }}
  .btn-mini {{ flex:0; min-width:auto; padding:6px 12px; font-size:0.82rem; border-radius:7px; }}
  .btn-play {{ background:#059669; color:#fff; }}
  .btn-del {{ background:#991b1b; color:#fff; }}
  .fav-item {{ display:flex; justify-content:space-between; align-items:center; gap:10px; padding:8px 10px; background:#0f172a; border-radius:8px; margin-bottom:8px; }}
  .path-sub {{ font-size:0.8rem; color:var(--muted); direction:ltr; text-align:left; word-break:break-all; }}
  .muted {{ color:var(--muted); font-size:0.88rem; }}
  .banner {{ padding:12px 14px; border-radius:10px; margin-bottom:16px; font-weight:600; text-align:center; }}
  .banner.ok {{ background:#064e3b; border:1px solid #10b981; color:#a7f3d0; }}
  .banner.err {{ background:#7f1d1d; border:1px solid #ef4444; color:#fecaca; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>Local NZB Streaming v1.5.4</h1>
  <div class="sub">الإعداد السريع والمزامنة ورفع ملفات NZB مباشرة إلى كودي — by Adel</div>
  {banner}

  <div class="card">
    <h2>رفع وتشغيل ملف NZB مباشرة (Upload &amp; Play)</h2>
    <form method="POST" action="/upload" enctype="multipart/form-data">
      <div class="row">
        <label>اختر ملف .nzb من جهازك</label>
        <input type="file" name="nzb_file" accept=".nzb" required>
      </div>
      <div class="actions">
        <button type="submit" name="mode" value="play" class="btn-play-main">رفع وتشغيل فوري على كودي</button>
        <button type="submit" name="mode" value="save" class="btn-test">رفع فقط</button>
      </div>
    </form>
    {('<div style="margin-top:14px">' + up_rows + '</div>') if up_rows else ''}
  </div>

  <form method="POST" action="/save">
    <div class="card">
      <h2>سيرفر اليوزنت الأساسي (Primary Usenet)</h2>
      <div class="row">
        <label>عنوان السيرفر (Host)</label>
        <input type="text" name="nntp_host" value="{g('nntp_host')}" placeholder="news.newshosting.com">
      </div>
      <div class="grid2">
        <div class="row">
          <label>المنفذ (Port)</label>
          <input type="number" name="nntp_port" value="{g('nntp_port', 563)}">
        </div>
        <div class="row">
          <label>أقصى اتصالات (Connections)</label>
          <input type="number" name="nntp_connections" value="{g('nntp_connections', 16)}" min="1" max="50">
        </div>
      </div>
      <div class="grid2">
        <div class="row">
          <label>السحب المسبق (Prefetch Segments)</label>
          <input type="number" name="prefetch_segments" value="{g('prefetch_segments', 16)}" min="1" max="40">
        </div>
        <div class="row">
          <label>حجم الكاش (Cache Segments)</label>
          <input type="number" name="cache_segments" value="{g('cache_segments', 32)}" min="4" max="80">
        </div>
      </div>
      <div class="grid2">
        <div class="row">
          <label>اسم المستخدم (Username)</label>
          <input type="text" name="nntp_user" value="{g('nntp_user')}">
        </div>
        <div class="row">
          <label>كلمة المرور (Password)</label>
          <input type="password" name="nntp_pass" value="{g('nntp_pass')}">
        </div>
      </div>
      <div class="row">
        <label class="chk"><input type="checkbox" name="nntp_ssl" value="true" {chk('nntp_ssl')}> تفعيل التشفير SSL / TLS</label>
      </div>
    </div>

    <div class="card">
      <h2>المزامنة ثنائية الاتجاه (Trakt / MDBList / WeTrakr)</h2>
      <div class="row">
        <label>خدمة المزامنة النشطة (اختر واحدة)</label>
        <select name="sync_provider">
          <option value="none" {sp_none}>معطّل (حفظ محلي فقط)</option>
          <option value="trakt" {sp_trakt}>Trakt.tv</option>
          <option value="mdblist" {sp_mdb}>MDBList</option>
          <option value="wetrakr" {sp_wt}>WeTrakr</option>
        </select>
      </div>
      <div class="grid2">
        <div class="row">
          <label>Trakt Client ID</label>
          <input type="text" name="trakt_client_id" value="{g('trakt_client_id')}" placeholder="من تطبيقات Trakt">
        </div>
        <div class="row">
          <label>Trakt Client Secret (اختياري - اتركه فارغاً لـ PKCE)</label>
          <input type="password" name="trakt_client_secret" value="{g('trakt_client_secret')}">
        </div>
      </div>
      <div class="row">
        <label>MDBList API Key</label>
        <input type="password" name="mdblist_api_key" value="{g('mdblist_api_key')}" placeholder="ألصق مفتاح MDBList هنا">
      </div>
      <div class="grid2">
        <div class="row">
          <label>WeTrakr API URL</label>
          <input type="text" name="wetrakr_api_url" value="{g('wetrakr_api_url', 'https://api.wetrakr.com')}">
        </div>
        <div class="row">
          <label>WeTrakr API Key / Token</label>
          <input type="password" name="wetrakr_api_key" value="{g('wetrakr_api_key')}">
        </div>
      </div>
      <div class="muted">ملاحظة لـ Trakt و WeTrakr: مفاتيح التطبيق مدمجة تلقائياً — فقط اختر الخدمة واحفظ ثم اضغط Authorize (QR Code) من القائمة الرئيسية في كودي.</div>
    </div>

    <div class="card">
      <h2>البيانات والبوسترات (TMDB / TheTVDB v4 / IMDb)</h2>
      <div class="row">
        <label class="chk"><input type="checkbox" name="meta_enabled" value="true" {chk('meta_enabled')}> تفعيل جلب البوسترات ومعرفات TMDB / TVDB / IMDb</label>
      </div>
      <div class="row">
        <label class="chk"><input type="checkbox" name="folder_posters" value="true" {chk('folder_posters')}> إظهار البوسترات داخل المجلدات</label>
      </div>
      <div class="row">
        <label>مفتاح TMDB API (v3)</label>
        <input type="text" name="tmdb_api_key" value="{g('tmdb_api_key')}" placeholder="ألصق مفتاح TMDB هنا">
      </div>
      <div class="row">
        <label>مفتاح TheTVDB API (v4) — ممتاز للمسلسلات العربية</label>
        <input type="text" name="tvdb_api_key" value="{g('tvdb_api_key')}" placeholder="ألصق مفتاح TVDB v4 هنا">
      </div>
      <div class="row">
        <label>لغة البيانات (Metadata Language)</label>
        <select name="meta_language">
          <option value="ar-SA" {sel_ar}>العربية (ar-SA)</option>
          <option value="en-US" {sel_en}>English (en-US)</option>
        </select>
      </div>
    </div>

    <div class="card">
      <h2>السيرفر الاحتياطي (Backup / Fill - اختياري)</h2>
      <div class="row">
        <label class="chk"><input type="checkbox" name="backup_enabled" value="true" {chk('backup_enabled')}> تفعيل السيرفر الاحتياطي</label>
      </div>
      <div class="row">
        <label>عنوان السيرفر الاحتياطي (Backup Host)</label>
        <input type="text" name="backup_host" value="{g('backup_host')}" placeholder="news.blocknews.net">
      </div>
      <div class="grid2">
        <div class="row">
          <label>المنفذ (Port)</label>
          <input type="number" name="backup_port" value="{g('backup_port', 563)}">
        </div>
        <div class="row">
          <label>الاتصالات (Connections)</label>
          <input type="number" name="backup_connections" value="{g('backup_connections', 4)}" min="1" max="20">
        </div>
      </div>
      <div class="grid2">
        <div class="row">
          <label>اسم المستخدم (Backup User)</label>
          <input type="text" name="backup_user" value="{g('backup_user')}">
        </div>
        <div class="row">
          <label>كلمة المرور (Backup Pass)</label>
          <input type="password" name="backup_pass" value="{g('backup_pass')}">
        </div>
      </div>
      <div class="row">
        <label class="chk"><input type="checkbox" name="backup_ssl" value="true" {chk('backup_ssl')}> تفعيل SSL للسيرفر الاحتياطي</label>
      </div>
    </div>

    <div class="card">
      <h2>خيارات التشغيل والمجلد الافتراضي</h2>
      <div class="row">
        <label>مجلد NZB الافتراضي (Local / USB / SMB)</label>
        <input type="text" name="default_folder" value="{g('default_folder')}" placeholder="/storage/downloads/ أو smb://192.168.x.x/...">
      </div>
      <div class="row">
        <label class="chk"><input type="checkbox" name="auto_select_largest" value="true" {chk('auto_select_largest')}> تشغيل أكبر ملف فيديو تلقائياً</label>
      </div>
      <div class="row">
        <label class="chk"><input type="checkbox" name="auto_queue_next" value="true" {chk('auto_queue_next')}> تشغيل الحلقات التالية تلقائياً في نفس المجلد</label>
      </div>
      <div class="row">
        <label class="chk"><input type="checkbox" name="save_resume" value="true" {chk('save_resume')}> حفظ نقطة الاستكمال وعلامة المشاهدة</label>
      </div>
    </div>

    <div class="actions">
      <button type="submit" class="btn-save">حفظ الإعدادات في كودي</button>
      <button type="submit" formaction="/test" class="btn-test">حفظ واختبار الاتصال</button>
    </div>
  </form>

  <div class="card" style="margin-top:16px">
    <h2>المجلدات المفضلة (Favorite Folders)</h2>
    {fav_rows}
    <form method="POST" action="/fav_add" style="margin-top:12px">
      <div class="grid2">
        <div class="row">
          <label>اسم المجلد</label>
          <input type="text" name="fav_name" placeholder="أفلام الشبكة" required style="direction:rtl;text-align:right">
        </div>
        <div class="row">
          <label>المسار (Local / USB / SMB)</label>
          <input type="text" name="fav_path" placeholder="smb://192.168.1.10/NZB/" required>
        </div>
      </div>
      <button type="submit" class="btn-test" style="width:100%">+ إضافة مجلد مفضل</button>
    </form>
  </div>
</div>
</body>
</html>"""
    return page.encode("utf-8")


def _apply_form(addon, form: dict):
    str_keys = [
        "nntp_host", "nntp_port", "nntp_user", "nntp_pass", "nntp_connections",
        "prefetch_segments", "cache_segments",
        "backup_host", "backup_port", "backup_user", "backup_pass", "backup_connections",
        "tmdb_api_key", "tvdb_api_key", "meta_language", "default_folder",
        "sync_provider", "trakt_client_id", "trakt_client_secret",
        "mdblist_api_key", "wetrakr_api_url", "wetrakr_api_key",
    ]
    bool_keys = [
        "nntp_ssl", "backup_enabled", "backup_ssl", "meta_enabled",
        "folder_posters", "auto_select_largest", "auto_queue_next", "save_resume",
    ]
    for k in str_keys:
        if k in form:
            val = form[k].strip()
            if addon.getSetting(k) != val:
                addon.setSetting(k, val)
    for k in bool_keys:
        val = "true" if form.get(k) == "true" else "false"
        if addon.getSetting(k).lower() != val:
            addon.setSetting(k, val)


def _make_config_handler(on_saved_cb, on_play_cb):
    class ConfigHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send_html(self, body: bytes):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            addon = xbmcaddon.Addon(ADDON_ID)
            self._send_html(_render_html(addon))

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw_bytes = self.rfile.read(length)
            addon = xbmcaddon.Addon(ADDON_ID)

            if self.path == "/upload":
                ctype = self.headers.get("Content-Type", "")
                fields, files = _parse_multipart(ctype, raw_bytes)
                if "nzb_file" not in files or not files["nzb_file"][1]:
                    self._send_html(_render_html(addon, "لم يتم اختيار ملف NZB صالح.", False))
                    return
                orig_name, file_bytes = files["nzb_file"]
                safe_name = re.sub(r'[\\/:*?"<>|]+', '_', orig_name).strip()
                if not safe_name.lower().endswith(".nzb"):
                    safe_name += ".nzb"
                out_path = os.path.join(_uploads_dir(), safe_name)
                with open(out_path, "wb") as f:
                    f.write(file_bytes)

                if fields.get("mode") == "play":
                    self._send_html(_render_html(addon, "تم رفع الملف وجاري تشغيله على كودي الآن: " + safe_name, True))
                    on_play_cb(out_path)
                else:
                    on_saved_cb("Uploaded: " + safe_name, True)
                    self._send_html(_render_html(addon, "تم رفع الملف بنجاح: " + safe_name, True))
                return

            raw = raw_bytes.decode("utf-8", errors="replace")
            parsed = urllib.parse.parse_qs(raw, keep_blank_values=True)
            form = {k: v[0] for k, v in parsed.items()}

            if self.path == "/play_uploaded":
                fn = os.path.basename(form.get("filename", ""))
                full = os.path.join(_uploads_dir(), fn)
                if os.path.exists(full):
                    self._send_html(_render_html(addon, "جاري تشغيل الملف على كودي: " + fn, True))
                    on_play_cb(full)
                else:
                    self._send_html(_render_html(addon, "الملف غير موجود.", False))
                return

            if self.path == "/delete_uploaded":
                fn = os.path.basename(form.get("filename", ""))
                full = os.path.join(_uploads_dir(), fn)
                try:
                    if os.path.exists(full):
                        os.remove(full)
                    self._send_html(_render_html(addon, "تم حذف الملف: " + fn, True))
                except Exception as e:
                    self._send_html(_render_html(addon, "فشل الحذف: " + str(e), False))
                return

            if self.path == "/fav_add":
                db.add_favorite(form.get("fav_name", ""), form.get("fav_path", ""))
                self._send_html(_render_html(addon, "تمت إضافة المجلد للمفضلة بنجاح.", True))
                return

            if self.path == "/fav_delete":
                if form.get("id", "").isdigit():
                    db.remove_favorite(int(form["id"]))
                self._send_html(_render_html(addon, "تم حذف المجلد من المفضلة.", True))
                return

            _apply_form(addon, form)

            if self.path == "/test":
                host = addon.getSetting("nntp_host").strip()
                if not host:
                    ok, msg = False, "تم الحفظ، لكن عنوان السيرفر فارغ!"
                else:
                    pool = NNTPServerPool(
                        host=host,
                        port=int(addon.getSetting("nntp_port") or 563),
                        use_ssl=addon.getSetting("nntp_ssl").lower() == "true",
                        user=addon.getSetting("nntp_user").strip(),
                        password=addon.getSetting("nntp_pass"),
                        max_conns=1,
                        timeout=int(addon.getSetting("socket_timeout") or 15),
                    )
                    ok, res_msg = pool.test()
                    msg = ("تم الحفظ بنجاح! " + res_msg) if ok else ("تم الحفظ، فشل الاتصال: " + res_msg)
                on_saved_cb(msg, ok)
                self._send_html(_render_html(addon, msg, ok))
            else:
                msg = "تم حفظ جميع الإعدادات في كودي بنجاح!"
                on_saved_cb(msg, True)
                self._send_html(_render_html(addon, msg, True))

    return ConfigHandler


class QRConfigDialog(xbmcgui.WindowDialog):
    def __init__(self, url: str, qr_path: str):
        super().__init__()
        cx, cy = 640, 360
        w, h = 640, 530
        x, y = cx - w // 2, cy - h // 2

        bg_path = self._ensure_solid_bg()
        self.addControl(xbmcgui.ControlImage(x, y, w, h, bg_path))

        self.addControl(xbmcgui.ControlLabel(
            x + 20, y + 18, w - 40, 40,
            "[B]Local NZB Streaming - Web Setup & Upload[/B]",
            font="font14", textColor="0xFF38BDF8", alignment=2
        ))

        qr_size = 280
        self.addControl(xbmcgui.ControlImage(
            cx - qr_size // 2, y + 70, qr_size, qr_size, qr_path
        ))

        self.addControl(xbmcgui.ControlLabel(
            x + 20, y + 365, w - 40, 36,
            "[B]{}[/B]".format(url),
            font="font13", textColor="0xFFFFFFFF", alignment=2
        ))

        self.status_lbl = xbmcgui.ControlLabel(
            x + 20, y + 405, w - 40, 36,
            "Scan QR to configure settings or upload & play .nzb",
            font="font12", textColor="0xFF94A3B8", alignment=2
        )
        self.addControl(self.status_lbl)

        self.btn_close = xbmcgui.ControlButton(
            cx - 90, y + 458, 180, 44,
            "Close", alignment=6
        )
        self.addControl(self.btn_close)
        self.setFocus(self.btn_close)

    def _ensure_solid_bg(self) -> str:
        profile_dir = xbmcvfs.translatePath(xbmcaddon.Addon(ADDON_ID).getAddonInfo("profile"))
        os.makedirs(profile_dir, exist_ok=True)
        bg_file = os.path.join(profile_dir, "qr_bg.png")
        if not os.path.exists(bg_file):
            try:
                from PIL import Image
                img = Image.new("RGBA", (64, 64), (15, 23, 42, 240))
                img.save(bg_file, "PNG")
            except Exception:
                return ""
        return bg_file

    def set_status(self, text: str):
        try:
            self.status_lbl.setLabel(text)
        except Exception:
            pass

    def onControl(self, control):
        if control == self.btn_close:
            self.close()

    def onAction(self, action):
        if action.getId() in (9, 10, 13, 92):
            self.close()


def open_web_config():
    addon = xbmcaddon.Addon(ADDON_ID)
    profile_dir = xbmcvfs.translatePath(addon.getAddonInfo("profile"))
    os.makedirs(profile_dir, exist_ok=True)

    lan_ip = _get_lan_ip()
    base_port = int(addon.getSetting("proxy_port") or 47325) + 1

    dlg_ref = [None]
    play_target = [None]

    def on_saved(msg, ok):
        icon = xbmcgui.NOTIFICATION_INFO if ok else xbmcgui.NOTIFICATION_ERROR
        xbmcgui.Dialog().notification("Local NZB Streaming", msg, icon, 4000)
        if dlg_ref[0]:
            dlg_ref[0].set_status("Settings Saved!" if ok else "Saved (Check Connection)")
        xbmc.executebuiltin("Container.Refresh")

    def on_play(nzb_path):
        play_target[0] = nzb_path
        if dlg_ref[0]:
            dlg_ref[0].close()

    try:
        server = QuietWebServer(("0.0.0.0", base_port), _make_config_handler(on_saved, on_play))
        port = base_port
    except OSError:
        server = QuietWebServer(("0.0.0.0", 0), _make_config_handler(on_saved, on_play))
        port = server.server_address[1]

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    url = "http://{}:{}/".format(lan_ip, port)
    qr_file = os.path.join(profile_dir, "qr_config.png")
    qr_path = _generate_qr_image(url, qr_file)

    xbmc.log("{} Web Config server started at {}".format(LOG_PREFIX, url), xbmc.LOGINFO)

    try:
        dlg = QRConfigDialog(url, qr_path)
        dlg_ref[0] = dlg
        dlg.doModal()
        del dlg
    finally:
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
        xbmc.log("{} Web Config server stopped".format(LOG_PREFIX), xbmc.LOGINFO)

    if play_target[0]:
        return play_target[0]
    return None
