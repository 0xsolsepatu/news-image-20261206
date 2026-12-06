#!/usr/bin/env python3
"""news-image-20261206: draw one front page summing up the world news of
Sunday 6 December 2026 and write it to /output/entry.png.

Pure standard library. The program ships its own PNG encoder and its own
TrueType glyph rasterizer (DejaVu fonts ship in fonts/ next to this file),
so the image is drawn by this code, with no network and no image library.
Output is fully deterministic: fixed content, fixed layout, no timestamps.
"""

import os
import struct
import sys
import zlib

W, H = 1024, 1024
OUT_NAME = "entry.png"

# ---------------------------------------------------------------- PNG writer

def _chunk(tag, data):
    out = struct.pack(">I", len(data)) + tag + data
    out += struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    return out


def write_png(path, rgb, w, h):
    """rgb: bytes of w*h*3. Deterministic: zlib level 9, filter 0."""
    raw = bytearray()
    stride = w * 3
    for y in range(h):
        raw.append(0)
        raw += rgb[y * stride:(y + 1) * stride]
    comp = zlib.compress(bytes(raw), 9)
    png = b"\x89PNG\r\n\x1a\n"
    png += _chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
    png += _chunk(b"IDAT", comp)
    png += _chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(png)


# ---------------------------------------------------------------- TrueType font

def _u16(b, o):
    return struct.unpack_from(">H", b, o)[0]


def _i16(b, o):
    return struct.unpack_from(">h", b, o)[0]


def _u32(b, o):
    return struct.unpack_from(">I", b, o)[0]


