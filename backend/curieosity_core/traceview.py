"""/trace and /history as full-screen viewers, instead of a wall of text in the chat.

    /trace    one line per step of the last turn (route → find → write → check →
              revise → remember), each with its model, tokens, time and a summary.
              Enter opens a step: what it decided, the passages, the prompt it was
              sent (system / earlier turns of the chat / your message), the raw
              output. Enter on any of those opens it in a scrollable pager.
              [ and ] (or ← →) step through older and newer traces.
    /history  your past conversations; Enter reads one, c continues it.

Both run on the terminal's alternate screen, like `less`: leaving puts the chat back
exactly as it was. Without a terminal, /trace prints the old text report instead.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import textwrap
import time

from . import look, menu, tracefile
from .prompt import _clip, _w

try:
    import select
    import termios
    import tty
except ImportError:          # Windows
    termios = None

NAMES = {"router": "route", "tutor": "write", "review": "check", "revise": "revise", "memory": "remember",
         "gap_same": "same gap?", "gap_match": "gap credit", "diagnose": "diagnose", "vision": "read picture",
         "quiz": "write quiz", "embed": "embed", "pick": "pick"}


# ── turning a trace into steps ──────────────────────────────────────────────
def _short(s, n):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _messages_sections(msgs, history_n=None) -> list:
    """The prompt a call was sent, split so the chat history is its own part."""
    out = []
    if not msgs:
        return out
    sys_m = [m for m in msgs if m.get("role") == "system"]
    rest = [m for m in msgs if m.get("role") != "system"]
    for m in sys_m:
        out.append((f"System prompt", f"{_tok(m)} tokens", _content(m)))
    if rest:
        earlier, last = rest[:-1], rest[-1]
        if earlier:
            convo = []
            for m in earlier:
                who = "You" if m.get("role") == "user" else "Curieosity"
                convo.append(f"── {who} ──\n{_content(m)}\n")
            out.append(("Chat history sent with it", f"{len(earlier)} earlier message"
                        f"{'s' if len(earlier) != 1 else ''}", "\n".join(convo)))
        elif history_n == 0:
            out.append(("Chat history sent with it", "none — first message of the chat", ""))
        out.append(("Message sent" if last.get("role") == "user" else last.get("role", "message"),
                    f"{_tok(last)} tokens", _content(last)))
    return out


def _content(m) -> str:
    c = m.get("content")
    if isinstance(c, list):
        return "\n".join(p.get("text", "") if p.get("type") == "text" else str(p.get("image_url", {}).get("url"))
                         for p in c)
    return str(c or "")


def _tok(m) -> str:
    try:
        import tokens
        return f"{tokens.count(_content(m)):,}"
    except Exception:  # noqa: BLE001
        return f"~{len(_content(m)) // 4:,}"


def _call_step(c, i, history_n=None) -> dict:
    flags = tracefile.call_flags(c)
    agent = c.get("agent", "?")
    where = f"{c.get('provider', '')} · {c.get('model', '')}"
    stats = (f"{c.get('in_tokens', 0):,}→{c.get('out_tokens') or 0:,} tok" if not c.get("error") else "")
    secs = f"{(c.get('ms') or 0) / 1000:.1f}s"
    detail = "\n".join([
        f"call        {i}",
        f"agent       {agent}",
        f"provider    {c.get('provider')}",
        f"model       {c.get('model')}  ({c.get('tier', '')} tier)",
        f"tokens      {c.get('in_tokens', 0):,} in (counted)  ·  billed {c.get('billed_in') or '?'}"
        f"  ·  {c.get('out_tokens') or 0:,} out",
        f"max_tokens  {c.get('max_tokens')}  (answer room {c.get('answer_budget', '?')})",
        f"finish      {c.get('finish')}",
        f"time        {secs}",
        f"temperature {c.get('temperature')}   json mode {c.get('json_mode')}",
    ] + ([f"trimmed     {c['trimmed']['from']:,} → {c['trimmed']['to']:,} tokens to fit "
          f"{c['trimmed']['limit']:,}/min"] if c.get("trimmed") else [])
      + ([f"limits      {json.dumps(c['limits'])}"] if c.get("limits") else []))
    sections = []
    if c.get("error"):
        sections.append(("Error", "", f"{c['error']}\n\n{c.get('detail') or ''}"))
    sections += _messages_sections(c.get("messages") or [], history_n if agent in ("router", "tutor") else None)
    sections.append(("Output", f"{c.get('out_tokens') or 0:,} tokens", _pretty(c.get("output") or "")))
    if c.get("first_try"):
        sections.append(("First try (ran out of room)", "", _pretty(c["first_try"].get("output") or "")))
    sections.append(("Details", "", detail))
    if flags:
        sections.insert(0, ("What looks wrong", f"{len(flags)}", "\n".join("⚑ " + f for f in flags)))
    return {"name": NAMES.get(agent, agent), "where": where, "stats": stats, "secs": secs,
            "ok": not c.get("error"), "flags": flags, "summary": _short(c.get("output") or c.get("error"), 80),
            "sections": sections}


def _pretty(s: str) -> str:
    t = str(s or "").strip()
    if t.startswith("{"):
        try:
            return json.dumps(json.loads(t), indent=2, ensure_ascii=False)
        except ValueError:
            pass
    return t


def steps(data: dict) -> list:
    """The trace as steps, in order, each with its parts."""
    calls = list(data.get("calls") or [])
    pl = data.get("pipeline") or {}
    hist = data.get("history")
    out = []
    if data.get("message") is not None:
        convo = "\n".join(f"── {'You' if m['role'] == 'user' else 'Curieosity'} ──\n{m['content']}\n"
                          for m in hist or [])
        secs = [("Your message", "", data["message"])]
        secs.append(("The conversation before it", f"{len(hist)} message{'s' if len(hist) != 1 else ''}"
                     if hist else "none", convo or "This was the first message of the conversation."))
        out.append({"name": "you", "where": "", "stats": f"{len(hist or [])} earlier msg" if hist is not None
                    else "", "secs": "", "ok": True, "flags": [], "summary": _short(data["message"], 80),
                    "sections": secs})
    hn = len(hist) if hist is not None else pl.get("history_turns")
    placed_find = False
    for i, c in enumerate(calls, 1):
        if c.get("agent") == "embed":
            continue
        if c.get("agent") == "tutor" and not placed_find and "search_query" in pl:
            out.append(_find_step(pl))
            placed_find = True
        st = _call_step(c, i, hn)
        if c.get("agent") == "router" and isinstance(pl.get("route"), dict):
            r = pl["route"]
            st["summary"] = _short(f"{r.get('skill', '?')}" + (f" · about: {r.get('target')}" if r.get("target")
                                                                else ""), 80)
            st["sections"].insert(0, ("Decision", "", json.dumps(r, indent=2, ensure_ascii=False)))
        if c.get("agent") == "tutor" and "tutor_answer" in pl:
            st["summary"] = ("covered · " if pl.get("covered") is not False else "NOT covered · ") + _short(
                pl.get("tutor_answer"), 70)
        if c.get("agent") == "pick" and pl.get("pick"):
            pk = pl["pick"]
            st["summary"] = _short(pk.get("fallback") or f"kept {len(pk.get('kept') or [])} of "
                                   f"{pk.get('lines')} lines", 80)
            if pl.get("picked_material"):
                st["sections"].insert(0, ("What the tutor got", "", pl["picked_material"]))
        if c.get("agent") == "review" and pl.get("review"):
            rv = pl["review"]
            verdict = "ok" if rv.get("supported") is not False else "found problems"
            st["summary"] = _short(f"{verdict}" + (f" · {rv.get('note')}" if rv.get("note") else ""), 80)
            st["flags"] = st["flags"] + ([] if rv.get("supported") is not False else
                                         ["the reviewer found problems" + (" (fixed)" if rv.get("applied") else "")])
            st["sections"].insert(0, ("Verdict", "", json.dumps(rv, indent=2, ensure_ascii=False)))
        out.append(st)
        if c.get("agent") == "router" and pl.get("recall"):
            out.append(_recall_step(pl))
    if "search_query" in pl and not placed_find:
        out.insert(min(2, len(out)), _find_step(pl))
    if data.get("answer") is not None:
        shown = data.get("answer") or ""
        secs = [("The answer you saw", "", shown)]
        if pl.get("revised_answer") and pl.get("tutor_answer"):
            secs.append(("The first draft (before the fix)", "", pl["tutor_answer"]))
        pf = tracefile.pipeline_flags(pl)
        if pf:
            secs.insert(0, ("What looks wrong", f"{len(pf)}", "\n".join("⚑ " + f for f in pf)))
        out.append({"name": "shown", "where": "", "stats": "", "secs": "", "ok": True, "flags": pf,
                    "summary": _short(pl.get("ended_at") or shown, 80), "sections": secs})
    return out


def _recall_step(pl) -> dict:
    rc = pl["recall"]
    turns = rc.get("turns") or []
    body = "\n".join(f"turn {t.get('turn')}  {t.get('role')}  ({t.get('score')})" for t in turns)
    return {"name": "recall", "where": "this chat", "stats": f"{len(turns)} turns", "secs": "", "ok": True,
            "flags": [], "summary": _short(rc.get("why") or "", 80),
            "sections": [("Recalled", f"{len(turns)}", body or "Nothing: the last few turns were enough."),
                         ("Why", "", f"{rc.get('why')}\nbest recent turn: {rc.get('best_recent')}")]}


def _find_step(pl) -> dict:
    ps = pl.get("passages") or []
    body = []
    for i, p in enumerate(ps, 1):
        body.append(f"#{i}  {p.get('name')} {p.get('page') or ''}   ({p.get('why')})\n{p.get('text')}\n")
    secs = [("Passages", f"{len(ps)}", "\n".join(body) or "Nothing matched."),
            ("Search query", "", str(pl.get("search_query") or ""))]
    if pl.get("search_mode"):
        secs.append(("Mode", "", pl["search_mode"]))
    if pl.get("gaps_given"):
        secs.append(("Your gaps given to the tutor", "", pl["gaps_given"]))
    flags = [f for f in tracefile.pipeline_flags({"passages": ps}) if f]
    return {"name": "find", "where": "your notes", "stats": f"{len(ps)} passage{'s' if len(ps) != 1 else ''}", "secs": "", "ok": bool(ps),
            "flags": flags, "summary": _short(", ".join(dict.fromkeys(
                f"{p.get('name')}" for p in ps)) or "nothing found", 80), "sections": secs}


# ── the screen ──────────────────────────────────────────────────────────────
class _Screen:
    """The alternate screen, raw keys, and a redraw of the whole thing each time."""

    def __enter__(self):
        self.fd = sys.stdin.fileno()
        self.old = termios.tcgetattr(self.fd)
        tty.setcbreak(self.fd, termios.TCSANOW)  # keep what was typed ahead
        sys.stdout.write("\x1b[?1049h\x1b[?25l")
        return self

    def __exit__(self, *exc):
        sys.stdout.write("\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
        termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)

    @staticmethod
    def size():
        s = shutil.get_terminal_size((100, 30))
        return max(40, s.columns), max(10, s.lines)

    def draw(self, lines):
        W, H = self.size()
        # no newline after the last row: on the bottom line it would scroll the screen
        sys.stdout.write("\x1b[H" + "\x1b[K\r\n".join(lines[:H]) + "\x1b[K\x1b[J")
        sys.stdout.flush()

    def key(self) -> str:
        ch = os.read(self.fd, 1)
        if ch in (b"", b"\x03", b"\x04"):
            return "quit"
        if ch == b"\x1b":
            seq = b""
            while select.select([self.fd], [], [], 0.03)[0]:
                seq += os.read(self.fd, 1)
                if seq[-1:].isalpha() or seq[-1:] == b"~" or len(seq) > 5:
                    break
            return {b"[A": "up", b"OA": "up", b"[B": "down", b"OB": "down", b"[C": "right", b"OC": "right",
                    b"[D": "left", b"OD": "left", b"[5~": "pgup", b"[6~": "pgdn", b"[H": "home",
                    b"[F": "end"}.get(seq, "back" if not seq else "")
        if ch in (b"\r", b"\n"):
            return "enter"
        if ch == b"\x7f":
            return "back"
        return ch.decode("utf-8", "ignore")


class _Close(Exception):
    """q or Ctrl+C anywhere: leave the whole viewer, not just this level."""


def _pad(s, w):
    return s + " " * max(0, w - _w(s))


def _list(scr, title, sub, rows, hint, start=0, extra_keys=""):
    """A full-screen list. rows: [(text, colour fn)]. -> (index, key) or (None, key)."""
    cur = max(0, min(start, len(rows) - 1)) if rows else 0
    top = 0
    while True:
        W, H = scr.size()
        room = H - 5
        top = min(max(top, cur - room + 1), cur) if rows else 0
        lines = [look.fg("white", _clip(title, W - 1), bold=True), look.fg("dim", _clip(sub, W - 1)), ""]
        for i in range(top, min(len(rows), top + room)):
            text, paint = rows[i]
            body = _clip(text, W - 4)
            lines.append((look.fg("blue", "› ") + paint(body)) if i == cur else ("  " + paint(body)))
        lines = (lines + [""] * H)[:H - 1] + [look.fg("dim", _clip(hint, W - 1))]
        scr.draw(lines)
        k = scr.key()
        if k in ("up", "k") and rows:
            cur = (cur - 1) % len(rows)
        elif k in ("down", "j") and rows:
            cur = (cur + 1) % len(rows)
        elif k == "pgdn" and rows:
            cur = min(len(rows) - 1, cur + room)
        elif k == "pgup" and rows:
            cur = max(0, cur - room)
        elif k in ("enter", "right", "l") and rows:
            return cur, "enter"
        elif k in ("q", "Q", "quit"):
            raise _Close
        elif k in ("back", "left", "h"):
            return None, "back"
        elif k and k in extra_keys:
            return cur, k


def _page(scr, title, text):
    """Scroll through `text`. Back with q, Esc or ←."""
    top = 0
    while True:
        W, H = scr.size()
        body = []
        for para in str(text or "").split("\n"):
            body += textwrap.wrap(para, W - 2, replace_whitespace=False, drop_whitespace=False) or [""]
        room = H - 3
        top = max(0, min(top, max(0, len(body) - room)))
        lines = [look.fg("white", _clip(title, W - 1), bold=True), ""]
        for ln in body[top:top + room]:
            paint = (lambda x: look.fg("blue", x)) if ln.startswith("── ") else (
                (lambda x: look.fg("pink", x)) if ln.startswith("⚑") else str)
            lines.append(paint(ln))
        end = min(len(body), top + room)
        lines = (lines + [""] * H)[:H - 1] + [look.fg("dim", _clip(
            f"lines {top + 1}–{end} of {len(body)} · ↑↓ scroll · space/b page · Esc back · q close", W - 1))]
        scr.draw(lines)
        k = scr.key()
        if k in ("down", "j", "enter"):
            top += 1
        elif k in ("up", "k"):
            top -= 1
        elif k in (" ", "pgdn", "f"):
            top += room
        elif k in ("b", "pgup"):
            top -= room
        elif k in ("g", "home"):
            top = 0
        elif k in ("G", "end"):
            top = len(body)
        elif k in ("q", "Q", "quit"):
            raise _Close
        elif k in ("back", "left", "h"):
            return


# ── /trace ──────────────────────────────────────────────────────────────────
def _step_row(st):
    mark = "⚑" if st["flags"] else ("✓" if st["ok"] else "✗")
    paint = (lambda x: look.fg("pink", x)) if st["flags"] else (
        (lambda x: x) if st["ok"] else (lambda x: look.fg("error", x)))
    head = f"{mark} {_pad(st['name'], 11)}{_pad(_clip(st['where'], 30), 31)}{_pad(st['stats'], 18)}{_pad(st['secs'], 6)}"
    return head + "  " + st["summary"], paint


def trace(which="1") -> bool:
    """The trace viewer. False if it can't run here (no terminal), so the caller prints text."""
    if termios is None or not menu.interactive():
        return False
    n = int(which) if str(which).isdigit() else 1
    with _Screen() as scr:
        try:
            return _trace_loop(scr, n)
        except _Close:
            return True


