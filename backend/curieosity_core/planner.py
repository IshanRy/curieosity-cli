"""Study plans and the diagnostic test, for one notebook. Ported from the web app's
/api/syllabus, /api/study_plan and the diagnostic, around the SAME planner
(backend/study_plan.py, imported unchanged).

  1. TOPICS     what this notebook's notes teach: the web app's syllabus pass
                (_SYLLABUS_SYSTEM) over passages sampled evenly through every file,
                one small-model call, cached until the notebook's files change.
  2. EVIDENCE   how well you know each topic: every quiz answer you've given in
                this notebook, each question tagged with the topic it tested.
                `curieosity diagnostic` exists to gather this fast — one question per topic.
  3. PLAN       study_plan.build: pure arithmetic, no model. Weak topics get more time,
                come first and come back for review; with no evidence every topic gets
                an equal share. An exam date (--exam) squeezes it into the days left and
                keeps the last day for a mixed mock — and, as on the web app, an exam
                plan needs the diagnostic first, because a plan built on nothing would
                be a guess dressed as a plan.
  4. NOTES      one optional small-model call adds a "do this" line per topic, and the
                tutor's opening line (study_plan.annotate / kickoff). The plan is
                complete without them.

The plan lives in curieosity.db (table `plans`) and is also written to the notebook as
generated/Study plan.md. Progress is the list of blocks you've marked done.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import date

import prompts
import study_plan as sp

from . import config, retrieve
from .grading import _gap_overlap
from .quiz_items import _build_quiz_items, _parse_quiz_questions


class PlanError(Exception):
    pass


def _ask(curieosity):
    """study_plan.py's model callback shape -> our LLM (small tier, JSON)."""
    def groq_json(task, messages, temperature=0.2, max_tokens=600, response_format=None, **_):
        return curieosity.llm.json(task, "small", messages, max_tokens=max_tokens, temperature=temperature)
    return groq_json


# ── 1. topics ────────────────────────────────────────────────────────────────
def _notebook_passages(curieosity, nb) -> list:
    sids = [f["source_id"] for f in curieosity.store.notebook_files(nb["id"]) if f["source_id"]]
    if not sids:
        return []
    q = ",".join("?" * len(sids))
    return curieosity.store._all(f"SELECT c.id, c.text, s.sha FROM chunks c JOIN sources s ON s.id = c.source_id "
                            f"WHERE c.source_id IN ({q}) ORDER BY c.source_id, c.id", tuple(sids))


