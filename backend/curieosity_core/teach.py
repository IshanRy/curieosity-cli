"""Guided teaching: Curieosity picks the topics and teaches them one at a time.

Nothing to type. Each explanation is followed by the app's own buttons, never a
question written into the reply:

    Did that land?
      ✗ not really  → Would you like another explanation?
                        yes → the same idea, taught a different way, then "Did that land?" again
                        no  → move on, ask your own question, or stop
      ✓ yes         → Test your understanding with a question, or move on to the next topic?

The same "Did that land?" follow-up runs after a teaching reply in ordinary chat
(`after_reply`), so the two never ask differently.

Where it got to is kept per notebook (the store's cache), so "Start teaching"
picks up at the first topic that hasn't landed yet.
"""
from __future__ import annotations

import time

from . import look, menu, planner

# Replies that taught something, and so get "Did that land?" after them in chat.
TEACHING = {"documents", "explain_mistake", "math", "diagram"}


def _cli():
    from . import cli
    return cli


def interactive() -> bool:
    return menu.interactive()


# ── drawing ─────────────────────────────────────────────────────────────────
def _w() -> int:
    return max(30, min(64, look.width() - 2))


def _box(lines, colour="blue"):
    """Lines in a rounded box. Each line is (text, style function)."""
    w = _w()
    edge = lambda s: look.fg(colour, s)          # noqa: E731
    print(edge("╭" + "─" * (w - 2) + "╮"))
    for text, paint in lines:
        vis = look.visible_len(text)
        if vis > w - 4:                          # never wider than the box
            text = text[: w - 5] + "…"
            vis = w - 4
        print(edge("│ ") + (paint(text) if paint else text) + " " * (w - 4 - vis) + edge(" │"))
    print(edge("╰" + "─" * (w - 2) + "╯"))


def _dots(i, n, landed) -> str:
    """●●◐○○: landed, this one, still to come. Shortened for a long syllabus."""
    out = []
    for k in range(n):
        out.append(look.fg("blue", "●") if k in landed and k != i else
                   look.fg("pink", "◉") if k == i else look.fg("dim", "○"))
    if n > 16:
        lo = max(0, min(i - 7, n - 16))
        out = ([look.fg("dim", "…")] if lo else []) + out[lo:lo + 16] + ([look.fg("dim", "…")] if lo + 16 < n else [])
    return "".join(out)


def banner(i, n, topic, landed=()):
    cli = _cli()
    print()
    head = f"LESSON {i + 1} OF {n}"
    dots = _dots(i, n, set(landed))
    gap = _w() - 4 - len(head) - look.visible_len(dots)
    _box([(cli.dim(head) + " " * max(1, gap) + dots, None),
          ("", None),
          ("▶ " + topic, lambda s: look.fg("blue", s, bold=True))])


def summary(stats):
    cli = _cli()
    if not stats["taught"]:
        return
    lines = [(cli.bold("Lesson over"), None), ("", None),
             (f"  topics taught      {stats['taught']}", None),
             (f"  landed first time  {stats['first_time']}", None)]
    if stats["asked"]:
        lines.append((f"  questions right    {stats['right']}/{stats['asked']}  "
                      + look.fg("blue", cli._bar(stats["right"] / stats["asked"], 10)), None))
    if stats["again"]:
        lines.append((f"  explained again    {stats['again']}×", None))
    print()
    _box(lines)


class _TypedIn(Exception):
    """The student started typing instead of pressing a button."""
    def __init__(self, text):
        super().__init__(text)
        self.text = text


def choose(title, options, typing=False):
    """A standalone prompt with buttons. options: [(label, detail)]. -> index, or None (Esc).
    typing: a question typed instead of a button raises _TypedIn with what was typed."""
    k = _cli()._buttons(title, options, typing=typing)
    if isinstance(k, menu.Typed):
        raise _TypedIn(k)
    return k


# ── where the lessons got to ────────────────────────────────────────────────
def _key(nb):
    return f"teach:{nb['id']}"


def _progress(c, nb) -> dict:
    p = c.store.cache_get(_key(nb))
    return p if isinstance(p, dict) else {"landed": []}


def _mark(c, nb, topic):
    p = _progress(c, nb)
    if topic not in p["landed"]:
        p["landed"].append(topic)
    c.store.cache_put(_key(nb), p, ttl=None)


def topics(c, nb, cache_only=False) -> list:
    """What the notebook teaches, in the order its notes teach it."""
    try:
        out = planner.syllabus(c, nb, cache_only=cache_only)
    except Exception:            # noqa: BLE001  a model hiccup: no list rather than a crash
        out = []
    if not out:
        plan, _done, _ = planner.current(c, nb)
        out = [t["topic"] for t in (plan or {}).get("topics", [])]
    return out


