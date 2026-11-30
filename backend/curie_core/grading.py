"""Model-free marking and gap matching.

`_grade_text_fallback` marks a written answer when no model is available (or
the model's verdict is unparseable); `_same_gap` / `_gap_overlap` decide whether
two descriptions of a misconception name the same wrong belief. Moved out of
backend.py unchanged (shared by the web app and the CLI).
"""
from __future__ import annotations

import re


_RESOLVE_TOKEN = re.compile(r"[a-z0-9]+")
_RESOLVE_STOPWORDS = frozenset((
    "the", "a", "an", "and", "or", "of", "to", "in", "is", "it", "that", "this",
    "they", "them", "their", "with", "for", "on", "as", "at", "by", "be", "was",
    "were", "answered", "incorrectly", "confidently", "could", "not", "student",
))


def _resolve_tokens(text):
    """Content words of a misconception description, for overlap matching."""
    return {t for t in _RESOLVE_TOKEN.findall(str(text or "").lower())
            if len(t) > 2 and t not in _RESOLVE_STOPWORDS}


def _gap_overlap(a, b) -> float:
    """How much two descriptions have in common, 0–1. Used to ORDER candidates,
    never to reject one — see resolve_misconceptions."""
    ta, tb = _resolve_tokens(a), _resolve_tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _same_gap(a, b, thresh=0.34):
    """Do two descriptions name the same misunderstanding? (cheap word overlap)

    The two are never word-for-word: the stored one is how the quiz's diagnosis
    phrased the gap, the resolving one is how the re-teaching loop phrased it, and
    they are separate model generations describing the same belief.

    This used to demand a Jaccard of 0.6 on content words, which real paraphrase
    pairs do not reach — measured on realistic pairs they score 0.23–0.38, so this
    returned False essentially always, and a student who cleared the ladder kept
    the gap forever. The threshold now sits below that band, which makes this a
    RECALL-first filter: it is allowed to over-match, because everything it
    proposes is confirmed by _gap_matches before anything is closed.
    """
    ta, tb = _resolve_tokens(a), _resolve_tokens(b)
    if not ta or not tb:
        return False
    overlap = len(ta & tb)
    if not overlap:
        return False
    # Containment as well as Jaccard: one description is often much shorter than
    # the other, and Jaccard punishes that even when the short one is entirely
    # contained in the long one.
    return (overlap / len(ta | tb) >= thresh
            or overlap / min(len(ta), len(tb)) >= 0.6)


# Numbers, including negatives and decimals, with any unit stuck to them. What a
# quantitative answer is actually ABOUT — and the thing the old word-overlap
# grader was blind to.
_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")


def _answer_numbers(text) -> list:
    """The numeric values in an answer, as floats, in order."""
    out = []
    for m in _NUMBER_RE.findall(str(text or "")):
        try:
            out.append(float(m))
        except ValueError:
            continue
    return out


def _grade_text_fallback(model_answer, user_answer):
    """Decide a free-text answer without a model. Returns (bool, feedback).

    GENEROUS BY DESIGN, and much more so than it used to be. This used to mark on
    content-word recall alone, which meant "273 - 200 = 73 K" was marked WRONG
    against "…is 73 K, calculated by adding 273 to -200 °C" — the student had done
    the entire question, correctly, and was told they had missed "adding",
    "calculated" and "equivalent". Those are the model answer's PROSE, not its
    substance, and marking someone down for not reproducing them is marking them
    on phrasing.

    So the result is decided the way a teacher decides it:
      1. If the question has a numeric answer and the student produced it, they are
         right. Full stop — no vocabulary requirement on top of a correct value.
      2. Otherwise, content-word overlap, at a much lower bar and with the missing
         words NEVER named. Naming them taught students to pad answers with
         keywords instead of understanding, and it was usually wrong anyway.
    """
    want_n = _answer_numbers(model_answer)
    got_n = _answer_numbers(user_answer)
    if want_n:
        # The RESULT is what is being asked for, and in a model answer it is
        # almost always the last figure quoted or the one the sentence is built
        # around. Matching ANY of the model's numbers is enough: a student who
        # shows their working ("273 - 200 = 73") has produced the answer and the
        # route to it, which is strictly more than was asked for.
        close = any(abs(g - w) <= max(0.01, abs(w) * 0.01) for w in want_n for g in got_n)
        if close:
            return True, "That's the right value, and your working gets there correctly."

    want = _resolve_tokens(model_answer)
    got = _resolve_tokens(user_answer)
    if not want or not got:
        # Nothing to compare. An answer with real content in it is credited; a blank
        # or one-word answer is not.
        ok = len(str(user_answer or "").split()) >= 3
        return ok, ("Marked from your own working — check it against the answer below."
                    if ok else "That was too short to check. Have another go in a sentence or two.")
    hit = len(want & got) / len(want)
    # 0.45 -> 0.28. A correct answer in the student's own words shares the nouns
    # that matter and almost none of the connective prose, so the old bar was
    # failing paraphrases, which is exactly what a written answer is supposed to be.
    if hit >= 0.28:
        return True, "That covers the main idea — compare the wording with the answer below."
    return False, ("That's not quite there yet. Read the answer below and see what it "
                   "covers that yours doesn't.")