class Font:
    """Minimal TrueType reader: cmap format 4, glyf outlines, hmtx advances."""

    def __init__(self, path):
        with open(path, "rb") as f:
            self.data = f.read()
        d = self.data
        ntab = _u16(d, 4)
        self.tables = {}
        for i in range(ntab):
            off = 12 + i * 16
            tag = d[off:off + 4].decode("latin-1")
            self.tables[tag] = (_u32(d, off + 8), _u32(d, off + 12))
        head_off, _ = self.tables["head"]
        self.units_per_em = _u16(d, head_off + 18)
        self.index_to_loc = _i16(d, head_off + 50)
        maxp_off, _ = self.tables["maxp"]
        self.num_glyphs = _u16(d, maxp_off + 4)
        hhea_off, _ = self.tables["hhea"]
        self.num_hmetrics = _u16(d, hhea_off + 34)
        self._load_cmap()
        self._load_hmtx()
        self._load_loca()
        self._glyph_cache = {}
        self._bitmap_cache = {}

    def _table(self, tag):
        off, ln = self.tables[tag]
        return self.data[off:off + ln]

    def _load_cmap(self):
        cmap = self._table("cmap")
        nsub = _u16(cmap, 2)
        fmt4 = None
        for i in range(nsub):
            plat, enc, sub_off = _u16(cmap, 4 + i * 8), _u16(cmap, 6 + i * 8), _u32(cmap, 8 + i * 8)
            if _u16(cmap, sub_off) == 4:
                if plat == 3 and enc == 1:
                    fmt4 = sub_off
                    break
                if fmt4 is None:
                    fmt4 = sub_off
        if fmt4 is None:
            raise ValueError("no format-4 cmap")
        o = fmt4
        seg_count = _u16(cmap, o + 6) // 2
        end_off = o + 14
        start_off = end_off + 2 * seg_count + 2
        delta_off = start_off + 2 * seg_count
        range_off = delta_off + 2 * seg_count
        self.cmap = {}
        for s in range(seg_count):
            end = _u16(cmap, end_off + 2 * s)
            start = _u16(cmap, start_off + 2 * s)
            delta = _i16(cmap, delta_off + 2 * s)
            ro = _u16(cmap, range_off + 2 * s)
            if start == 0xFFFF and end == 0xFFFF:
                break
            for code in range(start, end + 1):
                if ro == 0:
                    glyph = (code + delta) & 0xFFFF
                else:
                    addr = range_off + 2 * s + ro + 2 * (code - start)
                    glyph = _u16(cmap, addr)
                    if glyph:
                        glyph = (glyph + delta) & 0xFFFF
                if glyph:
                    self.cmap[code] = glyph

    def _load_hmtx(self):
        hmtx = self._table("hmtx")
        self.advances = []
        for i in range(self.num_hmetrics):
            self.advances.append(_u16(hmtx, i * 4))
        last = self.advances[-1] if self.advances else 0
        while len(self.advances) < self.num_glyphs:
            self.advances.append(last)

    def _load_loca(self):
        loca = self._table("loca")
        self.loca = []
        if self.index_to_loc == 0:
            for i in range(self.num_glyphs + 1):
                self.loca.append(_u16(loca, i * 2) * 2)
        else:
            for i in range(self.num_glyphs + 1):
                self.loca.append(_u32(loca, i * 4))

    def glyph_index(self, ch):
        return self.cmap.get(ord(ch), 0)

    def advance(self, gid):
        return self.advances[gid] if gid < len(self.advances) else 0

    def text_width(self, text, size, tracking=0.0):
        scale = size / self.units_per_em
        total = 0.0
        for ch in text:
            total += self.advance(self.glyph_index(ch)) * scale + tracking
        return total - tracking if text else 0.0

    # -- glyph outlines -------------------------------------------------
    def outline(self, gid):
        """Return a list of contours; each contour is a list of points
        (x, y, on_curve) in font units, y up."""
        if gid in self._glyph_cache:
            return self._glyph_cache[gid]
        glyf = self._table("glyf")
        g0, g1 = self.loca[gid], self.loca[gid + 1]
        if g1 <= g0:
            self._glyph_cache[gid] = []
            return []
        contours = self._parse_simple(glyf, g0, g1, 0, 0)
        self._glyph_cache[gid] = contours
        return contours

    def _parse_simple(self, glyf, g0, g1, dx, dy):
        ncont = _i16(glyf, g0)
        if ncont < 0:
            return self._parse_composite(glyf, g0, dx, dy)
        if ncont == 0:
            return []
        end_pts = [_u16(glyf, g0 + 10 + 2 * i) for i in range(ncont)]
        npts = end_pts[-1] + 1
        ins_len = _u16(glyf, g0 + 10 + 2 * ncont)
        p = g0 + 10 + 2 * ncont + 2 + ins_len
        flags = []
        while len(flags) < npts:
            fl = glyf[p]
            p += 1
            flags.append(fl)
            if fl & 0x08:
                rep = glyf[p]
                p += 1
                flags.extend([fl] * rep)
        xs = []
        x = 0
        for fl in flags:
            if fl & 0x02:
                d = glyf[p]
                p += 1
                x += d if (fl & 0x10) else -d
            elif not (fl & 0x10):
                x += _i16(glyf, p)
                p += 2
            xs.append(x)
        ys = []
        y = 0
        for fl in flags:
            if fl & 0x04:
                d = glyf[p]
                p += 1
                y += d if (fl & 0x20) else -d
            elif not (fl & 0x20):
                y += _i16(glyf, p)
                p += 2
            ys.append(y)
        contours = []
        start = 0
        for end in end_pts:
            pts = [(xs[i] + dx, ys[i] + dy, bool(flags[i] & 0x01))
                   for i in range(start, end + 1)]
            contours.append(pts)
            start = end + 1
        return contours

    def _parse_composite(self, glyf, g0, dx, dy):
        p = g0 + 10
        out = []
        while True:
            comp_flags, comp_gid = _u16(glyf, p), _u16(glyf, p + 2)
            p += 4
            if comp_flags & 0x0001:
                ax = _i16(glyf, p)
                ay = _i16(glyf, p + 2)
                p += 4
            else:
                ax = glyf[p] if (comp_flags & 0x0002) else -glyf[p]
                ay = glyf[p + 1] if (comp_flags & 0x0004) else -glyf[p + 1]
                p += 2
            sx = sy = 1.0
            if comp_flags & 0x0008:
                sx = _i16(glyf, p) / 16384.0
                sy = sx
                p += 2
            elif comp_flags & 0x0040:
                sx = _i16(glyf, p) / 16384.0
                sy = _i16(glyf, p + 2) / 16384.0
                p += 4
            elif comp_flags & 0x0080:
                sx = _i16(glyf, p) / 16384.0
                p += 2
                p += 2  # 0x01
                sy = _i16(glyf, p) / 16384.0
                p += 2
                p += 2  # 0x10
            sub = self.outline(comp_gid)
            for contour in sub:
                out.append([(x * sx + dx + ax, y * sy + dy + ay, on)
                            for (x, y, on) in contour])
            if not (comp_flags & 0x0020):
                break
        return out

