"""Gaps (misconceptions): recording them well, closing them carefully, and the day's review.

Ported from the web app's /api/misconceptions/* and /api/overnight, minus the accounts.

RECORDING (record)
  A new gap is checked against every gap already on file, open OR resolved, by
  any one of three tests:
    · meaning   cosine >= 0.75 between their embeddings (the local embedder), the
                web app's _MISCON_DEDUP_THRESH
    · words     grading._same_gap, the word-overlap test
    · topic     same topic and >= 0.2 word overlap — inside one topic, two gaps that
                share content words are the same gap written down twice
  A match is counted again instead of filed again. A match that had been RESOLVED
  is re-opened: the gap coming back is the most important thing this table records.

CLOSING (credit_matching)
  A right answer counts toward closing a gap only once something has read both
  sentences. Word overlap proposes candidates (it over-matches on purpose); the
  small model confirms with the web app's _GAP_MATCH_PROMPT. With no model it
  falls back to the strict end of the overlap. Two confirmed right answers close it.

NAMING (diagnose)
  A wrong quiz answer used to be filed as "Picked X for: <question>" — a label,
  not a belief, which is the bug the web app fixed with _DIAGNOSE_SYSTEM_PROMPT.
  Now the small model names the faulty belief and how it led to that answer.

PICKING THE ONES THAT MATTER NOW (relevant)
  The tutor is given the open gaps related to what you're asking about, not a
  list of every gap: the message (plus the last turn, so "why?" keeps its
  context) is embedded and compared with each gap's embedding. Up to RELEVANT_K
  gaps at cosine >= RELEVANT_COS make it, or any with real word overlap when
  there's no embedder. Gaps saved before the embedder worked are embedded on
  first use and stored.

THE DAY'S REVIEW (review_day)
  Every mistake since a time, grouped into the fewest underlying weaknesses with a
  fix for each (the web app's _OVERNIGHT_SYSTEM).
"""
from __future__ import annotations

import json
import re
import math
import time

import prompts

from .grading import _gap_overlap, _same_gap

DEDUP = 0.75
MAYBE = 0.4             # closer than this (but under DEDUP): ask the small model if it's the same
RELEVANT_K = 3          # at most this many gaps go to the tutor with a message
RELEVANT_COS = 0.62     # how close a gap must be to the message (BGE-small; tune per embedder)
RELEVANT_WORDS = 0.15   # word overlap that counts on its own (no embedder, or very literal matches)


def _cos(a, b) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _same_topic(a, b) -> bool:
    a, b = str(a or "").strip().lower(), str(b or "").strip().lower()
    return bool(a) and bool(b) and (a == b or a in b or b in a)


def record(curieosity, description: str, correction: str = "", origin: str = "chat",
           topic: str = "", why: str = "") -> dict:
    """File a gap, or count it again if it's one already on record (re-opening it if it
    had been resolved). -> {id, description, new, reopened}"""
    store, llm = curieosity.store, curieosity.llm
    model = llm.embed_model()
    vec = None
    if model:
        got = llm.embed([description])
        vec = got[0] if got else None
    rows = store.all_misconceptions()                    # open ones first
    close = []                                           # near, but not near enough to be sure
    for g in rows:
        near = False
        cos = 0.0
        if vec and g["embedding"] and g["embed_model"] == model:
            try:
                cos = _cos(vec, json.loads(g["embedding"]))
                near = cos >= DEDUP
            except (TypeError, ValueError):
                near = False
        same = (near or _same_gap(g["description"], description)
                or (_same_topic(g["topic"], topic) and _gap_overlap(g["description"], description) >= 0.2))
        if not same:
            if (cos >= MAYBE or _gap_overlap(g["description"], description) >= 0.15
                    or (g["resolved_at"] is None and _same_topic(g["topic"], topic))):
                close.append((max(cos, _gap_overlap(g["description"], description)), g))
            continue
        return _count_again(store, g)
    # Close calls go to the small model: the same wrong principle in a different example
    # ("the car needs a forward force" / "the spaceship will stop") is one gap, not two.
    close.sort(key=lambda x: -x[0])
    g = _same_as(curieosity, description, [g for _, g in close[:4]])
    if g:
        return _count_again(store, g)
    mid = store.add_misconception(description, correction, topic, origin, why=why,
                                  embedding=vec, embed_model=model if vec else "")
    return {"id": mid, "description": description, "new": True, "reopened": False}


