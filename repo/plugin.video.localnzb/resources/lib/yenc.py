# -*- coding: utf-8 -*-
"""Fast pure-Python yEnc decoder for Usenet NNTP article bodies."""

import re

_YENC_NORMAL_TABLE = bytes((i - 42) & 0xFF for i in range(256))
_YENC_ESCAPE_TABLE = bytes((i - 106) & 0xFF for i in range(256))

_RE_KV = re.compile(rb'(\w+)=([^\s]+)')
_RE_NAME = re.compile(rb'\bname=(.+)$')


def _parse_header_line(line: bytes) -> dict:
    info = {}
    name_match = _RE_NAME.search(line)
    if name_match:
        info['name'] = name_match.group(1).strip().decode('utf-8', errors='replace')
        line = line[:name_match.start()]
    for k, v in _RE_KV.findall(line):
        key = k.decode('ascii', errors='ignore')
        val = v.decode('ascii', errors='ignore')
        if key in ('size', 'line', 'part', 'total', 'begin', 'end'):
            try:
                info[key] = int(val)
            except ValueError:
                info[key] = val
        else:
            info[key] = val
    return info


def decode_yenc(raw_body: bytes):
    lines = raw_body.splitlines()
    meta = {}
    data_chunks = []
    in_data = False

    for line in lines:
        if not line:
            continue
        if line.startswith(b'..'):
            line = line[1:]

        if line.startswith(b'=ybegin '):
            meta.update(_parse_header_line(line[8:]))
            in_data = True
            continue
        if line.startswith(b'=ypart '):
            meta.update(_parse_header_line(line[7:]))
            in_data = True
            continue
        if line.startswith(b'=yend '):
            end_meta = _parse_header_line(line[6:])
            if 'size' in end_meta:
                meta['part_size'] = end_meta['size']
            break

        if in_data:
            data_chunks.append(line)

    if not data_chunks:
        return b'', meta

    joined = b''.join(data_chunks)

    if b'=' not in joined:
        return joined.translate(_YENC_NORMAL_TABLE), meta

    parts = joined.split(b'=')
    out = bytearray(parts[0].translate(_YENC_NORMAL_TABLE))
    for seg in parts[1:]:
        if not seg:
            continue
        out.append((seg[0] - 106) & 0xFF)
        if len(seg) > 1:
            out.extend(seg[1:].translate(_YENC_NORMAL_TABLE))

    return bytes(out), meta
