"""The live step view: one line per thing Curieosity does for a message, as it happens.

    ✓ route     groq · openai/gpt-oss-20b    2,061 → 38 tok   0.8s   7,100/8,000 tok/min left
    ✓ find      3 passages from 2 files · keywords + meaning   40ms
    ⠹ write     groq · openai/gpt-oss-120b   9,174 tok in   writing the answer…  2.3s
    ⏳ check     groq · rate limit: waiting 12s — tokens per minute (7,900 of 8,000 used, this needs 2,400)
    ✗ remember  groq · too big for this model: it asks for 9,174 tokens but the limit is 8,000 per minute
      4 model calls · 13,420 tokens in · 612 out · 6.1s

It listens to LLM.emit() events (providers.py) and retrieve.search()'s "find"
event. In a terminal the running step redraws in place with a spinner and a
timer; piped or redirected, only finished lines are printed. A bug in here can
never break a turn: emit() swallows anything this raises.

What each step is:
  route     small model: is this a question, a quiz request, a web search…
  recall    no model: older turns of this chat, when the last few don't cover the message
  find      no model: search the open notebook for passages
  pick      small model: which numbered lines of those passages the message needs
  write     large model: the tutor's answer, from those passages
  check     small model: the reviewer checks the answer against your notes
  remember  small model: did you state a misconception? saved to your gaps
  quiz      large model: writing quiz questions
  topics    small model: what this notebook's notes teach (for the study plan; cached)
  diagnose  small model: names the belief behind a wrong quiz answer
  match gap small model: confirms a right answer really is about an open gap
  cards     large model: flashcards
  teach     large model: a re-teaching explanation (curieosity fix)
"""
from __future__ import annotations

import os
import shutil
import sys
import threading
import time

_TTY = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
_LIVE = sys.stdout.isatty() and os.environ.get("TERM") != "dumb"
_SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

NAMES = {"router": "route", "tutor": "write", "review": "check", "memory": "remember",
         "quiz": "quiz", "find": "find", "embed": "embed", "syllabus": "topics", "diagnose": "diagnose",
         "gap_match": "match gap", "flashcards": "cards", "explain": "teach", "plan_notes": "plan notes",
         "kickoff": "opening", "plan_merge": "subjects", "day_review": "review", "gap_same": "same gap?",
         "revise": "fix", "notes_check": "check notes", "vision": "read picture",
         "pick": "pick", "recall": "recall"}
DOING = {"router": "deciding what you're asking", "tutor": "writing the answer",
         "review": "checking it against your notes", "memory": "looking for a misconception",
         "quiz": "writing questions", "embed": "embedding",
         "syllabus": "reading what your notes teach", "diagnose": "working out what went wrong",
         "gap_match": "checking which gap this answers", "flashcards": "writing flashcards",
         "explain": "writing the explanation", "plan_notes": "writing a step per topic",
         "kickoff": "writing the first lesson", "day_review": "grouping your mistakes",
         "gap_same": "checking it isn't a gap you already have", "revise": "fixing what the check found",
         "notes_check": "reading your notes for mistakes", "vision": "reading a picture in your notes",
         "pick": "picking the lines of your notes it needs"}


def _c(code, s):
    return f"\033[{code}m{s}\033[0m" if _TTY else s


def _dim(s):
    return _c("2", s)


def _secs(ms):
    return f"{ms}ms" if ms < 1000 else f"{ms / 1000:.1f}s"


def _width():
    return max(40, shutil.get_terminal_size((100, 20)).columns - 1)


