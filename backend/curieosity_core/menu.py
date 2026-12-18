"""Arrow-key menus for the terminal, with no extra packages.

pick() shows a list in place; ↑/↓ (or j/k) move, Enter chooses, a number
jumps straight to that item, q or Esc goes back. When the terminal can't do
raw keys (a pipe, a test, Windows without a console), it falls back to a
numbered list and a typed answer, so nothing here ever blocks a script.
"""
from __future__ import annotations

import os
import shutil
import sys

try:
    import select
    import termios
    import tty
except ImportError:          # Windows
    termios = None

BACK = None


class Typed(str):
    """What pick() returns when, in `typing` mode, the student starts typing instead of
    choosing: the text so far. The caller hands it to the prompt, so nothing is lost."""


def interactive() -> bool:
    return (termios is not None and sys.stdin.isatty() and sys.stdout.isatty()
            and os.environ.get("CURIEOSITY_PLAIN") is None)


class _Raw:
    """Keys arrive one at a time, unechoed, for as long as a menu is open. (Switching
    modes per key would drop keys typed quickly, or pasted, between switches.)"""
    def __enter__(self):
        self.fd = sys.stdin.fileno()
        self.old = termios.tcgetattr(self.fd)
        tty.setcbreak(self.fd, termios.TCSANOW)  # keep what was typed ahead
        return self

    def __exit__(self, *exc):
        termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)


def _key() -> str:
    """One keypress: 'up', 'down', 'enter', 'back', a digit, or the character."""
    with _Raw():
        return _read_key()


def _read_key() -> str:
    fd = sys.stdin.fileno()
    if True:
        ch = os.read(fd, 1)
        if ch == b"":                      # end of input (stdin closed): a stop, never an answer
            return "back"
        if ch == b"\x1b":
            # Arrow keys arrive as ESC [ A; a lone ESC means "back".
            seq = b""
            while select.select([fd], [], [], 0.03)[0]:
                seq += os.read(fd, 1)
                if len(seq) >= 2:
                    break
            return {b"[A": "up", b"OA": "up", b"[B": "down", b"OB": "down"}.get(seq, "back" if not seq else "")
        if ch in (b"\r", b"\n"):
            return "enter"
        if ch == b"\x03":
            raise KeyboardInterrupt
        if ch == b"\x04":
            return "back"
        if ch[0] >= 0xC0:                  # the rest of a UTF-8 character
            ch += os.read(fd, 1 if ch[0] < 0xE0 else 2 if ch[0] < 0xF0 else 3)
        return ch.decode("utf-8", "ignore")


def _wrap_plain(s: str, width: int) -> list:
    """`s` over as many lines of `width` as it needs (never cut off)."""
    import textwrap
    return textwrap.wrap(str(s), max(10, width), break_on_hyphens=False) or [""]


def _fit(s: str, width: int) -> str:
    return s if len(s) <= width else s[: max(1, width - 1)] + "…"