def _count_again(store, g) -> dict:
    reopened = g["resolved_at"] is not None
    store.bump_misconception(g["id"], reopen=reopened)
    return {"id": g["id"], "description": g["description"], "new": False, "reopened": reopened}


def _same_as(curieosity, description, candidates):
    """The candidate that's the same misconception as `description`, by the small model. Or None."""
    if not candidates:
        return None
    listing = "\n".join(f"[{i}] {g['description'][:220]}" for i, g in enumerate(candidates))
    try:
        out = curieosity.llm.text("gap_same", "small", [
            {"role": "system", "content": prompts.get("_CLI_SAME_GAP")},
            {"role": "user", "content": f"NEW: {description[:300]}\n\nON RECORD:\n{listing}"}],
            max_tokens=40, temperature=0.0)
    except Exception:  # noqa: BLE001 — no model: file it new rather than guess
        return None
    m = re.search(r"\[?(\d+)\]?", str(out or "")) if "none" not in str(out or "").lower() else None
    if m and int(m.group(1)) < len(candidates):
        return candidates[int(m.group(1))]
    return None


def relevant(curieosity, text: str, k: int = RELEVANT_K) -> list:
    """The open gaps most related to `text`, best first. -> [(row, score)]"""
    open_ = curieosity.store.open_misconceptions(limit=500)
    if not open_ or not str(text or "").strip():
        return []
    llm, store = curieosity.llm, curieosity.store
    model = llm.embed_model()
    qv = None
    if model:
        got = llm.embed([text[:2000]], query=True)
        qv = got[0] if got else None
    if qv:   # gaps without a vector from this embedder get one now, once
        missing = [g for g in open_ if not g["embedding"] or g["embed_model"] != model]
        if missing:
            vecs = llm.embed([g["description"] for g in missing])
            if vecs and len(vecs) == len(missing):
                for g, v in zip(missing, vecs):
                    store.set_misconception_vector(g["id"], v, model)
                open_ = store.open_misconceptions(limit=500)
    scored = []
    for g in open_:
        words = _gap_overlap(f"{g['description']} {g['topic'] or ''}", text)
        cos = 0.0
        if qv and g["embedding"] and g["embed_model"] == model:
            try:
                cos = _cos(qv, json.loads(g["embedding"]))
            except (TypeError, ValueError):
                cos = 0.0
        if cos >= RELEVANT_COS or words >= RELEVANT_WORDS:
            scored.append((g, max(cos, words)))
    scored.sort(key=lambda x: -x[1])
    return scored[:k]


def matches(curieosity, about: str, candidates: list) -> list:
    """Ids of the gaps in `candidates` (rows) that name the same misunderstanding as
    `about`. Word overlap proposes, the small model confirms."""
    proposed = [g for g in candidates if _same_gap(f"{g['description']} {g['topic']}", about)]
    if not proposed:
        return []
    strict = [g["id"] for g in proposed if _same_gap(g["description"], about, thresh=0.6)]
    listing = "\n".join(f"[{i}] {g['description'][:200]}" for i, g in enumerate(proposed))
    try:
        v = curieosity.llm.json("gap_match", "small", [
            {"role": "system", "content": prompts.get("_GAP_MATCH_PROMPT")},
            {"role": "user", "content": f"Reference: {about[:300]}\n\nCandidates:\n{listing}"}],
            max_tokens=250, temperature=0.0)
    except Exception:  # noqa: BLE001 — no model: err towards leaving gaps open
        return strict
    same = v.get("same") if isinstance(v, dict) else None
    if not isinstance(same, list):
        return strict
    out = []
    for x in same:
        try:
            i = int(x)
        except (TypeError, ValueError):
            continue
        if 0 <= i < len(proposed):
            out.append(proposed[i]["id"])
    return out


