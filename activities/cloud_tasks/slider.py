"""Pure-Python slide-captcha offset solver for the cloud-drive cloud-exchange (ported from ydyp.js).

The official `/ycloud/auth-service/slide/getSlide` returns two PNGs (base64): a jigsaw piece
with alpha channel (`puzzle`) and the background (`picture`). The offset is the x position
inside the background whose masked pixels best correlate (zero-mean NCC) with the piece.

Kept dependency-free (stdlib zlib only) because the Android Chaquopy build has no numpy/OpenCV.
"""
from __future__ import annotations

import base64
import math
import struct
import zlib

_PNG_SIG = b'\x89PNG\r\n\x1a\n'


def _decode_png(data: bytes) -> tuple[int, int, bytes]:
    if len(data) < 8 or data[:8] != _PNG_SIG:
        raise ValueError('png: bad signature')
    pos = 8
    width = height = depth = color = interlace = 0
    palette = b''
    trans = b''
    idat: list[bytes] = []
    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos:pos + 4], 'big')
        kind = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if kind == b'IHDR':
            width, height, depth, color, _comp, _filt, interlace = struct.unpack('>IIBBBBB', body[:13])
        elif kind == b'PLTE':
            palette = body
        elif kind == b'tRNS':
            trans = body
        elif kind == b'IDAT':
            idat.append(body)
        elif kind == b'IEND':
            break
    if not width or not height or interlace != 0:
        raise ValueError('png: unsupported header')
    if color not in (0, 2, 3, 4, 6):
        raise ValueError('png: bad color type')
    raw = zlib.decompress(b''.join(idat))
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
    stride = (width * channels * depth + 7) >> 3
    bpp = max(1, (channels * depth + 7) >> 3)
    expected = (stride + 1) * height
    if len(raw) < expected:
        raise ValueError('png: incomplete scanlines')
    out = bytearray(width * height * 4)
    prev = bytearray(stride)
    pos = 0
    for y in range(height):
        filt = raw[pos]
        pos += 1
        cur = bytearray(raw[pos:pos + stride])
        pos += stride
        if filt == 1:
            for x in range(bpp, stride):
                cur[x] = (cur[x] + cur[x - bpp]) & 255
        elif filt == 2:
            for x in range(stride):
                cur[x] = (cur[x] + prev[x]) & 255
        elif filt == 3:
            for x in range(stride):
                left = cur[x - bpp] if x >= bpp else 0
                cur[x] = (cur[x] + ((left + prev[x]) >> 1)) & 255
        elif filt == 4:
            for x in range(stride):
                a = cur[x - bpp] if x >= bpp else 0
                b = prev[x]
                c = prev[x - bpp] if x >= bpp else 0
                sa = b - c
                sb = a - c
                pa, pb, pc = abs(sa), abs(sb), abs(sa + sb)
                pred = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                cur[x] = (cur[x] + pred) & 255
        elif filt != 0:
            raise ValueError('png: bad filter')
        prev = cur
        row = y * width * 4
        if color == 6:
            out[row:row + width * 4] = cur
        elif color == 2:
            for x in range(width):
                o = row + x * 4
                out[o:o + 3] = cur[x * 3:x * 3 + 3]
                out[o + 3] = 255
        elif color == 0:
            for x in range(width):
                v = cur[x]
                o = row + x * 4
                out[o:o + 4] = bytes((v, v, v, 255))
        elif color == 4:
            for x in range(width):
                v = cur[x * 2]
                o = row + x * 4
                out[o:o + 4] = bytes((v, v, v, cur[x * 2 + 1]))
        else:  # palette
            for x in range(width):
                if depth == 8:
                    idx = cur[x]
                else:
                    bit = x * depth
                    idx = (cur[bit >> 3] >> (8 - depth - (bit & 7))) & ((1 << depth) - 1)
                p = idx * 3
                r = palette[p] if p + 2 < len(palette) else 0
                g = palette[p + 1] if p + 2 < len(palette) else 0
                b = palette[p + 2] if p + 2 < len(palette) else 0
                a = trans[idx] if idx < len(trans) else 255
                o = row + x * 4
                out[o:o + 4] = bytes((r, g, b, a))
    return width, height, bytes(out)


