from __future__ import annotations

import io
import math
import struct
import zlib
from dataclasses import dataclass
from typing import Iterable


@dataclass(frozen=True)
class KitPalette:
    primary: tuple[int, int, int]
    secondary: tuple[int, int, int]
    accent: tuple[int, int, int]
    name: str = ""


# A small curated map; fallback is deterministic from team name.
TEAM_KIT_COLORS: dict[str, tuple[tuple[int, int, int], tuple[int, int, int]]] = {
    # Premier League
    "Arsenal": ((234, 30, 45), (255, 255, 255)),
    "Aston Villa": ((103, 14, 54), (149, 191, 229)),
    "Bournemouth": ((218, 41, 28), (0, 0, 0)),
    "Brentford": ((227, 6, 19), (255, 255, 255)),
    "Brighton": ((0, 87, 184), (255, 255, 255)),
    "Chelsea": ((3, 70, 148), (255, 255, 255)),
    "Crystal Palace": ((27, 69, 143), (200, 16, 46)),
    "Everton": ((0, 51, 153), (255, 255, 255)),
    "Fulham": ((255, 255, 255), (0, 0, 0)),
    "Ipswich": ((0, 51, 160), (255, 255, 255)),
    "Leicester": ((0, 51, 160), (253, 190, 17)),
    "Liverpool": ((200, 16, 46), (255, 255, 255)),
    "Manchester City": ((108, 171, 221), (255, 255, 255)),
    "Manchester United": ((218, 41, 28), (255, 255, 255)),
    "Newcastle": ((0, 0, 0), (255, 255, 255)),
    "Nottingham Forest": ((229, 50, 51), (255, 255, 255)),
    "Southampton": ((215, 25, 32), (255, 255, 255)),
    "Tottenham": ((255, 255, 255), (19, 34, 87)),
    "West Ham": ((122, 38, 58), (27, 177, 231)),
    "Wolves": ((253, 185, 19), (0, 0, 0)),
    # La Liga
    "Real Madrid": ((255, 255, 255), (173, 153, 93)),
    "Barcelona": ((0, 77, 152), (168, 19, 62)),
    "Atletico Madrid": ((203, 53, 36), (255, 255, 255)),
    "Sevilla": ((255, 255, 255), (208, 12, 39)),
    "Real Betis": ((0, 141, 68), (255, 255, 255)),
    "Villarreal": ((255, 230, 0), (0, 51, 102)),
    "Real Sociedad": ((0, 81, 186), (255, 255, 255)),
    "Athletic Club": ((238, 36, 54), (255, 255, 255)),
    "Valencia": ((255, 255, 255), (0, 0, 0)),
    "Girona": ((205, 17, 44), (255, 255, 255)),
    # Serie A
    "Juventus": ((255, 255, 255), (0, 0, 0)),
    "Inter": ((0, 102, 177), (0, 0, 0)),
    "AC Milan": ((251, 9, 11), (0, 0, 0)),
    "Milan": ((251, 9, 11), (0, 0, 0)),
    "Napoli": ((0, 140, 214), (255, 255, 255)),
    "Roma": ((134, 38, 51), (240, 188, 66)),
    "Lazio": ((135, 206, 235), (255, 255, 255)),
    "Atalanta": ((30, 113, 184), (0, 0, 0)),
    "Fiorentina": ((72, 47, 146), (255, 255, 255)),
    "Torino": ((139, 26, 26), (255, 255, 255)),
    "Bologna": ((26, 44, 87), (161, 21, 40)),
    # Bundesliga
    "Bayern Munich": ((220, 5, 45), (255, 255, 255)),
    "Bayern München": ((220, 5, 45), (255, 255, 255)),
    "Borussia Dortmund": ((253, 225, 0), (0, 0, 0)),
    "Bayer Leverkusen": ((227, 34, 25), (0, 0, 0)),
    "RB Leipzig": ((221, 7, 66), (255, 255, 255)),
    "Eintracht Frankfurt": ((227, 0, 15), (0, 0, 0)),
    "VfB Stuttgart": ((255, 255, 255), (227, 0, 15)),
    "Borussia Monchengladbach": ((255, 255, 255), (0, 0, 0)),
    "Wolfsburg": ((101, 179, 46), (255, 255, 255)),
    "Freiburg": ((0, 0, 0), (255, 255, 255)),
    # Ligue 1
    "Paris Saint Germain": ((0, 65, 112), (218, 41, 28)),
    "Marseille": ((255, 255, 255), (0, 153, 221)),
    "Lyon": ((255, 255, 255), (218, 41, 28)),
    "Monaco": ((227, 6, 19), (255, 255, 255)),
    "Lille": ((227, 6, 19), (0, 35, 82)),
    "Nice": ((0, 0, 0), (227, 6, 19)),
    "Lens": ((255, 205, 0), (227, 6, 19)),
    "Rennes": ((227, 6, 19), (0, 0, 0)),
}


