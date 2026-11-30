"""Curieosity — the re-teaching loop.

The design this implements is the one sketched in memory_system/exam_mode.py:

    CREATE PRIORITY LIST AND START EXPLANATION (MUST BE TAGGED)
    CREATE QUIZ / FLASHCARDS ON WEAKEST AREA AFTER EXPLANATION
    IF OLD MISCONCEPTION REPEAT THEN CHANGE EXPLANATION TYPE

Concretely, one cycle is:

    1. DIAGNOSE  — what actually went wrong in that question? Taken from the
                   stored misconception when we have one; when we genuinely
                   don't know, ASK the student rather than guessing.
    2. EXPLAIN   — ONE explanation, in ONE tagged style.
    3. CHECK     — immediately ask a question on the same idea. Understanding is
                   demonstrated, not declared.
    4. If the check fails, or the student says they're lost: SWITCH STYLE and go
       back to 2. Never re-run a style that has already failed for this idea.

The three styles are the ones the schema already commits to
(explanation_preference: visual | analogy | technical) and that exam_mode.py
tags with:

    analogy_based          — the mental model is wrong; map it onto something familiar
    detailed_explanation   — mechanism/rigour is missing; give the full walkthrough
    simplified_explanation — they're overwhelmed; strip it back to the core

State (which styles have been tried, how many cycles, what we're fixing) is
persisted by backend.py as a `remediation` record in the generated-material
cache, so a loop survives a page reload and a serverless cold start.
"""
from __future__ import annotations

from typing import Any, Optional

import os
import prompts                 # the system prompts, read from prompts.md

# The house style, shared with backend.py — see the note there. Everything in
# this module writes prose a student reads on a screen, so all of it takes
# both blocks: the symbols to write maths in (there is no formula renderer in
# the app, so LaTeX arrives as backslashes) and the sentence and paragraph
# lengths that keep a re-teaching from being skimmed and abandoned.
_PROSE_STYLE = ("\n\n" + prompts.get("_NOTATION") + "\n\n" + prompts.get("_READABILITY")
                + "\n\n" + prompts.get("_NOTES_ONLY_RULE" if os.environ.get("NOTES_ONLY", "0") == "1"
                                         else "_TEACH_ANYWAY")
                + "\n\n" + prompts.get("_UNTRUSTED_SOURCE"))

TAGS = ("analogy_based", "detailed_explanation", "simplified_explanation")

# The student's stored explanation_preference maps onto the tags — a preference
# only decides where the loop STARTS, never where it's allowed to go.
PREFERENCE_TO_TAG = {
    "analogy": "analogy_based",
    "visual": "analogy_based",          # nearest tag until diagrams are a style
    "technical": "detailed_explanation",
    "detailed": "detailed_explanation",
    "simple": "simplified_explanation",
    "simplified": "simplified_explanation",
}

TAG_LABEL = {
    "analogy_based": "a different angle — an analogy",
    "detailed_explanation": "the full mechanism, step by step",
    "simplified_explanation": "the simplest version of the idea",
}

MAX_CYCLES = len(TAGS)          # three styles, then a human-shaped escape hatch


def first_tag(preference: str = "", signals: Optional[dict] = None) -> str:
    """Where the loop starts.

    A stored preference wins. Failing that we read the failure itself: someone
    who answered fast and confidently has a broken mental model (analogy), while
    someone who hesitated and edited repeatedly is tangled up and needs it
    simplified. Only when neither says anything do we default to the full
    explanation.
    """
    tag = PREFERENCE_TO_TAG.get(str(preference or "").strip().lower())
    if tag:
        return tag
    s = signals or {}
    try:
        secs = float(s.get("time_to_first_input") or 0)
        edits = int(s.get("edits") or 0)
    except (TypeError, ValueError):
        secs, edits = 0.0, 0
    if secs and secs < 6 and edits <= 1:
        return "analogy_based"          # answered on instinct — the instinct is wrong
    if edits >= 4 or secs > 45:
        return "simplified_explanation"  # thrashed — too much going on
    return "detailed_explanation"


def next_tag(tried: Any, preference: str = "") -> Optional[str]:
    """The next style to try, or None once all three have failed."""
    used = {t for t in (tried or []) if t in TAGS}
    if len(used) >= len(TAGS):
        return None
    start = PREFERENCE_TO_TAG.get(str(preference or "").strip().lower())
    order = ([start] if start else []) + [t for t in TAGS if t != start]
    return next((t for t in order if t not in used), None)


