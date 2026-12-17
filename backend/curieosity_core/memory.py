"""Turn-numbered chat memory: older turns of a conversation, recalled by meaning.

The tutor always gets the last few turns word for word (tutor.py, WINDOW). Anything
older used to be gone. Now every message is numbered (turn 1, 2, 3… in its
conversation, see store.add_message) and, once it might be needed, embedded with
the same embedder as the notes. No model is called here: it is code and the embedder.

When a message comes in:

  1. Nothing older than the window?  Done: there is nothing to recall.
  2. Embed what isn't embedded yet (each message once, ever), and the query: the
     message plus the subject the router resolved for it.
  3. Is it already in the last few turns? The closest recent turn is the bar. An
     older turn is recalled only if it is close to the query in its own right
     (RECALL_COS) AND closer than every recent turn (by RECALL_MARGIN). So "why?"
     after an explanation recalls nothing (the explanation is right there), while
     "go back to the osmosis thing" twenty turns later finds the osmosis turns.
  4. Each hit comes back with the other half of its exchange (a question with its
     answer), at most RECALL_K exchanges, in turn order, so the tutor reads them
     the way they happened: "[turn 7] Student: …  [turn 8] You: …".

With no embedder there is no recall, and the window works as it always did.
"""
from __future__ import annotations

import json
import math
import time

WINDOW = 5              # the most recent messages the tutor always gets verbatim
RECALL_COS = 0.65       # how close an older turn must be to the query (BGE-small; tune per embedder)
RECALL_MARGIN = 0.03    # …and how much closer than the best recent turn
RECALL_K = 2            # at most this many earlier exchanges are recalled
EMBED_CHARS = 2000      # what of a message is embedded (BGE-small reads ~512 tokens anyway)


def _cos(a, b) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def recall(store, llm, session_id, query: str, window: int = WINDOW) -> dict:
    """-> {"turns": [{turn, role, content, score}], "best_recent": float, "next_turn": int,
           "why": str}. "turns" is empty when nothing older is needed (or possible)."""
    t0 = time.time()
    out = {"turns": [], "best_recent": 0.0, "next_turn": 1, "why": ""}
    if not session_id or not query.strip():
        out["why"] = "no conversation yet"
        return out
    rows = store.turns_with_vectors(session_id)
    out["next_turn"] = (max((r["turn"] or 0) for r in rows) + 1) if rows else 1
    recent, older = rows[-window:], rows[:-window] if len(rows) > window else []
    if not older:
        out["why"] = f"the whole conversation ({len(rows)} message{'s' if len(rows) != 1 else ''}) is in the window"
        return out
    model = llm.embed_model() if llm is not None else ""
    if not model:
        out["why"] = "no embedder: only the last few turns are used"
        return out

    missing = [r for r in rows if not r.get("embedding") or r.get("embed_model") != model]
    if missing:
        vecs = llm.embed([str(r["content"])[:EMBED_CHARS] for r in missing])
        if not vecs or len(vecs) != len(missing):
            out["why"] = "the embedder failed: only the last few turns are used"
            return out
        store.set_message_vectors([(r["id"], v) for r, v in zip(missing, vecs)], model)
        for r, v in zip(missing, vecs):
            r["embedding"] = json.dumps(v)
    qv = llm.embed([query], query=True)
    if not qv:
        out["why"] = "the embedder failed: only the last few turns are used"
        return out
    q = qv[0]

    def score(r):
        try:
            return _cos(json.loads(r["embedding"]), q)
        except (TypeError, ValueError):
            return 0.0

    best_recent = max((score(r) for r in recent), default=0.0)
    out["best_recent"] = round(best_recent, 3)
    scored = sorted(((score(r), r) for r in older), key=lambda x: -x[0])
    hits = [(s, r) for s, r in scored if s >= RECALL_COS and s >= best_recent + RECALL_MARGIN][:RECALL_K]

    by_turn = {r["turn"]: r for r in older}
    picked: dict = {}
    for s, r in hits:
        # the other half of the exchange: a question's answer, or an answer's question
        other = by_turn.get(r["turn"] + 1 if r["role"] == "user" else r["turn"] - 1)
        for m in (r, other):
            if m is not None and m["turn"] not in picked:
                picked[m["turn"]] = {"turn": m["turn"], "role": m["role"], "content": m["content"],
                                     "score": round(s if m is r else score(m), 3)}
    out["turns"] = [picked[t] for t in sorted(picked)]
    top = scored[0][0] if scored else 0.0
    out["why"] = (f"recalled turn{'s' if len(out['turns']) != 1 else ''} "
                  + ", ".join(str(t["turn"]) for t in out["turns"]) if out["turns"] else
                  f"not needed: best older turn {top:.2f}, best recent {best_recent:.2f}")
    if hasattr(llm, "emit"):
        llm.emit(kind="step", agent="recall", ms=int((time.time() - t0) * 1000),
                 detail=(f"turns {', '.join(str(t['turn']) for t in out['turns'])} from earlier in this chat"
                         if out["turns"] else "the last few turns are enough"))
    return out


def as_block(rec: dict) -> str:
    """The recalled turns as the tutor reads them; "" when there are none."""
    if not rec.get("turns"):
        return ""
    lines = []
    for t in rec["turns"]:
        who = "Student" if t["role"] == "user" else "You (the tutor)"
        cap = 1000 if t["role"] == "user" else 2000
        lines.append(f"[turn {t['turn']}] {who}: {str(t['content'])[:cap]}")
    return ("EARLIER IN THIS CONVERSATION — older turns recalled because they match this message "
            "(the most recent turns are above as the chat itself; this message is turn "
            f"{rec.get('next_turn')}):\n" + "\n\n".join(lines))
