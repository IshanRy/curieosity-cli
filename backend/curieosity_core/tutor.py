"""One turn of tutoring: a message in, a checked reply out, and what was learned saved.

The same prompts as the web app (prompts.md), run as a shorter pipeline:

  1. route      small model  _ROUTER_SYSTEM_PROMPT   what kind of message is this?
  1b. recall    no model     memory.recall           older turns of this chat, if the last few
                                                     don't already cover the message (embedder only)
  2. find       no model     retrieve.search         passages from your notes
  2b. pick      small model  _CLI_PICK_SYSTEM        which numbered lines of them the message needs;
                                                     the code copies those lines word for word
  3. write      large model  _CONVERSATION_SYSTEM_PROMPT (+ the style rules), on the picked lines
  4. review     small model  _REVIEW_SYSTEM          is every claim in the notes? did it teach?
                                                     (checked against the WHOLE passages)
  5. remember   small model  _CHAT_MISCONCEPTION_SYSTEM  did you state something wrong?

Three to five calls a turn instead of the web app's ~15. What is NOT here, and
so is honest to say: the intent pass, decomposition of multi-part questions,
the re-ranker, the coverage/covers checks, scrutiny of maths and diagrams. The
review step is the safety net for most of what those caught; the rest are
later work, and each one is one more call on a machine where calls are slow.
"""
from __future__ import annotations

import re
from typing import Optional

import prompts

from . import config, memory, retrieve
from .grading import _same_gap  # noqa: F401  (gap focus for a topic)
from .jsonfix import _strip_reasoning
from .providers import LLM, NoModel
from .review import parse_review
from .store import Store

_P = prompts.get


def _skip(step: str) -> bool:
    """CURIEOSITY_SKIP=review,router_answer,gaps turns pipeline steps off for a swap test."""
    import os
    return step in {x.strip() for x in os.environ.get("CURIEOSITY_SKIP", "").split(",")}


# skill -> (what builds it, how many by default)
PRACTICE = {"question": ("quiz", 1), "quiz": ("quiz", 5), "test": ("quiz", 10),
            "flashcards": ("flashcards", 10)}
# Practice is started only when the message asks for it. The router (a small model) has sent
# a bare "why?" after an explanation to the quiz generator; a guess like that teaches instead.
_ASKS_PRACTICE = re.compile(
    r"\b(quiz|quizz|test|exam|question|questions|flash ?cards?|cards|practi[cs]e|drill|revise|revision|"
    r"check (?:me|my|if i|whether i)|ask me|mcqs?|multiple.choice|try one|another one|one more)\b", re.I)
SKILL_ADDENDA = {"math": "_CLI_SKILL_MATH", "diagram": "_CLI_SKILL_DIAGRAM",
                 "explain_mistake": "_CLI_SKILL_MISTAKE"}
ROUTER_ANSWER_MAX = 220     # a router reply longer than this is teaching, not a hello
PICK_MIN_CHARS = 2500       # notes shorter than this go to the tutor whole: picking would save nothing
_REDO = re.compile(r"\b(simpl|again|another way|differently|more detail|elaborate|shorter|longer|"
                   r"example|the other|that one|why|how come|explain|go on|continue|expand)", re.I)
# Messages that need no subject facts: hello, thanks, ok, bye, who are you, reply in French…
_SOCIAL = re.compile(
    r"(?:\W*(?:hi|hii+|hey+|hello|yo|sup|good (?:morning|afternoon|evening|night)|thanks?|thank you|thx|ty|"
    r"cheers|ok(?:ay)?|k|cool|nice|great|got it|makes sense|perfect|awesome|lol|haha|bye|see you|cya|gn|"
    r"who are you|what are you|what can you do|how are you|help|"
    r"(?:please )?(?:answer|reply|respond|talk|speak|write)(?: to me)? in [a-z]+(?: from now on)?|"
    r"(?:be )?(?:more )?(?:brief|shorter|concise)(?: please)?)\W*)+", re.I)
# "ok", "yes please", "sure, go on": a yes. Said right after the tutor offered something, it
# means "do that" — not a pleasantry for the router to answer by itself.
_YES_WORD = r"(?:yes|yeah|yep|yup|ye|ya|y|sure|ok(?:ay)?|k|alright|all right|go on|go ahead|go for it|do it|" \
            r"sounds good|definitely|of course|why not|continue|carry on|ready|i'?m ready|let'?s go|let'?s do it|" \
            r"let'?s start|let'?s|sure thing|absolutely|please do|yes pls)"
_AFFIRM = re.compile(r"(?:\W*(?:" + _YES_WORD[3:-1] + r"|please|pls|plz|thanks?|thank you|great|cool|perfect|nice)\W*)+",
                     re.I)
_YES = re.compile(r"\b" + _YES_WORD + r"\b", re.I)


def _offer_in(reply: str) -> str:
    """The question the tutor ended its last reply with ("Want me to go through the basics?"), or ""."""
    tail = str(reply or "").strip()[-400:]
    if not tail.endswith("?"):
        return ""
    parts = re.split(r"(?<=[.!?])\s+", tail)
    return parts[-1].strip() if parts else ""


