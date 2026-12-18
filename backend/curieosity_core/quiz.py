"""Quizzes from your notes, marked, with every wrong answer kept as a gap.

Questions are written by the large model with the web app's own
_QUIZ_GEN_SYSTEM_PROMPT, from passages retrieved for the topic, then run
through the same item builder (quiz_items._build_quiz_items) that strips
"A)" labels and drops malformed questions — so a broken draft never reaches you.

What a wrong answer does: the small model names the belief behind it (the web
app's _DIAGNOSE_SYSTEM_PROMPT) and that is recorded as a gap, or counts again
against one already on record (gaps.record). What a right answer does: a
question on an open gap that you get right counts toward closing it, once the
small model has confirmed it really is the same gap; two in a row close it.
That is the web app's rule too — a gap closes when you DEMONSTRATE it.
"""
from __future__ import annotations

import random

import prompts

from . import retrieve, verify
from .grading import _same_gap
from .quiz_items import _build_quiz_items, _parse_quiz_questions

DIFFICULTY = ("easy", "medium", "hard")


PAST = 30            # questions already asked in this notebook, shown so they aren't asked again


def _asked_before(curieosity, topic="") -> list:
    """Questions from earlier quizzes in this notebook, newest first (on this topic, if one)."""
    import json as _json
    out = []
    nid = curieosity.store.notebook_id
    for q, _at in reversed(curieosity.store.quizzes_for(nid)):
        try:
            items = _json.loads(q["items"] or "[]")
        except (TypeError, ValueError):
            continue
        for it in items if isinstance(items, list) else []:
            text = str((it or {}).get("question") or "").strip()
            if text and (not topic or _same_gap(f"{q['topic'] or ''} {text}", topic, thresh=0.1)):
                out.append(text[:140])
        if len(out) >= PAST:
            break
    return out[:PAST]


def _varied(passages, keep=3, k=8):
    """The best few passages, plus a random draw of the rest: the same topic shouldn't
    hand the model the same 8 passages (and so the same question) every time."""
    head, rest = passages[:keep], passages[keep:]
    random.shuffle(rest)
    picked = head + rest[: max(0, k - keep)]
    random.shuffle(picked)
    return picked


