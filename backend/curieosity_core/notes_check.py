"""Read the student's notes for mistakes: facts that are wrong, and files that disagree.

Curieosity teaches from your notes, and your notes are where your misconceptions live. The
reviewer catches a wrong passage only when an answer happens to touch it; this reads
the notebook on purpose (`curieosity check`, or "do my notes disagree?" in chat). Each wrong
idea is filed as a gap, so quizzes and `curieosity fix` work on it.
"""
from __future__ import annotations

import prompts

from . import retrieve

BATCH_CHARS = 11000        # passages per model call (fits Groq's free per-minute budget)
MAX_BATCHES = 4            # a bigger notebook is checked on its passages nearest `about`, or its first


def _all_passages(store) -> list:
    scope, sargs = store._scope("s")
    rows = store._all("SELECT c.id, c.page, c.text, s.name FROM chunks c JOIN sources s ON s.id = c.source_id "
                      "WHERE 1 = 1" + scope + " ORDER BY s.name, c.ord", sargs)
    return [{"id": r["id"], "name": r["name"], "page": r.get("page") or "", "text": r["text"]} for r in rows]


def _batches(passages):
    out, cur, n = [], [], 0
    for p in passages:
        block = f"[{p['name']}{' ' + p['page'] if p['page'] else ''}]\n{p['text']}"
        if cur and n + len(block) > BATCH_CHARS:
            out.append(cur)
            cur, n = [], 0
        cur.append(block)
        n += len(block)
    if cur:
        out.append(cur)
    return out


def check(curieosity, about: str = "") -> dict:
    """-> {problems: [...], checked: passages read, total: passages in the notebook, gaps: [...]}"""
    everything = _all_passages(curieosity.store)
    total = len(everything)
    if about.strip():
        chosen = retrieve.search(curieosity.store, curieosity.llm, about, k=24)
        chosen = [{"name": p["name"], "page": p.get("page") or "", "text": p["text"]} for p in chosen]
    else:
        chosen = everything
    batches = _batches(chosen)[:MAX_BATCHES]
    checked = sum(len(b) for b in batches)
    problems = []
    for b in batches:
        got = curieosity.llm.blocks("notes_check", "large", [
            {"role": "system", "content": prompts.get("_CLI_NOTES_CHECK")},
            {"role": "user", "content": "THE STUDENT'S NOTES:\n\n" + "\n\n".join(b)}],
            ["KIND", "WHERE", "SAYS", "RIGHT", "BELIEF", "PROBLEMS"], "KIND", max_tokens=1500, temperature=0.0)
        for p in got:
            if isinstance(p, dict) and str(p.get("says") or "").strip() and str(p.get("right") or "").strip():
                problems.append({k: str(p.get(k) or "").strip() for k in ("kind", "where", "says", "right", "belief")})
    # A second, independent reading of every flag: telling a student a correct note is
    # wrong (and filing it as a gap) teaches them a mistake. Only confirmed ones stay.
    from . import verify
    problems, rejected, confirmed_ok = verify.notes_problems(curieosity, problems)
    gaps = []
    for p in problems:
        belief = p["belief"] or (p["says"] if p["kind"] == "wrong" else "")
        if belief:
            gaps.append(curieosity.record_gap(belief, p["right"], "notes", topic=about))
    return {"problems": problems, "checked": checked, "total": total, "gaps": gaps,
            "unconfirmed": len(rejected), "confirmed": confirmed_ok}
