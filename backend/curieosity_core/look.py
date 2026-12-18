"""How Curieosity looks in a terminal: the palette, what the terminal can show, and when to hold still.

Roles, not colours: blue means Curieosity did this, pink means it's about you (your
gaps, wrong answers, the reviewer's fixes), red is kept for real failures. Each
role has a dark-terminal and a light-terminal shade, and is rounded to the
nearest of 256 colours on terminals without 24-bit colour (Terminal.app).

    look.fg("blue", "text")      coloured text (plain text when colour is off)
    look.depth()                 24 | 256 | 16 | 0
    look.still()                 True: no motion (piped, NO_COLOR, CI, CURIEOSITY_STILL=1…)
    look.theme()                 "dark" | "light" (CURIEOSITY_THEME, else asks the terminal)
"""
from __future__ import annotations

import os
import re
import sys

# role -> (dark terminal, light terminal)
PALETTE = {
    "tile":  ("#1a33c4", "#1a33c4"),
    "tilefg": ("#ffffff", "#ffffff"),
    "blue":  ("#8aa2ff", "#1a33c4"),
    "pink":  ("#f6b8cf", "#b8336a"),
    "pink2": ("#c98aa3", "#d77fa2"),
    "white": ("#f4f6fb", "#0d1020"),
    "ink":   ("#b7bfd4", "#454c63"),
    "dim":   ("#6c7389", "#7a8094"),
    "dim2":  ("#3a4055", "#c3c7d4"),
    "error": ("#ff6b6b", "#c62828"),
    "warn":  ("#e8c26a", "#9a6b00"),
    "c1":    ("#7f8fc4", "#7d8cc0"),
    "c2":    ("#4f5a85", "#a6b0d3"),
    "c3":    ("#323a5a", "#c9cfe4"),
    "c4":    ("#22283d", "#e2e5ef"),
}
# Without 256 colours: the nearest of the 16 basic ones (dark, light).
BASIC = {"tile": ("44", "44"), "tilefg": ("97", "97"), "blue": ("94", "34"), "pink": ("95", "35"),
         "pink2": ("35", "35"), "white": ("1", "1"), "ink": ("0", "0"), "dim": ("2", "2"),
         "dim2": ("2", "2"), "error": ("31", "31"), "warn": ("33", "33"),
         "c1": ("94", "34"), "c2": ("34", "2"), "c3": ("2", "2"), "c4": ("2", "2")}

_cache: dict = {}


def _env_off() -> bool:
    return (os.environ.get("NO_COLOR") is not None or os.environ.get("TERM") == "dumb"
            or os.environ.get("CI") is not None)


def depth() -> int:
    """How many colours the terminal shows: 24 (millions), 256, 16, or 0 (none)."""
    if "depth" not in _cache:
        if not sys.stdout.isatty() or _env_off():
            d = 0
        elif os.environ.get("CURIEOSITY_COLORS") in ("0", "16", "256", "24"):
            d = int(os.environ["CURIEOSITY_COLORS"])
        elif os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit"):
            d = 24
        elif os.environ.get("TERM_PROGRAM") in ("iTerm.app", "WezTerm", "ghostty", "vscode"):
            d = 24
        elif "256" in os.environ.get("TERM", "") or os.environ.get("TERM_PROGRAM") == "Apple_Terminal":
            d = 256
        else:
            d = 16
        _cache["depth"] = d
    return _cache["depth"]


def still() -> bool:
    """No motion: piped output, NO_COLOR, TERM=dumb, CI, or CURIEOSITY_STILL=1 (colour stays)."""
    return (depth() == 0 or os.environ.get("CURIEOSITY_STILL") not in (None, "", "0")
            or not sys.stdin.isatty())


def width() -> int:
    import shutil
    return shutil.get_terminal_size((80, 24)).columns


def height() -> int:
    import shutil
    return shutil.get_terminal_size((80, 24)).lines


def theme() -> str:
    """'light' or 'dark'. CURIEOSITY_THEME wins; otherwise the terminal is asked for its
    background colour (OSC 11, 80 ms to answer); no answer means dark."""
    if "theme" in _cache:
        return _cache["theme"]
    t = os.environ.get("CURIEOSITY_THEME", "").lower()
    if t not in ("light", "dark"):
        t = _ask_background() or "dark"
    _cache["theme"] = t
    return t


