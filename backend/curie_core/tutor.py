"""One turn of tutoring: a message in, a checked reply out, and what was learned saved.

The same prompts as the web app (prompts.md), run as a shorter pipeline:

  1. route      small model  _ROUTER_SYSTEM_PROMPT   what kind of message is this?
  2. find       no model     retrieve.search         passages from your notes
  3. write      large model  _CONVERSATION_SYSTEM_PROMPT (+ the style rules)
  4. review     small model  _REVIEW_SYSTEM          is every claim in the notes? did it teach?
  5. remember   small model  _CHAT_MISCONCEPTION_SYSTEM  did you state something wrong?

Three or four calls a turn instead of the web app's ~15. What is NOT here, and
so is honest to say: the intent pass, decomposition of multi-part questions,
the re-ranker, the coverage/covers checks, scrutiny of maths and diagrams. The
review step is the safety net for most of what those caught; the rest are
later work, and each one is one more call on a machine where calls are slow.
"""
from __future__ import annotations

import re
from typing import Optional

import prompts

from . import config, retrieve
from .grading import _same_gap  # noqa: F401  (gap focus for a topic)
from .providers import LLM, NoModel
from .review import parse_review
from .store import Store

_P = prompts.get


def _skip(step: str) -> bool:
    """CURIE_SKIP=review,router_answer,gaps turns pipeline steps off for a swap test."""
    import os
    return step in {x.strip() for x in os.environ.get("CURIE_SKIP", "").split(",")}


# skill -> (what builds it, how many by default)
PRACTICE = {"question": ("quiz", 1), "quiz": ("quiz", 5), "test": ("quiz", 10),
            "flashcards": ("flashcards", 10)}
SKILL_ADDENDA = {"math": "_CLI_SKILL_MATH", "diagram": "_CLI_SKILL_DIAGRAM",
                 "explain_mistake": "_CLI_SKILL_MISTAKE"}
ROUTER_ANSWER_MAX = 220     # a router reply longer than this is teaching, not a hello
_REDO = re.compile(r"\b(simpl|again|another way|differently|more detail|elaborate|shorter|longer|"
                   r"example|the other|that one|why|how come|explain|go on|continue|expand)", re.I)
_OVERVIEW = re.compile(r"\b(what('?s| is) (this|it|in here|the notebook) about|what'?s in (here|this|my notes)|"
                       r"overview|summar(y|ise|ize) (this|everything|my notes|the notebook))\b", re.I)
_NUMBERED_Q = re.compile(r"\b(q\s?\d+|question\s+\d+|(ex(ercise)?|problem|no\.?|number|part)\s*\d+[a-z]?|"
                         r"part\s*\(?[a-h]\)?)\b", re.I)


def _int(v) -> int:
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return 0