# ---------------------------------------------------------------- rasterizer

SS = 4  # supersampling factor for antialiasing


def _flatten(contour):
    """Expand a contour of (x, y, on_curve) into a list of line segments
    (x0, y0, x1, y1) in pixel space (y down already applied by caller)."""
    pts = list(contour)
    n = len(pts)
    if n == 0:
        return []
    # Rotate so the contour starts on-curve.
    if not pts[0][2]:
        for i in range(n):
            if pts[i][2]:
                pts = pts[i:] + pts[:i]
                break
        else:
            # All off-curve: implied on-curve midpoints close the loop.
            pts = [((pts[-1][0] + pts[0][0]) / 2, (pts[-1][1] + pts[0][1]) / 2, True)] + pts
            n = len(pts)
    segs = []
    cur = pts[0]
    i = 1
    while i <= n:
        nxt = pts[i % n]
        if nxt[2]:
            segs.append((cur[0], cur[1], nxt[0], nxt[1]))
            cur = nxt
            i += 1
        else:
            after = pts[(i + 1) % n]
            if after[2]:
                end = after
                i += 2
            else:
                end = ((nxt[0] + after[0]) / 2, (nxt[1] + after[1]) / 2, True)
                i += 1
            # Quadratic Bezier cur -> nxt -> end, fixed 12 steps.
            x0, y0 = cur[0], cur[1]
            cx, cy = nxt[0], nxt[1]
            x1, y1 = end[0], end[1]
            px, py = x0, y0
            for s in range(1, 13):
                t = s / 12.0
                mt = 1 - t
                qx = mt * mt * x0 + 2 * mt * t * cx + t * t * x1
                qy = mt * mt * y0 + 2 * mt * t * cy + t * t * y1
                segs.append((px, py, qx, qy))
                px, py = qx, qy
            cur = end
    return segs


