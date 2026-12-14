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


def interactive() -> bool:
    return (termios is not None and sys.stdin.isatty() and sys.stdout.isatty()
            and os.environ.get("CURIEOSITY_PLAIN") is None)


class _Raw:
    """Keys arrive one at a time, unechoed, for as long as a menu is open. (Switching
    modes per key would drop keys typed quickly, or pasted, between switches.)"""
    def __enter__(self):
        self.fd = sys.stdin.fileno()
        self.old = termios.tcgetattr(self.fd)
        tty.setcbreak(self.fd)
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
        return ch.decode("utf-8", "ignore")


def _fit(s: str, width: int) -> str:
    return s if len(s) <= width else s[: max(1, width - 1)] + "…"


def pick(items, title: str = "", hint: str = "", start: int = 0, style=None, numbers=True, keys: str = "",
         left=None, left_w: int = 0, collapse=False, wrap=False):
    """items: [label] or [(label, detail)]. -> the chosen index, or None (back).

    `style` is a dict of colour functions from the CLI: bold, dim, accent.
    `keys` gives each item a letter that chooses it at once (quiz answers: "abcd").
    `left` is a column of art drawn beside the list (the home screen's tile), one
    pre-coloured string per line, `left_w` characters wide.
    `wrap`: long labels go on over more lines instead of being cut off with "…"
    (quiz options); not with `left`.
    `collapse`: once answered, the list is wiped and only "title  answer" stays."""
    st = style or {}
    bold, dim, accent = st.get("bold", str), st.get("dim", str), st.get("accent", str)
    rows = [(i, "") if isinstance(i, str) else (i[0], i[1] if len(i) > 1 else "") for i in items]
    if not rows:
        return None
    if title:
        print(bold(title))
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
        return int(ans) - 1 if ans.isdigit() and 1 <= int(ans) <= len(rows) else None

    cur = max(0, min(start, len(rows) - 1))
    left = left or []
    width = shutil.get_terminal_size((80, 24)).columns - 2 - left_w
    total = max(len(rows) + 1, len(left))
    wrapped = None
    if wrap and not left_w:
        import textwrap
        wrapped = [textwrap.wrap(label, max(20, width - 6)) or [""] for label, _ in rows]
        total = sum(len(w) for w in wrapped) + 1

    def L(n):
        return (left[n] if n < len(left) else " " * left_w) if left_w else ""

    def draw(first=False):
        if not first:
            sys.stdout.write(f"\x1b[{total}A")
        for n, (label, detail) in enumerate(rows):
            num = keys[n].upper() if n < len(keys) else (f"{n + 1}" if numbers and n < 9 else " ")
            if wrapped is not None:
                for j, part in enumerate(wrapped[n]):
                    lead = ((accent("› ") if n == cur else "  ") + dim(num + " ")) if j == 0 else "    "
                    sys.stdout.write("\x1b[2K" + lead + (bold(part) if n == cur else part) + "\n")
                continue
            lab = _fit(label, width - 6)
            room = width - 8 - len(lab)
            det = _fit(detail, room) if detail and room > 6 else ""
            if n == cur:
                line = accent("› ") + dim(num + " ") + bold(lab) + (dim("  " + det) if det else "")
            else:
                line = "  " + dim(num + " ") + lab + (dim("  " + det) if det else "")
            sys.stdout.write("\x1b[2K" + L(n) + line + "\n")
        sys.stdout.write("\x1b[2K" + L(len(rows)) + dim(hint or "↑↓ move · Enter choose · number jumps · q back")
                         + "\n")
        for n in range(len(rows) + 1, total if wrapped is None else 0):
            sys.stdout.write("\x1b[2K" + L(n) + "\n")
        sys.stdout.flush()

    sys.stdout.write("\x1b[?25l")          # hide the cursor while choosing
    chosen = None
    try:
        raw = _Raw().__enter__()
        draw(first=True)
        while True:
            k = _read_key()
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
            sys.stdout.write(f"\x1b[{total + (1 if title else 0)}A\r\x1b[J")
            answer = accent(rows[chosen][0]) if chosen is not None else dim("cancelled")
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