def generate(curieosity, topic: str, n: int = 5, difficulty: str = "medium", from_gaps: bool = False) -> dict:
    """-> {items, passages, topic}. Raises ValueError when the notes hold nothing on it.
    from_gaps: a quiz on the student's open gaps, one question per gap (curieosity quiz --gaps)."""
    if from_gaps:
        return _from_gaps(curieosity, n, difficulty)
    query = topic or "key ideas"
    if topic:
        passages = _varied(retrieve.search(curieosity.store, curieosity.llm, query, k=16))
    else:                      # the whole notebook: a different spread of it each time
        from .notes_check import _all_passages
        everything = _all_passages(curieosity.store)
        passages = [dict(p, why="random draw", score=0.0)
                    for p in random.sample(everything, min(8, len(everything)))]
    if not passages:
        raise ValueError("Nothing in your notes matches that topic. Add some with `curieosity add`.")
    # Meaning-search always returns its nearest passages, however far away they
    # are, so on its own it would quiz you on whatever is closest to a topic your
    # notes never mention. A named topic must appear in the notes by name at
    # least once. (Strict: a topic your notes only cover under another word is
    # refused — name it as they do.)
    if topic and not any("keywords" in str(p.get("why")) for p in passages):
        raise ValueError(f"Your notes don't mention {topic!r}. Add notes on it with `curieosity add`, "
                         "or use the word your notes use for it.")
    material = retrieve.as_material(passages)
    focus = ""
    gaps = [g for g in curieosity.store.open_misconceptions(limit=20)
            if _same_gap(g["description"] + " " + g["topic"], topic)] if topic else []
    if gaps:
        focus = ("\n\nAIM SOME QUESTIONS AT THESE GAPS the student has shown (without naming them):\n"
                 + "\n".join(f"- {g['description']}" for g in gaps[:4]))
    before = _asked_before(curieosity, topic)
    if before:
        focus += ("\n\nALREADY ASKED in earlier quizzes. Write DIFFERENT questions: a different idea, "
                  "situation, numbers or angle, not these reworded:\n" + "\n".join(f"- {q}" for q in before))
    items: list = []
    dropped, unchecked = 0, False
    for _ in range(3):                         # top up if too few usable ones (or too few survive the check)
        want = n - len(items)
        if want <= 0:
            break
        raw = curieosity.llm.text("quiz", "large", [
            {"role": "system", "content": prompts.get("_QUIZ_GEN_SYSTEM_PROMPT")},
            {"role": "user", "content":
                f"Write {want} multiple-choice questions at {difficulty} difficulty on: {query}."
                + (f"\nDo not repeat these: {'; '.join(i['question'][:80] for i in items)}" if items else "")
                + focus + f'\n\nMATERIAL:\n"""\n{material[:12000]}\n"""'}],
            max_tokens=700 + 350 * want, temperature=0.6)
        fresh = _build_quiz_items(_parse_quiz_questions(raw) if raw else [], difficulty, want)
        seen = {i["question"].casefold() for i in items}
        fresh = [q for q in fresh if q["question"].casefold() not in seen]
        # A second model answers each one cold; a question whose key it doesn't agree with
        # is never shown (it would teach the wrong answer and mark it right).
        fresh, bad, ok = verify.keys(curieosity, fresh, material)
        dropped += len(bad)
        unchecked = unchecked or not ok
        items += fresh
    for i, it in enumerate(items):
        it["id"] = i + 1
        it["topic"] = topic or it.get("description", "")   # what the study plan counts it under
        # The model nearly always puts the right answer first or second; shuffle.
        opts = it["options"][:]
        random.shuffle(opts)
        it["options"], it["correct_index"] = opts, opts.index(it["answer"])
    return {"items": items[:n], "passages": passages, "topic": query, "dropped": dropped, "unchecked": unchecked}


def _from_gaps(curieosity, n, difficulty) -> dict:
    """One question per gap: today's due check-ups first, then open gaps, most urgent first. The CORRECTION on record is the right
    answer, even where a passage disagrees (a gap can come from a mistake in the notes)."""
    from .store import Store
    nid = curieosity.store.notebook_id
    from . import gaps as gapmod
    gapmod.rediagnose(curieosity)
    # Due check-ups first (today's allowance of them), then open gaps, most urgent first.
    checks = curieosity.store.due_checkups()
    rest = sorted((g for g in curieosity.store.open_misconceptions(limit=200)
                   if g["id"] not in {x["id"] for x in checks} and not g["pending"]
                   and not g["description"].startswith("Picked “")),
                  key=lambda g: (Store.urgency(g)[0], g["notebook_id"] != nid, Store.urgency(g)[1:]))
    gaps = (list(checks) + rest)[:n]
    if not gaps:
        raise ValueError("You have no open gaps yet. They're added when you get something wrong; "
                         "try a normal quiz first.")
    passages, seen = [], set()
    for g in gaps:
        for p in retrieve.search(curieosity.store, curieosity.llm, f"{g['correction'] or ''} {g['description']}", k=2):
            if p["id"] not in seen:
                seen.add(p["id"])
                passages.append(p)
    listing = "\n".join(f"G{i + 1}. wrong idea: {g['description']}\n    right idea: "
                         f"{g['correction'] or '(work it out from standard knowledge)'}" for i, g in enumerate(gaps))
    raw = curieosity.llm.text("quiz", "large", [
        {"role": "system", "content": prompts.get("_QUIZ_GEN_SYSTEM_PROMPT")},
        {"role": "user", "content":
            f"Write {len(gaps)} multiple-choice questions at {difficulty} difficulty, ONE PER GAP below, in "
            "order. Each question tests whether the student still holds that wrong idea: the right idea is "
            "the correct answer, the wrong idea is one of the distractors (worded naturally, never labelled). "
            "The RIGHT IDEA is authoritative: if the material disagrees with it, the material is the "
            "student's own mistaken notes, so don't follow it. Put each question's tag on its TESTS line: its "
            "gap's label, G1, G2…\n\nGAPS:\n" + listing
            + (f'\n\nMATERIAL (background only):\n"""\n{retrieve.as_material(passages)[:8000]}\n"""'
               if passages else "")}],
        max_tokens=700 + 350 * len(gaps), temperature=0.5)
    items = _build_quiz_items(_parse_quiz_questions(raw) if raw else [], difficulty, len(gaps))
    for i, it in enumerate(items):
        it["_order"] = i
    items, bad, ok = verify.keys(curieosity, items, retrieve.as_material(passages)[:5000] if passages else "")
    for it in items:
        i = it.pop("_order")
        tag = str(it.get("description") or "").strip().upper().lstrip("G")
        g = gaps[int(tag) - 1] if tag.isdigit() and 0 < int(tag) <= len(gaps) else gaps[min(i, len(gaps) - 1)]
        it["id"], it["gap_id"] = i + 1, g["id"]
        it["topic"] = g["topic"] or g["description"][:60]
        opts = it["options"][:]
        random.shuffle(opts)
        it["options"], it["correct_index"] = opts, opts.index(it["answer"])
    for k, it in enumerate(items):
        it["id"] = k + 1
    return {"items": items, "passages": passages, "topic": "your gaps", "dropped": len(bad), "unchecked": not ok}