# ── Prompts ─────────────────────────────────────────────────────────────────
# Deliberately close to exam_mode.py's wording: same rules, tightened for tokens.
# EACH OF THESE CHOOSES AN APPROACH. NONE OF THEM CHOOSES A LENGTH OR A SHAPE.
#
# They used to do both, and it showed: "Precision over brevity" produced a dense
# 160-word block, "strip it to the smallest correct core, short sentences"
# produced a two-line gist, and the analogy landed somewhere in between. Three
# styles meant three differently-shaped answers, so the same student asking the
# same kind of question twice got replies that did not look like they came from
# the same tutor — and the one that arrived as a wall was the one they stopped
# reading, which is the failure the whole re-teaching loop exists to prevent.
#
# The shape is set once, for all three, in EXPLAIN_SYSTEM and the READABILITY
# block appended to it. What a style may change is what it REACHES FOR: a
# comparison, a mechanism, or the core. Nothing here says how long to be, and
# nothing here says how to lay it out.
_STYLE_RULES = {
    "analogy_based": "Build the explanation on ONE named, everyday comparison (\"think of it like a "
                     "running tally at a till\"), carry every step of the idea across it explicitly, "
                     "then say plainly where the comparison stops holding. The comparison must "
                     "actually appear — a reply in this style with no comparison in it has failed.",
    "detailed_explanation": "Reach for the mechanism: the steps in the order they actually happen, "
                            "each term defined as it appears, and the causal link between one step "
                            "and the next made explicit.",
    "simplified_explanation": "Reach for the core: the one idea everything else here hangs off, "
                              "with every optional detail cut and any jargon you keep defined in "
                              "the same breath.",
}

REASON_SYSTEM = prompts.get("REASON_SYSTEM") + _PROSE_STYLE

EXPLAIN_SYSTEM = prompts.get("EXPLAIN_SYSTEM")

DIAGNOSE_SYSTEM = prompts.get("DIAGNOSE_SYSTEM") + _PROSE_STYLE

# What each cause changes about the teaching. The diagnosis is worthless if the
# explanation that follows it is the same explanation either way — this is the
# line that actually makes it different.
CAUSE_INSTRUCTION = {
    "guessed": "They did not really attempt this — they picked something. Do NOT re-explain the whole "
               "topic. Give them the one thing to LOOK FOR in a question like this so they have "
               "somewhere to start next time instead of guessing.",
    "wrong_rule": "They applied a rule confidently — it was just the wrong one. Name the rule they "
                  "reached for, say exactly when it DOES apply, and show the signal in the question "
                  "that tells them to use the other one instead.",
    "misread": "They understand more than the answer suggests — they answered a different question "
               "from the one asked. Show what the question was actually asking for and the words in "
               "it that say so. Teach the reading, not the topic.",
    "partial": "They had the right idea and stopped short. Start by telling them the part they got "
               "RIGHT, then teach only the missing step. Do not re-teach what they already had.",
    "overwhelmed": "They know the pieces and cannot assemble them. Cut everything optional. One idea, "
                   "in order, shortest correct version, no second thread.",
    "missing_knowledge": "This was never learned. Build it from the ground up, defining each term as "
                         "it appears.",
}


# The same six causes, said TO the student instead of to the lesson writer.
# CAUSE_INSTRUCTION above is an instruction ("do NOT re-explain the whole topic")
# and would read as nonsense to a learner; this is the readable half, used to
# build the description they expand and read before being re-taught.
CAUSE_TO_STUDENT = {
    "guessed": "This looks like a guess rather than a worked-out answer.",
    "wrong_rule": "You applied a rule confidently here — it was just the wrong rule for this question.",
    "misread": "You answered a different question from the one that was asked.",
    "partial": "You had the right idea and stopped a step short.",
    "overwhelmed": "You knew the pieces here but couldn't assemble them into one answer.",
    "missing_knowledge": "This idea hasn't been built yet, so there was nothing to reach for.",
}


