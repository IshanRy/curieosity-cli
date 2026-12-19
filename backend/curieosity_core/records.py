"""What Curieosity said to you, kept as ordinary files in the notebook's folder.

Quizzes, flashcards, the study plan and the daily review were already saved in
<notebook>/generated/. This adds the rest, so everything is one Finder window away:

    generated/Chats/<date time> - <first message>.md
        every conversation (chat and ask), rewritten after each message: what you
        asked, what Curieosity answered, which files it used, corrections it made
    generated/Explanations/<date time> - <gap>.md
        every `fix` session: the gap, each explanation, the check question, your answer
    generated/Gaps.md
        your gaps on this notebook and where each one is on the check-up ladder
    generated/Notes check <date>.md
        what the notes check found

The database stays the source of truth (search, plans, gaps); these are copies to
read, search, print or share. Deleting one changes nothing in the app. Writing one
never breaks a command: a failure here is ignored.
"""
from __future__ import annotations

import json
import os
import re
import time

from . import config, texmath


def _dir(nb, sub: str = "") -> str:
    d = os.path.join(nb["path"], config.GENERATED, sub) if sub else os.path.join(nb["path"], config.GENERATED)
    os.makedirs(d, exist_ok=True)
    return d


def _slug(s: str, n: int = 50) -> str:
    s = re.sub(r'[/\\:*?"<>|\n\r\t]', " ", str(s or "")).strip()
    s = " ".join(s.split())
    return (s[:n].rstrip() + ("…" if len(s) > n else "")) or "untitled"


def _write(path: str, text: str) -> str:
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(texmath.render(text))
        return path
    except OSError:
        return ""


def notebook_of(store, notebook_id):
    """The notebook row for an id (or None)."""
    if notebook_id is None:
        return None
    for nb in store.notebooks():
        if nb["id"] == notebook_id:
            return nb
    return None


# ── conversations ───────────────────────────────────────────────────────────
def chat(store, nb, session_id) -> str:
    """(Re)write one conversation's file. -> its path, or ""."""
    if not nb or not session_id:
        return ""
    try:
        msgs = store.messages(session_id)
        if not msgs:
            return ""
        key = f"chatfile:{session_id}"
        name = store.cache_get(key)
        if not name:
            first = next((m["content"] for m in msgs if m["role"] == "user"), "conversation")
            stamp = time.strftime("%Y-%m-%d %H%M", time.localtime(msgs[0]["created_at"] or time.time()))
            name = f"{stamp} - {_slug(first)}.md"
            store.cache_put(key, name, ttl=0)
        lines = [f"# {_slug(next((m['content'] for m in msgs if m['role'] == 'user'), 'Conversation'), 120)}",
                 "", f"Notebook: {nb['name']} · "
                 + time.strftime("%d %b %Y, %H:%M", time.localtime(msgs[0]["created_at"] or time.time())), ""]
        for m in msgs:
            when = time.strftime("%H:%M", time.localtime(m["created_at"] or 0))
            if m["role"] == "user":
                lines += [f"## You · {when}", "", str(m["content"]), ""]
            else:
                lines += [f"## Curieosity · {when}", "", str(m["content"]), ""]
                try:
                    meta = json.loads(m["meta"] or "{}")
                except (TypeError, ValueError):
                    meta = {}
                if meta.get("sources"):
                    lines += ["*From: " + ", ".join(meta["sources"]) + "*", ""]
                if meta.get("corrected"):
                    lines += [f"*Checked against your notes and corrected: {meta['corrected']}*", ""]
        return _write(os.path.join(_dir(nb, "Chats"), name), "\n".join(lines))
    except Exception:  # noqa: BLE001 — a copy for reading must never break a turn
        return ""


# ── re-teaching ─────────────────────────────────────────────────────────────
class Explanation:
    """One `fix` session, written out as it goes (so stopping half-way still leaves it)."""

    def __init__(self, nb, gap):
        self.nb, self.lines = nb, [f"# Re-learning: {gap['description']}", "",
                                   time.strftime("%d %b %Y, %H:%M") + f" · gap #{gap['id']}", ""]
        if gap.get("correction"):
            self.lines += [f"**The right idea:** {gap['correction']}", ""]
        self.path = ""
        if nb:
            name = f"{time.strftime('%Y-%m-%d %H%M')} - {_slug(gap['description'])}.md"
            try:
                self.path = os.path.join(_dir(nb, "Explanations"), name)
            except OSError:
                self.path = ""
        self.save()

    def add(self, *lines):
        self.lines += list(lines)
        self.save()

    def save(self):
        if self.path:
            _write(self.path, "\n".join(self.lines) + "\n")


# ── gaps ────────────────────────────────────────────────────────────────────
def gaps(store, nb) -> str:
    """Rewrite Gaps.md: this notebook's gaps (and ones from no notebook), most urgent first."""
    if not nb:
        return ""
    try:
        from .store import Store
        rows = [g for g in store.all_misconceptions() if g["notebook_id"] in (nb["id"], None)]
        lines = ["# Your gaps", "", f"Notebook: {nb['name']} · updated "
                 + time.strftime("%d %b %Y, %H:%M"), ""]
        if not rows:
            lines.append("None yet. Wrong quiz answers and mistakes you state in chat land here.")
        for g in sorted(rows, key=Store.urgency):
            lines += [f"## #{g['id']} · {Store.status(g)}", "", g["description"], ""]
            if g["correction"]:
                lines += [f"**Right idea:** {g['correction']}", ""]
            if g["why"]:
                lines += [f"*How it happened:* {g['why']}", ""]
            lines += [f"Seen {g['seen']}× · from {g['origin'] or '?'}", ""]
        return _write(os.path.join(_dir(nb), "Gaps.md"), "\n".join(lines))
    except Exception:  # noqa: BLE001
        return ""


# ── the notes check ─────────────────────────────────────────────────────────
def notes_check(nb, r, about="") -> str:
    if not nb:
        return ""
    lines = [f"# Notes check{': ' + about if about else ''}", "", time.strftime("%d %b %Y, %H:%M")
             + f" · {r.get('checked', 0)} of {r.get('total', 0)} passages read", ""]
    if not r.get("problems"):
        lines.append("Nothing wrong found, and no two files disagree. (A model read them: it can miss things.)")
    for p in r.get("problems") or []:
        tag = "These disagree" if p.get("kind") == "disagree" else "This looks wrong"
        lines += [f"## {tag}" + (f" · {p['where']}" if p.get("where") else ""), "",
                  f"**Your notes:** {p.get('says', '')}", "", f"**Actually:** {p.get('right', '')}", ""]
    return _write(os.path.join(_dir(nb), f"Notes check {time.strftime('%Y-%m-%d %H%M')}.md"), "\n".join(lines))