def _style(notes_only: bool) -> str:
    """The rules every student-facing reply is written under (as the web app's _PROSE_STYLE)."""
    return "\n\n".join([_P("_NOTATION"), _P("_READABILITY"),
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


def _might_assert(message: str) -> bool:
    m = str(message or "").strip()
    if len(m.split()) < 4:
        return False
    if _QUESTION_START.match(m) and not re.search(r"\b(i think|isn't|is it true|so .* right)\b", m, re.I):
        return False
    return True


class AnswerStream:
    """Pulls the "answer" string out of the tutor's JSON while it is still arriving,
    so the student sees the answer being written, not a long pause then a wall.
    The tutor's JSON puts "answer" last, after covered / used_sources / suggest."""
    _KEY = re.compile(r'"answer"\s*:\s*"')
    _ESC = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}

    def __init__(self, on_text):
        self.on_text = on_text          # called with each new piece of answer text, or None to reset
        self.reset(tell=False)

    def reset(self, tell=True):
        self.raw, self.i, self.text, self.done = "", -1, "", False
        if tell:
            self.on_text(None)

    def __call__(self, piece):
        if piece is None:
            self.reset()
            return
        self.raw += piece
        if self.done:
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


class Curie:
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
        recent = self.store.recent_messages(sid, limit=6)
        out = {"session_id": sid, "skill": "", "action": None, "sources": [], "review": None,
               "gap": None}
        try:
            out.update(self._turn(message, recent))
        except NoModel as e:
            out["answer"] = f"(No model answered: {e})"
            out["error"] = str(e)
        self.store.add_message(sid, "user", message)
        if out.get("answer") and not out.get("error"):
            self.store.add_message(sid, "assistant", out["answer"],
                                   {"sources": out["sources"], "skill": out["skill"]})
        out["trace"] = self.llm.trace[start:]
        from . import tracefile
        out["trace_file"] = tracefile.save(self.llm, "ask", message=message,
                                           pipeline=self.last_pipeline, answer=out.get("answer", ""))
        return out

    def _turn(self, message: str, recent: list) -> dict:
        # Long enough that "explain that again" still has the explanation it means.
        turns = [{"role": "assistant" if t["role"] == "assistant" else "user",
                  "content": str(t["content"])[:2000 if t["role"] == "assistant" else 1000]}
                 for t in recent[-5:]]
        last_user = next((t["content"] for t in reversed(turns) if t["role"] == "user"), "")
        state = "" if _skip("gaps") else self.student_state(f"{message}\n{last_user}".strip())
        pl = self.last_pipeline = {"history_turns": len(turns), "gaps_given": state}

        # 1. Route ──────────────────────────────────────────────────────────
        route = self.llm.json("router", "small", [
            {"role": "system", "content": _P("_ROUTER_SYSTEM_PROMPT")
             + (f"\n\nSTUDENT STATE (context for your decision — never repeat it back):\n{state}"
                if state else "")},
            *turns, {"role": "user", "content": message}], max_tokens=500, temperature=0.0) or {}
        pl["route"] = route or "(router gave nothing readable — fell back to 'documents')"
        skill = str(route.get("skill") or "documents").strip().lower()
        language = self.cfg.get("language") or str(route.get("language") or "")
        target = str(route.get("target") or "").strip()
        router_answer = str(route.get("answer") or "").strip() if route.get("can_answer") else ""
        count = _int(route.get("count"))

        # The router (a small model with no notes) may only answer what needs no
        # subject facts: hello, thanks, "answer in French", or one clarifying
        # question. A long reply, or a request to re-explain, goes to the tutor.
        if router_answer and not _skip("router_answer"):
            if skill in ("off_topic", "clarify") or (
                    len(router_answer) <= ROUTER_ANSWER_MAX and not _REDO.search(message)):
                pl["ended_at"] = f"router answered by itself ({skill}: short social or clarifying reply)"
                return {"answer": router_answer, "skill": skill}
            pl["router_answer_ignored"] = router_answer
        if skill == "off_topic":
            return {"answer": "That's not something I can help with. I'm here for your studying, so "
                              "ask me anything about your notes.", "skill": skill}
        if skill == "clarify":
            skill = "documents"           # no question to ask: make the best guess instead

        # Practice is built by its own generator, never written as chat text.
        if skill in PRACTICE:
            kind, default_n = PRACTICE[skill]
            n = count or default_n
            topic = target or message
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

        # 2. Find ──────────────────────────────────────────────────────────
        query = self._search_query(message, target, last_user)
        if _OVERVIEW.search(message) or not retrieve.content_words(query):
            passages = retrieve.overview(self.store, k=6)
            pl["search_mode"] = "overview: the opening passage of each file"
        else:
            passages = retrieve.search(self.store, self.llm, query, k=6)
        material = retrieve.as_material(passages)
        pl["search_query"] = query
        pl["passages"] = [{k: p.get(k) for k in ("name", "page", "why", "score")}
                          | {"text": p["text"]} for p in passages]

        # 3. Write ─────────────────────────────────────────────────────────
        notes_only = bool(self.cfg.get("notes_only"))
        homework = bool(_NUMBERED_Q.search(message))
        extras = [_P(SKILL_ADDENDA[skill])] if skill in SKILL_ADDENDA else []
        if homework:
            extras.append(_P("_CLI_HOMEWORK"))
        pl["addenda"] = ([SKILL_ADDENDA[skill]] if skill in SKILL_ADDENDA else []) + (
            ["_CLI_HOMEWORK"] if homework else [])
        system = (_P("_CONVERSATION_SYSTEM_PROMPT") + "\n\n" + _style(notes_only)
                  + ("\n\n" + _P("_GAPS_ADDENDUM") if state else "")
                  + "".join("\n\n" + x for x in extras)
                  + "\n\n" + _language_line(language))
        parts = []
        if state:
            parts.append(state)
        if material:
            parts.append(
                "STUDY MATERIAL — passages THIS APP retrieved by searching the notebook you are "
                "teaching from. The person you are writing to did not send these and CANNOT SEE "
                "them: never call them something they provided, never cite a file or page. They "
                "set WHICH TOPIC you may teach, and where they state something they are the "
                "authority. " + ("Where they stop short, do NOT fill it from your own knowledge: "
                                 "teach what they cover and name the missing part in one line."
                                 if notes_only else
                                 "Where they stop short of what the topic needs, teach the concept "
                                 "from ordinary subject knowledge.")
                + f'\n"""\n{material}\n"""')
        else:
            parts.append("STUDY MATERIAL: none — nothing in this student's notes matches what they "
                         "asked. Set \"covered\" false unless it is about this conversation itself.")
        if target and target.lower() not in message.lower():
            parts.append(f"WHAT THIS MESSAGE IS ABOUT (resolved from the conversation): {target}")
        parts.append(f"THE STUDENT'S MESSAGE:\n{message}")
        tutor_msgs = [{"role": "system", "content": system}, *turns,
                      {"role": "user", "content": "\n\n".join(parts)}]
        live = AnswerStream(self.on_answer) if self.on_answer else None
        obj = self.llm.json("tutor", "large", tutor_msgs, max_tokens=1600, temperature=0.4, stream=live)
        pl["tutor_parsed"] = obj is not None
        if obj is None:
            raw = (self.llm.trace[-1].get("output") or "") if self.llm.trace else ""
            obj = {"answer": raw if raw and not raw.lstrip().startswith("{") else "", "covered": True}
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

        used = [str(u) for u in (obj.get("used_sources") or [])]
        sources = sorted({p["name"] for p in passages
                          if any(u.startswith(p["name"]) or p["name"] in u for u in used)})

        # 4. Review ────────────────────────────────────────────────────────
        # The small model only CHECKS. If it finds problems, the tutor (the large
        # model, which wrote the answer) fixes them; the checker never rewrites.
        review = None
        if material and not _skip("review"):
            review = self._review(message, answer, material, notes_only, pl)
            if review and review["supported"] is False and review.get("problems"):
                fixed = self._revise(tutor_msgs, obj, review["problems"])
                if fixed:
                    answer = fixed
                    review["applied"] = True
                    pl["ended_at"] = "reviewer found problems; the tutor rewrote its own answer"
                    pl["revised_answer"] = fixed

        # 5. Remember ──────────────────────────────────────────────────────
        gap = self._spot_misconception(message, answer) if _might_assert(message) else None
        action = None
        sug = obj.get("suggest") if isinstance(obj.get("suggest"), dict) else {}
        if str(sug.get("type") or "") in PRACTICE:
            kind, default_n = PRACTICE[sug["type"]]
            action = {"type": kind, "topic": target or message, "count": _int(sug.get("count")) or default_n,
                      "difficulty": str(sug.get("difficulty") or "medium")}
        return {"answer": answer, "skill": skill, "sources": sources, "review": review,
                "gap": gap, "passages": passages, "action": action,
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

    def _not_covered(self, about: str) -> str:
        names = [s["name"] for s in self.store.sources()][:4]
        what = ", ".join(n.rsplit(".", 1)[0] for n in names)
        return (f"**Your notes don't cover {about.strip().rstrip('?.')}.** "
                + (f"This notebook has: {what}. " if what else "")
                + "Add pages on it to the notebook folder (or `curie add`), or search the web for it.")

    def _review(self, message, answer, material, notes_only, pl):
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
            if self.llm.trace and self.llm.trace[-1].get("finish") == "length":
                review = None          # a verdict cut off mid-way is no verdict
        pl["review_raw"] = text
        pl["review"] = review
        return review

    def _revise(self, tutor_msgs, obj, problems) -> str:
        import json as _json
        fixed = self.llm.json("revise", "large", tutor_msgs + [
            {"role": "assistant", "content": _json.dumps(obj, ensure_ascii=False)},
            {"role": "user", "content": _P("_CLI_REVISE").replace("{problems}", problems[:3000])}],
            max_tokens=1600, temperature=0.2)
        if not fixed or (self.llm.trace and self.llm.trace[-1].get("finish") == "length"):
            return ""
        return str(fixed.get("answer") or "").strip()

    def _spot_misconception(self, message: str, answer: str):
        v = self.llm.json("memory", "small", [
            {"role": "system", "content": _P("_CHAT_MISCONCEPTION_SYSTEM")},
            {"role": "user", "content": f"STUDENT'S MESSAGE:\n{message[:800]}\n\nTUTOR'S REPLY:\n{answer[:1500]}"}],
            max_tokens=400, temperature=0.0)
        if not v or v.get("wrong") is not True or not str(v.get("belief") or "").strip():
            return None
        return self.record_gap(str(v["belief"]).strip(), str(v.get("correction") or "").strip(), "chat")

    def record_gap(self, description: str, correction: str = "", origin: str = "chat",
                   topic: str = "", why: str = "") -> dict:
        """Add a misconception, or count it again if it's one on record (see gaps.record)."""
        from . import gaps
        return gaps.record(self, description, correction, origin, topic, why)
