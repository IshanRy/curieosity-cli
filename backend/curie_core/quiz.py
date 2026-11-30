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

from . import retrieve
from .grading import _same_gap
from .quiz_items import _build_quiz_items, _parse_quiz_questions

DIFFICULTY = ("easy", "medium", "hard")


def generate(curie, topic: str, n: int = 5, difficulty: str = "medium") -> dict:
    """-> {items, passages, topic}. Raises ValueError when the notes hold nothing on it."""
    query = topic or "key ideas"
    passages = retrieve.search(curie.store, curie.llm, query, k=8)
    if not passages:
        raise ValueError("Nothing in your notes matches that topic. Add some with `curie add`.")
    # Meaning-search always returns its nearest passages, however far away they
    # are, so on its own it would quiz you on whatever is closest to a topic your
    # notes never mention. A named topic must appear in the notes by name at
    # least once. (Strict: a topic your notes only cover under another word is
    # refused — name it as they do.)
    if topic and not any("keywords" in p["why"] for p in passages):
        raise ValueError(f"Your notes don't mention {topic!r}. Add notes on it with `curie add`, "
                         "or use the word your notes use for it.")
    material = retrieve.as_material(passages)
    focus = ""
    gaps = [g for g in curie.store.open_misconceptions(limit=20)
            if _same_gap(g["description"] + " " + g["topic"], topic)] if topic else []
    if gaps:
        focus = ("\n\nAIM SOME QUESTIONS AT THESE GAPS the student has shown (without naming them):\n"
                 + "\n".join(f"- {g['description']}" for g in gaps[:4]))
    items: list = []
    for _ in range(3):                         # top up if the model returns too few usable ones
        want = n - len(items)
        if want <= 0:
            break
        raw = curie.llm.json("quiz", "large", [
            {"role": "system", "content": prompts.get("_QUIZ_GEN_SYSTEM_PROMPT")},
            {"role": "user", "content":
                f"Write {want} multiple-choice questions at {difficulty} difficulty on: {query}."
                + (f"\nDo not repeat these: {'; '.join(i['question'][:80] for i in items)}" if items else "")
                + focus + f'\n\nMATERIAL:\n"""\n{material[:12000]}\n"""'}],
            max_tokens=700 + 350 * want, temperature=0.6)
        fresh = _build_quiz_items(_parse_quiz_questions(raw) if raw else [], difficulty, want)
        seen = {i["question"].casefold() for i in items}
        items += [q for q in fresh if q["question"].casefold() not in seen]
    for i, it in enumerate(items):
        it["id"] = i + 1
        it["topic"] = topic or it.get("description", "")   # what the study plan counts it under
        # The model nearly always puts the right answer first or second; shuffle.
        opts = it["options"][:]
        random.shuffle(opts)
        it["options"], it["correct_index"] = opts, opts.index(it["answer"])
    return {"items": items[:n], "passages": passages, "topic": query}


def mark(curie, quiz_id: int, item: dict, chosen_index: int) -> dict:
    """Mark one answer and update the gaps. -> {correct, answer, explanation, gap, why, closed}"""
    from . import gaps
    chosen = item["options"][chosen_index]
    correct = chosen_index == item["correct_index"]
    curie.store.add_attempt(quiz_id, item["id"], chosen, correct)
    out = {"correct": correct, "answer": item["answer"], "explanation": item.get("explanation", ""),
           "gap": None, "why": "", "closed": []}
    about = f"{item.get('topic') or item.get('description', '')} {item['question']}"
    if correct:
        out["closed"] = gaps.credit_matching(curie, about)
    else:
        d = gaps.diagnose(curie, item, chosen)
        out["why"] = d["why"]
        out["gap"] = curie.record_gap(
            d["gap"], item.get("explanation") or f"The answer is {item['answer']}.",
            origin="quiz", topic=item.get("topic") or item.get("description", ""), why=d["why"])
    return out