def credit_matching(curieosity, about: str) -> list:
    """A right answer about `about`: credit the open gaps it really is about.
    -> descriptions of the gaps that closed."""
    closed = []
    open_ = curieosity.store.open_misconceptions(limit=200)
    for mid in matches(curieosity, about, open_):
        if curieosity.store.credit_misconception(mid):
            row = curieosity.store.misconception(mid)
            closed.append(row["description"] if row else str(mid))
    return closed


def diagnose(curieosity, item: dict, chosen: str) -> dict:
    """Name the belief behind one wrong multiple-choice answer.
    -> {gap, why} (falls back to a plain description if no model answers)."""
    fallback = {"gap": f"Picked “{chosen}” for: {item['question']}", "why": ""}
    q = {"id": 1, "question": item["question"], "options": item.get("options", []),
         "your_answer": chosen, "correct_answer": item.get("answer", ""),
         "difficulty": item.get("difficulty", "")}
    try:
        v = curieosity.llm.json("diagnose", "small", [
            {"role": "system", "content": prompts.get("_DIAGNOSE_SYSTEM_PROMPT") + "\n\n"
             + prompts.get("_CLI_BELIEF_RULE")},
            {"role": "user", "content": "Questions they got wrong:\n" + json.dumps([q], ensure_ascii=False)}],
            max_tokens=500, temperature=0.2)
    except Exception:  # noqa: BLE001
        return fallback
    ds = v.get("diagnoses") if isinstance(v, dict) else None
    if not isinstance(ds, list) or not ds or not isinstance(ds[0], dict):
        return fallback
    gap = " ".join(str(ds[0].get("gap") or "").split())[:240]
    why = " ".join(str(ds[0].get("why") or "").split())[:700]
    if len(gap) < 8 or gap.endswith("?"):
        return fallback
    return {"gap": gap, "why": why}


def review_day(curieosity, since: float) -> dict:
    """Group every mistake since `since` into its underlying weaknesses.
    -> {mistakes, areas: [{topic, why, fix}]}"""
    rows = curieosity.store.attempts_since(since)
    wrong = []
    for a in rows:
        if a["correct"]:
            continue
        try:
            items = {it["id"]: it for it in json.loads(a["items"] or "[]")}
        except (TypeError, ValueError):
            items = {}
        it = items.get(a["item"]) or {}
        wrong.append(f"- Q: {it.get('question', '?')[:200]} | they answered: {a['answer'][:120]}"
                     f" | correct: {str(it.get('answer', '?'))[:120]}")
    for g in curieosity.store.open_misconceptions(limit=200):
        if (g["last_seen_at"] or g["created_at"] or 0) >= since and g["origin"] == "chat":
            wrong.append(f"- said in chat: {g['description'][:200]}")
    if not wrong:
        return {"mistakes": 0, "areas": []}
    v = curieosity.llm.json("day_review", "small", [
        {"role": "system", "content": prompts.get("_OVERNIGHT_SYSTEM")},
        {"role": "user", "content": "Today's mistakes:\n" + "\n".join(wrong[:60])}],
        max_tokens=700, temperature=0.2)
    areas = []
    for a in (v.get("areas") if isinstance(v, dict) else None) or []:
        if isinstance(a, dict) and str(a.get("topic") or "").strip():
            areas.append({k: " ".join(str(a.get(k) or "").split())[:240] for k in ("topic", "why", "fix")})
    return {"mistakes": len(wrong), "areas": areas[:5]}


def start_of_today() -> float:
    t = time.localtime()
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))