def accepts_offer(message: str, last_reply: str) -> str:
    """The offer `message` says yes to, or "" (not a plain yes, or nothing was offered)."""
    m = str(message or "").strip()
    if len(m) > 40 or not _AFFIRM.fullmatch(m) or not _YES.search(m):
        return ""
    return _offer_in(last_reply)


_GAPS_INTENT = re.compile(
    r"\b(what i (keep )?(get|got|getting) wrong|my (mistakes|gaps|weak (spots|points|areas)|misconceptions|"
    r"wrong answers)|things i (get|got|keep getting) wrong|where i('?m| am) weak|i keep (getting|messing))", re.I)
_NOTES = r"(notes|files|sources|material|pdfs?|documents?|slides|textbook|sheets?)"
_NOTES_CHECK = re.compile(
    r"\b(" + _NOTES + r"\s+(disagree|contradict|conflict|consistent|agree)|"
    r"(do|does|are|is|did|could|might)\s+(my|the|these|any of my)\s+(\w+\s+){0,2}" + _NOTES
    + r"\s+(\w+\s+){0,2}(right|correct|wrong|accurate|have (any )?(mistakes|errors)|contain (any )?(mistakes|errors)|"
    r"disagree|contradict|consistent|agree|make sense)|"
    r"(mistakes?|errors?|wrong things?|inaccurac(y|ies)|contradictions?)\s+in\s+(my|the)\s+(\w+\s+){0,2}" + _NOTES
    + r"|check\s+(my|the)\s+(\w+\s+){0,2}" + _NOTES + r"(\s+for\s+(mistakes|errors))?|"
    r"fact[- ]?check\s+(my|the))", re.I)
_OVERVIEW = re.compile(r"\b(what('?s| is) (this|it|in here|the notebook) about|what'?s in (here|this|my notes)|"
                       r"overview|summar(y|ise|ize) (this|everything|my notes|the notebook))\b", re.I)
_NUMBERED_Q = re.compile(r"\b(q\s?\d+|question\s+\d+|(ex(ercise)?|problem|no\.?|number|part)\s*\d+[a-z]?|"
                         r"part\s*\(?[a-h]\)?)\b", re.I)


_ASKING = {"quiz", "quizzes", "test", "tests", "question", "questions", "flashcard", "flashcards", "card",
           "cards", "practice", "make", "give", "need", "want", "please", "pls", "some", "few", "couple",
           "hard", "easy", "medium", "harder", "easier", "quick", "short", "long", "full", "mock", "exam"} | {
    str(n) for n in range(1, 51)} | {"one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
                                     "twenty", "fifteen"}
_KIND = re.compile(r"^\W*(WRONG|CONTRADICTS|NOTES_WRONG|OFF_TOPIC|CLAIMS_NOTES|GIVES_AWAY)\W*[:|]\s*(.+)$", re.I)


def _sort_problems(text: str):
    """The reviewer's typed lines -> (fixes for the tutor, [(notes' claim, what's right)])."""
    fixes, notes_wrong = [], []
    for ln in str(text or "").splitlines():
        m = _KIND.match(ln.strip())
        if not m:
            continue
        kind, rest = m.group(1).upper(), m.group(2).strip()
        if kind == "NOTES_WRONG":
            claim, _, right = rest.partition("→")
            claim, right = claim.strip().strip('"“”'), right.strip()
            if claim and right:
                notes_wrong.append((claim, right))
        else:
            fixes.append(f"{kind}: {rest}")
    return fixes, notes_wrong


def route_reply(raw) -> dict:
    """The router's labelled lines -> the dict the pipeline reads ({} if nothing readable).
    SKILL / TARGET / COUNT / DIFFICULTY / LANGUAGE, then REPLY (its own answer, or NONE)."""
    from . import fields as fx
    f = fx.fields(_strip_reasoning(str(raw or "")), ["SKILL", "TARGET", "COUNT", "DIFFICULTY", "LANGUAGE",
                                                     "REPLY", "CAN_ANSWER", "ANSWER"], rest="REPLY")
    if not f:
        return {}
    reply = f.get("reply") or (f.get("answer") if fx.yes(f.get("can_answer")) else "")   # JSON habit
    return {"skill": str(f.get("skill") or "").strip().lower().split()[0] if f.get("skill") else "",
            "target": f.get("target") or "", "count": fx.number(f.get("count"), 0),
            "difficulty": str(f.get("difficulty") or "").strip().lower(), "language": f.get("language") or "",
            "can_answer": bool(str(reply or "").strip()), "answer": str(reply or "").strip()}


_CHATTER = re.compile(r"^\s*(sure|certainly|of course|absolutely|okay|ok|great|here(?:'s| is| are)|i(?:'d| would) be happy"
                      r"|happy to help|let me)\b[^\n]*\n*", re.I)


def _usable_unlabelled(raw) -> str:
    """A reply with no labels, kept only if it is a real explanation once any chatty opening
    line is taken off: some local models never use labels but do teach. Else ""."""
    text = _strip_reasoning(str(raw or "")).strip()
    while True:
        cut = _CHATTER.sub("", text, count=1).strip()
        if cut == text:
            break
        text = cut
    return text if len(text) >= 250 and len(retrieve.content_words(text)) >= 25 else ""