def _ask_background():
    if not (sys.stdin.isatty() and sys.stdout.isatty()) or depth() == 0:
        return None
    try:
        import select
        import termios
        import tty
    except ImportError:
        return None
    fd = sys.stdin.fileno()
    try:
        old = termios.tcgetattr(fd)
    except termios.error:
        return None
    reply = b""
    try:
        tty.setcbreak(fd, termios.TCSANOW)      # NOW, not FLUSH: keep what was typed ahead
        sys.stdout.write("\x1b]11;?\x07")
        sys.stdout.flush()
        import time
        end = time.time() + 0.08
        while time.time() < end:
            if not select.select([fd], [], [], max(0.0, end - time.time()))[0]:
                break
            reply += os.read(fd, 64)
            if reply.endswith(b"\x07") or reply.endswith(b"\x1b\\"):
                break
    except OSError:
        return None
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
    m = re.search(rb"rgb:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)", reply)
    if not m:
        return None
    r, g, b = (int(x[:2], 16) for x in m.groups())
    return "light" if (0.2126 * r + 0.7152 * g + 0.0722 * b) > 140 else "dark"


# ── colour codes ────────────────────────────────────────────────────────────
def rgb(hexcode: str) -> tuple:
    h = hexcode.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


_CUBE = [0, 95, 135, 175, 215, 255]


