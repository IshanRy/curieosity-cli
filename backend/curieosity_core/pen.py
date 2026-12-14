"""The red pen: when the reviewer's problems are fixed, show exactly what changed.

An 8-bit pen (pink body, blue cap, white nib) slides in, crosses out the wrong
words in the answer already on screen, writes the fix in pink right after them,
and leaves. The crossings-out stay in scrollback: what Curieosity got wrong and what
it changed it to is the teaching moment. The ink is pink (it's about the
answer you were given), red is kept for real failures.

The words come from comparing the first answer with the fixed one (difflib), so
no extra model call. A rewrite that changes too much to show as a few
crossings-out is printed whole instead.
"""
from __future__ import annotations

import difflib
import time

from . import look
from .view import GUTTER, answer_width, render_line, tokens_of, wrap_tokens

# nib tip = pixel (1, 7): the bottom-left of the sprite
PEN = ["........bb", ".......bbb", "......ppp.", ".....ppp..", "....ppp...", "...ppp....", "..wp......",
       ".w........"]
MAX_SHARE = 1 / 3        # more of the answer changed than this: no pen, print it whole


def changes(before: str, after: str):
    """-> (ops, share): ops = [(i1, i2, new_words)] over before's tokens; share = how much changed."""
    a, b = tokens_of(before), tokens_of(after)
    aw, bw = [w for w, _ in a], [w for w, _ in b]
    sm = difflib.SequenceMatcher(None, aw, bw, autojunk=False)
    ops, changed = [], 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        ops.append((i1, i2, [w for w in bw[j1:j2] if w != "\n"]))
        changed += max(i2 - i1, j2 - j1)
    return ops, changed / max(1, len(aw))


def summary(before: str, after: str, limit: int = 4) -> list:
    """Plain lines: fix: "old" → "new"."""
    a = [w for w, _ in tokens_of(before)]
    out = []
    for i1, i2, new in changes(before, after)[0][:limit]:
        old = " ".join(w for w in a[i1:i2] if w != "\n")
        out.append(f'fix: "{old}" → "{" ".join(new)}"' if old else f'added: "{" ".join(new)}"')
    return out


def _sprite_cells():
    """{(dx, dy): (top, bottom)} with the nib at (0, 0) = the cell the nib sits in."""
    m = {}
    for py, row in enumerate(PEN):
        for px, c in enumerate(row):
            if c == ".":
                continue
            key = (px - 1, (py >> 1) - 3)
            t, b = m.get(key, (None, None))
            m[key] = (c, b) if py % 2 == 0 else (t, c)
    return m


_SPRITE = _sprite_cells()
# Near the top of the answer there's no room above the line for the pen's body,
# so it leans the other way: nib up, body hanging down to the right.
_SPRITE_DOWN = {(dx, -dy): (b, t) for (dx, dy), (t, b) in _SPRITE.items()}
_ROLE = {"p": "pink", "b": "blue", "w": "white"}


def _frame(tokens, nib=None):
    width = answer_width()
    lines = wrap_tokens(tokens, width)
    rows = [render_line(ln) for ln in lines]
    if nib is None:
        return rows, lines
    nx, ny = nib
    # Draw the pen over the rows it covers (clipped to the answer block).
    grid = {}
    down = ny < 3
    sprite = _SPRITE_DOWN if down else _SPRITE
    if down:              # the body may hang below the answer: those lines are free (nothing's under it yet)
        rows += [""] * max(0, int(round(ny)) + 4 - len(rows))
    for (dx, dy), (t, b) in sprite.items():
        x, y = int(round(nx)) + dx, int(round(ny)) + dy
        if 0 <= y < len(rows) and 0 <= x < look.width() - 1:
            c = t or b
            ch = "█" if t and b else ("▀" if t else "▄")
            grid.setdefault(y, {})[x] = look.fg(_ROLE[c], ch)
    for y, cols in grid.items():
        cells = ([look.fg("blue", GUTTER[0]), " "] + _styled_cells(lines[y])) if y < len(lines) else []
        need = max(cols) + 1
        cells += [" "] * max(0, need - len(cells))
        for x, s in cols.items():
            cells[x] = s
        rows[y] = "".join(cells)
    return rows, lines


