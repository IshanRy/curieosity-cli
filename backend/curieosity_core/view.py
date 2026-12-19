"""What a turn looks like while it happens: the decay chain, then the answer as it's written.

    ✓ route ── ✓ find ── ⠂ write                                1.9s
      groq · openai/gpt-oss-120b · 5,174 tokens in

The chain is Curieosity's real steps, not a generic spinner. When the first word of
the answer arrives the chain is erased and the answer streams in, in a blue
gutter. Steps after it (check, remember) show as a chain under the answer and
are erased too, so only the answer stays in scrollback.
"""
from __future__ import annotations

import sys
import threading
import time

from . import look, texmath
from .steps import NAMES

SPIN = "⠁⠂⠄⡀⢀⠠⠐⠈"          # one dot circling a braille cell: copper's single 4s electron
GUTTER = "│ "


def answer_width() -> int:
    return max(16, min(98, look.width() - 3))


def wrap_tokens(tokens: list, width: int) -> list:
    """Greedy word wrap of [(word, style)] where word "\\n" ends a paragraph.
    -> [[(word, style, col)], …] one list per line."""
    lines, cur, col = [], [], 0
    for word, style in tokens:
        if word == "\n":
            lines.append(cur)
            cur, col = [], 0
            continue
        need = len(word) + (1 if cur else 0)
        if cur and col + need > width:
            lines.append(cur)
            cur, col = [], 0
            need = len(word)
        start = col + (1 if cur else 0)
        cur.append((word, style, start))
        col = start + len(word)
    lines.append(cur)
    return lines


def tokens_of(text: str) -> list:
    out = []
    paras = texmath.render(str(text)).replace("\r", "").split("\n")
    for i, para in enumerate(paras):
        out += [(w, None) for w in para.split()]
        if i < len(paras) - 1:
            out.append(("\n", None))
    return out


def render_line(line: list, gutter=True) -> str:
    parts = [look.fg("blue", GUTTER) if gutter else ""]
    col = 0
    for word, style, start in line:
        parts.append(" " * (start - col))
        if style == "strike":
            parts.append(look.fg("pink", word, strike=True))
        elif style == "new":
            parts.append(look.fg("pink", word))
        else:
            parts.append(look.fg("white", word))
        col = start + len(word)
    return "".join(parts)


def print_answer(text: str) -> int:
    """A finished answer, in the gutter. -> how many lines it took."""
    lines = wrap_tokens(tokens_of(text), answer_width())
    for ln in lines:
        print(render_line(ln))
    return len(lines)


class _Printer:
    """Prints streamed text into the gutter, wrapping as it goes."""

    def __init__(self, out):
        self.out, self.width = out, answer_width()
        self.cur, self.lines, self.text = "", 0, ""
        self.pending = ""          # arrived, but inside a formula that isn't finished yet
        self.started = False
        self.blank = 0             # blank lines just printed: never more than one in a row

    def _draw_cur(self):
        self.out.write("\r\x1b[2K" + look.fg("blue", GUTTER) + look.fg("white", self.cur))

    def feed(self, piece: str):
        """`piece` is raw model text. LaTeX is turned into readable characters first, so a
        formula is held back until it has all arrived (texmath.safe_cut)."""
        self.text += piece
        self.pending += piece
        cut = texmath.safe_cut(self.pending)
        ready, self.pending = self.pending[:cut], self.pending[cut:]
        if ready:
            out = texmath.render(ready, edges=True)
            if not self.started:                    # no blank line before an answer that opens with a formula
                out = out.lstrip("\n")
            if out:
                self.started = True
                self._emit(out)

    def _emit(self, piece: str):
        for ch in piece:
            if ch == "\r":
                continue
            if ch == "\n":
                if not self.cur.strip():
                    if self.blank >= 1:
                        continue
                    self.blank += 1
                else:
                    self.blank = 0
                self._draw_cur()
                self.out.write("\n")
                self.lines += 1
                self.cur = ""
                continue
            if not (ch == " " and not self.cur):
                self.blank = 0
            self.cur += ch
            if len(self.cur) > self.width:
                cut = self.cur.rfind(" ", 0, self.width + 1)
                if cut <= 0:
                    cut = self.width
                head, self.cur = self.cur[:cut].rstrip(), self.cur[cut:].lstrip()
                self.out.write("\r\x1b[2K" + look.fg("blue", GUTTER) + look.fg("white", head) + "\n")
                self.lines += 1
        self._draw_cur()
        self.out.flush()

    def finish(self):
        if self.pending:                       # an unfinished formula at the very end: show it as it is
            rest, self.pending = self.pending, ""
            self._emit(texmath.render(rest, edges=True))
        self._draw_cur()
        self.out.write("\n")
        self.lines += 1
        self.out.flush()


