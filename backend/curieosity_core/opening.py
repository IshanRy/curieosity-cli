"""The two openings: the daily one (tile, cloud chamber, cherry tree → menu) and the
first-ever one (supernova → planet → seed → sapling → tile).

Both are drawn on the same grid the home screen uses, so the last frame IS the home
screen: the tile at the top left, the menu where the tree stood, and an 8-bit object
under the tile built from the tree's leftover particles.

    layout (cells)   x 1–25   the Cu²⁺ tile, rows 1–6; today's object, rows 8–13
                     x 30–    status (row 0), the menu (rows 1–10), the key hint (row 11)

Any key skips to the end. Nothing here runs when the terminal can't show it
(look.still(), fewer than 66 columns or 16 rows).
"""
from __future__ import annotations

import math
import random
import time

from . import look

W, H = 66, 14
LEFT = 30                    # the menu column
MENU_X = LEFT + 4            # "› 1 " then the label
TILE = (1, 1, 25, 6)         # x0, y0, x1, y1 (inclusive)


def fits() -> bool:
    return not look.still() and look.width() >= W + 2 and look.height() >= 20 and look.depth() >= 16


# ── a seeded LCG, the same as the mockups ───────────────────────────────────
def rng(seed):
    s = [seed & 0xFFFFFFFF]

    def r():
        s[0] = (s[0] * 1664525 + 1013904223) & 0xFFFFFFFF
        return s[0] / 4294967296
    return r


# ── the Cu²⁺ tile ───────────────────────────────────────────────────────────
C = [".####", "#....", "#....", "#....", "#....", "#....", ".####", "....."]
U = [".....", ".....", "#...#", "#...#", "#...#", "#..##", ".##.#", "....."]
TWO = ["###", "..#", "###", "#..", "###", "...", "...", "..."]
PLUS = ["...", ".#.", "###", ".#.", "...", "...", "...", "..."]
CUPX = [C[i] + ".." + U[i] + ".." + TWO[i] + "." + PLUS[i] for i in range(8)]


def _tile_pixels(seed=29):
    r = rng(seed)
    out = []
    for py, row in enumerate(CUPX):
        for px, ch in enumerate(row):
            if ch == "#":
                out.append({"cx": 3 + px, "cy": 2 + (py >> 1), "top": py % 2 == 0, "t": 120 + r() * 540})
    return out


PIX = _tile_pixels()


def draw_tile(g, t=1e9):
    x0, y0, x1, y1 = TILE
    if t >= 40:
        rows = min(y1 - y0 + 1, math.ceil((t - 40) / 18))
        for y in range(y0, y0 + rows):
            for x in range(x0, x1 + 1):
                g.put(x, y, " ", None, "tile")
    bits = {}
    for p in PIX:
        if t >= p["t"]:
            k = (p["cx"], p["cy"])
            bits[k] = bits.get(k, 0) | (1 if p["top"] else 2)
    for (x, y), b in bits.items():
        g.put(x, y, "█" if b == 3 else "▀" if b == 1 else "▄", "tilefg", "tile")


# ── today's object: built from the tree's leftovers (# pink, o blue) ────────
OBJECTS = [
    ["....#####....", ".....#.#.....", ".....#.#.....", "....#...#....", "...#.....#...", "..#ooooooo#..",
     ".#ooooooooo#.", "#ooooooooooo#", "#############"],                                     # flask
    ["...#####...", "..#.....#..", ".#.......#.", ".#...o...#.", ".#..o.o..#.", "..#.o.o.#..", "...#o.o#...",
     "....###....", "....ooo....", "....###...."],                                         # bulb
    [".......#######.......", ".....###########.....", "ooo.#############.ooo", "..ooooooooooooooooo..",
     "....#############....", ".....###########.....", ".......#######......."],             # Saturn
    [".######....######.", "#......#..#......#", "#.oooo..##..oooo.#", "#.......##.......#",
     "#.oooo..##..oooo.#", "#.......##.......#", "########..########"],                     # book
    ["......o......", ".....o.oo....", "..####.####..", ".###########.", "#############", "#############",
     ".###########.", "..#########..", "...###.###..."],                                    # apple
]
OBJECT_NAMES = ["flask", "light bulb", "Saturn", "open book", "apple"]