def tutor_reply(raw) -> dict:
    """The tutor's labelled lines -> {covered, suggest, answer, labelled}.
    COVERED: yes|no · SUGGEST: none | quiz 5 medium … · ANSWER: the reply (runs to the end).
    A reply in JSON (an old habit) is read too; one with no labels at all is all answer."""
    from . import fields as fx
    text = _strip_reasoning(str(raw or "")).strip()
    f = fx.fields(text, ["COVERED", "SUGGEST", "ANSWER"], rest="ANSWER")
    labelled = bool(f)
    if not f:
        return {"covered": True, "suggest": {}, "suggest_raw": "", "answer": text, "labelled": False}
    covered = fx.yes(f.get("covered"))
    sug_raw = f.get("suggest") if isinstance(f.get("suggest"), str) else ""
    sug = {}
    if isinstance(f.get("suggest"), dict):                      # from JSON
        sug = {k: v for k, v in f["suggest"].items()}
        if str(sug.get("type") or "none") == "none":
            sug = {}
    elif sug_raw:
        words = sug_raw.lower().replace(",", " ").split()
        if words and words[0] in PRACTICE:
            sug = {"type": words[0], "count": fx.number(sug_raw, 0),
                   "difficulty": next((w for w in words if w in ("easy", "medium", "hard")), "medium")}
    return {"covered": covered if covered is not None else True, "suggest": sug, "suggest_raw": sug_raw,
            "answer": str(f.get("answer") or ""), "labelled": labelled}


def cite(answer: str, passages: list) -> list:
    """The files an answer drew on, worked out from the text (the model isn't asked to list
    them, so it can't waste tokens on it or name a file it didn't use): a passage counts when
    the answer shares enough of its distinctive words. Pages come from the passages that
    counted: "chapter4.pdf p.2, p.5"."""
    said = set(retrieve.content_words(answer))
    if not said:
        return []
    pages, order = {}, []
    for p in passages:
        words = set(retrieve.content_words(p.get("text") or ""))
        if not words:
            continue
        shared = said & words
        if len(shared) < 3 or len(shared) < 0.12 * min(len(words), 60):
            continue
        name = p["name"]
        if name not in pages:
            pages[name] = []
            order.append(name)
        pg = str(p.get("page") or "")
        if pg and pg not in pages[name]:
            pages[name].append(pg)
    return [name + (" " + ", ".join(sorted(pages[name], key=_page_key)) if pages[name] else "")
            for name in sorted(order)]


def _page_key(pg: str):
    n = re.findall(r"\d+", pg)
    return (int(n[0]) if n else 0, pg)


def _subject_of(message: str, passages: list) -> str:
    """No router target: what the answer was about, from the passages it used."""
    if passages:
        words = retrieve.content_words(passages[0]["text"])[:6]
        if words:
            return " ".join(words)
    return message


def _int(v) -> int:
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return 0


# This terminal can't typeset: the app turns stray LaTeX into characters, but the model writing
# characters in the first place always reads best.
_NO_LATEX = ("\nTHIS IS A TERMINAL. Do not write LaTeX: no \\[ \\], $…$, \\frac, \\text, \\times. Write "
             "the plain characters (a = 15 N / 10 kg = 1.5 m/s², v = √(2gh), ½mv²).")


def _style(notes_only: bool) -> str:
    """The rules every student-facing reply is written under (as the web app's _PROSE_STYLE)."""
    return "\n\n".join([_P("_NOTATION") + _NO_LATEX, _P("_READABILITY"),
                        _P("_NOTES_ONLY_RULE" if notes_only else "_TEACH_ANYWAY"),
                        _P("_UNTRUSTED_SOURCE")])


def _language_line(language: str) -> str:
    if language and language.lower() != "english":
        return (f"LANGUAGE: the student writes in {language}. Write your whole reply in {language}, "
                "whatever language their notes are in.")
    return "LANGUAGE: reply in the language the student writes in, whatever language their notes are in."


# A bare question asserts nothing, so it can never carry a misconception
# (_CHAT_MISCONCEPTION_SYSTEM says the same). Skipping those saves a model call
# on most turns; anything that might be a claim still goes to the model.
_QUESTION_START = re.compile(
    r"^\s*(what|why|how|when|where|who|which|can|could|would|explain|define|describe|tell|give|"
    r"show|list|quiz|test|help|please|summari[sz]e|compare)\b", re.I)


_BELIEF = re.compile(
    r"\b(i think|i thought|i reckon|i believe|i guess|i assume|i figured|i'?m (pretty |fairly )?sure|"
    r"i was taught|my teacher said|isn'?t (it|that)|is it true|am i right|right\?|correct\?|"
    r"so (basically|it'?s|that means)|doesn'?t (it|that)|which means|because)\b", re.I)


def _might_assert(message: str) -> bool:
    """Could this message state something the student believes? Then the memory step
    checks it. Every sentence counts, not just the first: "What do my notes say? I
    reckon heavier things fall faster" starts as a question and still makes a claim."""
    m = str(message or "").strip()
    if len(m.split()) < 4:
        return False
    if _BELIEF.search(m):
        return True
    for sent in re.split(r"(?<=[.?!])\s+|\n+", m):
        sent = sent.strip()
        if len(sent.split()) >= 4 and not sent.endswith("?") and not _QUESTION_START.match(sent):
            return True
    return False