def _trace_loop(scr, n):
    while True:
        try:
            path, data = tracefile.load(str(n))
        except (FileNotFoundError, ValueError) as e:
            _page(scr, "No trace", str(e).replace("curieosity trace", "/trace")
                  .replace('curieosity ask "what is half-life?"', "a question"))
            return True
        st = steps(data)
        total = len(tracefile.recent(tracefile.KEEP))
        nflags = sum(len(s["flags"]) for s in st)
        title = (f"Trace {n} of {total} · {data.get('label')} · {data.get('at')}"
                 + (f" · ⚑ {nflags} thing{'s' if nflags != 1 else ''} to look at" if nflags else " · all clean"))
        sub = ("“" + _short(data.get("message"), 90) + "”") if data.get("message") else os.path.basename(path)
        i, k = _list(scr, title, sub, [_step_row(s) for s in st],
                     "↑↓ choose · Enter open · [ ] older / newer · q or Esc close", extra_keys="[]")
        if k == "quit" or (k == "back" and i is None):
            return True
        if k == "[":
            n = min(total, n + 1)
            continue
        if k == "]":
            n = max(1, n - 1)
            continue
        if k == "enter" and i is not None:
            _open_step(scr, st[i])


def _open_step(scr, st):
    secs = st["sections"]
    cur = 0
    while True:
        rows = [(f"{_pad(t, 34)}{look.fg('dim', d)}", (lambda x: look.fg("pink", x)) if t == "What looks wrong"
                 else str) for t, d, _ in secs]
        head = f"{st['name']}  {st['where']}"
        sub = "  ".join(x for x in (st["stats"], st["secs"], st["summary"]) if x)
        i, k = _list(scr, head, sub, rows, "↑↓ choose · Enter read · Esc back · q close", start=cur)
        if i is None:
            return
        cur = i
        t, d, body = secs[i]
        _page(scr, f"{st['name']} › {t}" + (f"  ({d})" if d else ""), body or "(empty)")


