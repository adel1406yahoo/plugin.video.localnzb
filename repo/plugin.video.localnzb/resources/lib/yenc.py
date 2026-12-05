# -*- coding: utf-8 -*-
"""High-speed pure-Python yEnc decoder using single-pass C translate + length verification."""

import re

_YENC_NORMAL_TABLE = bytes((i - 42) & 0xFF for i in range(256))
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
    meta = {}
    if not raw_body:
        return b'', meta

    p = 0
    data_start = 0
    found_header = False
    for _ in range(6):
        nl = raw_body.find(b'\n', p)
        if nl == -1:
            break
        line = raw_body[p:nl].rstrip(b'\r')
        p = nl + 1
        if not line:
            continue
        if line.startswith(b'..'):
            line = line[1:]
        if line.startswith(b'=ybegin '):
            meta.update(_parse_header_line(line[8:]))
            data_start = p
            found_header = True
        elif line.startswith(b'=ypart '):
            meta.update(_parse_header_line(line[7:]))
            data_start = p
            found_header = True
        elif found_header:
            break

    if not found_header:
        return b'', meta

    end_idx = raw_body.rfind(b'\n=yend ')
    if end_idx != -1 and end_idx >= data_start:
        end_line = raw_body[end_idx + 1:].split(b'\n', 1)[0].rstrip(b'\r')
        end_meta = _parse_header_line(end_line[6:])
        if 'size' in end_meta:
            meta['part_size'] = end_meta['size']
        body = raw_body[data_start:end_idx]
    elif raw_body[data_start:].startswith(b'=yend '):
        end_line = raw_body[data_start:].split(b'\n', 1)[0].rstrip(b'\r')
        end_meta = _parse_header_line(end_line[6:])
        if 'size' in end_meta:
            meta['part_size'] = end_meta['size']
        return b'', meta
    else:
        body = raw_body[data_start:]

    if not body:
        return b'', meta

    # Compute expected decoded part length when declared in =yend / =ypart
    expected_len = None
    if isinstance(meta.get('part_size'), int) and meta['part_size'] > 0:
        expected_len = meta['part_size']
    elif isinstance(meta.get('begin'), int) and isinstance(meta.get('end'), int):
        expected_len = meta['end'] - meta['begin'] + 1
    elif 'part' not in meta and isinstance(meta.get('size'), int) and meta['size'] > 0:
        expected_len = meta['size']

    # Unstuff NNTP leading double-dots in C
    if b'\n..' in body:
        body = body.replace(b'\n..', b'\n.')
    if body.startswith(b'..'):
        body = body[1:]

    # Single C pass: strip \r\n AND shift -42
    t = body.translate(_YENC_NORMAL_TABLE, b'\r\n')
    if b'\x13' not in t:
        return t, meta

    # Fast path for the 4 mandatory yEnc escapes (NUL, LF, CR, '=')
    t4 = (
        t.replace(b'\x13\x16', b'\xd6')
         .replace(b'\x13\x20', b'\xe0')
         .replace(b'\x13\x23', b'\xe3')
    )
    if expected_len is not None:
        t4_final = t4.replace(b'\x13\x53', b'\x13')
        if len(t4_final) == expected_len:
            return t4_final, meta
        # Try optional escapes (TAB, SPACE, DOT) on t4 before replacing \x13\x53
        t7 = (
            t4.replace(b'\x13\x1f', b'\xdf')
              .replace(b'\x13\x36', b'\xf6')
              .replace(b'\x13\x44', b'\x04')
              .replace(b'\x13\x53', b'\x13')
        )
        if len(t7) == expected_len:
            return t7, meta
    else:
        if t4.count(b'\x13') == t4.count(b'\x13\x53'):
            return t4.replace(b'\x13\x53', b'\x13'), meta
        t7 = (
            t4.replace(b'\x13\x1f', b'\xdf')
              .replace(b'\x13\x36', b'\xf6')
              .replace(b'\x13\x44', b'\x04')
        )
        if t7.count(b'\x13') == t7.count(b'\x13\x53'):
            return t7.replace(b'\x13\x53', b'\x13'), meta

    # General fallback for any exotic escaped byte
    clean = body.replace(b'\r', b'').replace(b'\n', b'')
    parts = clean.split(b'=')
    out = bytearray(parts[0].translate(_YENC_NORMAL_TABLE))
    for seg in parts[1:]:
        if not seg:
            continue
        out.append((seg[0] - 106) & 0xFF)
        if len(seg) > 1:
            out.extend(seg[1:].translate(_YENC_NORMAL_TABLE))
    return bytes(out), meta
