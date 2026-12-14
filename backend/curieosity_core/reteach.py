"""Re-teaching one gap until it lands: the web app's remediation loop, in the terminal.

Built on backend/remediation.py (imported unchanged), which owns the rules:

    1. EXPLAIN  one explanation in ONE style — an analogy, the full mechanism, or the
                simplest version — written by the large model with the web app's
                EXPLAIN_SYSTEM, grounded in passages from your notebook
    2. CHECK    straight away, one multiple-choice question that can only be answered
                with what was just explained (QUESTION_SYSTEM_SUFFIX)
    3. right -> the gap gets credit (two in a row closes it, as everywhere else)
       wrong -> SWITCH STYLE and go back to 1. A style that failed is never re-run.
    After all three styles: stop, and say so honestly (remediation.exhausted_message).

Where it starts: the style you set in config ("explain_style": analogy | technical |
simple), else the full mechanism.
"""
from __future__ import annotations

import random

import prompts
import remediation as rem

from . import retrieve
from .quiz_items import _build_quiz_items, _parse_quiz_questions


def start(curieosity, gap) -> dict:
    """A fresh loop for one gap row. -> state (remediation.new_state + what we need)."""
    pref = str(curieosity.cfg.get("explain_style") or "")
    state = rem.new_state(topic=gap["topic"] or "", misconception=gap["description"],
                          tag=rem.first_tag(pref), misco_id=str(gap["id"]))
    query = f"{gap['topic'] or ''} {gap['description']}".strip()
    state["passages"] = retrieve.search(curieosity.store, curieosity.llm, query, k=6)
    state["said"] = []
    state["gap"] = {k: gap[k] for k in ("id", "description", "correction", "topic", "why")}
    return state


def explain(curieosity, state) -> str:
    """One explanation in the loop's current style."""
    g = state["gap"]
    tag = state["tried"][-1]
    parts = [f"WHAT THEY GOT WRONG: {g['description']}"]
    if g.get("why"):
        parts.append(f"HOW THEY GOT THERE: {g['why']}")
    if g.get("correction"):
        parts.append(f"THE CORRECT IDEA: {g['correction']}")
    if g.get("topic"):
        parts.append(f"Topic: {g['topic']}")
    if state["said"]:
        parts.append("ALREADY SAID TO THEM — do not repeat any of this:\n"
                     + "\n".join(f"- {s[:300]}" for s in state["said"][-3:]))
    material = retrieve.as_material(state["passages"]) if state["passages"] else ""
    if material:
        parts.append(f'Study material:\n"""\n{material[:7000]}\n"""')
    for attempt in range(2):
        v = curieosity.llm.json("explain", "large", [
            {"role": "system", "content": rem.explain_system(tag)},
            {"role": "user", "content": "\n".join(parts)}],
            max_tokens=1400, temperature=0.7 if attempt == 0 else 0.4)
        text = str((v or {}).get("explanation") or "").strip()
        if text:
            state["said"].append(text)
            return text
    # The JSON envelope failed twice; the teaching needn't. Ask for plain prose.
    text = curieosity.llm.text("explain", "large", [
        {"role": "system", "content": rem.explain_system(tag)
         + "\n\nReply with the explanation as PLAIN PROSE. No JSON."},
        {"role": "user", "content": "\n".join(parts)}], max_tokens=1400, temperature=0.5).strip()
    state["said"].append(text)
    return text


def check_question(curieosity, state, explanation: str):
    """One question that can only be answered from `explanation`. None if none came back usable."""
    raw = curieosity.llm.json("quiz", "large", [
        {"role": "system", "content": prompts.get("_QUIZ_GEN_SYSTEM_PROMPT") + rem.QUESTION_SYSTEM_SUFFIX},
        {"role": "user", "content": "Write 1 multiple-choice question at medium difficulty that checks "
                                    f'they can USE what was just explained.\n\nEXPLANATION:\n"""\n'
                                    f'{explanation[:4000]}\n"""'}],
        max_tokens=900, temperature=0.5)
    items = _build_quiz_items(_parse_quiz_questions(raw) if raw else [], "medium", 1)
    if not items:
        return None
    it = items[0]
    it["id"], it["topic"] = 1, state["gap"].get("topic") or ""
    opts = it["options"][:]
    random.shuffle(opts)
    it["options"], it["correct_index"] = opts, opts.index(it["answer"])
    return it


def answered(curieosity, state, item, chosen_index: int, quiz_id: int) -> dict:
    """Mark the check. Right: credit the gap. Wrong: move to the next style.
    -> {correct, closed, next_tag (None when exhausted), answer, explanation}"""
    correct = chosen_index == item["correct_index"]
    curieosity.store.add_attempt(quiz_id, item["id"], item["options"][chosen_index], correct)
    gid = state["gap"]["id"]
    out = {"correct": correct, "closed": False, "next_tag": None,
           "answer": item["answer"], "explanation": item.get("explanation", "")}
    if correct:
        out["closed"] = curieosity.store.credit_misconception(gid)
        state["status"] = "closed" if out["closed"] else "credited"
    else:
        curieosity.store.bump_misconception(gid)
        out["next_tag"] = rem.advance(state, str(curieosity.cfg.get("explain_style") or ""))
    return out


STYLE_NAME = {"analogy_based": "an analogy", "detailed_explanation": "the full mechanism",
              "simplified_explanation": "the simplest version"}