def next_up(c, nb, cache_only=True):
    """-> (index, topic, total) of the first topic that hasn't landed, or None if unknown."""
    ts = topics(c, nb, cache_only=cache_only)
    if not ts:
        return None
    landed = set(_progress(c, nb)["landed"])
    i = next((k for k, t in enumerate(ts) if t not in landed), 0)
    return i, ts[i], len(ts)


def start_detail(c, nb) -> str:
    """What "Start teaching" would teach first, without a model call."""
    nu = next_up(c, nb)
    if not nu:
        return "picks the first topic in your notes"
    i, t, n = nu
    return f"picks up at: {t}  ·  {i + 1} of {n}"


# ── one explanation, shown ──────────────────────────────────────────────────
def _say(c, msg, sid, debug, quiet, echo=None):
    """Send `msg` to the tutor and show the reply. -> the turn's result."""
    cli = _cli()
    if echo:
        print(cli.bold("\ncu > ") + echo)
    r, tv = cli._turn(c, msg, sid, quiet, debug)
    action = cli._show_turn(c, r, debug, tv)
    if action:
        cli._run_action(c, action, debug)
    return r


def _again(c, topic, sid, debug, quiet):
    return _say(c, f"That didn't land. Teach {topic} again, a different way this time: a new angle, an "
                   f"everyday analogy and a fresh worked example. Don't repeat the last explanation.",
                sid, debug, quiet)


def _question(c, topic, debug, stats):
    """One checked question on `topic`. -> True right, False wrong, None skipped,
    "failed" when no question could be written (never counted as either)."""
    cli = _cli()
    q = cli._quiz(c, topic, 1, "medium", debug)
    if not q:
        return "failed"
    if not q.get("answers"):
        return None
    stats["asked"] += 1
    if q.get("score"):
        stats["right"] += 1
        return True
    return False


def _own_question(c, sid, debug, quiet):
    """Let them ask something in their own words, then come back to the buttons."""
    cli = _cli()
    q = cli._ask_input(look.fg("pink", "  your question") if look.depth() else "  your question", eof="")
    if q.strip():
        _say(c, q.strip(), sid, debug, quiet)
        return True
    return False


# ── the follow-up after an explanation ──────────────────────────────────────
def follow_up(c, topic, sid, debug, quiet, stats, in_lesson=True):
    """"Did that land?" and everything from it. -> "next", "stop", "chat", or (in chat) a
    menu.Typed: a question the student started typing instead, for the prompt to finish.
    In a lesson a typed question is answered there, then "Did that land?" comes back."""
    while True:
        try:
            return _follow_up(c, topic, sid, debug, quiet, stats, in_lesson)
        except _TypedIn as t:
            if not in_lesson:
                return t.text
            from .prompt import Prompt
            cli = _cli()
            q = Prompt(("cu > ", cli.bold("cu > ")), cli.SLASH, style=cli._MENU_STYLE).read(initial=t.text).strip()
            if q:
                _say(c, q, sid, debug, quiet)


def _follow_up(c, topic, sid, debug, quiet, stats, in_lesson=True):
    first = True
    while True:
        a = choose("Did that land?", [("✓  Yes, got it", ""), ("✗  Not really", "")], typing=True)
        if a is None:
            return "stop" if in_lesson else "chat"
        if a == 1:
            first = False
            b = choose("Would you like another explanation?",
                       [("↻  Yes, explain it another way", "new angle, new example"),
                        ("→  No, thanks", "")])
            if b == 0:
                stats["again"] += 1
                _again(c, topic, sid, debug, quiet)
                continue
            opts = [("→  Move on to the next topic", ""), ("✎  Ask my own question about it", "")]
            opts.append(("■  Stop the lesson", "") if in_lesson else ("⌨  Back to chat", ""))
            d = choose("No problem. What now?", opts)
            if d == 0:
                return "next"
            if d == 1:
                if _own_question(c, sid, debug, quiet):
                    continue
                return "chat" if not in_lesson else "stop"
            return "stop" if in_lesson else "chat"
        # it landed
        if first:
            stats["first_time"] += 1
        stats.setdefault("landed_topics", []).append(topic)
        lead, ask_now = "Nice. Test your understanding, or move on?", False
        stop = ("■  Stop the lesson", "") if in_lesson else ("⌨  Back to chat", "")
        while True:
            if not ask_now:
                e = choose(lead, [("?  Test my understanding with a question", "one question, marked"),
                                  ("→  Move on to the next topic", ""), stop], typing=True)
                if e is None or e == 2:
                    return "stop" if in_lesson else "chat"
                if e == 1:
                    return "next"
            ask_now = False
            got = _question(c, topic, debug, stats)
            if got == "failed":                 # no question was written: never a right answer
                f = choose("No question this time. What now?",
                           [("↻  Try again", "a short wait first helps"),
                            ("→  Move on to the next topic", ""), stop])
                if f == 0:
                    ask_now = True
                    continue
                if f == 1:
                    return "next"
                return "stop" if in_lesson else "chat"
            if got is True:
                lead = "Spot on. Another question, or move on?"
                continue
            if got is None:
                lead = "Skipped. Test your understanding, or move on?"
                continue
            f = choose("Not quite. What now?",
                       [("↻  Explain it another way", ""), ("?  Try another question", ""),
                        ("→  Move on to the next topic", ""), stop])
            if f == 0:
                stats["again"] += 1
                first = False
                _again(c, topic, sid, debug, quiet)
                break                           # back to "Did that land?"
            if f == 1:
                ask_now = True
                continue
            if f == 2:
                return "next"
            return "stop" if in_lesson else "chat"