class StepView:
    def __init__(self, stream=None):
        self.out = stream or sys.stdout
        self._lock = threading.Lock()
        self._live = None            # the step being redrawn: dict
        self._stop = threading.Event()
        self._thread = None
        self.begin()

    # ── per message ─────────────────────────────────────────────────────────
    def begin(self):
        self.calls, self.tin, self.tout, self.t0, self.failed = 0, 0, 0, time.time(), 0

    def end(self):
        self._finish_live()
        if self.calls or self.failed:
            bits = [f"{self.calls} model call{'s' if self.calls != 1 else ''}"]
            if self.calls:
                bits.append(f"{self.tin:,} tokens in · {self.tout:,} out")
            if self.failed:
                bits.append(_c("31", f"{self.failed} failed"))
            bits.append(_secs(int((time.time() - self.t0) * 1000)))
            self._print(_dim("  " + " · ".join(bits)))

    # ── events from providers.py / retrieve.py ──────────────────────────────
    def on_event(self, ev):
        k = ev.get("kind")
        agent = ev.get("agent", "")
        name = f"{NAMES.get(agent, agent):<9}"
        where = f"{ev.get('provider', '')} · {ev.get('model', '')}" if ev.get("model") else ev.get("provider", "")
        if k == "start":
            self._finish_live()
            self._start_live({"name": name, "where": where, "t0": time.time(),
                              "text": f"{ev.get('in_tokens', 0):,} tok in   {DOING.get(agent, 'working')}…"})
        elif k == "wait":
            first = False
            with self._lock:
                st = self._live
                if st is not None:
                    why = str(ev.get("reason", "")).replace("rate limited: ", "")
                    st["wait"] = f"rate limit: waiting {ev['seconds']}s — {why}"
                    first = "waited" not in st
                    st["waited"] = max(st.get("waited", 0), int(ev.get("seconds") or 0))
                    where = st["where"]
            if first and not _LIVE:
                self._print(_c("33", f"  ⏳ {name} {where}   rate limit: waiting {ev['seconds']}s — "
                                     + str(ev.get("reason", "")).replace("rate limited: ", "")))
        elif k == "retry":
            with self._lock:
                if self._live is not None:
                    self._live.pop("wait", None)
                    self._live["text"] = ("trying again — " + str(ev["reason"])) if ev.get("reason") \
                        else "trying again…"
        elif k == "done":
            waited = (self._live or {}).get("waited", 0)
            self._finish_live()
            self.calls += 1
            self.tin += int(ev.get("in_tokens") or 0)
            self.tout += int(ev.get("out_tokens") or 0)
            lim = ev.get("limits") or {}
            left = ""
            if lim.get("tpm_left") is not None and lim.get("tpm_limit"):
                left = f"   {lim['tpm_left']:,}/{lim['tpm_limit']:,} tok/min left"
            self._print(_c("32", "  ✓ ") + name + _dim(
                f" {where}   {int(ev.get('in_tokens') or 0):,} → {int(ev.get('out_tokens') or 0):,} tok"
                f"   {_secs(int(ev.get('ms') or 0))}{left}")
                + (_c("33", f"   (waited {waited}s for the rate limit)") if waited else ""))
        elif k == "error":
            if (self._live or {}).get("where"):
                where = self._live["where"]
            self._finish_live()
            self.failed += 1
            self._print(_c("31", "  ✗ ") + name + _dim(f" {where}   ") + str(ev.get("error", "")))
            if ev.get("detail"):
                self._print(_dim(f"    {' ' * 9} {ev['detail']}"))
        elif k == "skip":
            self._finish_live()
            self._print(_dim(f"  – {name} {ev.get('provider', '')}   skipped: {ev.get('reason', '')}"))
        elif k == "step":
            self._finish_live()
            self._print(_c("32", "  ✓ ") + name + _dim(f" {ev.get('detail', '')}   {_secs(int(ev.get('ms') or 0))}"))

    # ── drawing ─────────────────────────────────────────────────────────────
    def _print(self, line):
        with self._lock:
            self.out.write(line + "\n")
            self.out.flush()

    def _live_line(self, st, frame):
        el = time.time() - st["t0"]
        if st.get("wait"):
            plain = f"  ⏳ {st['name']} {st['where']}   {st['wait']}"
        else:
            plain = f"  {_SPIN[frame % len(_SPIN)]} {st['name']} {st['where']}   {st['text']}  {el:.1f}s"
        w = _width() - 2          # ⏳ and some spinners are two columns wide: never let it wrap
        return plain[:w - 1] + "…" if len(plain) > w else plain

    def _start_live(self, st):
        with self._lock:
            self._live = st
        if not _LIVE:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._spin, daemon=True)
        self._thread.start()

    def _spin(self):
        frame = 0
        while not self._stop.is_set():
            with self._lock:
                st = self._live
                if st is None:
                    break
                line = self._live_line(st, frame)
                self.out.write("\r\033[2K" + (_c("33", line) if st.get("wait") else _dim(line)))
                self.out.flush()
            frame += 1
            self._stop.wait(0.1)

    def _finish_live(self):
        if self._thread is not None:
            self._stop.set()
            self._thread.join(timeout=1)
            self._thread = None
            with self._lock:
                self.out.write("\r\033[2K")
                self.out.flush()
        with self._lock:
            self._live = None


class QuietView:
    """What a student sees while models work, with /steps off: one line saying what's
    happening ("⠹ writing questions… 4s"), erased when it's done, and a plain sentence when
    it has to wait for a rate limit. No models, tokens or budgets: that's /steps."""

    def __init__(self, stream=None):
        self.out = stream or sys.stdout
        self.tty = self.out.isatty()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self.doing, self.t0, self.shown, self.waited = "", time.time(), False, False

    def begin(self):
        self.doing, self.t0, self.waited = "", time.time(), False
        if self.tty and self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._spin, daemon=True)
            self._thread.start()

    def end(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1)
            self._thread = None
        with self._lock:
            if self.shown:
                self.out.write("\r\x1b[2K")
                self.out.flush()
                self.shown = False

    def on_event(self, ev):
        k, agent = ev.get("kind"), ev.get("agent", "")
        with self._lock:
            if k == "start":
                self.doing = DOING.get(agent, "working")
            elif k == "wait":
                msg = (f"waiting {ev.get('seconds')}s: the free model has a per-minute limit"
                       if "per minute" in str(ev.get("reason", "")) or "minute" in str(ev.get("reason", ""))
                       else f"waiting {ev.get('seconds')}s for the model")
                if self.tty:
                    self.doing = msg
                elif not self.waited:
                    self.out.write(f"({msg})\n")
                    self.out.flush()
                self.waited = True
        if self.tty and self._thread is None:
            self.begin()

    def _spin(self):
        frame = 0
        while not self._stop.wait(0.1):
            frame += 1
            with self._lock:
                if not self.doing:
                    continue
                el = f"{time.time() - self.t0:.0f}s"
                text = f"{'⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'[frame % 10]} {self.doing}… {el}"
                room = max(8, shutil.get_terminal_size((80, 24)).columns - 1)
                if len(text) > room:        # one line, always: it is redrawn in place
                    text = text[:room - 1] + "…"
                self.out.write("\r\x1b[2K" + _c("2", text))
                self.out.flush()
                self.shown = True
