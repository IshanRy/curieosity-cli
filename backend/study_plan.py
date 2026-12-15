"""Curieosity — the study planner.

Two entry conditions, one planner
---------------------------------
  EXAM MODE   the diagnostic test is mandatory, so a plan is ALWAYS built from
              real evidence: per-topic scores decide how much time each topic
              gets and how early it gets it, compressed into the days left before
              the exam date.

  NORMAL      the diagnostic is optional. If the student took it, the same
              evidence-weighted plan is built. If they didn't, every topic gets
              EQUAL weight — an even sweep of the material, which is the honest
              default when we know nothing about what they're weak at.

Deliberately arithmetic, not generative
---------------------------------------
The schedule itself — weights, ordering, session counts, calendar dates — is
computed in Python. It costs zero tokens, is reproducible, and can't hallucinate
a topic the student never uploaded. The model is invited in for exactly one
optional job: a one-line "what to actually do" note per topic (`annotate`), on
the cheap model, cached. A plan is fully usable without it.

Spacing
-------
Weak topics are front-loaded (you need the runway) AND revisited (spacing beats
cramming), so each topic's sessions are spread across the window rather than
stacked, with a review pass late for anything that started weak. In exam mode the
last day before the exam is reserved for a mixed mock test.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

import prompts                 # the system prompts, read from prompts.md

# Mastery below this is "weak" — it leads the plan and earns a review pass.
WEAK = 55
STRONG = 78
DEFAULT_DAILY_MINUTES = 60
MIN_BLOCK = 20            # no scheduled block shorter than this is worth having


def _clean_topic(t: Any) -> str:
    s = re.sub(r"\s+", " ", str(t or "")).strip(" .-–—:;,")
    return s[:90]


# ── Folding near-duplicate focus areas together ─────────────────────────────
# Merging used to be exact-string only, which is a much weaker test than it
# looks: the labeller writes a fresh label per question, so one weak area came
# back as "Absolute temperature", "Absolute temperature scale" and "Converting
# to absolute temperature (calculations)" — three entries, three plan blocks,
# three separate mastery scores, all of them the same gap. The student sees
# their one problem listed three times and the plan spends triple the time on
# it. Similarity is judged on content words, not characters, so wording and
# question-style suffixes stop mattering.
_TOPIC_STOP = frozenset({
    "the", "a", "an", "of", "and", "or", "in", "on", "to", "for", "with", "from",
    "by", "its", "their", "how", "why", "what", "when", "basic", "basics",
    "intro", "introduction", "understanding", "understand", "concept",
    "concepts", "topic", "topics", "question", "questions", "problem",
    "problems", "calculation", "calculations", "real", "world", "simple",
    "general", "using", "use", "applying", "based", "level", "part", "type",
    "types", "style", "styles", "scenario", "scenarios", "multi", "step",
})

_TOPIC_SIMILAR = 0.6      # shared content words as a fraction of the smaller label


def _topic_words(label: str) -> frozenset:
    """The content words of a topic label, crudely stemmed.

    Stemming is deliberately blunt — it only has to make "bonding"/"bond" and
    "properties"/"property" land on the same token, and a wrong stem costs at
    most a missed merge, never a wrong one.
    """
    out = set()
    for w in re.findall(r"[a-z0-9]+", str(label or "").lower()):
        if len(w) < 3 or w in _TOPIC_STOP:
            continue
        for suf, repl in (("ies", "y"), ("ings", ""), ("ing", ""), ("es", ""), ("s", "")):
            if len(w) > 4 and w.endswith(suf):
                w = w[: -len(suf)] + repl
                break
        out.add(w)
    return frozenset(out)


def _same_area(a: frozenset, b: frozenset) -> bool:
    if not a or not b:
        return False
    smaller = min(len(a), len(b))
    # A one-word label is too blunt to absorb anything: "Energy" would otherwise
    # swallow "Ionisation energy" and "Activation energy" into a single area that
    # names none of them. It only merges with an exact match.
    if smaller == 1:
        return a == b
    return len(a & b) / smaller >= _TOPIC_SIMILAR


def merge_buckets(buckets: dict) -> dict:
    """Fold {label: [score_sum, count]} so similar labels become one entry.

    The surviving label is the SHORTEST of the group — the shortest phrasing of
    a topic is nearly always the plain name of it ("Thermal expansion"), and the
    longer siblings are that name plus a question-style qualifier. Scores are
    summed across the group, so the merged mastery is the true average over
    every question that tested it rather than an average of averages.
    """
    groups: list = []          # [anchor_words, surviving_label, score_total, count]
    for label in sorted(buckets, key=lambda k: (len(k), k)):
        total, count = buckets[label]
        words = _topic_words(label)
        for g in groups:
            if _same_area(words, g[0]):
                g[2] += total
                g[3] += count
                break
        else:
            groups.append([words, label, total, count])
    return {g[1]: [g[2], g[3]] for g in groups}


def merge_similar(topics: list) -> list:
    """The same fold over an already-averaged [{topic, mastery}] list."""
    buckets: dict = {}
    for t in topics or []:
        label = _clean_topic(t.get("topic"))
        if not label:
            continue
        m = t.get("mastery")
        b = buckets.setdefault(label, [0.0, 0])
        b[0] += 60.0 if m is None else max(0.0, min(100.0, float(m)))
        b[1] += 1
    return [{"topic": t, "mastery": round(s / n, 1)}
            for t, (s, n) in merge_buckets(buckets).items()]


def normalize_diagnostic(results: Any) -> list:
    """Turn whatever the diagnostic hands us into [{topic, mastery}].

    Accepts the frontend's `priorities` ({topic, score, priority}), the graded
    per-question records ({question, correct}), or plain strings. Repeated topics
    are averaged, so five questions on one topic produce one mastery figure.
    """
    buckets: dict = {}
    for r in results or []:
        if isinstance(r, str):
            topic, score = _clean_topic(r), 50.0
        elif isinstance(r, dict):
            topic = _clean_topic(r.get("topic") or r.get("subtopic") or r.get("question") or "")
            if "score" in r or "mastery" in r:
                try:
                    score = float(r.get("score", r.get("mastery")))
                except (TypeError, ValueError):
                    score = 50.0
            elif r.get("correct") is True:
                score = 85.0
            elif r.get("correct") is False:
                score = 35.0
            else:
                score = 60.0
        else:
            continue
        if not topic:
            continue
        b = buckets.setdefault(topic, [0.0, 0])
        b[0] += max(0.0, min(100.0, score))
        b[1] += 1
    # Fold near-duplicates BEFORE averaging, so the merged score is the average
    # over every question in the group rather than an average of averages.
    return [{"topic": t, "mastery": round(s / n, 1)}
            for t, (s, n) in merge_buckets(buckets).items()]


def _weights(topics: list, source: str) -> list:
    """Time share per topic.

    Evidence-based: weight rises as mastery falls (a topic at 30% gets roughly
    three times the time of one at 85%), with a floor so a strong topic is still
    revisited rather than abandoned. Even: an equal share for everyone.
    """
    if source != "diagnostic":
        share = 1.0 / max(1, len(topics))
        return [dict(t, weight=round(share, 4), mastery=t.get("mastery")) for t in topics]
    raw = []
    for t in topics:
        m = t.get("mastery")
        m = 60.0 if m is None else max(0.0, min(100.0, float(m)))
        raw.append(0.25 + ((100.0 - m) / 100.0) ** 1.5 * 1.75)   # 0.25 … 2.0
    total = sum(raw) or 1.0
    return [dict(t, weight=round(r / total, 4)) for t, r in zip(topics, raw)]


def _priority(mastery: Optional[float]) -> str:
    if mastery is None:
        return "medium"
    return "high" if mastery < WEAK else ("low" if mastery >= STRONG else "medium")


_ACTIVITY_CYCLE = ["learn", "quiz", "flashcards", "quiz"]


def build(topics: list, *, scope: str = "normal", source: str = "even",
          exam_date: Any = None, today: Any = None, daily_minutes: int = DEFAULT_DAILY_MINUTES,
          days: int = 14, subject: str = "") -> dict:
    """Build a plan. `topics` is [{topic, mastery?}] (mastery None ⇒ unknown).

    Returns the full payload stored in `study_plan.payload` and rendered by the
    UI: weighted topic list + a dated schedule of blocks.
    """
    topics = [t for t in (topics or []) if _clean_topic(t.get("topic"))][:24]
    if not topics:
        return {"scope": scope, "source": source, "topics": [], "schedule": [],
                "notes": "Add a source or two and the plan writes itself.",
                "daily_minutes": daily_minutes}

    start = _as_date(today) or datetime.now(timezone.utc).date()
    exam = _as_date(exam_date)
    if exam and exam > start:
        days = max(1, min(60, (exam - start).days))
    days = max(1, min(60, int(days or 14)))
    daily_minutes = max(20, min(360, int(daily_minutes or DEFAULT_DAILY_MINUTES)))

    weighted = _weights(topics, source)
    # Weakest first — the ordering the student sees, and the order work is issued.
    weighted.sort(key=lambda t: (t.get("mastery") if t.get("mastery") is not None else 60.0))

    total_minutes = days * daily_minutes
    if exam:
        total_minutes = int(total_minutes * 0.9)   # keep the last day for the mock

    plan_topics = []
    for order, t in enumerate(weighted, start=1):
        minutes = int(round(t["weight"] * total_minutes / 5.0) * 5)
        minutes = max(MIN_BLOCK, minutes)
        sessions = max(1, min(8, int(round(minutes / max(MIN_BLOCK, daily_minutes / 2)))))
        plan_topics.append({
            "topic": _clean_topic(t["topic"]),
            "subject": subject,
            "mastery": t.get("mastery"),
            "priority": _priority(t.get("mastery")),
            "weight": t["weight"],
            "minutes": minutes,
            "sessions": sessions,
            "order": order,
            "note": "",
        })

    return {
        "scope": scope,
        "source": source,
        "subject": subject,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "start_date": start.isoformat(),
        "exam_date": exam.isoformat() if exam else None,
        "days": days,
        "daily_minutes": daily_minutes,
        "topics": plan_topics,
        "schedule": _schedule(plan_topics, start, days, daily_minutes, bool(exam)),
        "notes": _headline(plan_topics, source, scope, days, exam),
    }


def _as_date(v: Any) -> Optional[date]:
    if not v:
        return None
    if isinstance(v, date) and not isinstance(v, datetime):
        return v
    if isinstance(v, datetime):
        return v.date()
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _schedule(plan_topics: list, start: date, days: int, daily_minutes: int,
              exam_mode: bool) -> list:
    """Lay the topic sessions onto real dates.

    Sessions for one topic are SPREAD (day gaps grow with the window) rather than
    stacked, so the plan spaces repetition instead of cramming. Weak topics start
    on day one; strong ones start later and mostly get review passes.
    """
    slots: dict = {}
    n_topics = len(plan_topics)
    # A block is at most half a day, so two always fit. Blocks of ~50 minutes in a
    # 60-minute day fitted one a day, wasted the rest, and the overflow fell off
    # the end of the plan — the strongest topics were simply never scheduled.
    cap = (daily_minutes if daily_minutes < 2 * MIN_BLOCK          # a short day is one block
           else max(MIN_BLOCK, (daily_minutes // 2) // 5 * 5))
    for ti, t in enumerate(plan_topics):
        per = max(MIN_BLOCK, min(cap, int(round(t["minutes"] / t["sessions"] / 5) * 5)))
        sessions = max(t["sessions"], int(round(t["minutes"] / per)))   # the same time, in smaller blocks
        t["sessions"] = sessions
        # High priority starts immediately; low priority begins in the second half.
        # (Medium topics in the first half start on day one too: with no diagnostic every
        # topic is medium, and day one of a new plan used to be empty.)
        first = 0 if t["priority"] == "high" else (
            min(days - 1, ti // max(1, n_topics // 2)) if t["priority"] == "medium"
            else min(days - 1, days // 2))
        span = max(1, days - first - (1 if exam_mode else 0))
        for s in range(sessions):
            # Evenly across the window, several to a day when there are more blocks than days.
            day = min(days - 1, first + (s * span) // sessions)
            activity = _ACTIVITY_CYCLE[s % len(_ACTIVITY_CYCLE)]
            if s == sessions - 1 and t["priority"] == "high" and sessions > 1:
                activity = "review"
            slots.setdefault(day, []).append(
                {"topic": t["topic"], "minutes": per, "activity": activity,
                 "priority": t["priority"]})

    out = []
    for d in range(days):
        blocks = slots.get(d, [])
        # Respect the daily budget — anything over spills to the next free day.
        used, keep, spill = 0, [], []
        for b in blocks:
            if used + b["minutes"] <= daily_minutes or not keep:
                keep.append(b)
                used += b["minutes"]
            else:
                spill.append(b)
        # Spilled blocks go to the FRONT of the next day: they have already waited a
        # day. Appended at the back, a topic sharing its start day with a heavier one
        # was pushed on every day after, and never scheduled at all.
        if spill and d + 1 < days:
            slots[d + 1] = spill + slots.get(d + 1, [])
        elif spill:                         # the last day: over budget beats silently dropped
            keep += spill
            used += sum(b["minutes"] for b in spill)
        day_date = start + timedelta(days=d)
        out.append({"date": day_date.isoformat(),
                    "day": day_date.strftime("%a"),
                    "minutes": used,
                    "blocks": keep})

    # The forward pass packs blocks of uneven size, so the final day can end up over
    # budget. Move what's over back to the latest earlier day with room. In exam mode
    # the final day is the mock, so nothing else may stay on it.
    if out:
        last, limit = out[-1], (0 if exam_mode else daily_minutes)
        keep, extra, used = [], [], 0
        for b in last["blocks"]:
            if used + b["minutes"] <= limit:
                keep.append(b)
                used += b["minutes"]
            else:
                extra.append(b)
        for b in extra:
            for day in reversed(out[:-1]):
                if day["minutes"] + b["minutes"] <= daily_minutes:
                    day["blocks"].append(b)
                    day["minutes"] += b["minutes"]
                    break
            else:
                keep.append(b)
                used += b["minutes"]
        last["blocks"], last["minutes"] = keep, used

    # Day one is never empty: a plan you can't start today isn't a plan.
    if out and not out[0]["blocks"]:
        for day in out[1:]:
            if day["blocks"] and not (exam_mode and day is out[-1]):
                b = day["blocks"].pop(0)
                day["minutes"] -= b["minutes"]
                out[0]["blocks"].append(b)
                out[0]["minutes"] += b["minutes"]
                break

    if exam_mode and out:
        out[-1] = {"date": out[-1]["date"], "day": out[-1]["day"],
                   "minutes": min(daily_minutes, 90),
                   "blocks": [{"topic": "Full mixed mock test", "minutes": min(daily_minutes, 90),
                               "activity": "test", "priority": "high"}]}
    return out


def _headline(plan_topics: list, source: str, scope: str, days: int, exam: Optional[date]) -> str:
    weak = [t["topic"] for t in plan_topics if t["priority"] == "high"][:3]
    lead = (f"{days} days to the exam. " if exam else f"A {days}-day sweep. ")
    if source == "diagnostic":
        body = ("Built from your diagnostic — "
                + (f"most time goes to {', '.join(weak)}." if weak
                   else "your scores were even, so time is spread evenly."))
    else:
        body = ("No diagnostic yet, so every topic gets an equal share. "
                "Take the diagnostic and this rebuilds around your weak spots.")
    return lead + body


# ── Optional: one cheap model call to add a line of guidance per topic ───────
_ANNOTATE_SYSTEM = prompts.get("_ANNOTATE_SYSTEM")

_KICKOFF_SYSTEM = prompts.get("_KICKOFF_SYSTEM")


def annotate(plan: dict, material: str, groq_json, cache=None) -> dict:
    """Attach a one-line 'do this' note to each topic. Best-effort and optional —
    the plan is complete and correct without it, so any failure is swallowed."""
    topics = [t["topic"] for t in plan.get("topics", [])][:12]
    if not topics or groq_json is None:
        return plan
    key = None
    if cache is not None:
        key = cache.cache_key("plan_notes", {"t": topics, "m": (material or "")[:1500]})
        hit = cache.cache_get(key)
        if isinstance(hit, dict):
            _apply_notes(plan, hit.get("notes") or hit)
            if hit.get("strategy"):
                plan["strategy"] = hit["strategy"]
            return plan
    # The model sees the SHAPE of the plan (priority, minutes, mastery), not just
    # the labels — that is what stops the notes reading like generic filler.
    lines = []
    for t in plan.get("topics", [])[:12]:
        mastery = "unknown" if t.get("mastery") is None else f"{t['mastery']}%"
        lines.append(f"- {t['topic']} | priority {t['priority']} | mastery {mastery} "
                     f"| {t['minutes']} min over {t['sessions']} sessions")
    try:
        obj = groq_json(
            "plan_notes",
            [{"role": "system", "content": _ANNOTATE_SYSTEM},
             {"role": "user", "content":
              f"Scope: {plan.get('scope')} plan, {plan.get('days')} days"
              + (f", exam on {plan['exam_date']}" if plan.get("exam_date") else "")
              + f", built from the {plan.get('source')} signal.\n\nTopics:\n"
              + "\n".join(lines)
              + (f"\n\nMaterial (excerpt):\n{(material or '')[:3000]}" if material else "")}],
            temperature=0.3, max_tokens=700, response_format={"type": "json_object"},
        ) or {}
    except Exception as e:  # noqa: BLE001
        print("PLAN ANNOTATE ERROR:", e)
        return plan
    notes = obj.get("notes") if isinstance(obj.get("notes"), dict) else {}
    strategy = str(obj.get("strategy") or "").strip()[:220]
    if strategy:
        plan["strategy"] = strategy
    if notes:
        _apply_notes(plan, notes)
    if (notes or strategy) and cache is not None and key:
        cache.cache_put(key, {"notes": notes, "strategy": strategy}, ttl=7 * 24 * 3600)
    return plan


def kickoff(plan: dict, groq_json=None) -> str:
    """The tutor's unprompted opening line once a plan exists.

    This is the app speaking without being spoken to: the plan lands, and the
    tutor immediately says what they're starting with and why. Falls back to a
    written line built from the plan itself, so there is ALWAYS a message even
    with no model, no key, or no budget left.
    """
    topics = plan.get("topics") or []
    if not topics:
        return ""
    first = topics[0]
    mastery = first.get("mastery")
    why = (f"it came out lowest in your diagnostic ({round(mastery)}%)"
           if plan.get("source") == "diagnostic" and mastery is not None
           else "it's the foundation the rest of this plan leans on")
    fallback = (f"Right — we're starting with {first['topic']}, because {why}. "
                + (f"{first['note']}. " if first.get("note") else "")
                + "Let me take you through it.")
    if groq_json is None:
        return fallback

    lines = [f"- {t['topic']} | priority {t['priority']}"
             + (f" | mastery {t['mastery']}%" if t.get("mastery") is not None else "")
             + (f" | first step: {t['note']}" if t.get("note") else "")
             for t in topics[:5]]
    try:
        obj = groq_json(
            "kickoff",
            [{"role": "system", "content": _KICKOFF_SYSTEM},
             {"role": "user", "content":
              f"Plan: {plan.get('scope')}, {plan.get('days')} days"
              + (f", exam on {plan['exam_date']}" if plan.get("exam_date") else "")
              + f".\nStarting topic: {first['topic']}.\n"
              + (f"Strategy: {plan['strategy']}\n" if plan.get("strategy") else "")
              + "Topics in order:\n" + "\n".join(lines)}],
            temperature=0.6, max_tokens=350, response_format={"type": "json_object"},
        ) or {}
        msg = str(obj.get("message") or "").strip()
        # A kickoff is the first thing a student ever sees — never risk narration.
        if not msg or len(msg) > 900 or "\n\n" in msg[:80]:
            return fallback
        return msg[:900]
    except Exception as e:  # noqa: BLE001 — the student still gets an opening
        print("PLAN KICKOFF ERROR:", e)
        return fallback


def _apply_notes(plan: dict, notes: dict) -> None:
    lower = {str(k).strip().lower(): str(v)[:120] for k, v in (notes or {}).items()}
    for t in plan.get("topics", []):
        n = lower.get(t["topic"].strip().lower())
        if n:
            t["note"] = n


# ── Late-night guard: the planner's opinion on whether to keep going ────────
def session_advice(local_hour: Optional[int], minutes_studied: int = 0) -> Optional[str]:
    """A light, never-forced suggestion based on the student's OWN clock."""
    if local_hour is None:
        return None
    h = int(local_hour) % 24
    if 0 <= h < 5:
        return ("It's past midnight where you are. Your recall tomorrow will be better "
                "than anything you squeeze out now — want to pick this up in the morning?")
    if h >= 23:
        return ("It's getting late. One more topic and then sleep sounds like a good deal — "
                "totally your call.")
    if h == 22 and minutes_studied > 90:
        return ("You've been at this a while and it's nearly 11. A stop here would be a "
                "strong finish — but I'm happy to keep going.")
    return None