def syllabus(curieosity, nb, limit: int = 14, fresh: bool = False, cache_only: bool = False) -> list:
    """The topics this notebook's notes actually teach, in the order they teach them.
    `cache_only`: only what is already known, never a model call ([] if nothing is)."""
    rows = _notebook_passages(curieosity, nb)
    if not rows:
        return []
    key = "syllabus:" + hashlib.sha256(
        ("|".join(sorted({r["sha"] for r in rows})) + f"|{limit}").encode()).hexdigest()
    if not fresh:
        hit = curieosity.store.cache_get(key)
        if isinstance(hit, list) and hit:
            return hit
    if cache_only:
        return []
    step = max(1, len(rows) // 30)                      # evenly through every file, not the first 30
    text = "\n\n".join(r["text"][:700] for r in rows[::step][:30])
    got = curieosity.llm.blocks("syllabus", "small", [
        {"role": "system", "content": prompts.get("_SYLLABUS_SYSTEM").format(limit=limit)},
        {"role": "user", "content": f'Excerpts from their material:\n"""\n{text[:9000]}\n"""'}],
        ["TOPIC", "TOPICS"], "TOPIC", max_tokens=60 * limit + 200, temperature=0.2)
    raw = []
    for b in got:
        if isinstance(b.get("topics"), list):                     # JSON from a model that wrote it anyway
            raw += b["topics"]
        elif b.get("topic"):
            raw.append(b["topic"])
    out, seen = [], []
    for t in raw:
        label = " ".join(str(t or "").split()).strip('"-• ')[:90]
        if len(label) < 3 or label.endswith("?"):
            continue
        words = sp._topic_words(label)
        if any(sp._same_area(words, w) for w in seen):  # one topic written two ways
            continue
        seen.append(words)
        out.append(label)
    if out:
        curieosity.store.cache_put(key, out)
    return out


def _match(label: str, topics: list) -> str:
    """The syllabus topic a question's label belongs to, or "" if none fits."""
    if not label:
        return ""
    lw = sp._topic_words(label)
    for t in topics:
        if t.lower() == label.lower() or sp._same_area(lw, sp._topic_words(t)):
            return t
    best = max(topics, key=lambda t: _gap_overlap(t, label), default="")
    return best if best and _gap_overlap(best, label) >= 0.25 else ""


def _match_loose(text: str, topics: list) -> str:
    """Last resort: the one topic sharing the most (stemmed) words with `text`, if exactly
    one does best. "Enzyme denaturation" → "Enzymes and catalysis"; a tie means unsure: ""."""
    def stems(x):                # 5-letter stems: "enzyme" and "enzymes" are one word here
        return {w[:5] for w in sp._topic_words(x)}
    tw = stems(text)
    scored = sorted(((len(tw & stems(t)), t) for t in topics), reverse=True)
    if not scored or scored[0][0] == 0 or (len(scored) > 1 and scored[1][0] == scored[0][0]):
        return ""
    return scored[0][1]


# ── 2. evidence ──────────────────────────────────────────────────────────────
def evidence(curieosity, nb, topics: list) -> dict:
    """{topic: {"mastery": %, "answered": n}} from every quiz answer in this notebook."""
    tally: dict = {}
    for q, attempts in curieosity.store.quizzes_for(nb["id"]):
        try:
            items = {it["id"]: it for it in json.loads(q["items"] or "[]")}
        except (TypeError, ValueError):
            items = {}
        for a in attempts:
            it = items.get(a["item"]) or {}
            t = (_match(it.get("topic") or "", topics) or _match(it.get("description") or "", topics)
                 or _match(q["topic"] or "", topics)
                 or _match_loose(f"{it.get('topic') or ''} {it.get('description') or ''}", topics)
                 or _match_loose(it.get("question") or "", topics))
            if not t:
                continue
            b = tally.setdefault(t, [0, 0])
            b[0] += 1 if a["correct"] else 0
            b[1] += 1
    return {t: {"mastery": round(100.0 * r / n, 1), "answered": n, "right": r} for t, (r, n) in tally.items()}


def estimate(ev_row) -> float:
    """How well a topic is known, for PLANNING: cautious with few answers. One right answer
    is not "100% known": (right + 1) / (answered + 2), so 1 of 1 → 67%, 0 of 3 → 20%."""
    return round(100.0 * (ev_row.get("right", 0) + 1) / (ev_row["answered"] + 2), 1)


def refresh(curieosity, nb, plan: dict) -> dict:
    """The plan's topics with what your quizzes say NOW (a plan is saved when it's built;
    quizzes taken since then would otherwise never show). -> the plan, updated in place;
    plan["changed"] = topics whose results moved since it was built."""
    topics = [t["topic"] for t in plan.get("topics", [])]
    ev = evidence(curieosity, nb, topics)
    changed = []
    for t in plan.get("topics", []):
        e = ev.get(t["topic"])
        before = t.get("answered", 0)
        t["answered"] = e["answered"] if e else 0
        t["right"] = e.get("right", 0) if e else 0
        t["mastery"] = e["mastery"] if e else None
        if t["answered"] != before:
            changed.append(t["topic"])
    plan["changed"] = changed
    return plan


# ── the diagnostic: one question per topic ───────────────────────────────────
def diagnostic(curieosity, nb, per_topic: int = 1, max_topics: int = 10) -> dict:
    """-> {items, topics}. Each item carries the topic it tests."""
    old = curieosity.store.plan(nb["id"])
    dropped = {x.lower() for x in (json.loads(old["excluded"]) if old else [])}
    topics = [t for t in syllabus(curieosity, nb) if t.lower() not in dropped][:max_topics]
    if not topics:
        raise PlanError("This notebook has no notes to test you on yet — drop some files in first.")
    items: list = []
    for i in range(0, len(topics), 5):                  # 5 topics per call keeps each call small
        group = topics[i:i + 5]
        passages, seen = [], set()
        for t in group:
            for p in retrieve.search(curieosity.store, curieosity.llm, t, k=2):
                if p["id"] not in seen:
                    seen.add(p["id"])
                    passages.append(p)
        material = retrieve.as_material(passages)
        n = len(group) * per_topic
        listing = "\n".join(f"{k + 1}. {t}" for k, t in enumerate(group))
        raw = curieosity.llm.text("quiz", "large", [
            {"role": "system", "content": prompts.get("_QUIZ_GEN_SYSTEM_PROMPT")},
            {"role": "user", "content":
                f"This is a diagnostic: write {n} multiple-choice questions at medium difficulty, "
                f"exactly {per_topic} on EACH of these topics, in this order, and set each question's "
                f"TESTS line to its topic exactly as written here:\n{listing}"
                f'\n\nMATERIAL:\n"""\n{material[:12000]}\n"""'}],
            max_tokens=700 + 350 * n, temperature=0.5)
        built = _build_quiz_items(_parse_quiz_questions(raw) if raw else [], "medium", n)
        for k, it in enumerate(built):
            it["_order"] = k
        from . import verify
        built, _bad, _ok = verify.keys(curieosity, built, material)
        for it in built:
            k = it.pop("_order")
            # The model's own label first; failing that, the order we asked for.
            it["topic"] = (_match(it.get("description") or "", group)
                           or _match(it["question"], group) or group[min(k // per_topic, len(group) - 1)])
            items.append(it)
    import random
    for k, it in enumerate(items):
        it["id"] = k + 1
        opts = it["options"][:]
        random.shuffle(opts)
        it["options"], it["correct_index"] = opts, opts.index(it["answer"])
    if not items:
        raise PlanError("The model didn't write any usable questions — try again in a minute.")
    return {"items": items, "topics": topics, "topic": "diagnostic"}


# ── 3 + 4. the plan ──────────────────────────────────────────────────────────
def check_inputs(exam=None, days=14, minutes=60, today=None):
    """Refuse what can't make a real plan, rather than quietly building something untrue
    (a past exam date used to give "14 days to the exam"). -> exam as a date string, or None"""
    today = today or date.today()
    if exam:
        try:
            when = date.fromisoformat(str(exam).strip())
        except ValueError:
            raise PlanError(f"{exam!r} isn't a date. Write it like 2027-05-20.")
        if when <= today:
            raise PlanError(f"{when.isoformat()} isn't in the future, so there's nothing to plan towards. "
                            "Give the date of an exam still to come.")
        if (when - today).days < 2:
            raise PlanError("Your exam is tomorrow: too soon for a plan. Revise your gaps tonight instead "
                            "(curieosity quiz --gaps), and good luck.")
        exam = when.isoformat()
    if days is not None and not (1 <= int(days) <= 60):
        raise PlanError(f"--days {days}: a plan runs for 1 to 60 days.")
    if minutes is not None and not (10 <= int(minutes) <= 360):
        raise PlanError(f"--minutes {minutes}: give between 10 and 360 minutes a day.")
    return exam


def _basis(curieosity, nb, ev) -> str:
    """What the plan is honestly built from: "diagnostic" (one was taken), "quizzes" (results,
    but no diagnostic), or "" (nothing yet)."""
    if not ev:
        return ""
    took = curieosity.store._all("SELECT 1 FROM quizzes WHERE notebook_id IS ? AND kind = 'diagnostic' LIMIT 1",
                                 (nb["id"],))
    return "diagnostic" if took else "quizzes"


def build(curieosity, nb, *, exam=None, days=14, minutes=60, notes=True) -> dict:
    """Build (or rebuild) this notebook's plan from its topics and your evidence."""
    exam = check_inputs(exam, days, minutes)
    old = curieosity.store.plan(nb["id"])
    excluded = json.loads(old["excluded"]) if old else []
    topics = [t for t in syllabus(curieosity, nb) if t.lower() not in {x.lower() for x in excluded}]
    if not topics:
        raise PlanError("This notebook has no notes to plan from yet — drop some files in first.")
    ev = evidence(curieosity, nb, topics)
    if exam and not ev:
        raise PlanError("An exam plan is built from what you actually know, so take the diagnostic "
                        "first: curieosity diagnostic")
    # Planned on a cautious estimate (few answers say little); shown as what really happened.
    rows = [{"topic": t, "mastery": estimate(ev[t]) if t in ev else None} for t in topics]
    source = "diagnostic" if ev else "even"
    if ev:   # untested topics are planned as middling, but never SHOWN as a made-up score
        for r in rows:
            if r["mastery"] is None:
                r["mastery"] = 50.0
    plan = sp.build(rows, scope="exam" if exam else "normal", source=source, exam_date=exam,
                    days=days, daily_minutes=minutes, subject=nb["name"])
    # study_plan calls any results "diagnostic" (that's what weights the topics); say what
    # they really are: a plan built from quizzes never claims a diagnostic was taken.
    plan["basis"] = basis = _basis(curieosity, nb, ev)
    plan["evidence_answers"] = sum(e["answered"] for e in ev.values())
    if basis == "quizzes":
        plan["notes"] = str(plan.get("notes") or "").replace(
            "Built from your diagnostic", f"Built from your quiz results so far ({plan['evidence_answers']} answers)")
    for t in plan["topics"]:
        e = ev.get(t["topic"])
        t["answered"] = e["answered"] if e else 0
        t["right"] = e.get("right", 0) if e else 0
        t["mastery"] = e["mastery"] if e else None
    if notes:
        material = "\n\n".join(r["text"][:500] for r in _notebook_passages(curieosity, nb)[:8])
        try:
            sp.annotate(plan, material, _ask(curieosity))
        except Exception:  # noqa: BLE001 — notes are optional
            pass
        try:
            plan["kickoff"] = sp.kickoff(plan, _ask(curieosity))
        except Exception:  # noqa: BLE001
            plan["kickoff"] = sp.kickoff(plan, None)
        if basis == "quizzes":
            plan["kickoff"] = str(plan.get("kickoff") or "").replace("your diagnostic", "your quizzes so far")
    # Progress carries across a rebuild for blocks that still exist.
    done = json.loads(old["done"]) if old else []
    keys = {block_key(d, b) for d in plan["schedule"] for b in d["blocks"]}
    done = [k for k in done if k in keys]
    curieosity.store.save_plan(nb["id"], plan, done=done, excluded=excluded)
    write_markdown(nb, plan, done)
    return plan


def current(curieosity, nb):
    """-> (plan, done list, plan row) or (None, [], None)."""
    row = curieosity.store.plan(nb["id"])
    if not row:
        return None, [], None
    return json.loads(row["payload"]), json.loads(row["done"]), row


def block_key(day: dict, block: dict) -> str:
    return f"{day['date']}|{block['topic']}|{block['activity']}"


def today(plan: dict, on: date = None) -> dict:
    """Today's day of the plan, or the nearest one ahead; None if the plan is over."""
    d = (on or date.today()).isoformat()
    days = plan.get("schedule") or []
    for day in days:
        if day["date"] >= d:
            return day
    return None


def overdue(plan: dict, done: list, on: date = None) -> list:
    """Blocks from days before today that aren't done. -> [(day, block)]"""
    d = (on or date.today()).isoformat()
    return [(day, b) for day in plan.get("schedule") or [] if day["date"] < d
            for b in day["blocks"] if block_key(day, b) not in done]


def exclude(curieosity, nb, topic: str) -> str:
    """Strike a topic out of the plan for good (it survives rebuilds). -> the topic matched."""
    plan, done, row = current(curieosity, nb)
    names = [t["topic"] for t in (plan or {}).get("topics", [])] or syllabus(curieosity, nb)
    hit = next((t for t in names if t.lower() == topic.lower()), "") or _match(topic, names)
    if not hit:
        raise PlanError(f"No topic like {topic!r} in this notebook's plan.")
    excluded = json.loads(row["excluded"]) if row else []
    if hit not in excluded:
        excluded.append(hit)
    curieosity.store.save_plan(nb["id"], plan or {}, done=done, excluded=excluded)
    return hit


def write_markdown(nb, plan: dict, done: list) -> str:
    path = os.path.join(nb["path"], config.GENERATED, "Study plan.md")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = [f"# Study plan: {nb['name']}", "", plan.get("notes", ""), ""]
    if plan.get("strategy"):
        lines += [f"**Strategy:** {plan['strategy']}", ""]
    lines += ["## Topics", "", "| # | Topic | Priority | Known | Time | Next step |", "|---|---|---|---|---|---|"]
    for t in plan.get("topics", []):
        known = "—" if t.get("mastery") is None else f"{round(t['mastery'])}%"
        lines.append(f"| {t['order']} | {t['topic']} | {t['priority']} | {known} | "
                     f"{t['minutes']} min × {t['sessions']} | {t.get('note', '')} |")
    lines += ["", "## Schedule", ""]
    for day in plan.get("schedule", []):
        if not day["blocks"]:
            continue
        lines.append(f"**{day['day']} {day['date']}** · {day['minutes']} min")
        for b in day["blocks"]:
            tick = "x" if block_key(day, b) in done else " "
            lines.append(f"- [{tick}] {b['activity']}: {b['topic']} ({b['minutes']} min)")
        lines.append("")
    lines.append(f"_Made {time.strftime('%d %b %Y, %H:%M')} by Curieosity._")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    return path