def mark(curieosity, quiz_id: int, item: dict, chosen_index: int) -> dict:
    """Mark one answer and update the gaps. -> {correct, answer, explanation, gap, why, closed}"""
    from . import gaps
    chosen = item["options"][chosen_index]
    correct = chosen_index == item["correct_index"]
    curieosity.store.add_attempt(quiz_id, item["id"], chosen, correct)
    out = {"correct": correct, "answer": item["answer"], "explanation": item.get("explanation", ""),
           "gap": None, "why": "", "closed": []}
    # What a right answer shows: the question AND its right answer (the question alone
    # can't say which wrong idea it rules out).
    about = (f"Topic: {item.get('topic') or item.get('description', '')}\nQuestion: {item['question']}\n"
             f"Correct answer (the student chose it): {item['answer']}")
    if item.get("gap_id"):                     # a question written for one gap: credit or count THAT gap
        g = curieosity.store.misconception(item["gap_id"])
        if correct:
            out["closed"] = [g["description"]] if g and curieosity.store.credit_misconception(g["id"]) else []
        elif g:
            curieosity.store.bump_misconception(g["id"])
            out["gap"] = {"id": g["id"], "description": g["description"], "new": False, "reopened": False}
            out["why"] = f"That's the idea on record as a gap: the right one is {g['correction']}" \
                if g["correction"] else ""
        return out
    if correct:
        out["closed"] = gaps.credit_matching(curieosity, about)
    elif item.get("unchecked"):
        # Its answer key couldn't be double-checked: say what the key says, but don't file
        # a gap on its word (it may be the key that's wrong, not the student).
        out["why"] = ""
    else:
        d = gaps.diagnose(curieosity, item, chosen)
        out["why"] = d["why"]
        if d.get("failed"):
            # No model could name the belief: keep the mistake to name later, rather than
            # filing a label that gaps, next and fix can do nothing with.
            gid = curieosity.store.add_pending_misconception(
                d["gap"], {"item": item, "chosen": chosen}, topic=item.get("topic") or "")
            out["gap"] = {"id": gid, "description": d["gap"], "new": True, "reopened": False, "pending": True}
            return out
        out["gap"] = curieosity.record_gap(
            d["gap"], item.get("explanation") or f"The answer is {item['answer']}.",
            origin="quiz", topic=item.get("topic") or item.get("description", ""), why=d["why"])
    return out
