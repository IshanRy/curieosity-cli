"""The chat prompt: a line editor that opens a command list as soon as you type "/".

    cu > /qz
      › /quiz [topic]        a 5-question quiz
        /flashcards [topic]  flashcards, reviewed here

Type and the list narrows (fuzzy: "/fc" finds /flashcards, "/mist" finds the
command about mistakes). ↑/↓ move, Tab fills the command in, Enter runs it (or
fills it in and waits, when it needs something after it), Esc hides the list.
Without a list, ↑/↓ walk back through what you sent before.

No extra packages: raw keys through termios, drawing with plain ANSI. Where
there is no terminal to draw in (a pipe, a test, Windows), it is input().
"""
from __future__ import annotations

import os
import shutil
import sys
import unicodedata

try:
    import select
    import termios
    import tty
except ImportError:          # Windows
    termios = None

MAX_SHOWN = 8


# ── fuzzy matching ──────────────────────────────────────────────────────────
def _fuzzy(query: str, text: str):
    """(score, matched positions) for `query` as a subsequence of `text`, or None.

    Higher is better: a prefix beats a word start, which beats a run of letters
    in the middle, which beats letters scattered about."""
    q, t = query.lower(), text.lower()
    if not q:
        return 0, []
    n, m = len(q), len(t)
    if n > m:
        return None
    NEG = float("-inf")
    # best[i][j]: best score matching q[:i+1] with q[i] at t[j]
    best = [[NEG] * m for _ in range(n)]
    back = [[-1] * m for _ in range(n)]
    for i in range(n):
        for j in range(i, m):
            if t[j] != q[i]:
                continue
            start = j == 0 or not t[j - 1].isalnum()
            bonus = 8 if j == 0 else 6 if start else 0
            if i == 0:
                best[i][j] = bonus - j * 0.1
                continue
            for k in range(i - 1, j):
                if best[i - 1][k] == NEG:
                    continue
                s = best[i - 1][k] + bonus + (5 if k == j - 1 else -min(3, j - k - 1))
                if s > best[i][j]:
                    best[i][j], back[i][j] = s, k
    j = max(range(m), key=lambda x: best[n - 1][x])
    if best[n - 1][j] == NEG:
        return None
    score, pos = best[n - 1][j], []
    for i in range(n - 1, -1, -1):
        pos.append(j)
        j = back[i][j]
    return score, pos[::-1]


def matches(query: str, commands):
    """The commands for what's typed after "/", best first: [(command, positions)].

    commands: [(name, args, what)] — name like "/quiz", args like "[topic]"."""
    q = query.strip().lower()
    out = []
    for order, cmd in enumerate(commands):
        name = cmd[0].lstrip("/")
        hit = _fuzzy(q, name)
        if hit is not None:
            out.append((hit[0] + 100, -order, cmd, [p + 1 for p in hit[1]]))
            continue
        # The description counts too, but only for whole pieces of words: "/mistakes"
        # finds /review, while scattered letters in a long description find nothing.
        if len(q) >= 3 and any(w.startswith(q) for w in _words(cmd[2])):
            out.append((0, -order, cmd, []))
    out.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [(cmd, pos) for _, _, cmd, pos in out]


def _words(s: str):
    return "".join(ch.lower() if ch.isalnum() else " " for ch in s).split()