# ── /history ────────────────────────────────────────────────────────────────
def history(store) -> int | None:
    """Past conversations. -> a session id to continue, or None."""
    rows_db = [r for r in store.sessions(limit=200) if r["n"]]
    if termios is None or not menu.interactive():
        for r in rows_db[:30]:
            print(f"  {time.strftime('%d %b %H:%M', time.localtime(r['updated_at']))}  "
                  f"{r['n']:>3} msgs  {r['title'] or '(untitled)'}")
        return None
    names = {nb["id"]: nb["name"] for nb in store.notebooks()}
    with _Screen() as scr:
        try:
            return _history_loop(scr, store, rows_db, names)
        except _Close:
            return None


def _history_loop(scr, store, rows_db, names):
    cur = 0
    while True:
        rows = []
        for r in rows_db:
            when = time.strftime("%d %b %H:%M", time.localtime(r["updated_at"] or r["created_at"] or 0))
            nb = names.get(r["notebook_id"], "")
            rows.append((f"{when}  {_pad(_clip(nb, 14), 15)}{r['n']:>3} msgs  {r['title'] or '(untitled)'}",
                         str))
        i, k = _list(scr, "Your conversations", f"{len(rows_db)} saved · newest first", rows,
                     "↑↓ choose · Enter read · c continue it · q or Esc close", start=cur, extra_keys="c")
        if i is None:
            return None
        cur = i
        if k == "c":
            return rows_db[i]["id"]
        msgs = store.messages(rows_db[i]["id"])
        text = []
        for m in msgs:
            who = "You" if m["role"] == "user" else "Curieosity"
            when = time.strftime("%H:%M", time.localtime(m["created_at"] or 0))
            text.append(f"── {who} · {when} ──\n{m['content']}\n")
        _page(scr, rows_db[i]["title"] or "Conversation", "\n".join(text) or "(empty)")
