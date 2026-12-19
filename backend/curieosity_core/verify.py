"""Second opinions, before the student sees anything that could teach them a mistake.

- Answer keys: one model writes a quiz; another answers each question cold, without
  being shown the key. A question is used only when the two agree. A wrong key both
  teaches wrong science and marks it right, so a dropped question is the safe side.
- The notes check: every "your notes are wrong here" gets an independent second
  reading, and only the ones it confirms are shown or filed as gaps.

When the second opinion can't be had (no model answered), nothing is claimed for it:
quiz questions go out marked `unchecked` (their wrong answers aren't filed as gaps),
and notes-check findings aren't shown at all.
"""
from __future__ import annotations

import re

import prompts

from .providers import NoModel

_PICK = re.compile(r"^\s*Q\s*(\d+)\s*[:.)\-]\s*([A-D]|none)\b", re.I | re.M)
_VERDICT = re.compile(r"^\s*P\s*(\d+)\s*[:.)\-]\s*(WRONG|FINE|UNSURE)\b", re.I | re.M)


def keys(curieosity, items, material: str = ""):
    """-> (kept, dropped, checked). `checked` False: no model could check them, so they are
    all kept and marked unchecked."""
    if not items:
        return [], [], True
    blocks = []
    for n, it in enumerate(items, 1):
        letters = "ABCD"[:len(it["options"])]
        blocks.append(f"Q{n}. {it['question']}\n" + "\n".join(f"{L}. {o}" for L, o in zip(letters, it["options"])))
    try:
        raw = curieosity.llm.text("key_check", "large", [
            {"role": "system", "content": prompts.get("_CLI_KEYS_CHECK")},
            {"role": "user", "content": "QUESTIONS:\n\n" + "\n\n".join(blocks)
                + (f'\n\nSTUDY MATERIAL:\n"""\n{material[:5000]}\n"""' if material else "")}],
            max_tokens=40 + 12 * len(items), temperature=0.0)
    except NoModel:
        for it in items:
            it["unchecked"] = True
        return list(items), [], False
    picks = {int(n): p.upper() for n, p in _PICK.findall(raw or "")}
    if not picks:                       # an unreadable reply checked nothing
        for it in items:
            it["unchecked"] = True
        return list(items), [], False
    kept, dropped = [], []
    for n, it in enumerate(items, 1):
        letters = "ABCD"[:len(it["options"])]
        p = picks.get(n, "NONE")
        ok = p in letters and it["options"][letters.index(p)] == it["answer"]
        (kept if ok else dropped).append(it)
    return kept, dropped, True


def notes_problems(curieosity, problems):
    """-> (confirmed, rejected, checked). Each finding's SAYS (what the notes say, and the
    first reader calls wrong) is judged again, cold."""
    if not problems:
        return [], [], True
    lines = []
    for n, p in enumerate(problems, 1):
        lines.append(f"P{n}. {p['says']}")
    try:
        raw = curieosity.llm.text("notes_confirm", "large", [
            {"role": "system", "content": prompts.get("_CLI_NOTES_CONFIRM")},
            {"role": "user", "content": "STATEMENTS FROM THE NOTES:\n" + "\n".join(lines)}],
            max_tokens=40 + 10 * len(problems), temperature=0.0)
    except NoModel:
        return [], list(problems), False
    verdicts = {int(n): v.upper() for n, v in _VERDICT.findall(raw or "")}
    if not verdicts:
        return [], list(problems), False
    confirmed = [p for n, p in enumerate(problems, 1) if verdicts.get(n) == "WRONG"]
    rejected = [p for n, p in enumerate(problems, 1) if verdicts.get(n) != "WRONG"]
    return confirmed, rejected, True