# ── widths ──────────────────────────────────────────────────────────────────
def _cw(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _w(s: str) -> int:
    return sum(_cw(c) for c in s)


def _wrap_w(s: str, width: int) -> list:
    """`s` over as many lines of `width` display columns as it needs."""
    width = max(8, width)
    lines, cur = [], ""
    for word in str(s).split():
        while _w(word) > width:                          # one word longer than the line
            room = width - _w(cur) - (1 if cur else 0)
            if room < 4 and cur:
                lines.append(cur)
                cur = ""
                continue
            cut = room if cur else width
            lines.append((cur + " " if cur else "") + word[:cut])
            cur, word = "", word[cut:]
        if cur and _w(cur) + 1 + _w(word) > width:
            lines.append(cur)
            cur = word
        else:
            cur = (cur + " " + word) if cur else word
    if cur:
        lines.append(cur)
    return lines or [""]


def _clip(s: str, width: int) -> str:
    out, n = [], 0
    for ch in s:
        if n + _cw(ch) > width:
            return "".join(out)[:-1] + "…" if out else ""
        out.append(ch)
        n += _cw(ch)
    return "".join(out)


# ── the editor ──────────────────────────────────────────────────────────────
def interactive() -> bool:
    return (termios is not None and sys.stdin.isatty() and sys.stdout.isatty()
            and os.environ.get("CURIEOSITY_PLAIN") is None)


class Prompt:
    """read() one line. `prompt` is (plain text, the same text coloured)."""

    def __init__(self, prompt, commands, style=None):
        self.plain, self.styled = prompt
        self.commands = commands
        st = style or {}
        self.bold = st.get("bold", str)
        self.dim = st.get("dim", str)
        self.accent = st.get("accent", str)
        self.history: list = []

    # Plain input() where nothing can be drawn.
    def read(self, initial: str = "") -> str:
        """`initial`: text already typed (into a menu that handed over to this prompt)."""
        if not interactive():
            if initial:
                return initial
            return input(self.styled if sys.stdout.isatty() else self.plain)
        return self._edit(initial)

    def _edit(self, initial: str = "") -> str:
        self.buf, self.pos = list(initial), len(initial)
        self.sel, self.hidden, self.row = 0, False, 0
        self.hist_at, self.draft = len(self.history), ""
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        tty.setcbreak(fd, termios.TCSANOW)      # NOW, not FLUSH: keep what was typed ahead
        sys.stdout.write("\n")
        try:
            self._draw()
            while True:
                k = self._key(fd)
                done = self._handle(k)
                if done is not None:
                    self._draw(final=True)
                    line = "".join(self.buf)
                    if line.strip() and (not self.history or self.history[-1] != line):
                        self.history.append(line)
                    return line
                self._draw()
        except KeyboardInterrupt:
            self._draw(final=True)
            raise
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
            sys.stdout.flush()

    # ── keys ────────────────────────────────────────────────────────────────
    @staticmethod
    def _key(fd) -> str:
        ch = os.read(fd, 1)
        if ch == b"":
            raise EOFError
        if ch == b"\x1b":
            seq = b""
            while select.select([fd], [], [], 0.03)[0]:
                seq += os.read(fd, 1)
                if seq[-1:].isalpha() or seq[-1:] == b"~" or len(seq) > 6:
                    break
            return {b"[A": "up", b"OA": "up", b"[B": "down", b"OB": "down",
                    b"[C": "right", b"OC": "right", b"[D": "left", b"OD": "left",
                    b"[H": "home", b"OH": "home", b"[1~": "home", b"[F": "end", b"OF": "end",
                    b"[4~": "end", b"[3~": "delete", b"[Z": "backtab",
                    b"b": "wordleft", b"f": "wordright", b"[1;5D": "wordleft", b"[1;5C": "wordright",
                    b"[1;3D": "wordleft", b"[1;3C": "wordright"}.get(seq, "esc" if not seq else "")
        lead = ch[0]
        if lead >= 0xC0:                         # the rest of a UTF-8 character
            more = 1 if lead < 0xE0 else 2 if lead < 0xF0 else 3
            ch += os.read(fd, more)
            return ch.decode("utf-8", "ignore")
        return {b"\r": "enter", b"\n": "enter", b"\x7f": "backspace", b"\x08": "backspace",
                b"\t": "tab", b"\x01": "home", b"\x05": "end", b"\x02": "left", b"\x06": "right",
                b"\x15": "kill_left", b"\x0b": "kill_right", b"\x17": "kill_word",
                b"\x03": "ctrl_c", b"\x04": "ctrl_d", b"\x0c": "ctrl_l",
                b"\x10": "up", b"\x0e": "down"}.get(ch, ch.decode("utf-8", "ignore"))

    def _listing(self):
        """The commands to show under the line now ([] when the list is closed)."""
        text = "".join(self.buf)
        if self.hidden or not text.startswith("/") or " " in text:
            return []
        return matches(text[1:], self.commands)

    def _handle(self, k):
        items = self._listing()
        if k == "ctrl_c":
            if self.buf:                              # first Ctrl+C clears the line, like a shell
                self.buf, self.pos, self.hidden = [], 0, False
                return None
            raise KeyboardInterrupt
        if k == "ctrl_d":
            if not self.buf:
                raise EOFError
            k = "delete"
        if items:
            if k in ("up", "backtab"):
                self.sel = (self.sel - 1) % len(items)
                return None
            if k == "down":
                self.sel = (self.sel + 1) % len(items)
                return None
            if k == "tab":
                self._fill(items[self.sel][0], space=True)
                return None
            if k == "enter":
                cmd = items[self.sel][0]
                if cmd[1].startswith("<"):            # needs something after it: fill in, wait
                    self._fill(cmd, space=True)
                    return None
                self._fill(cmd, space=False)
                return True
            if k == "esc":
                self.hidden = True
                return None
        if k == "enter":
            return True
        if k == "esc":
            return None
        if k == "tab":                                # the list was closed: open it again
            self.hidden = False
            return None
        if k in ("up", "down"):
            self._history(-1 if k == "up" else 1)
            return None
        if k == "ctrl_l":
            sys.stdout.write("\x1b[2J\x1b[H\n")
            self.row = 0
            return None
        before = list(self.buf)
        if k == "left":
            self.pos = max(0, self.pos - 1)
        elif k == "right":
            self.pos = min(len(self.buf), self.pos + 1)
        elif k == "home":
            self.pos = 0
        elif k == "end":
            self.pos = len(self.buf)
        elif k == "wordleft":
            self.pos = self._word_start()
        elif k == "wordright":
            p = self.pos
            while p < len(self.buf) and self.buf[p] == " ":
                p += 1
            while p < len(self.buf) and self.buf[p] != " ":
                p += 1
            self.pos = p
        elif k == "backspace":
            if self.pos:
                del self.buf[self.pos - 1]
                self.pos -= 1
        elif k == "delete":
            if self.pos < len(self.buf):
                del self.buf[self.pos]
        elif k == "kill_left":
            del self.buf[:self.pos]
            self.pos = 0
        elif k == "kill_right":
            del self.buf[self.pos:]
        elif k == "kill_word":
            s = self._word_start()
            del self.buf[s:self.pos]
            self.pos = s
        elif len(k) == 1 and (k.isprintable() or k == " "):
            self.buf.insert(self.pos, k)
            self.pos += 1
        if self.buf != before:
            self.sel, self.hidden = 0, False
        return None

    def _word_start(self) -> int:
        p = self.pos
        while p > 0 and self.buf[p - 1] == " ":
            p -= 1
        while p > 0 and self.buf[p - 1] != " ":
            p -= 1
        return p

    def _fill(self, cmd, space):
        self.buf = list(cmd[0] + (" " if space and cmd[1] else ""))
        self.pos, self.sel = len(self.buf), 0

    def _history(self, step):
        if not self.history:
            return
        if self.hist_at == len(self.history):
            self.draft = "".join(self.buf)
        self.hist_at = max(0, min(len(self.history), self.hist_at + step))
        text = self.draft if self.hist_at == len(self.history) else self.history[self.hist_at]
        self.buf, self.pos, self.hidden = list(text), len(text), True

    # ── drawing ─────────────────────────────────────────────────────────────
    def _ghost(self) -> str:
        """What a command still wants, greyed out after the cursor: "/web " → "<query>"."""
        text = "".join(self.buf)
        if self.pos != len(self.buf) or not text.startswith("/") or not text.endswith(" "):
            return ""
        word = text.split()[0] if text.split() else ""
        if text.strip() != word:
            return ""
        for name, args, _ in self.commands:
            if name == word and args:
                return args
        return ""

    def _draw(self, final=False):
        W = max(20, shutil.get_terminal_size((80, 24)).columns)
        out = ["\r"]
        if self.row:
            out.append(f"\x1b[{self.row}A")
        out.append("\x1b[J")
        text = "".join(self.buf)
        ghost = "" if final else self._ghost()
        out.append(self.styled + text + (self.dim(ghost) if ghost else ""))
        total = _w(self.plain) + _w(text) + _w(ghost)
        if total and total % W == 0:
            out.append("\r\n")                    # a line that fills the width exactly: move on
        end_row = total // W
        items = [] if final else self._listing()
        if items:
            self.sel = min(self.sel, len(items) - 1)
            top = max(0, min(self.sel - MAX_SHOWN + 1, len(items) - MAX_SHOWN))
            shown = items[top:top + MAX_SHOWN]
            namew = min(28, max(_w(c[0] + (" " + c[1] if c[1] else "")) for c, _ in shown))
            # As many rows as fit under the prompt (a wrapped row takes several lines),
            # always including the chosen one.
            room = max(3, shutil.get_terminal_size((80, 24)).lines - end_row - 3)
            rows = [(i, self._row(cmd, pos, i == self.sel, namew, W - 1)) for i, (cmd, pos) in
                    enumerate(shown, start=top)]
            while len(rows) > 1 and sum(len(r) for _, r in rows) > room:
                rows.pop(0 if rows[-1][0] == self.sel else -1)
            for _, lines in rows:
                for ln in lines:
                    out.append("\r\n" + ln)
                    end_row += 1
            shown = rows
            more = len(items) - len(shown)
            hint = "↑↓ choose · Tab fill in · Enter run · Esc hide" + (f" · {more} more" if more else "")
            for ln in _wrap_w(hint, W - 3):
                out.append("\r\n  " + self.dim(ln))
                end_row += 1
        if final:
            out.append("\r\n")
            self.row = 0
        else:
            cur = _w(self.plain) + _w(text[:self.pos])
            crow, ccol = cur // W, cur % W
            up = end_row - crow
            out.append(("\x1b[%dA" % up if up > 0 else "") + "\r" + ("\x1b[%dC" % ccol if ccol else ""))
            self.row = crow
        sys.stdout.write("".join(out))
        sys.stdout.flush()

    def _row(self, cmd, pos, chosen, namew, width):
        name, args, what = cmd
        lit = set(pos)
        plain = self.bold if chosen else str
        shown = "".join(self.accent(self.bold(ch)) if i in lit else plain(ch) for i, ch in enumerate(name))
        label_w = _w(name) + (1 + _w(args) if args else 0)
        label = shown + (" " + self.dim(args) if args else "")
        pad = " " * max(1, namew - label_w + 2)
        room = width - 4 - max(label_w, namew) - 2
        mark = self.accent("› ") if chosen else "  "
        if _w(what) <= room:                           # fits beside the command
            return ["  " + mark + label + pad + self.dim(what)]
        # Doesn't: the description goes underneath, as many lines as it needs. Nothing cut.
        return ["  " + mark + label] + ["      " + self.dim(x) for x in _wrap_w(what, width - 6)]
