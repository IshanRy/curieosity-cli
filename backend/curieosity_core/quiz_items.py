"""Turning a model's draft questions into quiz items the app can grade.

Moved out of backend.py unchanged (shared by the web app and the CLI).
"""
from __future__ import annotations

import re

from .jsonfix import _coerce_json


def _parse_quiz_questions(raw):
    """Tolerant parse of the model's output into its questions list: QUESTION / A–D / CORRECT /
    EXPLANATION / TESTS blocks (see fields.py), or JSON from a model that writes it anyway."""
    if isinstance(raw, str) and not raw.lstrip().startswith(("{", "[", "```json")):
        from .fields import blocks
        out = []
        for b in blocks(raw, ["QUESTION", "A", "B", "C", "D", "CORRECT", "EXPLANATION", "TESTS"], "QUESTION"):
            opts = [b.get(k, "") for k in "abcd" if b.get(k)]
            letter = str(b.get("correct") or "").strip().strip("().").upper()[:1]
            if not b.get("question") or len(opts) < 2 or letter not in "ABCD"[:len(opts)] or not letter:
                continue
            out.append({"question": b["question"], "options": opts, "correct_index": "ABCD".index(letter),
                        "explanation": b.get("explanation", ""), "description": b.get("tests", "")})
        return out
    obj = raw if isinstance(raw, dict) else _coerce_json(raw)
    if not obj:
        return []
    for key in ("questions", "items", "quiz", "mcqs", "cards", "data"):
        v = obj.get(key)
        if isinstance(v, list):
            return v
    return [obj] if obj.get("question") else []   # a lone question object


# ── The system owns the lettering, not the model ────────────────────────────
# Models label their options unprompted — "A) 273 K", "b. 273 K", "(iii) 273 K",
# "1. 273 K" — and every one of those is a bug here, because the CLIENT renders
# the letter itself. The student sees "A) A) 273 K", and worse: grading compares
# the submitted option text against the stored `answer`, so a label the critic
# rewrote off one copy and not the other makes a correct pick mark as wrong.
#
# Stripped at the door instead of asked for politely in the prompt, because a
# prompt is a request and this is a guarantee. Only leading labels go; a genuine
# answer that happens to start with a letter and a bracket is protected by the
# separator requirement (a bare "A" is not a label, "A)" followed by text is).
_OPTION_LABEL = re.compile(
    r"^\s*(?:\(\s*)?(?:[A-Za-z]|[ivxIVX]{1,4}|\d{1,2})\s*[).\]:-]\s+",
)


def _strip_option_label(text: str) -> str:
    """Drop a leading 'A)', 'b.', '(iii)', '2 -' from one option or answer."""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    stripped = _OPTION_LABEL.sub("", s, count=1).strip()
    # Never strip an option down to nothing — if the label WAS the whole option
    # the item is malformed and the validator below should see it as it is.
    return stripped or s


def _build_quiz_items(raw_questions, difficulty, n):
    """Validate raw model questions into stored quiz items (id, options, correct
    answer, explanation, ...). Drops anything malformed so a bad element never
    injects a broken question."""
    items = []
    for q in (raw_questions or []):
        if len(items) >= n:
            break
        if not isinstance(q, dict):
            continue
        question = str(q.get("question", "")).strip()
        options = q.get("options")
        if not question or not isinstance(options, list):
            continue
        options = [_strip_option_label(o) for o in options if str(o).strip()]
        options = [o for o in options if o]
        if len(options) < 2:
            continue
        # See `_build_test_items`: two options that say the same thing make a
        # question with two right answers, and no client can draw that honestly.
        if len({str(o).strip().casefold() for o in options}) != len(options):
            continue
        try:
            ci = int(q.get("correct_index"))
        except (TypeError, ValueError):
            continue
        if not (0 <= ci < len(options)):
            continue
        items.append({
            "id": len(items) + 1,
            "question_type": "mcq",
            "question": question,
            "options": options,
            "answer": options[ci],            # correct option text (used to grade)
            "correct_index": ci,
            "explanation": str(q.get("explanation", "")).strip(),
            "description": str(q.get("description", "")).strip(),
            "difficulty": difficulty,
            "answered": False,
            # The picture this question is about, when there is one. Only ever set
            # by _sole_image_tag, so it names exactly one stored snip; the client
            # fetches and decrypts it (the server cannot — see doc_image).
            **({"image_tag": str(q["image_tag"])[:200]} if q.get("image_tag") else {}),
        })
    return items