# ── the lesson ──────────────────────────────────────────────────────────────
def run(c, nb, sid, debug=False, quiet=False, start=None):
    """Teach the notebook topic by topic. `start`: a topic to begin at (else where it got to).
    -> "chat" (back to the prompt)."""
    cli = _cli()
    if not c.store.notebook_files(nb["id"]):
        print(cli.pink("\n✗ nothing to teach from yet: ") + cli.dim("add your notes first  →  /add <file> or /folder"))
        return "chat"
    print(cli.dim("\nreading what your notes teach…"))
    ts = topics(c, nb)
    if not ts:
        print(cli.pink("✗ couldn't work out the topics in your notes") + cli.dim(" — ask about anything instead"))
        return "chat"
    landed = set(_progress(c, nb)["landed"])
    hit = (planner._match(start, ts) or planner._match_loose(start, ts)) if start else ""
    if hit in ts:                                       # "next topic" after a chat answer
        i = ts.index(hit) + 1
    else:
        i = next((k for k, t in enumerate(ts) if t not in landed), None)
        if i is None:
            again = choose(f"Every topic in {nb['name']} has landed. Start over?",
                           [("↻  Yes, from the top", f"{len(ts)} topics"), ("⌨  No, back to chat", "")])
            if again != 0:
                return "chat"
            c.store.cache_put(_key(nb), {"landed": []}, ttl=None)
            landed, i = set(), 0
    stats = {"taught": 0, "first_time": 0, "asked": 0, "right": 0, "again": 0}
    while i < len(ts):
        topic = ts[i]
        banner(i, len(ts), topic, {k for k, t in enumerate(ts) if t in landed})
        r = _say(c, f"Teach me {topic}.", sid, debug, quiet)
        if r.get("error") or not (r.get("answer") or "").strip():
            k = choose("That one didn't come through. What now?",
                       [("↻  Try again", ""), ("→  Skip to the next topic", ""), ("■  Stop", "")])
            if k == 0:
                time.sleep(0.5)
                continue
            if k == 1:
                i += 1
                continue
            break
        stats["taught"] += 1
        before = len(stats.get("landed_topics", []))
        nxt = follow_up(c, topic, sid, debug, quiet, stats, in_lesson=True)
        if len(stats.get("landed_topics", [])) > before:
            _mark(c, nb, topic)
            landed.add(topic)
        if nxt == "next":
            i += 1
            continue
        break
    else:
        print()
        _box([(cli.bold("★ That's every topic in this notebook."), None),
              (cli.dim("/quiz to test the lot · /plan for a schedule"), None)])
    summary(stats)
    return "chat"


def after_reply(c, nb, r, sid, debug, quiet, asked=""):
    """In chat: after a reply that taught something, the same buttons as a lesson.
    "Next topic" starts the lesson from the topic after this one."""
    if not interactive() or r.get("error") or r.get("action") or not (r.get("answer") or "").strip():
        return
    if (r.get("skill") or "documents") not in TEACHING:
        return
    topic = r.get("topic") or asked
    stats = {"taught": 1, "first_time": 0, "asked": 0, "right": 0, "again": 0}
    nxt = follow_up(c, topic, sid, debug, quiet, stats, in_lesson=False)
    if isinstance(nxt, menu.Typed):
        return nxt
    if nxt == "next":
        run(c, nb, sid, debug, quiet, start=topic)
    return None