class TurnView:
    """Owns the terminal for one turn: the chain, the streamed answer, the chain after it."""

    def __init__(self, out=None, show_chain=True, simple=False):
        self.out = out or sys.stdout
        self.show_chain = show_chain
        self.simple = simple          # no chain: one line saying what's happening (a student's view)
        self.agent = ""
        self.lock = threading.RLock()
        self.screen = look.Screen(self.out)
        self.steps, self.detail, self.warn = [], "", ""
        self.state = "idle"
        self.printer = None
        self.answer_lines = 0
        self.streamed = ""
        self._stop = threading.Event()
        self._thread = None
        self.t0 = time.time()

    # ── lifecycle ───────────────────────────────────────────────────────────
    def begin(self):
        with self.lock:
            self.steps, self.detail, self.warn = [], "", ""
            self.state, self.printer, self.answer_lines, self.streamed = "chain", None, 0, ""
            self.t0 = time.time()
        self._stop.clear()
        self._thread = threading.Thread(target=self._spin, daemon=True)
        self._thread.start()

    def end(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1)
            self._thread = None
        with self.lock:
            if self.state == "answer" and self.printer:
                self.printer.finish()
                self.answer_lines = self.printer.lines
            self.screen.erase()
            self.state = "idle"

    # ── the answer, as it arrives ───────────────────────────────────────────
    def on_text(self, piece):
        with self.lock:
            if piece is None:                       # thrown away: a retry, or another provider
                if self.printer:
                    n = self.printer.lines + 1
                    if n < look.height() - 2:
                        self.out.write("\r\x1b[2K" + (f"\x1b[{n - 1}A" if n > 1 else "")
                                       + "\x1b[2K\n" * n + f"\x1b[{n}A")
                    else:
                        self.out.write("\n" + look.fg("dim", "(starting that answer again)") + "\n")
                    self.out.flush()
                self.printer, self.streamed = None, ""
                self.state = "chain"
                return
            if self.state != "answer":
                self.screen.erase()
                self.state = "answer"
                self.printer = _Printer(self.out)
            self.printer.feed(piece)
            self.streamed += piece

    # ── events from providers.py / retrieve.py ──────────────────────────────
    def on_event(self, ev):
        k, agent = ev.get("kind"), ev.get("agent", "")
        with self.lock:
            if k == "start":
                if self.state == "answer":          # the answer is done; later steps go under it
                    self.printer.finish()
                    self.answer_lines = self.printer.lines
                    self.state = "chain"
                    self.steps = []
                self.steps.append([NAMES.get(agent, agent), "run"])
                self.agent = agent
                self.detail = (f"{ev.get('provider', '')} · {ev.get('model', '')} · "
                               f"{int(ev.get('in_tokens') or 0):,} tokens in")
                self.warn = ""
            elif k in ("done", "step"):
                if k == "step":
                    self.steps.append([NAMES.get(agent, agent), "done"])
                    self.detail = str(ev.get("detail", ""))
                elif self.steps:
                    self.steps[-1][1] = "done"
                self.warn = ""
                if k == "done" and self.state == "answer" and agent == "tutor":
                    self.printer.finish()
                    self.answer_lines = self.printer.lines
                    self.state = "chain"
                    self.steps = []
            elif k == "error":
                if self.steps:
                    self.steps[-1][1] = "fail"
                line = (look.fg("error", "✗ ") + f"{NAMES.get(agent, agent)} · {ev.get('provider', '')}: "
                        + str(ev.get("error", "")))
                if self.state == "chain" and self.show_chain:    # a student sees the outcome, not each try
                    self.screen.erase()
                    self.out.write(line + "\n")
                    self.out.flush()
            elif k == "wait":
                why = str(ev.get("reason", "")).replace("rate limited: ", "")
                self.warn = (f"rate limit: waiting {ev.get('seconds')}s — {why}" if self.show_chain else
                             f"waiting {ev.get('seconds')}s: the free model has a per-minute limit")
            elif k == "retry":
                self.warn = str(ev.get("reason") or "trying again")
            elif k == "skip":
                pass
            if self.state == "chain":
                self._draw(0)

    # ── drawing ─────────────────────────────────────────────────────────────
    def _chain(self, frame):
        parts = []
        for i, (name, st) in enumerate(self.steps):
            if st == "done":
                parts.append(look.fg("blue", "✓ " + name))
            elif st == "fail":
                parts.append(look.fg("error", "✗ " + name))
            else:
                parts.append(look.fg("white", SPIN[frame % len(SPIN)] + " " + name))
            if i < len(self.steps) - 1:
                parts.append(look.fg("blue" if st == "done" else "dim2", " ── "))
        el = f"{time.time() - self.t0:.1f}s"
        line = "  " + "".join(parts)
        pad = max(2, min(look.width(), 72) - look.visible_len(line) - len(el))
        return [line + " " * pad + look.fg("dim", el),
                "    " + (look.fg("warn", self.warn) if self.warn else look.fg("dim", self.detail))]

    def _draw(self, frame):
        if self.simple and not self.show_chain and self.steps:
            from .steps import DOING
            el = f"{time.time() - self.t0:.0f}s"
            what = self.warn or DOING.get(self.agent, "working")
            # One line, always: it is redrawn in place, and a line that wrapped would leave a copy.
            text = f"{SPIN[frame % len(SPIN)]} {what}… {el}"
            room = max(8, look.width() - 3)
            if len(text) > room:
                text = text[:room - 1] + "…"
            self.screen.draw(["  " + look.fg("dim", text)])
            return
        if not self.steps or not self.show_chain:
            return
        lines = self._chain(frame)
        w = look.width() - 1
        lines = [ln if look.visible_len(ln) <= w else _cut(ln, w) for ln in lines]
        self.screen.draw(lines)

    def _spin(self):
        frame = 0
        while not self._stop.wait(0.09):
            frame += 1
            with self.lock:
                if self.state == "chain":
                    self._draw(frame)