def object_cells(i):
    rows = OBJECTS[i % len(OBJECTS)]
    w, h = max(len(r) for r in rows), len(rows)
    x0, py0 = 1 + (25 - w) // 2, 16 + (12 - h) // 2
    m = {}
    for py, r in enumerate(rows):
        for px, c in enumerate(r):
            if c == ".":
                continue
            X, PY = x0 + px, py0 + py
            o = m.setdefault((X, PY >> 1), {"t": None, "b": None})
            o["t" if PY % 2 == 0 else "b"] = c
    out = []
    for (x, y), o in m.items():
        c = o["t"] or o["b"]
        out.append({"x": x, "y": y, "ch": "█" if o["t"] and o["b"] else "▀" if o["t"] else "▄",
                    "fg": "blue" if c == "o" else "pink"})
    return out


def left_art(obj_index=None) -> list:
    """The still left column of the home screen: the tile and today's object.
    -> one rendered string per menu row (rows 1–13 of the grid)."""
    g = look.Cells(LEFT, H)
    draw_tile(g)
    if obj_index is not None:
        for c in object_cells(obj_index):
            g.put(c["x"], c["y"], c["ch"], c["fg"])
    return [ln + " " * max(0, LEFT - look.visible_len(ln)) for ln in g.lines()[1:]]


# ── the cloud chamber ───────────────────────────────────────────────────────
def make_tracks(seed, count, w, h, tmax):
    r = rng(seed)
    out = []
    for _ in range(count):
        alpha = r() < 0.4
        x, y, a = r() * w, r() * h, r() * math.pi * 2
        n = 3 + int(r() * 3) if alpha else 10 + int(r() * 14)
        cells, last = [], None
        for _s in range(n * 3):
            if len(cells) >= n:
                break
            if not alpha:
                a += (r() - 0.5) * 0.35
            x += math.cos(a) * 0.7
            y += math.sin(a) * 0.4
            key = (round(x), round(y))
            if key == last:
                continue
            last = key
            if alpha:
                dx, dy = math.cos(a), math.sin(a)
                ratio = abs(dy) * 2 / max(0.001, abs(dx))
                ch = "━" if ratio < 0.5 else "┃" if ratio > 2.2 else ("╲" if dx * dy > 0 else "╱")
            else:
                ch = "·" if r() < 0.78 else "˙"
            cells.append((key[0], key[1], ch))
        out.append({"t0": r() * tmax, "alpha": alpha, "cells": cells})
    return out


def chamber(g, t, tracks):
    for tr in tracks:
        age = t - tr["t0"]
        if age < 0:
            continue
        grow, hold, fade = (70 if tr["alpha"] else 160), 220, 780
        if age > grow + hold + fade:
            continue
        n = max(1, math.ceil(len(tr["cells"]) * age / grow)) if age < grow else len(tr["cells"])
        f, role = age - grow - hold, "c1"
        if f > 0:
            role = "c2" if f < fade / 3 else "c3" if f < 2 * fade / 3 else "c4"
        for x, y, ch in tr["cells"][:n]:
            if tr["alpha"] and role in ("c3", "c4"):
                ch = "·"
            if g.empty(x, y):
                g.put(x, y, ch, role)


# ── the cherry tree ─────────────────────────────────────────────────────────
DIRS = {"ul": (-1, -1, "╲", "\\"), "l": (-1, 0, "─", "-"), "ur": (1, -1, "╱", "/"), "r": (1, 0, "─", "-"),
        "u": (0, -1, "│", "|")}


def _path(x, y, steps, t0, t1):
    cells = []
    for i, s in enumerate(steps):
        dx, dy, a, b = DIRS[s]
        cells.append({"x": x, "y": y, "a": a, "b": b, "t": t0 + (t1 - t0) * i / max(1, len(steps) - 1)})
        x += dx
        y += dy
    return cells


TREE = (_path(48, 11, ["u", "u", "u", "u"], 220, 420)
        + _path(47, 7, ["ul", "l", "l", "ul", "l", "l", "ul", "l"], 430, 820)
        + _path(48, 7, ["u", "u", "ur", "u"], 430, 700)
        + _path(49, 7, ["ur", "r", "r", "ur", "r", "ur", "r"], 430, 800)
        + _path(44, 5, ["u", "ul"], 650, 780) + _path(53, 4, ["u", "ur"], 650, 780)
        + _path(39, 4, ["ul", "l"], 820, 900) + _path(56, 4, ["ur", "r"], 800, 880)
        + _path(49, 3, ["ul", "u"], 700, 800))
