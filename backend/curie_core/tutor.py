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


class Curie:
    last_pipeline: dict = {}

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
        turns = [{"role": "assistant" if t["role"] == "assistant" else "user",
                  "content": str(t["content"])[:700]} for t in recent[-5:]]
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
        skill = str(route.get("skill") or "documents")
        language = self.cfg.get("language") or str(route.get("language") or "")
        target = str(route.get("target") or "")
        if (route.get("can_answer") and str(route.get("answer") or "").strip()
                and not _skip("router_answer")):
            pl["ended_at"] = "router answered by itself (small model; no notes, no review)"
            return {"answer": str(route["answer"]).strip(), "skill": skill or "chat"}
        if skill == "question":
            return {"answer": "", "skill": skill,
                    "action": {"type": "quiz", "topic": target or message,
                               "count": int(route.get("count") or 5)}}
        if skill == "web_search":
            return {"answer": "", "skill": skill,
                    "action": {"type": "web", "query": target or message}}
        if skill == "misconceptions":
            state = self.student_state(every=True)   # "what are my gaps?" wants all of them
        if skill == "misconceptions" and not state:
            return {"answer": "You don't have any open gaps on record yet. They're added when you "
                              "get a quiz question wrong or say something that isn't right. "
                              "Want a quick quiz to find some?", "skill": skill}

        # 2. Find ──────────────────────────────────────────────────────────
        query = f"{message} {target}".strip() if target and target.lower() not in message.lower() else message
        passages = retrieve.search(self.store, self.llm, query, k=6)
        material = retrieve.as_material(passages)
        pl["search_query"] = query
        pl["passages"] = [{k: p.get(k) for k in ("name", "page", "why", "score")}
                          | {"text": p["text"]} for p in passages]

        # 3. Write ─────────────────────────────────────────────────────────
        notes_only = bool(self.cfg.get("notes_only"))
        system = (_P("_CONVERSATION_SYSTEM_PROMPT") + "\n\n" + _style(notes_only)
                  + ("\n\n" + _P("_GAPS_ADDENDUM") if state else "")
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
        parts.append(f"THE STUDENT'S MESSAGE:\n{message}")
        obj = self.llm.json("tutor", "large", [
            {"role": "system", "content": system}, *turns,
            {"role": "user", "content": "\n\n".join(parts)}], max_tokens=1600, temperature=0.4)
        pl["tutor_parsed"] = obj is not None
        if obj is None:
            raw = (self.llm.trace[-1].get("output") or "") if self.llm.trace else ""
            obj = {"answer": raw if raw and not raw.lstrip().startswith("{") else "", "covered": True}
        answer = str(obj.get("answer") or "").strip()
        pl["tutor_answer"] = answer
        pl["covered"] = obj.get("covered")
        # "covered": false comes with an empty answer (the prompt forbids writing
        # from general knowledge then), so an empty answer is the refusal.
        if not answer:
            pl["ended_at"] = "tutor gave no answer (covered=false or unreadable) — canned refusal shown"
            return {"answer": "That isn't in the notes you've added, so I'd only be guessing. "
                              "Add the chapter with `curie add`, or search the web for it with "
                              "`curie web`.", "skill": skill,
                    "action": {"type": "web", "query": query}, "sources": []}

        used = [str(u) for u in (obj.get("used_sources") or [])]
        sources = sorted({p["name"] for p in passages
                          if any(u.startswith(p["name"]) or p["name"] in u for u in used)})

        # 4. Review ────────────────────────────────────────────────────────
        review = None
        if material and not _skip("review"):
            text = self.llm.text("review", "small", [
                {"role": "system", "content": _P("_REVIEW_SYSTEM")},
                {"role": "user", "content": f"THE STUDENT ASKED:\n{message[:300]}\n\n"
                                            f"REPLY TO REVIEW:\n{answer[:2400]}\n\n"
                                            f"SOURCE MATERIAL:\n{material[:9000]}"}],
                max_tokens=1200, temperature=0.0)
            review = parse_review(text)
            pl["review_raw"] = text
            pl["review"] = review
            # As in the web app: an unsupported reply is replaced by the
            # reviewer's corrected one; with no correction it stands, flagged.
            if review and review["supported"] is False and review["corrected"]:
                answer = review["corrected"]
                review["applied"] = True
                pl["ended_at"] = "REVIEWER (small model) REPLACED the tutor's answer with its own"

        # 5. Remember ──────────────────────────────────────────────────────
        gap = self._spot_misconception(message, answer) if _might_assert(message) else None
        return {"answer": answer, "skill": skill, "sources": sources, "review": review,
                "gap": gap, "passages": passages}

    def _spot_misconception(self, message: str, answer: str):
        v = self.llm.json("memory", "small", [
            {"role": "system", "content": _P("_CHAT_MISCONCEPTION_SYSTEM")},
            {"role": "user", "content": f"STUDENT'S MESSAGE:\n{message[:800]}\n\nTUTOR'S REPLY:\n{answer[:1500]}"}],
            max_tokens=200, temperature=0.0)
        if not v or v.get("wrong") is not True or not str(v.get("belief") or "").strip():
            return None
        return self.record_gap(str(v["belief"]).strip(), str(v.get("correction") or "").strip(), "chat")

    def record_gap(self, description: str, correction: str = "", origin: str = "chat",
                   topic: str = "", why: str = "") -> dict:
        """Add a misconception, or count it again if it's one on record (see gaps.record)."""
        from . import gaps
        return gaps.record(self, description, correction, origin, topic, why)
