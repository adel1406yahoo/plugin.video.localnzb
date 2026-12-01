# -*- coding: utf-8 -*-
"""NZB XML parser supporting direct video, multi-volume 7z/RAR/split archives, passwords, and obfuscated files."""

import os
import re
import xml.etree.ElementTree as ET
import xbmcvfs

VIDEO_EXTS = (
    '.mkv', '.mp4', '.avi', '.ts', '.m2ts', '.mov',
    '.wmv', '.webm', '.m4v', '.mpg', '.mpeg', '.flv',
)
IGNORE_EXTS = (
    '.par2', '.nfo', '.sfv', '.srr', '.srs', '.txt', '.jpg', '.jpeg', '.png',
    '.gif', '.bmp', '.srt', '.ass', '.ssa', '.sub', '.idx', '.nzb', '.url',
    '.htm', '.html', '.md5', '.sha1', '.sha256', '.diz', '.rev',
)

_RE_QUOTED = re.compile(r'"([^"]+)"')
_RE_PW_BRACES = re.compile(r'\{\{([^}]+)\}\}')

_RE_7Z_SPLIT = re.compile(r'^(.+?\.7z)\.(\d+)$', re.IGNORECASE)
_RE_7Z_SINGLE = re.compile(r'^(.+?)\.7z$', re.IGNORECASE)
_RE_RAR_PART = re.compile(r'^(.+?)\.part(\d+)\.rar$', re.IGNORECASE)
_RE_RAR_MAIN = re.compile(r'^(.+?)\.rar$', re.IGNORECASE)
_RE_RAR_OLD = re.compile(r'^(.+?)\.([r-z])(\d{2})$', re.IGNORECASE)
_RE_GENERIC_SPLIT = re.compile(r'^(.+?)\.(\d{3,4})$', re.IGNORECASE)
_RE_ZIP_FILE = re.compile(r'^(.+?)\.zip(?:\.\d+)?$', re.IGNORECASE)


def _extract_filename(subject: str) -> str:
    m = _RE_QUOTED.search(subject)
    if m:
        return m.group(1).strip()
    tokens = subject.split()
    for tok in tokens:
        clean = tok.strip('"\'[]()')
        low = clean.lower()
        if (any(low.endswith(ext) for ext in VIDEO_EXTS)
                or _RE_7Z_SPLIT.match(clean) or _RE_7Z_SINGLE.match(clean)
                or _RE_RAR_PART.match(clean) or _RE_RAR_MAIN.match(clean)
                or _RE_RAR_OLD.match(clean) or _RE_GENERIC_SPLIT.match(clean)):
            return clean
    return subject.strip()


def _strip_ns(tag: str) -> str:
    if '}' in tag:
        return tag.split('}', 1)[1]
    return tag


def _extract_password_from_filename(vfs_path: str) -> str:
    base = os.path.basename((vfs_path or '').replace('\\', '/'))
    m = _RE_PW_BRACES.search(base)
    return m.group(1).strip() if m else ''


