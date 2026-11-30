# -*- coding: utf-8 -*-
"""NZB XML parser supporting Kodi VFS paths (local, USB, SMB, NFS, etc.)."""

import re
import xml.etree.ElementTree as ET
import xbmcvfs

VIDEO_EXTS = (
    '.mkv', '.mp4', '.avi', '.ts', '.m2ts', '.mov',
    '.wmv', '.webm', '.m4v', '.mpg', '.mpeg', '.flv'
)
ARCHIVE_EXTS = ('.rar', '.r00', '.r01', '.7z', '.zip')

_RE_QUOTED = re.compile(r'"([^"]+)"')


def _extract_filename(subject: str) -> str:
    m = _RE_QUOTED.search(subject)
    if m:
        return m.group(1).strip()
    tokens = subject.split()
    for tok in tokens:
        low = tok.lower().strip('"\'[]()')
        if any(low.endswith(ext) for ext in VIDEO_EXTS + ARCHIVE_EXTS):
            return tok.strip('"\'[]()')
    return subject.strip()


def _strip_ns(tag: str) -> str:
    if '}' in tag:
        return tag.split('}', 1)[1]
    return tag


def parse_nzb_vfs(vfs_path: str) -> dict:
    f = xbmcvfs.File(vfs_path, 'rb')
    try:
        raw_data = f.readBytes()
    finally:
        f.close()

    if not raw_data:
        raise ValueError("NZB file is empty or unreadable: {}".format(vfs_path))

    root = ET.fromstring(raw_data)
    all_files = []
    video_files = []
    archive_files = []

    for elem in root:
        if _strip_ns(elem.tag).lower() != 'file':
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
        if any(low.endswith(ext) for ext in VIDEO_EXTS):
            video_files.append(entry)
        elif any(low.endswith(ext) for ext in ARCHIVE_EXTS) or '.part0' in low or '.part1' in low:
            archive_files.append(entry)

    video_files.sort(key=lambda x: x['estimated_size'], reverse=True)
    all_files.sort(key=lambda x: x['estimated_size'], reverse=True)

    return {
        'video_files': video_files,
        'archive_files': archive_files,
        'all_files': all_files,
    }