def _cut(s: str, w: int) -> str:
    """Shorten a coloured line to w visible characters."""
    import re
    out, n = [], 0
    for tok in re.split(r"(\x1b\[[0-9;?]*[A-Za-z])", s):
        if tok.startswith("\x1b"):
            out.append(tok)
            continue
        if n + len(tok) > w:
            out.append(tok[: max(0, w - n - 1)] + "…")
            break
        out.append(tok)
        n += len(tok)
    return "".join(out) + "\x1b[0m"


class AddView:
    """Files going into a notebook: each one's bar fills in uneven ticks as its passages
    are read and embedded (it isn't smooth, so neither is the bar)."""
    BAR = 16

    def __init__(self, out=None):
        self.out = out or sys.stdout
        self.screen = look.Screen(self.out)
        self.files = self.passages = 0
        self.meaning = True
        self.live = look.depth() > 0 and self.out.isatty()

    def _bar(self, done, total):
        fill = done / max(1, total) * self.BAR
        cells = "".join("█" if fill - c >= 1 else "▌" if fill - c >= 0.5 else " " for c in range(self.BAR))
        return look.fg("dim2", "▕") + look.fg("blue", cells) + look.fg("dim2", "▏")

    def _row(self, mark, name, done, total, final=False):
        nm = name if len(name) <= 22 else name[:21] + "…"
        return (mark + " " + (look.fg("white", f"{nm:<22}") if final else f"{nm:<22}") + " "
                + self._bar(done, total) + " " + look.fg("white" if final else "dim", f"{done:>3}")
                + look.fg("dim", " passages"))

    def on_event(self, e):
        k, name = e["kind"], e.get("name", "")
        if not self.live:
            return False
        if k == "reading":
            self.screen.draw([self._row(" ", name, 0, 1)])
        elif k == "progress":
            row = self._row(" ", name, e["done"], e["total"])
            if e.get("what") == "pictures":
                row = row.replace(" passages", " pictures")
            self.screen.draw([row])
        elif k in ("added", "updated"):
            n = int(e.get("chunks") or 0)
            self.files += 1
            self.passages += n
            self.meaning = self.meaning and bool(e.get("embedded"))
            pics = int(e.get("pictures") or 0)
            note = ""
            if pics:
                got, bad = int(e.get("pictures_read") or 0), int(e.get("pictures_failed") or 0)
                note = look.fg("dim", f"  · read {got} of {pics} picture{'s' if pics != 1 else ''}")
                if bad and e.get("no_vision"):
                    note += look.fg("warn", " (no vision model: `curieosity setup` with Groq or OpenAI)")
                elif bad:
                    note += look.fg("warn", " (the rest later: rate limit)")
            self.screen.draw([self._row(look.fg("blue", "+" if k == "added" else "~"), name, n, n, True)
                              + ("" if e.get("embedded") else look.fg("dim", "  keywords only")) + note])
            self.screen.keep()
        elif k == "failed":
            self.screen.erase()
            self.out.write(look.fg("error", "✗ ") + f"{name}  " + look.fg("dim", str(e.get("error"))) + "\n")
        elif k == "linked":
            self.screen.erase()
            self.out.write(look.fg("dim", "= ") + name + look.fg("dim", f"  (the same file as {e['twin']}, already read)"
                                                                   if e.get("twin") else "  (already read in another notebook)") + "\n")
        elif k == "removed":
            self.screen.erase()
            self.out.write(look.fg("dim", f"- {name}  gone from the folder, removed") + "\n")
        elif k == "figures":
            self.screen.erase()
            self.out.write(look.fg("blue", "+ ") + f"{name}" + look.fg("dim", f"  {e['chunks']} more passage{'s' if e['chunks'] != 1 else ''} "
                           "from its pictures (read now the rate limit's passed)") + "\n")
        elif k == "embedded":
            self.out.write(look.fg("dim", f"  embedded {e['chunks']} older passages for search by meaning") + "\n")
        self.out.flush()
        return True

    def summary(self):
        if self.live and self.files:
            self.out.write(look.fg("white", str(self.files)) + look.fg("dim", f" file{'s' if self.files != 1 else ''}  ·  ")
                           + look.fg("white", str(self.passages)) + look.fg("dim", "  passages  ·  ")
                           + look.fg("dim", "searchable by meaning" if self.meaning else "keywords only for now")
                           + "\n")
            self.out.flush()