def _decode_img(value: str) -> tuple[int, int, bytes]:
    text = str(value or '')
    if ',' in text[:100]:
        text = text.split(',', 1)[1]
    return _decode_png(base64.b64decode(text))


def slide_offset(puzzle_b64: str, picture_b64: str) -> int | None:
    """Return the x offset (px) of the puzzle piece inside the background, or None."""
    try:
        pw, ph, pz = _decode_img(puzzle_b64)
        bw, bh, bg = _decode_img(picture_b64)
    except Exception:
        return None

    mask = bytearray(pw * ph)
    any_pixel = False
    for y in range(ph):
        base = y * pw * 4
        for x in range(pw):
            if pz[base + x * 4 + 3] > 128:
                mask[y * pw + x] = 1
                any_pixel = True
    if not any_pixel:
        return None

    y0, y1, x0, x1 = ph, -1, pw, -1
    for y in range(ph):
        row = y * pw
        for x in range(pw):
            if mask[row + x]:
                if y < y0:
                    y0 = y
                if y > y1:
                    y1 = y
                if x < x0:
                    x0 = x
                if x > x1:
                    x1 = x
    y1 += 1
    x1 += 1
    piece_h, piece_w = y1 - y0, x1 - x0
    if piece_h > bh or piece_w > bw or y0 + piece_h > bh:
        return None

    pixels: list[tuple[int, int]] = []
    for yy in range(piece_h):
        row = (y0 + yy) * pw
        for xx in range(piece_w):
            if mask[row + x0 + xx]:
                pixels.append((y0 + yy, x0 + xx))
    n = len(pixels)
    if n < 100:
        return None

    pr = [0.0] * n
    pg = [0.0] * n
    pb = [0.0] * n
    for i, (py, px) in enumerate(pixels):
        o = (py * pw + px) * 4
        pr[i], pg[i], pb[i] = pz[o], pz[o + 1], pz[o + 2]
    mean_r, mean_g, mean_b = sum(pr) / n, sum(pg) / n, sum(pb) / n
    tr = [v - mean_r for v in pr]
    tg = [v - mean_g for v in pg]
    tb = [v - mean_b for v in pb]
    t_norm_sq = sum(a * a + b * b + c * c for a, b, c in zip(tr, tg, tb))
    if t_norm_sq < 1e-9:
        return None
    t_norm = math.sqrt(t_norm_sq)

    max_x = bw - piece_w
    best_score, best_x = -2.0, -1
    scores: list[float | None] = [None] * (max_x + 1)
    for cx in range(max_x + 1):
        sr = sg = sb = 0.0
        vals: list[float] = []
        for py, px in pixels:
            o = (py * bw + cx + (px - x0)) * 4
            r, g, b = bg[o], bg[o + 1], bg[o + 2]
            vals.append(r)
            vals.append(g)
            vals.append(b)
            sr += r
            sg += g
            sb += b
        mr, mg, mb = sr / n, sg / n, sb / n
        dot = norm_sq = 0.0
        for i in range(n):
            cr = vals[i * 3] - mr
            cg = vals[i * 3 + 1] - mg
            cb = vals[i * 3 + 2] - mb
            norm_sq += cr * cr + cg * cg + cb * cb
            dot += tr[i] * cr + tg[i] * cg + tb[i] * cb
        if norm_sq < 1e-9:
            continue
        score = dot / (t_norm * math.sqrt(norm_sq))
        scores[cx] = score
        if score > best_score:
            best_score, best_x = score, cx
    if best_x < 0:
        return None

    second = None
    for cx, score in enumerate(scores):
        if score is None or abs(cx - best_x) <= 10:
            continue
        if second is None or score > second:
            second = score
    _margin = best_score - (0.0 if second is None else second)
    if best_score < 0.35 or _margin < 0.08:
        # low confidence; still return the best candidate like the JS script does
        pass
    offset = best_x - x0
    if offset < 0 or offset > bw:
        return None
    return int(offset)
