"""Re-teaching one gap until it lands: the web app's remediation loop, in the terminal.

Built on backend/remediation.py (imported unchanged), which owns the rules:

    1. EXPLAIN  one explanation in ONE style — an analogy, the full mechanism, or the
                simplest version — written by the large model with the web app's
                EXPLAIN_SYSTEM, grounded in passages from your notebook
    1b. REVIEW  the explanation goes through the same reviewer as a chat answer; if it
                finds anything WRONG, the explanation is rewritten with the problems named
                (up to twice). A re-teaching that adds a misconception is worse than none.
    2. CHECK    straight away, one multiple-choice question that can only be answered
                with what was just explained (QUESTION_SYSTEM_SUFFIX), and that must be
                right by the notes too
    2b. VERIFY  a second model answers the question from the notes alone; if it doesn't
                pick the same answer, the question is rewritten once, then dropped. An
                answer key that agrees with a wrong explanation can't credit a gap.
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
    state["material"] = material
    text = _write(curieosity, tag, parts)
    for _ in range(2):                                   # 1b. reviewed, like a chat answer
        problems = _problems(curieosity, state, text)
        if not problems:
            break
        state.setdefault("review_fixes", []).append(problems)
        text = _write(curieosity, tag, parts + [
            "A CHECKER FOUND THESE PROBLEMS IN YOUR LAST DRAFT. Your new explanation must not "
            "contain them; where it says something is wrong, say what is right instead:\n" + problems])
    else:
        state["unchecked"] = bool(_problems(curieosity, state, text))
    state["said"].append(text)
    return text


def _plain(system: str) -> str:
    """The shared explain prompt (remediation.py, also the web app's) asks for JSON; here its
    output line is swapped for plain text, so there is no envelope to break."""
    import re as _re
    system = _re.sub(r"Output ONLY this JSON:.*$", "", system, flags=_re.S | _re.M).rstrip()
    return system + ("\n\nSend back ONLY the explanation itself, as plain text, exactly as the student "
                     "should read it: no JSON, no label, no quotes around it.")


def _write(curieosity, tag, parts) -> str:
    from .jsonfix import _coerce_json
    for attempt in range(2):
        text = curieosity.llm.text("explain", "large", [
            {"role": "system", "content": _plain(rem.explain_system(tag))},
            {"role": "user", "content": "\n".join(parts)}],
            max_tokens=1400, temperature=0.7 if attempt == 0 else 0.4).strip()
        if text.startswith("{"):                       # JSON anyway (an old habit)
            text = str((_coerce_json(text) or {}).get("explanation") or "").strip()
        if text:
            return text
    return ""


def _problems(curieosity, state, text) -> str:
    """What the reviewer says is wrong with an explanation ("" = nothing, or no verdict)."""
    g = state["gap"]
    ask = (f"Re-teach the idea behind this mistake: {g['description']}"
           + (f"\nThe correct idea: {g['correction']}" if g.get("correction") else ""))
    try:
        rv = curieosity._review(ask, text, state.get("material") or "(no notes on this topic: judge it by "
                                "established subject knowledge)", bool(curieosity.cfg.get("notes_only")), {})
    except Exception:  # noqa: BLE001 — no reviewer: say nothing, the key check still guards credit
        return ""
    if not rv or rv.get("supported") is not False:
        return ""
    return "\n".join(rv.get("fixes") or [])


def check_question(curieosity, state, explanation: str):
    """One question that can only be answered from `explanation`. None if none came back usable."""
    material = state.get("material") or ""
    for attempt in range(2):
        raw = curieosity.llm.text("quiz", "large", [
            {"role": "system", "content": prompts.get("_QUIZ_GEN_SYSTEM_PROMPT") + rem.QUESTION_SYSTEM_SUFFIX},
            {"role": "user", "content": "Write 1 multiple-choice question at medium difficulty that checks "
                                        "they can USE what was just explained. Its right answer must also be "
                                        "right by the study material and established subject knowledge, not "
                                        "only by the explanation."
                                        f'\n\nEXPLANATION:\n"""\n{explanation[:4000]}\n"""'
                                        + (f'\n\nSTUDY MATERIAL:\n"""\n{material[:5000]}\n"""' if material else "")}],
            max_tokens=900, temperature=0.5 if attempt == 0 else 0.3)
        items = _build_quiz_items(_parse_quiz_questions(raw) if raw else [], "medium", 1)
        if items and _key_holds(curieosity, items[0], material):
            break
        items = []
    if not items:
        return None
    it = items[0]
    it["id"], it["topic"] = 1, state["gap"].get("topic") or ""
    opts = it["options"][:]
    random.shuffle(opts)
    it["options"], it["correct_index"] = opts, opts.index(it["answer"])
    return it


def _key_holds(curieosity, item, material) -> bool:
    """Does a second model, reading only the notes (not the explanation), pick the same right
    answer? False when it picks another, or can't say: then the question can't credit a gap."""
    letters = "ABCD"[:len(item["options"])]
    listing = "\n".join(f"{L}. {o}" for L, o in zip(letters, item["options"]))
    try:
        v = curieosity.llm.fields("key_check", "small", [
            {"role": "system", "content": prompts.get("_CLI_KEY_CHECK")},
            {"role": "user", "content": f"QUESTION:\n{item['question']}\n\nOPTIONS:\n{listing}"
                                        + (f'\n\nSTUDY MATERIAL:\n"""\n{material[:6000]}\n"""' if material else "")}],
            ["ANSWER"], max_tokens=200, temperature=0.0)
    except Exception:  # noqa: BLE001 — nothing to check it with: don't trust it
        return False
    pick = str((v or {}).get("answer") or "").strip().upper()[:1]
    return bool(pick) and pick in letters and item["options"][letters.index(pick)] == item["answer"]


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