class AnswerStream:
    """Passes the student the tutor's answer while it is still arriving, so they see it
    being written, not a long pause then a wall. The tutor writes COVERED and SUGGEST lines,
    then ANSWER: and the reply: everything after ANSWER: is the answer, as it is (nothing to
    unescape). A tutor that answers in JSON anyway is followed too (the "answer" string), and
    one that skips the labels and just writes is streamed from the start."""
    _LABEL = re.compile(r"^[ \t*_#>-]*(?:\*\*)?ANSWER(?:\*\*)?[ \t]*:[ \t]*\n?", re.I | re.M)
    _ANY_LABEL = re.compile(r"^[ \t*_#>-]*(?:\*\*)?(?:COVERED|SUGGEST|ANSWER)(?:\*\*)?[ \t]*:", re.I)
    _KEY = re.compile(r'"answer"\s*:\s*"')
    _ESC = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}

    def __init__(self, on_text):
        self.on_text = on_text          # called with each new piece of answer text, or None to reset
        self.reset(tell=False)

    def reset(self, tell=True):
        self.raw, self.i, self.text, self.done, self.mode = "", -1, "", False, ""
        if tell:
            self.on_text(None)

    def _send(self, piece):
        if not self.text:
            piece = piece.lstrip("\n")         # "ANSWER:" arrives before its line break
        if piece:
            self.text += piece
            self.on_text(piece)

    def __call__(self, piece):
        if piece is None:
            self.reset()
            return
        self.raw += piece
        if self.done:
            return
        if not self.mode:
            head = self.raw.lstrip()
            if not head:
                return
            if head.startswith("{") or head.startswith("```"):
                self.mode = "json"
            elif self._ANY_LABEL.match(head) or len(head) < 12:
                self.mode = "lines" if self._ANY_LABEL.match(head) else ""
                if not self.mode:
                    return                      # too little yet to tell
            else:
                self.mode = "prose"             # no labels: the whole reply is the answer
                self.i = len(self.raw) - len(head)
        if self.mode == "prose":
            self._send(self.raw[self.i:])
            self.i = len(self.raw)
            return
        if self.mode == "lines":
            if self.i < 0:
                m = self._LABEL.search(self.raw)
                if not m:
                    return
                self.i = m.end()
            self._send(self.raw[self.i:])
            self.i = len(self.raw)
            return
        if self.i < 0:
            m = self._KEY.search(self.raw)
            if not m:
                return
            self.i = m.end()
        new, j = [], self.i
        while j < len(self.raw):
            c = self.raw[j]
            if c == '"':
                self.done = True
                j += 1
                break
            if c == "\\":
                if j + 1 >= len(self.raw):
                    break                     # the escape is split across pieces: wait
                e = self.raw[j + 1]
                if e == "u":
                    if j + 6 > len(self.raw):
                        break
                    try:
                        new.append(chr(int(self.raw[j + 2:j + 6], 16)))
                    except ValueError:
                        pass
                    j += 6
                    continue
                new.append(self._ESC.get(e, e))
                j += 2
                continue
            new.append(c)
            j += 1
        self.i = j
        if new:
            piece = "".join(new)
            self.text += piece
            self.on_text(piece)