def _styled_cells(line):
    """One coloured string per character, so the pen can sit on top of any of them."""
    out, col = [], 0
    for word, style, start in line:
        out += [" "] * (start - col)
        for ch in word:
            if style == "strike":
                out.append(look.fg("pink", ch, strike=True))
            elif style == "new":
                out.append(look.fg("pink", ch))
            else:
                out.append(look.fg("white", ch))
        col = start + len(word)
    return out


def _pos(lines, ti, tokens):
    """(x, y) on screen of token index ti (counting real words only)."""
    seen = 0
    for y, ln in enumerate(lines):
        for word, _s, start in ln:
            if seen == ti:
                return 2 + start, y
            seen += 1
    last = lines[-1] if lines else []
    return (2 + (last[-1][2] + len(last[-1][0]) if last else 0), max(0, len(lines) - 1))


def animate(before: str, after: str, lines_on_screen: int, out=None) -> bool:
    """Cross out and rewrite in place. The answer must be the last thing printed,
    `lines_on_screen` lines tall. False (nothing drawn) when it can't: too big a
    change, too tall for the screen, or no motion. Otherwise the number of lines
    the marked-up answer takes (it grows when fixes are written in)."""
    import sys
    out = out or sys.stdout
    ops, share = changes(before, after)
    if not ops or share > MAX_SHARE or look.still() or lines_on_screen >= look.height() - 3:
        return False
    toks = [[w, None] for w, _ in tokens_of(before)]
    screen = look.Screen(out)
    screen.n = lines_on_screen
    W = look.width()

    def show(nib=None):
        flat = [(w, s) for w, s in toks]
        rows, lines = _frame(flat, nib)
        screen.draw(rows)
        return lines

    def words_only():
        return [i for i, (w, _s) in enumerate(toks) if w != "\n"]

    with look.raw_input_mode():
        lines = show()
        offset = 0                      # tokens inserted so far shift later ops
        for i1, i2, new in ops:
            a1, a2 = i1 + offset, i2 + offset
            idx = words_only()
            # where the change starts, in word positions
            wpos = sum(1 for j in range(min(a1, len(toks))) if toks[j][0] != "\n")
            tx, ty = _pos(lines, min(wpos, max(0, len(idx) - 1)), toks)
            # slide in from the right edge, along that line
            for f in range(8):
                u = (f + 1) / 8
                lines = show((W - 2 + (tx - (W - 2)) * (1 - (1 - u) ** 3), ty))
                time.sleep(0.03)
            # cross out, one word at a time
            for j in range(a1, a2):
                if toks[j][0] == "\n":
                    continue
                toks[j][1] = "strike"
                wj = sum(1 for q in range(j) if toks[q][0] != "\n")
                x, y = _pos(lines, wj, toks)
                lines = show((x + len(toks[j][0]), y))
                time.sleep(0.09)
            # write the fix right after, a few letters at a time
            at = a2
            for word in new:
                toks.insert(at, [word, "new"])
                full = word
                for n in range(1, len(full) + 1, 2):
                    toks[at][0] = full[:n]
                    wj = sum(1 for q in range(at) if toks[q][0] != "\n")
                    x, y = _pos(lines, wj, toks)
                    lines = show((x + n, y))
                    time.sleep(0.035)
                toks[at][0] = full
                at += 1
            offset += len(new)
            lines = show()
        # lift off up and to the right
        rows_nib = (W - 2, 0)
        for f in range(6):
            lines = show((rows_nib[0] - 6 + f * 2, max(0, len(lines) - 1 - f)))
            time.sleep(0.03)
        show()
        drawn = screen.n
        screen.keep()
    return max(1, drawn)            # how many lines the crossed-out answer now takes


def static(before: str, after: str) -> list:
    """The crossed-out-and-fixed answer without motion (for a short screen or still mode).
    -> rendered lines"""
    ops, _ = changes(before, after)
    toks = [[w, None] for w, _ in tokens_of(before)]
    offset = 0
    for i1, i2, new in ops:
        for j in range(i1 + offset, i2 + offset):
            if toks[j][0] != "\n":
                toks[j][1] = "strike"
        for k, w in enumerate(new):
            toks.insert(i2 + offset + k, [w, "new"])
        offset += len(new)
    return [render_line(ln) for ln in wrap_tokens([(w, s) for w, s in toks], answer_width())]