def pick(items, title: str = "", hint: str = "", start: int = 0, style=None, numbers=True, keys: str = "",
         left=None, left_w: int = 0, collapse=False, wrap=False, typing=False):
    """items: [label] or [(label, detail)]. -> the chosen index, or None (back).

    `style` is a dict of colour functions from the CLI: bold, dim, accent.
    `keys` gives each item a letter that chooses it at once (quiz answers: "abcd").
    `left` is a column of art drawn beside the list (the home screen's tile), one
    pre-coloured string per line, `left_w` characters wide.
    Long labels and descriptions always go on over more lines; nothing is cut off.
    (`wrap` is still accepted, for callers that ask for it.)
    `collapse`: once answered, the list is wiped and only "title  answer" stays.
    `typing`: the list sits under a text prompt, so a letter (or any key that isn't a
    number, an arrow, Enter or Esc) closes it and comes back as Typed(text): j/k/q are
    letters then, not moves. Typed answers in plain mode come back the same way."""
    st = style or {}
    bold, dim, accent = st.get("bold", str), st.get("dim", str), st.get("accent", str)
    rows = [(i, "") if isinstance(i, str) else (i[0], i[1] if len(i) > 1 else "") for i in items]
    if not rows:
        return None
    title_lines = 0
    if title:
        tw = max(24, shutil.get_terminal_size((80, 24)).columns - 1)
        head = [ln for part in title.split("\n") for ln in (_wrap_plain(part, tw) if "\x1b" not in part else [part])]
        for ln in head:
            print(bold(ln))
        title_lines = len(head)
    if not interactive():
        for n, (label, detail) in enumerate(rows, 1):
            tag = keys[n - 1].upper() if n <= len(keys) else str(n)
            print(f"  {tag}. {label}" + (dim(f"  {detail}") if detail else ""))
        try:
            ans = input("  " + ("letter" if keys else "number") + " (Enter to go back): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return None
        if keys and len(ans) == 1 and ans in keys[:len(rows)]:  # (len 1: see above)
            return keys.index(ans)
        if ans.isdigit() and 1 <= int(ans) <= len(rows):
            return int(ans) - 1
        return Typed(ans) if typing and ans and not ans.isdigit() and ans not in ("q", "Q") else None

    cur = max(0, min(start, len(rows) - 1))
    left = left or []
    drawn = [0]                  # how many lines the last draw took (to go back up over)

    def L(n):
        return (left[n] if n < len(left) else " " * left_w) if left_w else ""

    def layout():
        """Every row as the lines it takes at the terminal's width NOW: a long label goes on
        over more lines, and a description that won't fit beside it goes underneath.
        Nothing is cut off."""
        width = max(24, shutil.get_terminal_size((80, 24)).columns - 1 - left_w)
        avail = width - 4                                   # "› 1 " in front
        out = []
        for n, (label, detail) in enumerate(rows):
            num = keys[n].upper() if n < len(keys) else (f"{n + 1}" if numbers and n < 9 else " ")
            mark = (accent("› ") if n == cur else "  ") + dim(num + " ")
            text = bold if n == cur else (lambda x: x)
            if len(label) + (2 + len(detail) if detail else 0) <= avail:
                out.append(mark + text(label) + (dim("  " + detail) if detail else ""))
                continue
            parts = _wrap_plain(label, avail)
            out.append(mark + text(parts[0]))
            out += ["    " + text(x) for x in parts[1:]]
            out += ["    " + dim(x) for x in (_wrap_plain(detail, avail) if detail else [])]
        out += [dim(x) for x in _wrap_plain(hint or "↑↓ move · Enter choose · number jumps · q back", width)]
        return out

    def draw(first=False):
        lines = layout()
        total = max(len(lines), len(left))
        buf = [] if first or not drawn[0] else [f"\x1b[{drawn[0]}A"]
        for n in range(total):
            buf.append("\x1b[2K" + L(n) + (lines[n] if n < len(lines) else "") + "\n")
        for _ in range(drawn[0] - total):               # the menu got shorter (a wider terminal)
            buf.append("\x1b[2K\n")
        if drawn[0] > total:
            buf.append(f"\x1b[{drawn[0] - total}A")
        sys.stdout.write("".join(buf))
        sys.stdout.flush()
        drawn[0] = total

    sys.stdout.write("\x1b[?25l")          # hide the cursor while choosing
    chosen = None
    typed = None
    try:
        raw = _Raw().__enter__()
        draw(first=True)
        while True:
            k = _read_key()
            if typing and len(k) == 1 and k.isprintable() and not (k.isdigit() and numbers):
                typed = Typed(k)
                return typed
            if k in ("up", "k"):
                cur = (cur - 1) % len(rows)
            elif k in ("down", "j", "\t"):
                cur = (cur + 1) % len(rows)
            elif k == "enter":
                chosen = cur
                return cur
            elif keys and len(k) == 1 and k.lower() in keys[:len(rows)]:
                # len 1: "" is "in" every string, and used to pick A on end of input
                cur = keys.index(k.lower())
                draw()
                chosen = cur
                return cur
            elif k in ("back", "q", "Q"):
                return None
            elif k.isdigit() and numbers and 1 <= int(k) <= min(9, len(rows)):
                cur = int(k) - 1
                draw()
                chosen = cur
                return cur
            draw()
    finally:
        try:
            raw.__exit__(None, None, None)
        except (NameError, termios.error):
            pass
        if collapse:
            sys.stdout.write(f"\x1b[{drawn[0] + title_lines}A\r\x1b[J")
            if typed is None:              # typing: the menu goes quietly, the prompt takes over
                answer = accent(rows[chosen][0]) if chosen is not None else dim("skipped")
                sys.stdout.write((bold(title) + "  " if title else "  ") + answer + "\n")
        sys.stdout.write("\x1b[?25h")
        sys.stdout.flush()


def clear():
    if sys.stdout.isatty():
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.flush()


def pause(dim=str):
    """Wait for any key (or Enter, without a terminal) before going back."""
    if interactive():
        print(dim("\npress any key to go back"))
        try:
            _key()
        except KeyboardInterrupt:
            pass
    else:
        try:
            input(dim("\nEnter to go back"))
        except EOFError:
            pass