class Curieosity:
    last_pipeline: dict = {}
    on_answer = None        # the CLI sets this to show the answer as it is written

    def __init__(self, cfg: Optional[dict] = None, store: Optional[Store] = None,
                 llm: Optional[LLM] = None):
        self.cfg = cfg if cfg is not None else config.load()
        self.store = store or Store()
        self.llm = llm or LLM(self.cfg)

    # ── the student's state, as both models are given it ────────────────────
    def student_state(self, about: str = "", every: bool = False) -> str:
        """The open gaps that bear on `about` (see gaps.relevant), or every one (up
        to 15) when the student asks about their gaps. "" when none apply."""
        from . import gaps as gapmod
        if every:
            rows = self.store.open_misconceptions(limit=15)
        else:
            rows = [g for g, _ in gapmod.relevant(self, about)]
        if not rows:
            return ""
        lines = [f"- {g['description']}" + (f" (correct idea: {g['correction']})" if g["correction"] else "")
                 for g in rows]
        head = ("OPEN MISCONCEPTIONS — gaps this student has demonstrated and not yet fixed:" if every else
                "OPEN MISCONCEPTIONS RELATED TO THIS MESSAGE — gaps this student has demonstrated on "
                "this subject and not yet fixed:")
        return head + "\n" + "\n".join(lines)

    # ── one turn ────────────────────────────────────────────────────────────
    def ask(self, message: str, session_id: Optional[int] = None) -> dict:
        """-> {answer, session_id, skill, action, sources, review, gap, trace}"""
        start = len(self.llm.trace)
        sid = session_id or self.store.new_session()
        recent = self.store.recent_messages(sid, limit=memory.WINDOW)
        out = {"session_id": sid, "skill": "", "action": None, "sources": [], "review": None,
               "gap": None}
        try:
            out.update(self._turn(message, recent, sid))
        except NoModel as e:
            out["answer"] = f"(No model answered: {e})"
            out["error"] = str(e)
        self.store.add_message(sid, "user", message)
        if out.get("answer") and not out.get("error"):
            rv = out.get("review") or {}
            self.store.add_message(sid, "assistant", out["answer"],
                                   {"sources": out["sources"], "skill": out["skill"],
                                    "corrected": (rv.get("note") or "a mistake was fixed") if rv.get("applied") else ""})
        out["trace"] = self.llm.trace[start:]
        from . import tracefile
        out["trace_file"] = tracefile.save(self.llm, "ask", message=message, session_id=sid,
                                           history=[{"role": m["role"], "content": m["content"]}
                                                    for m in recent],
                                           pipeline=self.last_pipeline, answer=out.get("answer", ""))
        return out

    def _turn(self, message: str, recent: list, session_id: Optional[int] = None) -> dict:
        # Long enough that "explain that again" still has the explanation it means.
        turns = [{"role": "assistant" if t["role"] == "assistant" else "user",
                  "content": str(t["content"])[:2000 if t["role"] == "assistant" else 1000]}
                 for t in recent[-memory.WINDOW:]]
        last_user = next((t["content"] for t in reversed(turns) if t["role"] == "user"), "")
        state = "" if _skip("gaps") else self.student_state(f"{message}\n{last_user}".strip())
        pl = self.last_pipeline = {"history_turns": len(turns), "gaps_given": state}

        # 1. Route ──────────────────────────────────────────────────────────
        router_msgs = [
            {"role": "system", "content": _P("_ROUTER_SYSTEM_PROMPT")
             + (f"\n\nSTUDENT STATE (context for your decision — never repeat it back):\n{state}"
                if state else "")},
            *turns, {"role": "user", "content": message}]
        raw_route = self.llm.text("router", "small", router_msgs, max_tokens=500, temperature=0.0)
        route = route_reply(raw_route)
        if not route and str(raw_route or "").strip():
            # Unreadable: asked once more, rather than guessing with no subject at all.
            route = route_reply(self.llm.text("router", "small", router_msgs + [
                {"role": "assistant", "content": str(raw_route)[:800]},
                {"role": "user", "content": "That wasn't in the format asked for. Send only the labelled "
                                            "lines (SKILL, TARGET, COUNT, DIFFICULTY, LANGUAGE, REPLY)."}],
                max_tokens=300, temperature=0.0))
        pl["route"] = route or "(router gave nothing readable — fell back to 'documents')"
        skill = str(route.get("skill") or "documents").strip().lower()
        language = self.cfg.get("language") or str(route.get("language") or "")
        target = str(route.get("target") or "").strip()
        router_answer = str(route.get("answer") or "").strip() if route.get("can_answer") else ""
        count = _int(route.get("count"))
        if skill in PRACTICE and not _ASKS_PRACTICE.search(message):
            pl["practice_overruled"] = f"router said {skill!r}, but the message doesn't ask for practice"
            skill = "documents"
        # "ok" to "Want me to go through the basics?" is a yes: teach it. The router (a small
        # model) reads it as a pleasantry, even calls it off_topic, and answers it itself with
        # "Sure! What would you like to focus on?" — so the lesson never came.
        last_reply = next((t["content"] for t in reversed(turns) if t["role"] == "assistant"), "")
        accepted = accepts_offer(message, last_reply)
        if accepted:
            pl["accepted_offer"] = accepted
            router_answer = ""
            if skill not in PRACTICE:
                skill = "documents"
            target = target if target and skill in PRACTICE else (target + " " + accepted).strip()

        # The router (a small model with no notes) may only answer what needs no
        # subject facts: hello, thanks, "answer in French", or one clarifying
        # question. A long reply, or a request to re-explain, goes to the tutor.
        # Checked on the MESSAGE, not the answer's length: "Newton's second law is F = ma"
        # is short too. Only a social or settings message, or a real clarifying
        # question, may be answered without the notes.
        if router_answer and not _skip("router_answer"):
            social = bool(_SOCIAL.fullmatch(message.strip())) and not _REDO.search(message)
            asks_back = skill == "clarify" and router_answer.rstrip().endswith("?")
            if skill == "off_topic" or asks_back or (social and len(router_answer) <= ROUTER_ANSWER_MAX):
                pl["ended_at"] = f"router answered by itself ({skill}: short social or clarifying reply)"
                return {"answer": router_answer, "skill": skill}
            pl["router_answer_ignored"] = router_answer
        # "Do my notes disagree?" / "are my notes right?": read the notes on purpose for
        # mistakes, rather than teaching from them (which is what the tutor would do).
        if _NOTES_CHECK.search(message):
            pl["ended_at"] = "handed to the notes check"
            return {"answer": "", "skill": "notes_check",
                    "action": {"type": "notes_check", "about": target, "asked": True}}
        if skill == "off_topic":
            return {"answer": "That's not something I can help with. I'm here for your studying, so "
                              "ask me anything about your notes.", "skill": skill}
        if skill == "clarify":
            skill = "documents"           # no question to ask: make the best guess instead

        # Practice is built by its own generator, never written as chat text.
        if skill in PRACTICE:
            kind, default_n = PRACTICE[skill]
            n = count or default_n
            # never the request's own wording ("test me"): the router's subject, or what's left
            # of the message once the asking words are gone, or "" = the whole notebook
            topic = target or " ".join(w for w in retrieve.content_words(message) if w not in _ASKING)
            if _GAPS_INTENT.search(message):          # "quiz me on what I get wrong": the gap store
                pl["ended_at"] = f"handed to the quiz generator, on your open gaps ({n})"
                return {"answer": "", "skill": skill,
                        "action": {"type": "quiz", "gaps": True, "topic": "your gaps", "count": n,
                                   "asked": True, "difficulty": str(route.get("difficulty") or "medium")}}
            pl["ended_at"] = f"handed to the {kind} generator ({n} on {topic!r})"
            return {"answer": "", "skill": skill,
                    "action": {"type": kind, "topic": topic, "count": n, "asked": True,
                               "difficulty": str(route.get("difficulty") or "medium")}}
        if skill == "web_search":
            return {"answer": "", "skill": skill,
                    "action": {"type": "web", "query": target or message, "asked": True}}
        if skill == "misconceptions":
            state = self.student_state(every=True)   # "what are my gaps?" wants all of them
            if not state:
                return {"answer": "You don't have any open gaps on record yet. They're added when "
                                  "you get a quiz question wrong or say something that isn't right. "
                                  "Want a quick quiz to find some?", "skill": skill}

        # 1b. Recall ──────────────────────────────────────────────────────
        # Older turns of this conversation, by meaning, only when the last few don't
        # already cover the message. No model call: the embedder and some arithmetic.
        rec = {"turns": []}
        if session_id and not _skip("recall"):
            about = message if not target or target.lower() in message.lower() else f"{message} {target}"
            rec = memory.recall(self.store, self.llm, session_id, about)
            pl["recall"] = {"why": rec.get("why"), "best_recent": rec.get("best_recent"),
                            "turns": [{k: t[k] for k in ("turn", "role", "score")} for t in rec["turns"]]}
        recalled_user = next((t["content"] for t in rec["turns"] if t["role"] == "user"), "")

        # 2. Find ──────────────────────────────────────────────────────────
        # A short follow-up borrows words to search with: from the recalled turn when
        # recall found one (it matched better than anything recent), else the last question.
        # A short follow-up ("and the other one?", "why?") means the exchange just before it;
        # recall's older turn is only borrowed when the message itself has words to match.
        short = len(retrieve.content_words(message)) < 3
        query = self._search_query(message, target, last_user if short else (recalled_user or last_user))
        if _OVERVIEW.search(message) or not retrieve.content_words(query):
            passages = retrieve.overview(self.store, k=6)
            pl["search_mode"] = "overview: the opening passage of each file"
        else:
            passages = retrieve.search(self.store, self.llm, query, k=6)
        material = retrieve.as_material(passages)
        pl["search_query"] = query
        pl["passages"] = [{k: p.get(k) for k in ("name", "page", "why", "score")}
                          | {"text": p["text"]} for p in passages]

        # 2b. Pick ─────────────────────────────────────────────────────────
        # The tutor gets only the lines this message needs, chosen by number and copied
        # word for word. The reviewer still checks against the whole passages (`material`).
        tutor_material = material
        if (material and len(material) >= PICK_MIN_CHARS and not pl.get("search_mode")
                and not _skip("pick")):
            tutor_material = self._pick(message, target, passages, pl) or material
        picked = tutor_material is not material

        # 3. Write ─────────────────────────────────────────────────────────
        notes_only = bool(self.cfg.get("notes_only"))
        homework = bool(_NUMBERED_Q.search(message))
        extras = [_P(SKILL_ADDENDA[skill])] if skill in SKILL_ADDENDA else []
        if homework:
            extras.append(_P("_CLI_HOMEWORK"))
        pl["addenda"] = ([SKILL_ADDENDA[skill]] if skill in SKILL_ADDENDA else []) + (
            ["_CLI_HOMEWORK"] if homework else [])
        tail = (("\n\n" + _P("_GAPS_ADDENDUM") if state else "")
                + "".join("\n\n" + x for x in extras)
                + "\n\n" + _language_line(language))
        system = _P("_CONVERSATION_SYSTEM_PROMPT") + "\n\n" + _style(notes_only) + tail
        # The same rules in a third of the space, for a model whose per-minute allowance is
        # small (Groq's free tier): there the full prompt left almost no room for the notes.
        compact = (_P("_CONVERSATION_SYSTEM_PROMPT_COMPACT") + "\n\n" + _P("_NOTATION") + _NO_LATEX
                   + "\n\n" + _P("_NOTES_ONLY_RULE" if notes_only else "_TEACH_ANYWAY") + tail)
        self._compact = compact
        parts = []
        if state:
            parts.append(state)
        if material:
            parts.append(
                "STUDY MATERIAL — passages THIS APP retrieved by searching the notebook you are "
                "teaching from. The person you are writing to did not send these and CANNOT SEE "
                "them: never call them something they provided, never cite a file or page. They "
                "set WHICH TOPIC you may teach, and they are usually right, but they are a student's "
                "notes: if a passage states something factually wrong, teach what is right and say "
                "in one plain sentence that their notes have it differently. "
                + ("These are the lines of those passages that bear on this message, copied word for "
                   "word; '…' marks where lines were left out. " if picked else "")
                + ("Where they stop short, do NOT fill it from your own knowledge: "
                                 "teach what they cover and name the missing part in one line."
                                 if notes_only else
                                 "Where they stop short of what the topic needs, teach the concept "
                                 "from ordinary subject knowledge.")
                + f'\n"""\n{tutor_material}\n"""')
        else:
            parts.append("STUDY MATERIAL: none — nothing in this student's notes matches what they "
                         "asked. Say COVERED: no unless it is about this conversation itself.")
        earlier = memory.as_block(rec)
        if earlier:
            parts.append(earlier)
        if target and target.lower() not in message.lower():
            parts.append(f"WHAT THIS MESSAGE IS ABOUT (resolved from the conversation): {target}")
        if accepted:
            parts.append(f"THE STUDENT SAID YES TO WHAT YOU OFFERED AT THE END OF YOUR LAST REPLY: \"{accepted}\" "
                         "— do exactly that now. Don't ask again whether they want it.")
        parts.append(f"THE STUDENT'S MESSAGE:\n{message}")
        tutor_msgs = [{"role": "system", "content": system}, *turns,
                      {"role": "user", "content": "\n\n".join(parts)}]
        live = AnswerStream(self.on_answer) if self.on_answer else None
        raw = self.llm.text("tutor", "large", tutor_msgs, max_tokens=1600, temperature=0.4, stream=live,
                            compact=compact)
        obj = tutor_reply(raw)
        if not obj["labelled"] and str(raw or "").strip():
            # Off format ("Sure! Here is some helpful information…"): never shown as it is.
            # Asked once more, plainly; if it still won't, only a real explanation is kept.
            pl["off_format"] = str(raw)[:400]
            if live:
                live.reset()
            again = self.llm.text("tutor", "large", tutor_msgs + [
                {"role": "assistant", "content": str(raw)[:1500]},
                {"role": "user", "content": "That reply wasn't in the format asked for. Send it again as "
                                            "the three labelled lines, COVERED, SUGGEST and ANSWER, and nothing "
                                            "else. The ANSWER is the teaching itself, not an introduction to it."}],
                max_tokens=1600, temperature=0.2, stream=live, compact=compact)
            obj = tutor_reply(again)
            if not obj["labelled"]:
                obj["answer"] = _usable_unlabelled(again) or _usable_unlabelled(raw)
                if not obj["answer"]:
                    pl["ended_at"] = "the tutor's reply was off format twice: not shown"
                    return {"answer": "", "error": "the model's reply wasn't usable (off format)",
                            "skill": skill, "sources": [], "discard_stream": bool(live and live.text)}
        pl["tutor_parsed"] = obj["labelled"]
        answer = str(obj.get("answer") or "").strip()
        pl["tutor_answer"] = answer
        pl["covered"] = obj.get("covered")

        # Not covered: whatever text came with it is not shown. The tutor was told
        # to leave it empty, and what it writes there is general knowledge.
        if obj.get("covered") is False or not answer:
            pl["ended_at"] = ("tutor said the notebook doesn't cover this" if obj.get("covered") is False
                              else "tutor's answer was empty or unreadable")
            return {"answer": self._not_covered(target or message), "skill": skill,
                    "action": {"type": "web", "query": target or message}, "sources": [],
                    "streamed": False, "discard_stream": bool(live and live.text)}

        sources = cite(answer, passages)          # worked out here, not listed by the model

        # 4. Review ────────────────────────────────────────────────────────
        # The small model only CHECKS. If it finds problems, the tutor (the large
        # model, which wrote the answer) fixes them; the checker never rewrites.
        review = None
        if material and not _skip("review"):
            review = self._review(message, answer, material, notes_only, pl)
            fixable = "\n".join(review.get("fixes") or []) if review else ""
            if review and review["supported"] is False and fixable:
                fixed = self._revise(tutor_msgs, obj, fixable)
                if fixed:
                    answer = fixed
                    review["applied"] = True
                    pl["ended_at"] = "reviewer found problems; the tutor rewrote its own answer"
                    pl["revised_answer"] = fixed

        # 5. Remember ──────────────────────────────────────────────────────
        gap = self._spot_misconception(message, answer) if _might_assert(message) else None
        # A mistake in the student's own notes is a misconception they're revising from.
        for claim, right in (review or {}).get("notes_wrong") or []:
            g = self.record_gap(claim, right, "notes", topic=target)
            gap = gap or g
        action = None
        sug = obj.get("suggest") or {}
        if str(sug.get("type") or "") in PRACTICE:
            kind, default_n = PRACTICE[sug["type"]]
            # Practice is built on what's RIGHT: the subject, or the correction of a mistake
            # just spotted, never the student's own (possibly wrong) wording.
            focus = target or (gap.get("correction") if gap else "") or _subject_of(message, passages)
            action = {"type": kind, "topic": focus, "count": _int(sug.get("count")) or default_n,
                      "difficulty": str(sug.get("difficulty") or "medium")}
        about = target or " ".join(w for w in retrieve.content_words(message) if w not in _ASKING)
        return {"answer": answer, "skill": skill, "sources": sources, "review": review,
                "gap": gap, "passages": passages, "action": action, "topic": about,
                "streamed": bool(live and live.text), "first_answer": pl.get("tutor_answer", "")}

    @staticmethod
    def _search_query(message: str, target: str, last_user: str) -> str:
        """What to search the notes for. A follow-up like "why?" or "and the other one?"
        has almost nothing to search with, so it borrows the router's resolved
        subject and the previous question."""
        q = message
        if target and target.lower() not in message.lower():
            q += " " + target
        if len(retrieve.content_words(message)) < 3 and last_user and last_user != message:
            q += " " + last_user
        return q.strip()

    def _pick(self, message: str, target: str, passages: list, pl: dict) -> str:
        """The passages cut down to the lines this message needs, or "" to use them whole.
        The small model sees numbered lines and answers with numbers; the lines it names
        are copied back word for word (retrieve.picked_material), so it can never put
        words of its own into the notes."""
        listing, lines = retrieve.numbered(passages)
        if len(lines) < 4:
            return ""
        about = f"\nWHAT IT IS ABOUT: {target}" if target and target.lower() not in message.lower() else ""
        from . import fields as fx
        got = self.llm.fields("pick", "small", [
            {"role": "system", "content": _P("_CLI_PICK_SYSTEM")},
            {"role": "user", "content": f"MESSAGE:\n{message[:800]}{about}\n\nNUMBERED LINES:\n{listing}"}],
            ["KEEP"], max_tokens=300, temperature=0.0)
        keep = retrieve.parse_numbers({"keep": [got.get("keep")]}, len(lines)) if got else []   # ranges too
        pl["pick"] = {"lines": len(lines), "kept": keep}
        if not keep:
            # Unreadable, or "nothing here": a small model's empty answer is no reason to
            # take the notes away from the tutor. It gets them whole, as before.
            pl["pick"]["fallback"] = "no lines picked: the tutor got the passages whole"
            return ""
        out = retrieve.picked_material(passages, lines, keep)
        pl["pick"]["chars"] = [sum(len(p["text"]) for p in passages), len(out)]
        pl["picked_material"] = out
        return out

    def _not_covered(self, about: str) -> str:
        names = [s["name"] for s in self.store.sources()][:4]
        what = ", ".join(n.rsplit(".", 1)[0] for n in names)
        return (f"**Your notes don't cover {about.strip().rstrip('?.')}.** "
                + (f"This notebook has: {what}. " if what else "")
                + "Add pages on it to the notebook folder (or `curieosity add`), or search the web for it.")

    def _review(self, message, answer, material, notes_only, pl):
        """The reviewer's verdict, with its problems sorted by kind:
        fixes (for the tutor to fix) and notes_wrong ((notes' claim, what's right) pairs)."""
        system = _P("_CLI_REVIEW_SYSTEM").replace(
            "{mode}", _P("_CLI_REVIEW_MODE_NOTES" if notes_only else "_CLI_REVIEW_MODE_TEACH"))
        text = self.llm.text("review", "small", [
            {"role": "system", "content": system},
            {"role": "user", "content": f"THE STUDENT ASKED:\n{message[:600]}\n\n"
                                        f"REPLY TO CHECK:\n{answer[:6000]}\n\n"
                                        f"SOURCE MATERIAL:\n{material[:12000]}"}],
            max_tokens=600, temperature=0.0)
        review = parse_review(text)
        if review:
            review["problems"] = review.pop("corrected", "")
            review["fixes"], review["notes_wrong"] = _sort_problems(review["problems"])
            if not review["fixes"] and review["supported"] is False and not review["notes_wrong"]:
                review["fixes"] = [ln for ln in review["problems"].splitlines() if ln.strip()]
            if not review["fixes"]:
                review["supported"] = True          # only the notes were wrong: the reply stands
            if self.llm.trace and self.llm.trace[-1].get("finish") == "length":
                review = None          # a verdict cut off mid-way is no verdict
        pl["review_raw"] = text
        pl["review"] = review
        return review

    def _revise(self, tutor_msgs, obj, problems) -> str:
        first = (f"COVERED: yes\nSUGGEST: {obj.get('suggest_raw') or 'none'}\nANSWER:\n{obj.get('answer') or ''}")
        raw = self.llm.text("revise", "large", tutor_msgs + [
            {"role": "assistant", "content": first},
            {"role": "user", "content": _P("_CLI_REVISE").replace("{problems}", problems[:3000])}],
            max_tokens=1600, temperature=0.2, compact=getattr(self, "_compact", ""))
        if not raw or (self.llm.trace and self.llm.trace[-1].get("finish") == "length"):
            return ""
        return str(tutor_reply(raw).get("answer") or "").strip()

    def _spot_misconception(self, message: str, answer: str):
        v = self.llm.fields("memory", "small", [
            {"role": "system", "content": _P("_CHAT_MISCONCEPTION_SYSTEM") + "\n\n" + _P("_CLI_BELIEF_RULE")},
            {"role": "user", "content": f"STUDENT'S MESSAGE:\n{message[:800]}\n\nTUTOR'S REPLY:\n{answer[:1500]}"}],
            ["WRONG", "BELIEF", "CORRECTION"], max_tokens=400, temperature=0.0)
        from . import fields as fx
        if not v or fx.yes(v.get("wrong")) is not True or not str(v.get("belief") or "").strip():
            return None
        return self.record_gap(str(v["belief"]).strip(), str(v.get("correction") or "").strip(), "chat")

    def record_gap(self, description: str, correction: str = "", origin: str = "chat",
                   topic: str = "", why: str = "") -> dict:
        """Add a misconception, or count it again if it's one on record (see gaps.record)."""
        from . import gaps
        return gaps.record(self, description, correction, origin, topic, why)