CLUSTERS = [(37, 3), (43, 3), (48, 1), (54, 2), (58, 3), (40, 1), (46, 2), (51, 1), (56, 1), (61, 4), (34, 4),
            (45, 0), (52, 0)]


def _canopy(seed=41):
    r = rng(seed)
    can = {}
    for cx, cy in CLUSTERS:
        rx, ryp, cpy = 3.3, 2.7, cy * 2 + 1
        for py in range(math.floor(cpy - ryp - 1), math.ceil(cpy + ryp + 1) + 1):
            if py < 0:
                continue
            for x in range(math.floor(cx - rx - 1), math.ceil(cx + rx + 1) + 1):
                d = math.hypot((x - cx) / rx, (py - cpy) / ryp)
                if d > 1.2:
                    continue
                o = can.setdefault((x, py >> 1), {"bits": 0, "dot": None, "t": 1e9})
                tt = 880 + d * 240 + r() * 200
                if d < 0.74 and r() < 0.97 - d * 0.25:
                    o["bits"] |= 1 if py % 2 == 0 else 2
                    o["t"] = min(o["t"], tt)
                elif r() < 0.42:
                    if not o["dot"]:
                        o["dot"] = "•" if r() < 0.45 else "·"
                    o["t"] = min(o["t"], tt + 80)
    out = []
    for (x, y), o in can.items():
        if not (o["bits"] or o["dot"]):
            continue
        b = o["bits"]
        out.append({"x": x, "y": y, "t": o["t"],
                    "ch": "█" if b == 3 else "▀" if b == 1 else "▄" if b == 2 else o["dot"],
                    "fg": "pink" if b else "pink2"})
    return out


CANOPY = _canopy()
IMPACT = {"x": 48, "y": 9, "t": 2200}
PIX_IN, FLY = 1700, 650


def _final_tree():
    m = {}
    for gx in range(38, 59):
        m[(gx, 11)] = {"x": gx, "y": 11, "ch": "─", "fg": "dim2"}
    for c in TREE:
        m[(c["x"], c["y"])] = {"x": c["x"], "y": c["y"], "ch": c["a"], "fg": "ink"}
    for c in CANOPY:
        m[(c["x"], c["y"])] = {"x": c["x"], "y": c["y"], "ch": c["ch"], "fg": c["fg"]}
    return list(m.values())


FINAL = _final_tree()


def menu_cells(labels, hint, status=""):
    """Where each character of the home menu sits, as the opening's target."""
    out = []
    for i, lab in enumerate(labels[:10]):
        y = 1 + i
        if i == 0:
            out.append({"x": LEFT, "y": y, "ch": "›", "fg": "blue"})
        if i < 9:
            out.append({"x": LEFT + 2, "y": y, "ch": str(i + 1), "fg": "dim"})
        for j, ch in enumerate(lab[: W - MENU_X]):
            if ch != " ":
                out.append({"x": MENU_X + j, "y": y, "ch": ch, "fg": "white" if i == 0 else "ink"})
    for j, ch in enumerate(hint[: W - LEFT]):
        if ch != " ":
            out.append({"x": LEFT + j, "y": 11, "ch": ch, "fg": "dim"})
    return out


def _ease(u):
    return 4 * u * u * u if u < 0.5 else 1 - (-2 * u + 2) ** 3 / 2