def _hash_color(name: str) -> tuple[int, int, int]:
    h = abs(hash(name))
    r = 40 + (h % 180)
    g = 40 + ((h // 256) % 180)
    b = 40 + ((h // 65536) % 180)
    return (r, g, b)


def _contrast(c: tuple[int, int, int]) -> tuple[int, int, int]:
    lum = 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
    return (255, 255, 255) if lum < 140 else (20, 20, 20)


def get_team_colors(team_name: str) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    if not team_name:
        return ((60, 90, 160), (255, 255, 255))
    if team_name in TEAM_KIT_COLORS:
        return TEAM_KIT_COLORS[team_name]
    # case-insensitive partial
    low = team_name.lower()
    for k, v in TEAM_KIT_COLORS.items():
        if k.lower() == low or k.lower() in low or low in k.lower():
            return v
    p = _hash_color(team_name)
    s = _contrast(p)
    return (p, s)


def make_three_kits(team_name: str) -> list[KitPalette]:
    p, s = get_team_colors(team_name)
    # Kit 1: home (primary)
    kit1 = KitPalette(primary=p, secondary=s, accent=s, name="Kit 1")
    # Kit 2: away (invert-ish)
    kit2 = KitPalette(primary=s, secondary=p, accent=p, name="Kit 2")
    # Kit 3: third (accented blend)
    acc = tuple(int((p[i] * 0.4 + 80) % 256) for i in range(3))
    if sum(acc) / 3 < 60:
        acc = tuple(min(255, v + 120) for v in acc)
    kit3 = KitPalette(primary=acc, secondary=_contrast(acc), accent=p, name="Kit 3")
    return [kit1, kit2, kit3]


# ---------- tiny raster / PNG ----------
class Canvas:
    def __init__(self, w: int, h: int, bg: tuple[int, int, int] = (24, 26, 32)):
        self.w, self.h = int(w), int(h)
        self.bg = bg
        self.px = bytearray(self.w * self.h * 3)
        self.fill(bg)

    def fill(self, c: tuple[int, int, int]):
        r, g, b = c
        row = bytes((r, g, b)) * self.w
        for y in range(self.h):
            i = y * self.w * 3
            self.px[i:i + self.w * 3] = row

    def set_px(self, x: int, y: int, c: tuple[int, int, int], a: float = 1.0):
        if x < 0 or y < 0 or x >= self.w or y >= self.h:
            return
        i = (y * self.w + x) * 3
        if a >= 0.999:
            self.px[i] = c[0]; self.px[i + 1] = c[1]; self.px[i + 2] = c[2]
        elif a > 0.001:
            ia = 1.0 - a
            self.px[i] = int(self.px[i] * ia + c[0] * a)
            self.px[i + 1] = int(self.px[i + 1] * ia + c[1] * a)
            self.px[i + 2] = int(self.px[i + 2] * ia + c[2] * a)

    def fill_rect(self, x0: int, y0: int, x1: int, y1: int, c: tuple[int, int, int], a: float = 1.0):
        x0, x1 = max(0, min(x0, x1)), min(self.w, max(x0, x1))
        y0, y1 = max(0, min(y0, y1)), min(self.h, max(y0, y1))
        for y in range(y0, y1):
            for x in range(x0, x1):
                self.set_px(x, y, c, a)

    def fill_circle(self, cx: int, cy: int, r: int, c: tuple[int, int, int], a: float = 1.0):
        r2 = r * r
        for y in range(max(0, cy - r), min(self.h, cy + r + 1)):
            dy = y - cy
            for x in range(max(0, cx - r), min(self.w, cx + r + 1)):
                dx = x - cx
                if dx * dx + dy * dy <= r2:
                    self.set_px(x, y, c, a)

    def fill_poly(self, pts: list[tuple[float, float]], c: tuple[int, int, int], a: float = 1.0):
        if len(pts) < 3:
            return
        ys = [p[1] for p in pts]
        y0, y1 = int(max(0, math.floor(min(ys)))), int(min(self.h - 1, math.ceil(max(ys))))
        for y in range(y0, y1 + 1):
            inter: list[float] = []
            n = len(pts)
            j = n - 1
            for i in range(n):
                xi, yi = pts[i]
                xj, yj = pts[j]
                if (yi > y) != (yj > y) and (yj - yi) != 0:
                    x = xi + (y - yi) * (xj - xi) / (yj - yi)
                    inter.append(x)
                j = i
            inter.sort()
            for k in range(0, len(inter), 2):
                if k + 1 >= len(inter):
                    break
                xa = int(max(0, math.ceil(inter[k])))
                xb = int(min(self.w - 1, math.floor(inter[k + 1])))
                for x in range(xa, xb + 1):
                    self.set_px(x, y, c, a)

    def line(self, x0: int, y0: int, x1: int, y1: int, c: tuple[int, int, int], a: float = 1.0):
        dx = abs(x1 - x0); dy = -abs(y1 - y0)
        sx = 1 if x0 < x1 else -1
        sy = 1 if y0 < y1 else -1
        err = dx + dy
        while True:
            self.set_px(x0, y0, c, a)
            if x0 == x1 and y0 == y1:
                break
            e2 = 2 * err
            if e2 >= dy:
                err += dy
                x0 += sx
            if e2 <= dx:
                err += dx
                y0 += sy

    def to_png(self) -> bytes:
        raw = bytearray()
        for y in range(self.h):
            raw.append(0)  # filter type 0
            row = self.px[y * self.w * 3:(y + 1) * self.w * 3]
            raw.extend(row)
        compressed = zlib.compress(bytes(raw), 9)

        def chunk(tag: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

        ihdr = struct.pack(">IIBBBBB", self.w, self.h, 8, 2, 0, 0, 0)
        out = b"\x89PNG\r\n\x1a\n"
        out += chunk(b"IHDR", ihdr)
        out += chunk(b"IDAT", compressed)
        out += chunk(b"IEND", b"")
        return out


# Tiny 5x7 bitmap font (uppercase, digits, space, colon, dash, dot)
_FONT_5x7: dict[str, list[str]] = {
    " ": ["00000","00000","00000","00000","00000","00000","00000"],
    "A": ["01110","10001","10001","11111","10001","10001","10001"],
    "B": ["11110","10001","11110","10001","10001","10001","11110"],
    "C": ["01110","10001","10000","10000","10000","10001","01110"],
    "D": ["11110","10001","10001","10001","10001","10001","11110"],
    "E": ["11111","10000","11110","10000","10000","10000","11111"],
    "F": ["11111","10000","11110","10000","10000","10000","10000"],
    "G": ["01110","10001","10000","10111","10001","10001","01110"],
    "H": ["10001","10001","11111","10001","10001","10001","10001"],
    "I": ["01110","00100","00100","00100","00100","00100","01110"],
    "J": ["00111","00010","00010","00010","10010","10010","01100"],
    "K": ["10001","10010","11100","10010","10001","10001","10001"],
    "L": ["10000","10000","10000","10000","10000","10000","11111"],
    "M": ["10001","11011","10101","10101","10001","10001","10001"],
    "N": ["10001","11001","10101","10011","10001","10001","10001"],
    "O": ["01110","10001","10001","10001","10001","10001","01110"],
    "P": ["11110","10001","10001","11110","10000","10000","10000"],
    "Q": ["01110","10001","10001","10001","10101","10010","01101"],
    "R": ["11110","10001","10001","11110","10010","10001","10001"],
    "S": ["01111","10000","10000","01110","00001","00001","11110"],
    "T": ["11111","00100","00100","00100","00100","00100","00100"],
    "U": ["10001","10001","10001","10001","10001","10001","01110"],
    "V": ["10001","10001","10001","10001","10001","01010","00100"],
    "W": ["10001","10001","10001","10101","10101","10101","01010"],
    "X": ["10001","10001","01010","00100","01010","10001","10001"],
    "Y": ["10001","10001","01010","00100","00100","00100","00100"],
    "Z": ["11111","00001","00010","00100","01000","10000","11111"],
    "0": ["01110","10001","10011","10101","11001","10001","01110"],
    "1": ["00100","01100","00100","00100","00100","00100","01110"],
    "2": ["01110","10001","00001","00010","00100","01000","11111"],
    "3": ["11110","00001","00001","01110","00001","00001","11110"],
    "4": ["00010","00110","01010","10010","11111","00010","00010"],
    "5": ["11111","10000","11110","00001","00001","10001","01110"],
    "6": ["01110","10000","11110","10001","10001","10001","01110"],
    "7": ["11111","00001","00010","00100","01000","01000","01000"],
    "8": ["01110","10001","10001","01110","10001","10001","01110"],
    "9": ["01110","10001","10001","01111","00001","00001","01110"],
    "-": ["00000","00000","00000","11111","00000","00000","00000"],
    ".": ["00000","00000","00000","00000","00000","00110","00110"],
    ":": ["00000","00110","00110","00000","00110","00110","00000"],
}


def draw_text(cv: Canvas, x: int, y: int, text: str, c: tuple[int, int, int], scale: int = 2, a: float = 1.0):
    cx = x
    for ch in str(text).upper():
        glyph = _FONT_5x7.get(ch, _FONT_5x7[" "])
        for gy, row in enumerate(glyph):
            for gx, bit in enumerate(row):
                if bit == "1":
                    for sy in range(scale):
                        for sx in range(scale):
                            cv.set_px(cx + gx * scale + sx, y + gy * scale + sy, c, a)
        cx += 6 * scale


def _lerp(a: int, b: int, t: float) -> int:
    return int(max(0, min(255, a + (b - a) * t)))


def _shade(c: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    # t in [-1,1], positive = lighter
    if t >= 0:
        return (_lerp(c[0], 255, t), _lerp(c[1], 255, t), _lerp(c[2], 255, t))
    tt = -t
    return (_lerp(c[0], 0, tt), _lerp(c[1], 0, tt), _lerp(c[2], 0, tt))


def draw_kit(cv: Canvas, cx: int, cy: int, kit: KitPalette, label: str, scale: float = 1.0, phase: float = 0.0):
    s = scale
    W = int(170 * s)
    H = int(210 * s)
    x0 = cx - W // 2
    y0 = cy - H // 2

    # background card
    card_pad = int(18 * s)
    cv.fill_rect(x0 - card_pad, y0 - card_pad - int(20 * s), x0 + W + card_pad, y0 + H + card_pad + int(24 * s), (36, 39, 48), 1.0)
    # subtle border
    for i in range(int(2 * s)):
        cv.fill_rect(x0 - card_pad + i, y0 - card_pad - int(20 * s) + i, x0 + W + card_pad - i, y0 - card_pad - int(20 * s) + i + 1, (80, 85, 100), 0.35)
        cv.fill_rect(x0 - card_pad + i, y0 + H + card_pad + int(24 * s) - i - 1, x0 + W + card_pad - i, y0 + H + card_pad + int(24 * s) - i, (80, 85, 100), 0.35)

    # Jersey body
    body_top = y0 + int(28 * s)
    body_bot = y0 + int(150 * s)
    body_l = x0 + int(28 * s)
    body_r = x0 + W - int(28 * s)
    shoulder_y = y0 + int(38 * s)
    neck_w = int(22 * s)
    neck_d = int(12 * s)

    body = [
        (cx - neck_w, body_top),
        (cx - neck_w - int(12*s), shoulder_y),
        (body_l - int(18*s), shoulder_y + int(12*s)),  # left sleeve outer
        (body_l - int(8*s), shoulder_y + int(52*s)),   # left sleeve bottom
        (body_l, shoulder_y + int(40*s)),
        (body_l, body_bot),
        (body_r, body_bot),
        (body_r, shoulder_y + int(40*s)),
        (body_r + int(8*s), shoulder_y + int(52*s)),
        (body_r + int(18*s), shoulder_y + int(12*s)),
        (cx + neck_w + int(12*s), shoulder_y),
        (cx + neck_w, body_top),
    ]
    cv.fill_poly(body, kit.primary)

    # 3D shading: darken sides, lighten center
    for y in range(body_top, body_bot):
        # find x span roughly
        for x in range(x0, x0 + W):
            i = (y * cv.w + x) * 3
            if i < 0 or i + 2 >= len(cv.px):
                continue
            # only shade pixels that are close to primary (body)
            r0,g0,b0 = kit.primary
            r,g,b = cv.px[i], cv.px[i+1], cv.px[i+2]
            if abs(r-r0) + abs(g-g0) + abs(b-b0) > 30:
                continue
            t = (x - (cx + phase * W * 0.18)) / float(max(1, W/2))
            shade = -abs(t) * 0.25 + (1 - abs(t)) * 0.06
            # vertical highlight
            vy = (y - body_top) / float(max(1, body_bot-body_top))
            shade += (0.08 - vy * 0.12)
            nc = _shade(kit.primary, shade)
            cv.px[i], cv.px[i+1], cv.px[i+2] = nc[0], nc[1], nc[2]

    # Collar
    collar = [
        (cx - neck_w, body_top),
        (cx, body_top + neck_d),
        (cx + neck_w, body_top),
        (cx + neck_w - int(5*s), body_top - int(2*s)),
        (cx, body_top + neck_d - int(5*s)),
        (cx - neck_w + int(5*s), body_top - int(2*s)),
    ]
    cv.fill_poly(collar, kit.secondary, 0.95)

    # Sleeve trim
    cv.line(body_l - int(18*s), shoulder_y + int(12*s), body_l - int(8*s), shoulder_y + int(52*s), kit.secondary, 0.9)
    cv.line(body_r + int(18*s), shoulder_y + int(12*s), body_r + int(8*s), shoulder_y + int(52*s), kit.secondary, 0.9)

    # Center stripe / accent detail for kit 3
    if label == "KIT 3":
        for y in range(body_top + int(5*s), body_bot - int(5*s)):
            for dx in range(-int(6*s), int(6*s)+1):
                x = cx + dx
                cv.set_px(x, y, kit.accent, 0.18)
    # Kit 2: subtle horizontal stripes
    if label == "KIT 2":
        for y in range(body_top + int(12*s), body_bot - int(8*s), int(14*s)):
            for yy in range(y, min(body_bot - int(8*s), y + int(3*s))):
                for x in range(body_l + int(4*s), body_r - int(4*s)):
                    i = (yy * cv.w + x) * 3
                    if i < 0 or i + 2 >= len(cv.px):
                        continue
                    r0,g0,b0 = kit.primary
                    r,g,b = cv.px[i], cv.px[i+1], cv.px[i+2]
                    if abs(r-r0) + abs(g-g0) + abs(b-b0) < 60:
                        nc = _shade(kit.primary, -0.08)
                        cv.px[i], cv.px[i+1], cv.px[i+2] = nc[0], nc[1], nc[2]

    # Shorts
    shorts_top = body_bot - int(2*s)
    shorts_bot = y0 + int(192*s)
    shorts_l = cx - int(42*s)
    shorts_r = cx + int(42*s)
    shorts = [
        (shorts_l, shorts_top),
        (shorts_r, shorts_top),
        (shorts_r + int(6*s), shorts_bot),
        (cx + int(4*s), shorts_bot),
        (cx, shorts_bot - int(14*s)),
        (cx - int(4*s), shorts_bot),
        (shorts_l - int(6*s), shorts_bot),
    ]
    shorts_color = kit.secondary if sum(kit.secondary) / 3 < 200 else _shade(kit.primary, -0.35)
    cv.fill_poly(shorts, shorts_color)

    # Number on back/front hint
    num = "10" if label == "KIT 1" else ("7" if label == "KIT 2" else "9")
    draw_text(cv, cx - int(10*s), body_top + int(42*s), num, _contrast(kit.primary), scale=max(1, int(3*s)), a=0.85)

    # Label
    draw_text(cv, cx - int(28*s), y0 - int(6*s), label, (235, 238, 245), scale=max(1, int(2*s)))

    # Small "3D" tag
    draw_text(cv, x0 + W + card_pad - int(34*s), y0 - card_pad - int(14*s), "3D", (140, 200, 255), scale=max(1, int(1*s)), a=0.8)


def render_kit_selector_image(team_name: str) -> bytes:
    kits = make_three_kits(team_name)
    cv = Canvas(980, 420, bg=(20, 22, 28))
    # header bar
    cv.fill_rect(0, 0, cv.w, 56, (32, 35, 43))
    title = f"{team_name.upper()} - KIT SELECTOR"
    draw_text(cv, 24, 18, title[:42], (240, 243, 250), scale=2)
    draw_text(cv, 24, 390, "SELECT A KIT USING THE BUTTONS BELOW", (170, 176, 188), scale=2)

    centers = [170, 490, 810]
    for i, kit in enumerate(kits):
        draw_kit(cv, centers[i], 225, kit, f"KIT {i+1}", scale=1.0)

    return cv.to_png()


# ---------- minimal GIF89a (animated) ----------
def _lzw_encode(data: bytes, min_code_size: int = 8) -> bytes:
    clear = 1 << min_code_size
    end = clear + 1
    code_size = min_code_size + 1
    table: dict[bytes, int] = {bytes([i]): i for i in range(clear)}
    next_code = end + 1
    out_bits = 0
    out_val = 0
    out = bytearray()

    def emit(code: int, size: int):
        nonlocal out_bits, out_val
        out_val |= (code & ((1 << size) - 1)) << out_bits
        out_bits += size
        while out_bits >= 8:
            out.append(out_val & 0xFF)
            out_val >>= 8
            out_bits -= 8

    emit(clear, code_size)
    w = b""
    for b in data:
        k = bytes([b])
        wk = w + k
        if wk in table:
            w = wk
        else:
            emit(table[w], code_size)
            table[wk] = next_code
            next_code += 1
            w = k
            if next_code == (1 << code_size) and code_size < 12:
                code_size += 1
            elif next_code >= 4096:
                emit(clear, code_size)
                table = {bytes([i]): i for i in range(clear)}
                next_code = end + 1
                code_size = min_code_size + 1
    if w:
        emit(table[w], code_size)
    emit(end, code_size)
    if out_bits:
        out.append(out_val & 0xFF)
    # sub-blocks
    res = bytearray()
    i = 0
    while i < len(out):
        chunk = out[i:i + 255]
        res.append(len(chunk))
        res.extend(chunk)
        i += 255
    res.append(0)
    return bytes(res)


def _rgb_to_palette_indexed(px: bytes, w: int, h: int) -> tuple[bytes, bytes]:
    # Build a simple 6x6x6 color cube + 40 grays = 256 colors
    palette: list[int] = []
    for r in range(6):
        for g in range(6):
            for b in range(6):
                palette.extend([int(r * 51), int(g * 51), int(b * 51)])
    for i in range(40):
        v = int(i * 255 / 39)
        palette.extend([v, v, v])
    # palette is 256*3
    pal_bytes = bytes(palette)
    # map pixels
    indexed = bytearray(w * h)
    for i in range(w * h):
        r, g, b = px[i * 3], px[i * 3 + 1], px[i * 3 + 2]
        ri = max(0, min(5, round(r / 51)))
        gi = max(0, min(5, round(g / 51)))
        bi = max(0, min(5, round(b / 51)))
        idx = ri * 36 + gi * 6 + bi
        # for near-gray, use gray ramp
        if abs(r - g) < 10 and abs(g - b) < 10:
            gi2 = 216 + max(0, min(39, round((r / 255) * 39)))
            # pick whichever is closer
            pr, pg, pb = palette[idx*3], palette[idx*3+1], palette[idx*3+2]
            grv = palette[gi2*3]
            if (abs(r-grv)+abs(g-grv)+abs(b-grv)) < (abs(r-pr)+abs(g-pg)+abs(b-pb)):
                idx = gi2
        indexed[i] = idx
    return bytes(indexed), pal_bytes


def encode_gif(frames_rgb: list[bytes], w: int, h: int, delays_cs: list[int] | None = None) -> bytes:
    if not frames_rgb:
        return b""
    delays_cs = delays_cs or [8] * len(frames_rgb)
    indexed0, pal = _rgb_to_palette_indexed(frames_rgb[0], w, h)
    out = bytearray()
    out.extend(b"GIF89a")
    out.extend(struct.pack("<HHBBB", w, h, 0xF7, 0, 0))  # GCT 256 colors
    out.extend(pal)
    # Netscape loop
    out.extend(b"\x21\xFF\x0BNETSCAPE2.0\x03\x01\x00\x00\x00")
    for i, fr in enumerate(frames_rgb):
        idxd, pal_i = _rgb_to_palette_indexed(fr, w, h)
        # use local color table per frame for better quality? easier: use global from first; but quality varies. Use local.
        delay = delays_cs[i] if i < len(delays_cs) else delays_cs[-1]
        out.extend(b"\x21\xF9\x04\x00")
        out.extend(struct.pack("<H", int(delay)))
        out.extend(b"\x00\x00")
        out.extend(b"\x2C")
        out.extend(struct.pack("<HHHHB", 0, 0, w, h, 0x87))  # local color table 256
        out.extend(pal_i)
        out.extend(bytes([8]))  # LZW min code size
        out.extend(_lzw_encode(idxd, 8))
    out.extend(b"\x3B")
    return bytes(out)


def render_kit_selector_frame(team_name: str, phase: float = 0.0) -> tuple[bytes, int, int]:
    kits = make_three_kits(team_name)
    cv = Canvas(980, 420, bg=(20, 22, 28))
    cv.fill_rect(0, 0, cv.w, 56, (32, 35, 43))
    title = f"{team_name.upper()} - KIT SELECTOR"
    draw_text(cv, 24, 18, title[:42], (240, 243, 250), scale=2)
    draw_text(cv, 24, 390, "SELECT A KIT USING THE BUTTONS BELOW", (170, 176, 188), scale=2)
    centers = [170, 490, 810]
    for i, kit in enumerate(kits):
        ph = phase * (1.0 if i % 2 == 0 else -1.0)
        draw_kit(cv, centers[i], 225, kit, f"KIT {i+1}", scale=1.0, phase=ph)
    return bytes(cv.px), cv.w, cv.h


def render_kit_selector_animated_gif(team_name: str) -> bytes:
    phases = [0.0, 0.35, 0.7, 0.35, 0.0, -0.35, -0.7, -0.35]
    frames = []
    w = h = 0
    for ph in phases:
        px, w, h = render_kit_selector_frame(team_name, ph)
        frames.append(px)
    return encode_gif(frames, w, h, delays_cs=[10] * len(frames))