def _rasterize_glyph(font, gid, size):
    """Return (bitmap, left, top, width, height): coverage 0..255 per pixel,
    left/top = pixel offset of the bitmap's top-left relative to the
    glyph origin (baseline, left side bearing)."""
    contours = font.outline(gid)
    if not contours:
        return None
    scale = size / font.units_per_em
    all_segs = []
    minx = miny = 1e18
    maxx = maxy = -1e18
    for contour in contours:
        px = [(x * scale, -y * scale, on) for (x, y, on) in contour]
        for (x, y, _) in px:
            minx = min(minx, x)
            maxx = max(maxx, x)
            miny = min(miny, y)
            maxy = max(maxy, y)
        all_segs.extend(_flatten(px))
    if not all_segs:
        return None
    left = int(minx // 1)
    top = int(miny // 1)
    gw = int(maxx // 1) - left + 2
    gh = int(maxy // 1) - top + 2
    if gw <= 0 or gh <= 0 or gw > 400 or gh > 400:
        return None
    # Supersampled scanline fill with nonzero winding.
    sw, sh = gw * SS, gh * SS
    cover = bytearray(sw * sh)
    for (x0, y0, x1, y1) in all_segs:
        sx0 = (x0 - left) * SS
        sy0 = (y0 - top) * SS
        sx1 = (x1 - left) * SS
        sy1 = (y1 - top) * SS
        if sy0 == sy1:
            continue
        lo, hi = (sy0, sy1) if sy0 < sy1 else (sy1, sy0)
        direction = 1 if sy1 > sy0 else -1
        y_start = max(0, int(lo // 1))
        y_end = min(sh, int(hi // 1) + 1)
        for yy in range(y_start, y_end):
            yc = yy + 0.5
            if not (lo <= yc < hi):
                continue
            t = (yc - sy0) / (sy1 - sy0)
            xc = sx0 + t * (sx1 - sx0)
            xi = int(xc // 1)
            if 0 <= xi < sw:
                cover[yy * sw + xi] = (cover[yy * sw + xi] + direction) & 0xFF
    # Resolve winding per supersampled row, carrying the winding count
    # across the whole row, then downsample.
    bitmap = bytearray(gw * gh)
    for sy in range(sh):
        wind = 0
        row = sy * sw
        py = sy // SS
        for sx in range(sw):
            v = cover[row + sx]
            wind += v if v < 128 else v - 256
            if wind != 0:
                bitmap[py * gw + sx // SS] += 1
    for i in range(gw * gh):
        bitmap[i] = (bitmap[i] * 255) // (SS * SS)
    return (bytes(bitmap), left, top, gw, gh)


class TextFace:
    def __init__(self, font, size):
        self.font = font
        self.size = size
        self.scale = size / font.units_per_em
        self._cache = {}

    def glyph(self, ch):
        gid = self.font.glyph_index(ch)
        key = (gid, self.size)
        if key not in self._cache:
            self._cache[key] = _rasterize_glyph(self.font, gid, self.size)
        return self._cache[key]

    def width(self, text, tracking=0.0):
        return self.font.text_width(text, self.size, tracking)

    def draw(self, canvas, x, baseline_y, text, color, tracking=0.0):
        cx = x
        for ch in text:
            g = self.glyph(ch)
            if g is not None:
                bitmap, left, top, gw, gh = g
                canvas.blit_alpha(bitmap, gw, gh,
                                 int(round(cx)) + left,
                                 int(round(baseline_y)) + top, color)
            cx += self.font.advance(self.font.glyph_index(ch)) * self.scale + tracking
        return cx


def wrap_text(face, text, max_w, tracking=0.0):
    words = text.split(" ")
    lines = []
    cur = ""
    for word in words:
        trial = word if not cur else cur + " " + word
        if face.width(trial, tracking) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


# ---------------------------------------------------------------- canvas

class Canvas:
    def __init__(self, w, h, bg):
        self.w, self.h = w, h
        self.px = bytearray(bg) * (w * h)

    def set(self, x, y, color):
        if 0 <= x < self.w and 0 <= y < self.h:
            i = (y * self.w + x) * 3
            self.px[i:i + 3] = bytes(color)

    def blend(self, x, y, color, alpha):
        if 0 <= x < self.w and 0 <= y < self.h and alpha > 0:
            i = (y * self.w + x) * 3
            a = alpha / 255.0
            for c in range(3):
                self.px[i + c] = int(self.px[i + c] * (1 - a) + color[c] * a)

    def blit_alpha(self, bitmap, gw, gh, x0, y0, color):
        for yy in range(gh):
            y = y0 + yy
            if y < 0 or y >= self.h:
                continue
            row = yy * gw
            for xx in range(gw):
                a = bitmap[row + xx]
                if a:
                    self.blend(x0 + xx, y, color, a)

    def rect(self, x, y, w, h, color):
        x, y, w, h = int(x), int(y), int(w), int(h)
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(self.w, x + w), min(self.h, y + h)
        for yy in range(y0, y1):
            i = (yy * self.w + x0) * 3
            self.px[i:(y1 - y0) * 0 + i + (x1 - x0) * 3] = bytes(color) * (x1 - x0)

    def hline(self, x0, x1, y, color, thick=1):
        for t in range(thick):
            self.rect(x0, y + t, x1 - x0, 1, color)

    def vline(self, x, y0, y1, color, thick=1):
        for t in range(thick):
            self.rect(x + t, y0, 1, y1 - y0, color)

    def vgrad(self, x, y, w, h, top, bottom):
        for yy in range(h):
            t = yy / max(1, h - 1)
            c = tuple(int(top[i] * (1 - t) + bottom[i] * t) for i in range(3))
            self.rect(x, y + yy, w, 1, c)

    def circle(self, cx, cy, r, color):
        cx, cy, r = int(cx), int(cy), int(r)
        for yy in range(cy - r, cy + r + 1):
            dy = yy - cy
            dx = int((r * r - dy * dy) ** 0.5) if abs(dy) <= r else -1
            if dx >= 0:
                self.rect(cx - dx, yy, 2 * dx + 1, 1, color)

    def polygon(self, points, color):
        """Scanline fill of a simple polygon (even-odd)."""
        if len(points) < 3:
            return
        ys = [p[1] for p in points]
        y0, y1 = max(0, int(min(ys))), min(self.h - 1, int(max(ys)) + 1)
        n = len(points)
        for yy in range(y0, y1 + 1):
            xs = []
            for i in range(n):
                x0, y0p = points[i]
                x1, y1p = points[(i + 1) % n]
                if (y0p <= yy < y1p) or (y1p <= yy < y0p):
                    t = (yy + 0.5 - y0p) / (y1p - y0p)
                    xs.append(x0 + t * (x1 - x0))
            xs.sort()
            for k in range(0, len(xs) - 1, 2):
                xa, xb = int(xs[k]), int(xs[k + 1])
                self.rect(xa, yy, max(0, xb - xa), 1, color)

    def line(self, x0, y0, x1, y1, color, thick=1):
        x0, y0, x1, y1 = int(x0), int(y0), int(x1), int(y1)
        dx, dy = abs(x1 - x0), abs(y1 - y0)
        steps = max(dx, dy, 1)
        for s in range(steps + 1):
            t = s / steps
            x = int(x0 + (x1 - x0) * t)
            y = int(y0 + (y1 - y0) * t)
            self.rect(x, y, thick, thick, color)

# ---------------------------------------------------------------- palette

PAPER = (247, 243, 234)
INK = (24, 24, 22)
MUTED = (96, 92, 84)
RULE = (24, 24, 22)
NAVY = (20, 33, 61)
RED = (178, 34, 34)
BLUE = (31, 84, 148)
GOLD = (176, 124, 24)
GREEN = (46, 110, 62)
TEAL = (18, 110, 110)
CARD_BG = (255, 255, 255)
SKY_TOP = (38, 54, 96)
SKY_BOT = (214, 128, 64)

MARGIN = 28
CW = W - 2 * MARGIN  # 968


# ---------------------------------------------------------------- icons

def icon_flame(cv, x, y, s, c1, c2):
    cv.polygon([(x + s * 0.5, y), (x + s * 0.95, y + s * 0.55),
                (x + s * 0.8, y + s), (x + s * 0.2, y + s),
                (x + s * 0.05, y + s * 0.55)], c1)
    cv.polygon([(x + s * 0.5, y + s * 0.38), (x + s * 0.72, y + s * 0.68),
                (x + s * 0.62, y + s * 0.9), (x + s * 0.38, y + s * 0.9),
                (x + s * 0.28, y + s * 0.68)], c2)


def icon_mountain(cv, x, y, s, c1, c2):
    cv.polygon([(x, y + s), (x + s * 0.38, y + s * 0.1), (x + s * 0.62, y + s * 0.55),
                (x + s * 0.8, y + s * 0.25), (x + s, y + s)], c1)
    cv.polygon([(x + s * 0.38, y + s * 0.1), (x + s * 0.5, y + s * 0.35),
                (x + s * 0.28, y + s * 0.35)], (255, 255, 255))
    cv.circle(x + s * 0.72, y + s * 0.72, max(2, s // 12), c2)
    cv.circle(x + s * 0.55, y + s * 0.82, max(2, s // 12), c2)


def icon_rocket(cv, x, y, s, c1, c2):
    cv.polygon([(x + s * 0.5, y), (x + s * 0.72, y + s * 0.45),
                (x + s * 0.62, y + s * 0.62), (x + s * 0.38, y + s * 0.62),
                (x + s * 0.28, y + s * 0.45)], c1)
    cv.polygon([(x + s * 0.28, y + s * 0.45), (x + s * 0.1, y + s * 0.75),
                (x + s * 0.34, y + s * 0.62)], c2)
    cv.polygon([(x + s * 0.72, y + s * 0.45), (x + s * 0.9, y + s * 0.75),
                (x + s * 0.66, y + s * 0.62)], c2)
    cv.polygon([(x + s * 0.5, y + s * 0.62), (x + s * 0.62, y + s * 0.85),
                (x + s * 0.5, y + s), (x + s * 0.38, y + s * 0.85)], (232, 126, 32))
    cv.circle(x + s // 2, y + s // 3, max(2, s // 10), (255, 255, 255))


def icon_shield(cv, x, y, s, c1, c2):
    cv.polygon([(x + s * 0.5, y), (x + s * 0.95, y + s * 0.18),
                (x + s * 0.88, y + s * 0.62), (x + s * 0.5, y + s),
                (x + s * 0.12, y + s * 0.62), (x + s * 0.05, y + s * 0.18)], c1)
    cv.line(x + s * 0.3, y + s * 0.5, x + s * 0.46, y + s * 0.68, c2, 3)
    cv.line(x + s * 0.46, y + s * 0.68, x + s * 0.74, y + s * 0.32, c2, 3)


def icon_capitol(cv, x, y, s, c1, c2):
    cx = x + s // 2
    cv.circle(cx, y + s * 0.3, s // 5, c1)
    cv.rect(x + s * 0.18, y + s * 0.42, int(s * 0.64), s // 10, c1)
    for i in range(4):
        px = x + int(s * (0.2 + i * 0.18))
        cv.rect(px, y + s * 0.52, s // 12, int(s * 0.32), c1)
    cv.rect(x + s * 0.12, y + s * 0.84, int(s * 0.76), s // 10, c1)
    cv.rect(x + s * 0.08, y + s * 0.94, int(s * 0.84), max(2, s // 16), c2)


def icon_plane(cv, x, y, s, c1, c2):
    cv.polygon([(x, y + s * 0.62), (x + s * 0.55, y + s * 0.5),
                (x + s, y + s * 0.18), (x + s * 0.82, y + s * 0.5),
                (x + s * 0.62, y + s * 0.62), (x + s * 0.7, y + s * 0.82),
                (x + s * 0.55, y + s * 0.72), (x + s * 0.3, y + s * 0.78),
                (x + s * 0.32, y + s * 0.66)], c1)
    cv.circle(x + int(s * 0.86), y + int(s * 0.34), max(2, s // 14), c2)


# ---------------------------------------------------------------- lead illustration

def draw_lead_scene(cv, x, y, w, h):
    """Dusk over a flagpole: sky gradient, low sun, US flag, fence line."""
    cv.vgrad(x, y, w, h, SKY_TOP, SKY_BOT)
    cv.circle(x + int(w * 0.78), y + int(h * 0.34), 26, (244, 196, 110))
    cv.circle(x + int(w * 0.78), y + int(h * 0.34), 20, (250, 214, 140))
    # distant hills
    cv.polygon([(x, y + h), (x, y + int(h * 0.72)), (x + int(w * 0.35), y + int(h * 0.6)),
                (x + int(w * 0.7), y + int(h * 0.74)), (x + w, y + int(h * 0.66)),
                (x + w, y + h)], (30, 32, 54))
    # ground
    cv.rect(x, y + int(h * 0.82), w, h - int(h * 0.82), (22, 22, 30))
    # flagpole
    px = x + int(w * 0.22)
    cv.rect(px, y + int(h * 0.1), 5, int(h * 0.74), (210, 208, 200))
    cv.circle(px + 2, y + int(h * 0.1), 5, (232, 200, 90))
    # flag: 13 stripes simplified to 7 bands, blue canton with star dots
    fx, fy = px + 5, y + int(h * 0.12)
    fw, fh = int(w * 0.42), int(h * 0.3)
    for i in range(7):
        col = (178, 34, 52) if i % 2 == 0 else (240, 240, 235)
        cv.rect(fx, fy + i * fh // 7, fw, fh // 7 + 1, col)
    cv.rect(fx, fy, int(fw * 0.42), int(fh * 0.55), (28, 44, 96))
    for r in range(3):
        for c in range(4):
            cv.circle(fx + 8 + c * 13, fy + 8 + r * 11, 2, (240, 240, 235))
    # fence silhouettes
    for i in range(9):
        bx = x + int(w * 0.6) + i * 18
        cv.rect(bx, y + int(h * 0.72), 4, int(h * 0.12), (18, 18, 24))
    cv.rect(x + int(w * 0.6), y + int(h * 0.72), 9 * 18, 4, (18, 18, 24))
    # caption bar
    cv.rect(x, y + h - 26, w, 26, (0, 0, 0))
    return y + h - 26


# ---------------------------------------------------------------- content

LEAD = {
    "kicker": "LEAD STORY  |  UNITED STATES",
    "headline": "FIRST U.S. MILITARY EXECUTION SINCE 1961",
    "deck": ("Nidal Hasan, the Army major who killed 13 people at Fort Hood "
             "in 2009, was executed by firing squad on Saturday - the first "
             "U.S. military execution in 65 years."),
    "source": "BBC  |  6 DEC 2026",
}

CARDS = [
    {"kicker": "CHINA  |  DISASTER", "color": RED, "icon": "flame",
     "headline": "Tunnel fire kills 26 in Fujian",
     "body": ("A truck caught fire in the Jikeng Tunnel in Ningde, trapping "
              "drivers in smoke. The driver was detained."),
     "source": "XINHUA  |  6 DEC"},
    {"kicker": "PAKISTAN  |  SECURITY", "color": GOLD, "icon": "mountain",
     "headline": "Mine attack kills 8, hostages freed",
     "body": ("Militants hit Barrick's Reko Diq mine: an Australian and two "
              "South Africans among the dead. All seven gunmen killed."),
     "source": "SCMP  |  6 DEC"},
    {"kicker": "MIDDLE EAST  |  CONFLICT", "color": NAVY, "icon": "rocket",
     "headline": "Saudi strikes back at Houthis",
     "body": ("Riyadh answers Houthi threats to the capital as fears grow "
              "of a wider U.S.-Iran war."),
     "source": "REUTERS  |  6 DEC"},
    {"kicker": "UKRAINE  |  WAR", "color": BLUE, "icon": "shield",
     "headline": "MI6: 600,000 Russians killed",
     "body": ("Britain's spy chief puts Russia's dead above 600,000 and "
              "warns AI is supercharging disinformation."),
     "source": "REUTERS  |  6 DEC"},
    {"kicker": "WASHINGTON  |  POLITICS", "color": TEAL, "icon": "capitol",
     "headline": "Waltz named press secretary",
     "body": ("Trump picks UN ambassador Mike Waltz for the White House "
              "podium; Hegseth seeks a $1.5 trillion Pentagon budget."),
     "source": "REUTERS  |  6 DEC"},
    {"kicker": "THE GULF  |  MARKETS", "color": GREEN, "icon": "plane",
     "headline": "F-16 down; Bitcoin slides",
     "body": ("A U.S. jet crashed by the Strait of Hormuz and its pilot was "
              "rescued; Bitcoin fell below $41,000."),
     "source": "WSJ / INSHORTS  |  6 DEC"},
]

ALSO = ("ALSO TODAY:  15,000 gather at Bondi Beach a year after the Hanukkah "
       "attack  |  Bolsonaro leaves hospital in Brasilia  |  Man Utd beat "
       "Coventry 3-1  |  Heavy rain floods Gaza tent camps")

FOOTER = ("All stories first reported 6 December 2026  -  Sources: Reuters, "
          "BBC, AP, Japan Today, SCMP, Xinhua, WSJ")


# ---------------------------------------------------------------- build

def build():
    here = os.path.dirname(os.path.abspath(__file__))
    serif = Font(os.path.join(here, "fonts", "DejaVuSerif-Bold.ttf"))
    sans = Font(os.path.join(here, "fonts", "DejaVuSans.ttf"))
    bold = Font(os.path.join(here, "fonts", "DejaVuSans-Bold.ttf"))

    cv = Canvas(W, H, PAPER)
    # outer frame
    cv.rect(0, 0, W, 10, INK)
    cv.rect(0, H - 10, W, 10, INK)

    # ---- masthead ----
    mast = TextFace(serif, 62)
    title = "THE WORLD IN ONE DAY"
    tw = mast.width(title, tracking=1.0)
    mast.draw(cv, (W - tw) / 2, 78, title, INK, tracking=1.0)
    cv.hline(MARGIN, W - MARGIN, 96, RULE, 3)
    cv.hline(MARGIN, W - MARGIN, 101, RULE, 1)
    date_face = TextFace(bold, 21)
    dateline = "SUNDAY, 6 DECEMBER 2026"
    dw = date_face.width(dateline, tracking=2.0)
    date_face.draw(cv, (W - dw) / 2, 130, dateline, RED, tracking=2.0)
    sub_face = TextFace(sans, 16)
    sub = "The day's world news in one image  -  every story first reported today"
    sw = sub_face.width(sub)
    sub_face.draw(cv, (W - sw) / 2, 154, sub, MUTED)

    # ---- lead story ----
    ly = 172
    img_x, img_y, img_w, img_h = MARGIN, ly, 400, 268
    cap_y = draw_lead_scene(cv, img_x, img_y, img_w, img_h)
    cap_face = TextFace(sans, 12)
    cap_face.draw(cv, img_x + 10, cap_y + 18,
                  "FORT HOOD, TEXAS  -  DAWN AFTER THE EXECUTION", (220, 220, 215))
    tx = MARGIN + 424
    tw2 = W - MARGIN - tx
    kick = TextFace(bold, 15)
    kick.draw(cv, tx, ly + 22, LEAD["kicker"], RED, tracking=1.5)
    cv.hline(tx, tx + tw2, ly + 34, RED, 2)
    head = TextFace(bold, 40)
    hl = wrap_text(head, LEAD["headline"], tw2)
    hy = ly + 76
    for line in hl:
        head.draw(cv, tx, hy, line, INK)
        hy += 46
    deck = TextFace(sans, 19)
    dl = wrap_text(deck, LEAD["deck"], tw2)
    dy = hy + 12
    for line in dl:
        deck.draw(cv, tx, dy, line, (52, 50, 46))
        dy += 26
    src = TextFace(bold, 13)
    src.draw(cv, tx, dy + 14, LEAD["source"], MUTED, tracking=1.0)

    # ---- cards grid ----
    gy = 468
    gap = 14
    colw = (CW - 2 * gap) // 3
    rowh = 196
    icons = {"flame": icon_flame, "mountain": icon_mountain,
             "rocket": icon_rocket, "shield": icon_shield,
             "capitol": icon_capitol, "plane": icon_plane}
    for idx, card in enumerate(CARDS):
        r, c = divmod(idx, 3)
        cx = MARGIN + c * (colw + gap)
        cy = gy + r * (rowh + gap)
        cv.rect(cx, cy, colw, rowh, CARD_BG)
        cv.rect(cx, cy, colw, 4, card["color"])
        # thin border
        cv.hline(cx, cx + colw, cy + rowh - 1, (210, 205, 195), 1)
        cv.vline(cx + colw - 1, cy, cy + rowh, (210, 205, 195), 1)
        cv.vline(cx, cy, cy + rowh, (210, 205, 195), 1)
        ix = cx + colw - 54
        iy = cy + 10
        icons[card["icon"]](cv, ix, iy, 40, card["color"], (232, 126, 32)
                            if card["icon"] == "flame" else (200, 200, 195))
        kf = TextFace(bold, 13)
        kf.draw(cv, cx + 14, cy + 26, card["kicker"], card["color"], tracking=0.8)
        hf = TextFace(bold, 21)
        hl2 = wrap_text(hf, card["headline"], colw - 28 - 58)
        hy2 = cy + 56
        for line in hl2[:2]:
            hf.draw(cv, cx + 14, hy2, line, INK)
            hy2 += 25
        bf = TextFace(sans, 15)
        bl = wrap_text(bf, card["body"], colw - 28)
        by = hy2 + 6
        for line in bl[:3]:
            bf.draw(cv, cx + 14, by, line, (62, 60, 56))
            by += 20
        sf = TextFace(bold, 11)
        sf.draw(cv, cx + 14, cy + rowh - 14, card["source"], MUTED, tracking=0.8)

    # ---- also today ----
    ay = gy + 2 * rowh + gap + 22
    cv.hline(MARGIN, W - MARGIN, ay, RULE, 2)
    af = TextFace(sans, 15)
    al = wrap_text(af, ALSO, CW)
    ayy = ay + 24
    for line in al:
        af.draw(cv, MARGIN, ayy, line, (52, 50, 46))
        ayy += 21

    # ---- footer ----
    cv.hline(MARGIN, W - MARGIN, H - 44, RULE, 1)
    ff = TextFace(sans, 13)
    fw = ff.width(FOOTER)
    ff.draw(cv, (W - fw) / 2, H - 22, FOOTER, MUTED)
    return cv.px


def main():
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    os.makedirs(out_dir, exist_ok=True)
    rgb = build()
    write_png(os.path.join(out_dir, OUT_NAME), rgb, W, H)
    print("wrote", os.path.join(out_dir, OUT_NAME))


if __name__ == "__main__":
    main()