def to256(r: int, g: int, b: int) -> int:
    """The nearest xterm-256 colour."""
    def near(v):
        return min(range(6), key=lambda i: abs(_CUBE[i] - v))
    ci = 16 + 36 * near(r) + 6 * near(g) + near(b)
    cr, cg, cb = _CUBE[near(r)], _CUBE[near(g)], _CUBE[near(b)]
    grey = max(0, min(23, round((r + g + b) / 3 - 8) // 10))
    gv = 8 + grey * 10
    d_cube = (cr - r) ** 2 + (cg - g) ** 2 + (cb - b) ** 2
    d_grey = (gv - r) ** 2 + (gv - g) ** 2 + (gv - b) ** 2
    return 232 + grey if d_grey < d_cube else ci


def code(color, background=False) -> str:
    """The SGR parameters for a role name or an (r, g, b) tuple; "" when colour is off."""
    d = depth()
    if d == 0 or color is None:
        return ""
    if isinstance(color, str):
        if d == 16:
            c = BASIC[color][1 if theme() == "light" else 0]
            if background and c.isdigit() and 30 <= int(c) <= 37:
                return str(int(c) + 10)
            if background and c.isdigit() and 90 <= int(c) <= 97:
                return str(int(c) + 10)
            return "" if background else c
        color = rgb(PALETTE[color][1 if theme() == "light" else 0])
    r, g, b = color
    if d == 24:
        return f"{48 if background else 38};2;{r};{g};{b}"
    return f"{48 if background else 38};5;{to256(r, g, b)}"


def fg(role, s, bold=False, strike=False) -> str:
    c = code(role)
    extra = (";1" if bold else "") + (";9" if strike else "")
    if not c and not extra:
        return str(s)
    if depth() == 0:
        return str(s)
    return f"\x1b[{(c + extra).lstrip(';')}m{s}\x1b[0m"


def on(role_bg, role_fg, s) -> str:
    b, f = code(role_bg, background=True), code(role_fg)
    if not b:
        return str(s)
    return f"\x1b[{b}{';' + f if f else ''}m{s}\x1b[0m"


def visible_len(s: str) -> int:
    return len(re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", s))


# ── drawing grids ───────────────────────────────────────────────────────────
class Cells:
    """A grid of characters, each with a role (text colour) and an optional background role.
    Rendered line by line with as few colour codes as possible."""

    def __init__(self, w: int, h: int):
        self.w, self.h = w, h
        self.clear()

    def clear(self):
        self.ch = [[" "] * self.w for _ in range(self.h)]
        self.st = [[None] * self.w for _ in range(self.h)]   # (fg, bg, strike) or None

    def put(self, x, y, c, fg_=None, bg=None, strike=False):
        x, y = int(round(x)), int(round(y))
        if 0 <= x < self.w and 0 <= y < self.h:
            self.ch[y][x] = c
            self.st[y][x] = (fg_, bg, strike) if (fg_ or bg or strike) else None

    def text(self, x, y, s, fg_=None, bg=None):
        for i, c in enumerate(s):
            self.put(x + i, y, c, fg_, bg)

    def empty(self, x, y):
        x, y = int(round(x)), int(round(y))
        return 0 <= x < self.w and 0 <= y < self.h and self.ch[y][x] == " " and self.st[y][x] is None

    def line(self, y) -> str:
        out, cur = [], None
        for x in range(self.w):
            st = self.st[y][x]
            if st != cur:
                out.append("\x1b[0m" if cur is not None else "")
                if st is not None:
                    parts = [p for p in (code(st[0]) if st[0] else "",
                                         code(st[1], background=True) if st[1] else "",
                                         "9" if st[2] else "") if p]
                    if parts and depth():
                        out.append(f"\x1b[{';'.join(parts)}m")
                cur = st
            out.append(self.ch[y][x])
        if cur is not None and depth():
            out.append("\x1b[0m")
        return "".join(out).rstrip() if cur is None else "".join(out)

    def lines(self) -> list:
        return [self.line(y) for y in range(self.h)]


class Pixels:
    """Square 'pixels', two per terminal cell (▀: top = text colour, bottom = background).
    None is see-through: the terminal's own background."""

    def __init__(self, w: int, h: int):
        self.w, self.h = w, h
        self.px = [[None] * w for _ in range(h)]

    def fill(self, c):
        for row in self.px:
            for x in range(self.w):
                row[x] = c

    def set(self, x, y, c):
        import math
        x, y = math.floor(x), math.floor(y)
        if 0 <= x < self.w and 0 <= y < self.h:
            self.px[y][x] = c

    def lines(self) -> list:
        out = []
        for cy in range(0, self.h, 2):
            top, bot = self.px[cy], self.px[cy + 1] if cy + 1 < self.h else [None] * self.w
            row, cur = [], None
            for x in range(self.w):
                t, b = top[x], bot[x]
                if t is None and b is None:
                    key, ch = ("", ""), " "
                elif t is None:
                    key, ch = (code(b), ""), "▄"
                elif b is None:
                    key, ch = (code(t), ""), "▀"
                elif t == b:
                    key, ch = (code(t), ""), "█"
                else:
                    key, ch = (code(t), code(b, background=True)), "▀"
                if key != cur:
                    row.append("\x1b[0m" + (f"\x1b[{';'.join(p for p in key if p)}m" if any(key) else ""))
                    cur = key
                row.append(ch)
            row.append("\x1b[0m")
            out.append("".join(row))
        return out


class Screen:
    """Redraws a block of lines in place: each frame moves back up and rewrites them."""

    def __init__(self, out=None):
        self.out = out or sys.stdout
        self.n = 0

    def draw(self, lines: list):
        buf = []
        if self.n:
            buf.append(f"\x1b[{self.n}A\r")
        for ln in lines:
            buf.append("\x1b[2K" + ln + "\n")
        for _ in range(self.n - len(lines)):        # a shorter frame: blank what's left
            buf.append("\x1b[2K\n")
        extra = max(0, self.n - len(lines))
        if extra:
            buf.append(f"\x1b[{extra}A")
        self.out.write("".join(buf))
        self.out.flush()
        self.n = len(lines)

    def erase(self):
        """Remove the block and leave the cursor where it started."""
        if self.n:
            self.out.write(f"\x1b[{self.n}A\r" + "\x1b[2K\n" * self.n + f"\x1b[{self.n}A")
            self.out.flush()
        self.n = 0

    def keep(self):
        """Leave the block where it is; the next print goes under it."""
        self.n = 0


def hide_cursor(hide=True):
    if sys.stdout.isatty():
        sys.stdout.write("\x1b[?25l" if hide else "\x1b[?25h")
        sys.stdout.flush()


def key_waiting() -> bool:
    """A key was pressed (used to skip animations). Consumes it."""
    try:
        import select
    except ImportError:
        return False
    if not sys.stdin.isatty():
        return False
    fd = sys.stdin.fileno()
    if select.select([fd], [], [], 0)[0]:
        try:
            os.read(fd, 32)
        except OSError:
            pass
        return True
    return False


class raw_input_mode:
    """Keys aren't echoed and arrive one at a time while an animation plays,
    so a key press can skip it without printing junk."""

    def __enter__(self):
        self.old = None
        try:
            import termios
            import tty
            if sys.stdin.isatty():
                self.fd = sys.stdin.fileno()
                self.old = termios.tcgetattr(self.fd)
                tty.setcbreak(self.fd, termios.TCSANOW)  # keep what was typed ahead
        except Exception:      # noqa: BLE001
            self.old = None
        hide_cursor(True)
        return self

    def __exit__(self, *exc):
        hide_cursor(False)
        if self.old is not None:
            import termios
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)