class Daily:
    """The daily opening, one frame at a time."""
    END = 3600

    def __init__(self, labels, hint, status, obj_index):
        self.labels, self.hint, self.status, self.obj = labels, hint, status, obj_index
        self.tracks = make_tracks(int(time.time()) % 1000 + 7, 18, W, 12, 1000)
        r = rng(5 + obj_index)
        key = lambda a: a["x"] + a["y"] * 1.5          # noqa: E731
        S = sorted(FINAL, key=key)
        O = object_cells(obj_index)
        T = sorted(menu_cells(labels, hint) + O, key=key)
        used = [False] * len(S)
        self.parts, self.done_at = [], 0

        def mk(s, tg):
            d = math.hypot(s["x"] - IMPACT["x"], (s["y"] - IMPACT["y"]) * 2)
            p = {"s": s, "tg": tg, "delay": d * 13 + r() * 70, "jx": (r() - 0.5) * 6}
            self.done_at = max(self.done_at, IMPACT["t"] + p["delay"] + FLY)
            return p
        for i, tg in enumerate(T):
            si = min(len(S) - 1, i * len(S) // max(1, len(T)))
            used[si] = True
            self.parts.append(mk(S[si], tg))
        Os = sorted(O, key=key)
        left = [s for i, s in enumerate(S) if not used[i]]
        for i, s in enumerate(left):
            self.parts.append(mk(s, Os[i * len(Os) // max(1, len(left))]))
        self.END = self.done_at + 500

    def frame(self, t) -> list:
        g = look.Cells(W, H)
        chamber(g, t, self.tracks)
        draw_tile(g, t)
        if t < IMPACT["t"]:
            if t >= 200:
                for gx in range(38, 59):
                    g.put(gx, 11, "─", "dim2")
            boiling = t < 950
            for i, c in enumerate(TREE):
                if t >= c["t"]:
                    alt = boiling and (int(t / 110) + i) % 2 == 1
                    g.put(c["x"], c["y"], c["b"] if alt else c["a"], "ink")
            for c in CANOPY:
                if t >= c["t"]:
                    g.put(c["x"], c["y"], c["ch"], c["fg"])
            if t >= PIX_IN:
                g.put(65 - (t - PIX_IN) / (IMPACT["t"] - PIX_IN) * (65 - IMPACT["x"] - 1), IMPACT["y"], "▄", "white")
        elif t < self.done_at:
            for p in self.parts:
                s, u = p["s"], (t - IMPACT["t"] - p["delay"]) / FLY
                if u < 0:
                    g.put(s["x"], s["y"], s["ch"], s["fg"])
                    continue
                tg = p["tg"]
                if u >= 1:
                    g.put(tg["x"], tg["y"], tg["ch"], tg["fg"])
                    continue
                e = _ease(u)
                cx, cy = s["x"] + (tg["x"] - s["x"]) * 0.25 + p["jx"], 11
                a, b, c2 = (1 - e) ** 2, 2 * (1 - e) * e, e * e
                late = e > 0.82
                g.put(a * s["x"] + b * cx + c2 * tg["x"], a * s["y"] + b * cy + c2 * tg["y"],
                      tg["ch"] if late else s["ch"], tg["fg"] if late else s["fg"])
        else:
            for c in menu_cells(self.labels, self.hint) + object_cells(self.obj):
                g.put(c["x"], c["y"], c["ch"], c["fg"])
        if t >= 1400 and self.status:
            n = int((t - 1400) / 7)
            g.text(LEFT, 0, self.status[:n], "dim")
        return g.lines()


def play(scene, end: float, fps=30) -> bool:
    """Run a scene's frames until `end` ms or a key. -> True if it played to the end."""
    scr = look.Screen()
    t0 = time.time()
    finished = True
    with look.raw_input_mode():
        while True:
            t = (time.time() - t0) * 1000
            if t >= end:
                break
            if look.key_waiting():
                finished = False
                break
            scr.draw(scene(t))
            time.sleep(max(0.0, 1 / fps - ((time.time() - t0) * 1000 - t) / 1000))
        scr.draw(scene(end))
    scr.keep()
    return finished


def daily(labels, hint, status, obj_index):
    d = Daily(labels, hint, status, obj_index)
    play(d.frame, d.END)


# ── the first-ever opening: supernova → planet → seed ───────────────────────
def _hx(c):
    return look.rgb(c)


SPACE = _hx("#05060a")
NOVA = [_hx(c) for c in ["#ffffff", "#fff3a0", "#ffd04a", "#ff9a1f", "#e8501a", "#a02414", "#4a1212"]]
LAVA = [_hx(c) for c in ["#2a0806", "#5c140a", "#9c2a0e", "#e0520f", "#ff8a1a", "#ffc24a", "#fff2a8"]]
OCEAN = [_hx(c) for c in ["#08245a", "#13479c", "#2f72d6"]]
LAND = [_hx(c) for c in ["#174a22", "#2a7a34", "#53b046"]]
SAND = [_hx(c) for c in ["#9c8a4a", "#cdb46a", "#e8d48a"]]
ICE = [_hx(c) for c in ["#9fb0c8", "#d6e2f2", "#ffffff"]]
CRUST = [_hx(c) for c in ["#1a1012", "#33201c", "#5a3326"]]
SKY = [_hx(c) for c in ["#4f8fe0", "#6fa8ee", "#9cc8f6"]]
GRASS = [_hx(c) for c in ["#1f6a2c", "#2f8a3a", "#53b046"]]
SOIL = [_hx(c) for c in ["#4a2f18", "#5a3a1e", "#6b4626"]]
STEAM, ROCK, HOLE, STONE = _hx("#e6e6ea"), _hx("#b8b8c4"), _hx("#24160b"), _hx("#8a6e52")
SEED = [_hx("#e0b070"), _hx("#a87838")]
SPROUT, LEAF, BUD = _hx("#7fd65a"), _hx("#53b046"), _hx("#f6b8cf")
CLOUD = [_hx("#ffffff"), _hx("#dfe9f8")]
STAR = [_hx("#46495c"), _hx("#969cb0")]
TILEC = _hx("#1a33c4")
BAY = [0, 8, 2, 10, 12, 4, 14, 6, 3, 11, 1, 9, 15, 7, 13, 5]
PW, PH = 66, 32


def bay(x, y):
    return (BAY[(int(y) & 3) * 4 + (int(x) & 3)] + 0.5) / 16


def h3(i, j, k):
    n = (i * 374761393 + j * 668265263 + k * 1440662683) & 0xFFFFFFFF
    n = ((n ^ (n >> 13)) * 1274126177) & 0xFFFFFFFF
    n ^= n >> 16
    return n / 4294967296


def sm(t):
    return t * t * (3 - 2 * t)


def lp(a, b, t):
    return a + (b - a) * t


def noise3(x, y, z):
    xi, yi, zi = math.floor(x), math.floor(y), math.floor(z)
    u, v, w = sm(x - xi), sm(y - yi), sm(z - zi)
    return lp(lp(lp(h3(xi, yi, zi), h3(xi + 1, yi, zi), u), lp(h3(xi, yi + 1, zi), h3(xi + 1, yi + 1, zi), u), v),
              lp(lp(h3(xi, yi, zi + 1), h3(xi + 1, yi, zi + 1), u),
                 lp(h3(xi, yi + 1, zi + 1), h3(xi + 1, yi + 1, zi + 1), u), v), w)


def fbm(x, y, z):
    return (noise3(x, y, z) * 0.55 + noise3(x * 2.1 + 17, y * 2.1, z * 2.1) * 0.3
            + noise3(x * 4.3, y * 4.3 + 31, z * 4.3) * 0.15)


def cl(v, a, b):
    return a if v < a else b if v > b else v


def pick(pal, lit, x, y):
    return pal[int(cl(math.floor(lit * len(pal) + (bay(x, y) - 0.5) * 0.9), 0, len(pal) - 1))]


C0, R0 = (33, 16), 10
T_NOVA, T_SPH, T_MET, T_HIT, T_EARTH, T_ZOOM, T_ZEND, T_DIS = 400, 1300, 3300, 3900, 6000, 6600, 8400, 8250
T_DIG, T_FALL, T_LAND, T_COVER, T_SPROUT, T_BGOFF, T_MOVE, T_GROW, T_LOGO = (8800, 9100, 9600, 9750, 10150,
                                                                            10900, 11500, 11800, 12300)
T_TEXT, FIRST_END = 13100, 14300


def rot(t):
    return 0.0006 * min(t, T_ZOOM)


class First:
    def __init__(self, seed=2026, setup_next=True):
        r = rng(seed)
        self.setup_next = setup_next
        self.stars = [(int(r() * PW), int(r() * PH), r()) for _ in range(34)]
        self.np = []
        for _ in range(170):
            a0 = r() * math.pi * 2
            self.np.append((math.cos(a0), math.sin(a0), 0.006 + 0.032 * r() ** 1.4, 700 + r() * 800))
        self.deb = []
        for _ in range(16):
            a1 = -math.pi / 4 + (r() - 0.5) * 2.2
            self.deb.append((math.cos(a1), math.sin(a1), 0.01 + 0.02 * r(), 400 + r() * 400))
        self.hit = (C0[0] + 0.97 * 0.7071 * R0, C0[1] - 0.97 * 0.7071 * R0)
        dx, dy = 0.6859, -0.6859
        dz = math.sqrt(1 - dx * dx - dy * dy)
        a = rot(T_HIT)
        self.imp = (dx * math.cos(a) + dz * math.sin(a), dy, -dx * math.sin(a) + dz * math.cos(a))
        self.anc = self._anchor()
        self.T = 0

    def _landv(self, bx, by, bz):
        return fbm(bx * 2.2 + 11, by * 2.2 + 3, bz * 2.2 + 7)

    def _anchor(self):
        best, bv = C0, -1
        a = rot(T_ZOOM)
        ca, sa = math.cos(a), math.sin(a)
        for py in range(PH):
            for px in range(PW):
                dx, dy = (px + 0.5 - C0[0]) / R0, (py + 0.5 - C0[1]) / R0
                r2 = dx * dx + dy * dy
                if r2 > 0.3 or abs(dy) > 0.6:
                    continue
                dz = math.sqrt(1 - r2)
                v = self._landv(dx * ca + dz * sa, dy, -dx * sa + dz * ca)
                if v > bv:
                    bv, best = v, (px + 0.5, py + 0.5)
        return best

    def _sphere(self, P, cx, cy, R, a, shade):
        ca, sa = math.cos(a), math.sin(a)
        for py in range(max(0, int(cy - R)), min(PH - 1, int(math.ceil(cy + R))) + 1):
            for px in range(max(0, int(cx - R)), min(PW - 1, int(math.ceil(cx + R))) + 1):
                dx, dy = (px + 0.5 - cx) / R, (py + 0.5 - cy) / R
                r2 = dx * dx + dy * dy
                if r2 > 1:
                    continue
                dz = math.sqrt(1 - r2)
                L = max(0.0, -0.55 * dx - 0.45 * dy + 0.7 * dz)
                c = shade(dx * ca + dz * sa, dy, -dx * sa + dz * ca, L, px, py, dz)
                if c:
                    P.set(px, py, c)

    def _lava(self, bx, by, bz, L, px, py, dz, boost=0.0):
        v = fbm(bx * 2.6 + 5, by * 2.6, bz * 2.6 + self.T * 0.0004)
        return pick(LAVA, cl((v - 0.2) * 1.5 * (0.4 + 0.8 * L) + 0.12 * dz + boost, 0, 0.999), px, py)

    def _earth(self, bx, by, bz, L, px, py, dz=0):
        v = self._landv(bx, by, bz)
        lit = cl(0.15 + 0.9 * L, 0, 0.999)
        pal = ICE if abs(by) > 0.84 - (v - 0.5) * 0.3 else LAND if v > 0.555 else SAND if v > 0.53 else OCEAN
        return pick(pal, lit, px, py)

    def _cooling(self, bx, by, bz, L, px, py, dz):
        d = math.acos(cl(bx * self.imp[0] + by * self.imp[1] + bz * self.imp[2], -1, 1))
        front = (math.pi * 1.08 * sm(cl((self.T - T_HIT) / (T_EARTH - T_HIT), 0, 1))
                 + (noise3(bx * 4 + 3, by * 4, bz * 4) - 0.5) * 0.5)
        if d < front - 0.14:
            return self._earth(bx, by, bz, L, px, py)
        if d < front:
            return STEAM if h3(px, py, int(self.T / 90)) > 0.9 else pick(CRUST, cl(0.2 + 0.8 * L, 0, 0.999), px, py)
        return self._lava(bx, by, bz, L, px, py, dz)

    def _sapling(self, t):
        s = []
        if t >= T_COVER:
            s += [(-1, 0, SOIL[2]), (0, 0, SOIL[2]), (1, 0, SOIL[2])]
        if t >= T_SPROUT:
            s.append((0, -1, SPROUT))
        if t >= T_SPROUT + 150:
            s.append((0, -2, SPROUT))
        if t >= T_SPROUT + 300:
            s.append((1, -2, SPROUT))
        tall = t >= T_GROW
        if tall:
            s.append((0, -3, SPROUT))
        if t >= T_GROW + 200:
            s.append((-1, -3, LEAF))
        if t >= T_SPROUT + 450:
            s.append((0, -4 if tall else -3, BUD))
        return s

    def _ground(self, P, t, mask=None):
        for py in range(PH):
            for px in range(PW):
                if mask and not mask(px, py):
                    continue
                if py < 20:
                    c = pick(SKY, cl(0.999 - py / 22, 0, 0.999), px, py)
                    c1 = ((px - 14) / 5.5) ** 2 + ((py - 6) / 1.7) ** 2
                    c2 = ((px - 50) / 6.5) ** 2 + ((py - 4) / 1.8) ** 2
                    if c1 < 1:
                        c = CLOUD[1 if py > 6 else 0]
                    elif c2 < 1:
                        c = CLOUD[1 if py > 4 else 0]
                    if py == 19 and h3(px, 9, 2) > 0.72:
                        c = GRASS[2]
                elif py == 20:
                    c = GRASS[2] if h3(px, 7, 1) > 0.55 else GRASS[1]
                elif py == 21:
                    c = GRASS[0]
                else:
                    c = STONE if h3(px, py, 3) > 0.965 else pick(SOIL, noise3(px * 0.35, py * 0.35, 1), px, py)
                P.set(px, py, c)
        if mask:
            return
        hole = [(33, 22), (32, 22), (34, 22), (33, 23)]
        if T_DIG <= t < T_COVER + 300:
            dn = (math.ceil(cl((t - T_DIG) / 250, 0, 1) * 4) if t < T_COVER
                  else 4 - math.floor(cl((t - T_COVER) / 300, 0, 1) * 4))
            for k in range(dn):
                P.set(hole[k][0], hole[k][1], HOLE)
            if t < T_COVER:
                P.set(30, 21, SOIL[2])
                P.set(36, 21, SOIL[2])
                P.set(31, 21, SOIL[1])
        if T_FALL <= t < T_COVER + 150:
            sy = -2 + 24 * ((t - T_FALL) / (T_LAND - T_FALL)) ** 2 if t < T_LAND else 22
            P.set(33, sy, SEED[0])
            P.set(33, sy + 1, SEED[1])
        for dx, dy, c in self._sapling(t):
            P.set(33 + dx, 21 + dy, c)

    def frame(self, t) -> list:
        self.T = t
        P = look.Pixels(PW, PH)
        P.fill(SPACE)
        zs = math.exp(_ease(cl((t - T_ZOOM) / (T_ZEND - T_ZOOM), 0, 1)) * math.log(45)) if t >= T_ZOOM else 1
        if t < T_DIS + 400 and zs < 1.6:
            for sx, sy, sb in self.stars:
                if sb > 0.4 or int(t / 350 + sb * 9) % 3:
                    P.set(sx, sy, STAR[1 if sb > 0.72 else 0])
        if t < T_NOVA and int(t / 100) % 2 == 0:
            P.set(33, 16, NOVA[0])
        if T_NOVA <= t < T_NOVA + 1700:
            age = t - T_NOVA
            for dx, dy, sp, life in self.np:
                if age > life:
                    continue
                d = sp * age * (1 - age / (life * 2.4))
                P.set(C0[0] + dx * d, C0[1] + dy * d, NOVA[min(6, int(age / life * 7))])
            if age < 1100:
                rr = 0.045 * age
                col = NOVA[min(6, int(age / 1100 * 7))]
                n = math.ceil(math.pi * 2 * rr * 1.2) + 6
                for k in range(n):
                    if h3(k, 7, int(age / 60)) < 0.3:
                        continue
                    an = k / n * math.pi * 2
                    P.set(C0[0] + math.cos(an) * rr, C0[1] + math.sin(an) * rr, col)
            if age < 220:
                fr = 1 + 4 * (1 - age / 220)
                for y in range(-5, 6):
                    for x in range(-5, 6):
                        if x * x + y * y <= fr * fr:
                            P.set(C0[0] + x, C0[1] + y, NOVA[0 if x * x + y * y < fr * fr * 0.4 else 1])
        if T_SPH <= t < T_DIS + 400:
            a = rot(t)
            if t < T_HIT:
                g = _ease(cl((t - T_SPH) / 600, 0, 1))
                boost = 0.5 * (1 - cl((t - T_SPH) / 900, 0, 1))
                if g > 0.05:
                    self._sphere(P, C0[0], C0[1], R0 * g, a,
                                 lambda bx, by, bz, L, px, py, dz: self._lava(bx, by, bz, L, px, py, dz, boost))
            elif t < T_EARTH:
                self._sphere(P, C0[0], C0[1], R0, a, self._cooling)
            elif t < T_ZOOM:
                self._sphere(P, C0[0], C0[1], R0, a, self._earth)
            else:
                u = _ease(cl((t - T_ZOOM) / (T_ZEND - T_ZOOM), 0, 1))
                ax, ay = self.anc[0] + (C0[0] - self.anc[0]) * u, self.anc[1] + (C0[1] - self.anc[1]) * u
                self._sphere(P, ax + (C0[0] - self.anc[0]) * zs, ay + (C0[1] - self.anc[1]) * zs, R0 * zs, a,
                             self._earth)
        if T_MET <= t < T_HIT:
            um = (t - T_MET) / (T_HIT - T_MET)
            for q in range(7, -1, -1):
                uk = um - q * 0.035
                if uk < 0:
                    continue
                e = uk * uk
                P.set(68 + (self.hit[0] - 68) * e, -4 + (self.hit[1] + 4) * e, ROCK if q == 0 else NOVA[q - 1])
        if T_HIT <= t < T_HIT + 800:
            ag = t - T_HIT
            if ag < 200:
                ri = ag / 200 * 3.5
                for yy in range(-4, 5):
                    for xx in range(-4, 5):
                        dd = math.sqrt(xx * xx + yy * yy)
                        if abs(dd - ri) < 0.8 or dd < ri * 0.4:
                            P.set(self.hit[0] + xx, self.hit[1] + yy, NOVA[0 if dd < ri * 0.4 else 1])
            for dx, dy, sp, life in self.deb:
                if ag > life:
                    continue
                d = sp * ag
                P.set(self.hit[0] + dx * d, self.hit[1] + dy * d, NOVA[min(6, 2 + int(ag / life * 5))])
        if T_DIS <= t < T_BGOFF + 500:
            du = cl((t - T_DIS) / 400, 0, 1)
            self._ground(P, t, (lambda px, py: bay(px, py) < du) if du < 1 else None)
        if t >= T_BGOFF:
            bu = cl((t - T_BGOFF) / 500, 0, 1)
            if bu < 1:
                for gy in range(PH):
                    for gx in range(PW):
                        if bay(gx, gy) < bu:
                            P.px[gy][gx] = None
                for dx, dy, c in self._sapling(t):
                    P.set(33 + dx, 21 + dy, c)
            else:
                P.fill(None)
                mv = _ease(cl((t - T_MOVE) / 700, 0, 1))
                sx, sy = 33 + 15 * mv, 21 + 1 * mv       # ends at the daily tree's trunk: x48, row 11
                for dx, dy, c in self._sapling(t):
                    P.set(sx + dx, sy + dy, c)
            if t >= T_LOGO:
                rows = min(12, math.ceil((t - T_LOGO) / 10))
                for ly in range(2, 2 + rows):          # the tile: cells 1–6 = pixel rows 2–13
                    for lx in range(1, 26):
                        P.set(lx, ly, TILEC)
                for p in PIX:
                    if t >= T_LOGO + 120 + p["t"] * 0.8:
                        P.set(p["cx"], p["cy"] * 2 + (0 if p["top"] else 1), NOVA[0])
        lines = P.lines()
        if t < T_TEXT:
            lines += ["", look.fg("dim2", " " * 52 + "any key skips")]
        else:
            n = int((t - T_TEXT) / 18)
            l1 = "welcome to curieosity."
            l2a, l2b = ("let's get you set up  ›  ", "pick a model provider") if self.setup_next else \
                ("good to see you.  ›  ", "here's your notebook")
            second = (look.fg("dim", l2a[: max(0, n - len(l1))])
                      + look.fg("blue", l2b[: max(0, n - len(l1) - len(l2a))]))
            lines += [look.fg("white", l1[:n]), second]
        return lines


def first(setup_next=True) -> bool:
    f = First(setup_next=setup_next)
    return play(f.frame, FIRST_END + 400, fps=24)


def pick_object() -> int:
    return random.randrange(len(OBJECTS))