def detail_from_why(why=None, misconception=""):
    """The student-facing account of how they got to their answer.

    Built from the diagnosis the tutor already produced (`cause`, `what_to_fix`),
    so the single-question path can show the same readable description the batched
    quiz path does without a second model call.

    THE BEHAVIOUR IS DELIBERATELY NOT IN IT. `behaviour` reads "waited 33s before
    answering; changed the answer 141 times" — measured, true, and useless to the
    person reading it: it describes their mouse, not their misunderstanding, and
    a student told they "seemed confused throughout" has been given nothing to go
    and fix. It stays where it belongs, as evidence for the diagnosis call that
    decides WHICH content mistake this was. What comes back here is the mistake
    itself and the one thing to put right.
    """
    w = why or {}
    bits = []
    if misconception:
        m = misconception.strip()
        bits.append(m if m.endswith(".") else m + ".")
    if w.get("cause") and CAUSE_TO_STUDENT.get(w["cause"]):
        bits.append(CAUSE_TO_STUDENT[w["cause"]])
    if w.get("what_to_fix"):
        fix = w["what_to_fix"].strip()
        bits.append("The part to put right: " + (fix if fix.endswith(".") else fix + "."))
    return " ".join(bits)[:900]


def behaviour_note(signals=None):
    """Plain-English reading of the interaction telemetry, for the diagnosis call.

    `edits` and `time_to_first_input` are already collected on every answer and
    were only ever used to pick a starting STYLE. They also say a great deal about
    what kind of failure this was, which is a different and more useful question —
    so they are described here in words the model can actually reason about.
    """
    s = signals or {}
    try:
        secs = float(s.get("time_to_first_input") or 0)
    except (TypeError, ValueError):
        secs = 0.0
    try:
        edits = int(s.get("edits") or 0)
    except (TypeError, ValueError):
        edits = 0
    if not secs and not edits:
        return ""
    bits = []
    if secs:
        bits.append(f"waited {secs:.0f}s before answering"
                    + (" (instant — no working out)" if secs < 6 else
                       " (a long pause — they were stuck, not careless)" if secs > 45 else ""))
    if edits:
        bits.append(f"changed the answer {edits} time{'s' if edits != 1 else ''}"
                    + (" (rewrote it repeatedly — unsure throughout)" if edits >= 4 else
                       " (committed to it first time)" if edits <= 1 else ""))
    return "How they answered: " + "; ".join(bits) + "."


# The style blocks too: this prompt does not only JUDGE an explanation, it
# rewrites the ones it rejects — and that rewrite goes to the student in place
# of the original. Without them, a rejected explanation came back in a
# different shape and different notation from every explanation around it,
# which is the inconsistency the shared blocks exist to remove.
SCRUTINY_SYSTEM = prompts.get("SCRUTINY_SYSTEM") + _PROSE_STYLE

# A SUFFIX, and it owns the newline that joins it — see the note on
# _DIAGRAM_ADDENDUM in backend.py. A fenced block cannot carry a leading blank
# line, so the join is written where the joining happens.
QUESTION_SYSTEM_SUFFIX = "\n" + prompts.get("QUESTION_SYSTEM_SUFFIX")


WALKTHROUGH_SYSTEM = prompts.get("WALKTHROUGH_SYSTEM") + _PROSE_STYLE


def explain_system(tag: str) -> str:
    return (EXPLAIN_SYSTEM.format(
        style_rule=_STYLE_RULES.get(tag, _STYLE_RULES["detailed_explanation"]))
        + _PROSE_STYLE)


def switch_note(tag: str) -> str:
    """The one line that introduces a retry, so the switch is legible to the
    student rather than feeling like the tutor is repeating itself."""
    # No preamble: announcing the style ("Let me try a different angle — an
    # analogy") added a line of nothing and promised things the teaching then
    # had to live up to. The teaching itself is the switch.
    return ""


def exhausted_message(topic: str = "") -> str:
    """After all three styles: stop cycling and hand back control. Pretending a
    fourth rephrasing will land is worse than admitting the loop is done."""
    what = f" on {topic}" if topic else ""
    return ("We've come at this three different ways and it still isn't landing, which usually means "
            f"the gap is a step earlier{what}. Tell me the part that feels shakiest — even roughly — "
            "and we'll start from there instead.")


def new_state(*, topic: str = "", misconception: str = "", tag: str = "",
              misco_id: str = "") -> dict:
    return {"topic": topic, "misconception": misconception, "misco_id": misco_id,
            "tried": [tag] if tag else [], "cycles": 1 if tag else 0,
            "status": "explaining"}


def advance(state: dict, preference: str = "") -> Optional[str]:
    """Move a loop to its next style, mutating `state`. None when exhausted."""
    tag = next_tag(state.get("tried"), preference)
    if tag is None:
        state["status"] = "exhausted"
        return None
    state.setdefault("tried", []).append(tag)
    state["cycles"] = int(state.get("cycles") or 0) + 1
    state["status"] = "explaining"
    return tag