def parse_nzb_bytes(raw_data: bytes, vfs_path: str = "") -> dict:
    if not raw_data:
        raise ValueError("NZB file is empty or unreadable: {}".format(vfs_path))

    root = ET.fromstring(raw_data)
    password = ""
    all_files = []
    video_files = []
    archive_files = []
    unknown_files = []

    groups_7z = {}
    groups_rar_part = {}
    groups_rar_old = {}
    groups_split = {}

    for elem in root:
        tag_low = _strip_ns(elem.tag).lower()
        if tag_low == 'head':
            for meta in elem:
                if _strip_ns(meta.tag).lower() == 'meta':
                    mtype = (meta.attrib.get('type') or '').strip().lower()
                    if mtype == 'password' and meta.text and meta.text.strip():
                        password = meta.text.strip()
            continue

        if tag_low != 'file':
            continue

        subject = elem.attrib.get('subject', '')
        filename = _extract_filename(subject)
        segments = []
        total_bytes = 0

        for child in elem:
            if _strip_ns(child.tag).lower() == 'segments':
                for seg in child:
                    if _strip_ns(seg.tag).lower() != 'segment':
                        continue
                    msgid = (seg.text or '').strip()
                    if not msgid:
                        continue
                    try:
                        num = int(seg.attrib.get('number', '0'))
                    except ValueError:
                        num = 0
                    try:
                        bsize = int(seg.attrib.get('bytes', '0'))
                    except ValueError:
                        bsize = 0
                    segments.append({
                        'number': num,
                        'bytes': bsize,
                        'msgid': msgid,
                    })
                    total_bytes += bsize

        if not segments:
            continue

        segments.sort(key=lambda s: s['number'])
        entry = {
            'filename': filename,
            'subject': subject,
            'estimated_size': total_bytes,
            'segments': segments,
        }
        all_files.append(entry)

        low = filename.lower()
        if any(low.endswith(ext) for ext in IGNORE_EXTS) or ('.vol' in low and '.par2' in low):
            continue

        if any(low.endswith(ext) for ext in VIDEO_EXTS):
            video_files.append(entry)
            continue

        m = _RE_7Z_SPLIT.match(filename)
        if m:
            base_k = m.group(1).lower()
            vol_num = int(m.group(2))
            archive_files.append(entry)
            groups_7z.setdefault(base_k, {'name': m.group(1), 'items': []})['items'].append((vol_num, entry))
            continue

        m = _RE_7Z_SINGLE.match(filename)
        if m:
            base_k = filename.lower()
            archive_files.append(entry)
            groups_7z.setdefault(base_k, {'name': filename, 'items': []})['items'].append((0, entry))
            continue

        m = _RE_RAR_PART.match(filename)
        if m:
            base_k = m.group(1).lower()
            vol_num = int(m.group(2))
            archive_files.append(entry)
            groups_rar_part.setdefault(base_k, {'name': m.group(1) + '.rar', 'items': []})['items'].append((vol_num, entry))
            continue

        m = _RE_RAR_MAIN.match(filename)
        if m:
            base_k = m.group(1).lower()
            archive_files.append(entry)
            groups_rar_old.setdefault(base_k, {'name': filename, 'items': []})['items'].append(((-1, 0), entry))
            continue

        m = _RE_RAR_OLD.match(filename)
        if m:
            base_k = m.group(1).lower()
            sort_k = (ord(m.group(2).lower()), int(m.group(3)))
            archive_files.append(entry)
            groups_rar_old.setdefault(base_k, {'name': m.group(1) + '.rar', 'items': []})['items'].append((sort_k, entry))
            continue

        m = _RE_GENERIC_SPLIT.match(filename)
        if m:
            base_k = m.group(1).lower()
            vol_num = int(m.group(2))
            archive_files.append(entry)
            groups_split.setdefault(base_k, {'name': m.group(1), 'items': []})['items'].append((vol_num, entry))
            continue

        if _RE_ZIP_FILE.match(filename):
            archive_files.append(entry)
            continue

        if total_bytes >= 5 * 1024 * 1024:
            unknown_files.append(entry)

    if not password:
        password = _extract_password_from_filename(vfs_path)

    archive_sets = []
    for grp_type, grp_dict in (
        ('7z', groups_7z),
        ('rar', groups_rar_part),
        ('rar', groups_rar_old),
        ('split', groups_split),
    ):
        for g in grp_dict.values():
            g['items'].sort(key=lambda x: x[0])
            vols = [x[1] for x in g['items']]
            archive_sets.append({
                'name': g['name'],
                'archive_type': grp_type,
                'volumes': vols,
                'volume_count': len(vols),
                'estimated_size': sum(v['estimated_size'] for v in vols),
            })

    video_files.sort(key=lambda x: x['estimated_size'], reverse=True)
    archive_sets.sort(key=lambda x: x['estimated_size'], reverse=True)
    unknown_files.sort(key=lambda x: x['estimated_size'], reverse=True)
    all_files.sort(key=lambda x: x['estimated_size'], reverse=True)

    return {
        'video_files': video_files,
        'archive_files': archive_files,
        'archive_sets': archive_sets,
        'unknown_files': unknown_files,
        'all_files': all_files,
        'password': password,
    }


def parse_nzb_vfs(vfs_path: str) -> dict:
    f = xbmcvfs.File(vfs_path, 'rb')
    try:
        raw_data = f.readBytes()
    finally:
        f.close()
    return parse_nzb_bytes(bytes(raw_data), vfs_path=vfs_path)
