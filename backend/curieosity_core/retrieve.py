"""Finding the passages in your notes that a question is about.

Two searches, fused:
  keywords   SQLite FTS5, ranked by BM25 — exact terms, symbols, names, numbers
  meaning    cosine similarity on embeddings, when an embedding model is set up
             (Ollama's nomic-embed-text locally, or your provider's)

They are combined by reciprocal-rank fusion: each passage scores 1/(60 + rank)
in each list it appears in. That needs no tuning between two scores on
different scales, and a passage both searches agree on rises to the top.
Without embeddings it is keyword search alone, and still works.

The web app does more here (a model re-ranks and summarises passages, and a
coverage check decides whether the notes are about the question at all). The
CLI leaves that judgement to the tutor's own "covered" verdict and to the
reviewer, which costs two fewer model calls per turn — an honest trade on a
local machine, where every call is slow.
"""
from __future__ import annotations

import json
import math
import re

from .store import Store

_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9'_-]*")
_STOP = frozenset("""a an the and or of to in on for is are was were be been it its this that these
those with as at by from what which who how why when where do does did can could would should i
me my you your we our they their them he she his her explain tell about please give show define
""".split())


def content_words(text: str) -> list:
    """The words a search can use: no stopwords, no one-letter words."""
    out = []
    for w in _WORD.findall(str(text or "").lower()):
        w = w.strip("'_-")
        if len(w) > 1 and w not in _STOP and w not in out:
            out.append(w)
    return out


def overview(store: Store, k: int = 6) -> list:
    """For "what is this about?": the opening passage of each file in the notebook."""
    scope, sargs = store._scope("s")
    rows = store._all(
        "SELECT c.id, c.page, c.text, s.name FROM chunks c JOIN sources s ON s.id = c.source_id "
        "WHERE c.ord = (SELECT MIN(ord) FROM chunks WHERE source_id = c.source_id)" + scope
        + " ORDER BY s.added_at DESC LIMIT ?", sargs + (k,))
    return [{"id": r["id"], "name": r["name"], "page": r.get("page") or "", "text": r["text"],
             "why": "opening of the file", "score": 0.0} for r in rows]


def fts_query(text: str) -> str:
    """A safe FTS5 query: every content word, quoted, OR-ed together."""
    words = content_words(text)
    return " OR ".join('"' + w.replace('"', "") + '"' for w in words[:24])


def _cos(a, b) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def search(store: Store, llm, query: str, k: int = 6) -> list:
    """The best `k` passages: [{id, name, page, text, why}]."""
    import time
    t0 = time.time()
    used_meaning = False
    ranked: dict = {}
    hits = store.keyword_search(fts_query(query), limit=30)
    for rank, h in enumerate(hits):
        ranked.setdefault(h["id"], {"row": h, "rrf": 0.0, "why": []})
        ranked[h["id"]]["rrf"] += 1.0 / (60 + rank)
        ranked[h["id"]]["why"].append(f"keywords #{rank + 1}")

    model = llm.embed_model() if llm is not None else ""
    if model:
        rows = store.chunks_with_vectors(model)
        if rows:
            qv = llm.embed([query], query=True)
            if qv:
                q = qv[0]
                try:
                    import numpy as np
                    mat = np.array([json.loads(r["embedding"]) for r in rows], dtype="float32")
                    qa = np.array(q, dtype="float32")
                    sims = mat @ qa / (np.linalg.norm(mat, axis=1) * np.linalg.norm(qa) + 1e-9)
                    order = list(np.argsort(-sims)[:30])
                    scored = [(rows[i], float(sims[i])) for i in order]
                except ImportError:
                    scored = sorted(((r, _cos(json.loads(r["embedding"]), q)) for r in rows),
                                    key=lambda x: -x[1])[:30]
                for rank, (r, s) in enumerate(scored):
                    ranked.setdefault(r["id"], {"row": r, "rrf": 0.0, "why": []})
                    ranked[r["id"]]["rrf"] += 1.0 / (60 + rank)
                    ranked[r["id"]]["why"].append(f"meaning #{rank + 1} ({s:.2f})")
                    ranked[r["id"]]["cos"] = s
                used_meaning = True

    best = sorted(ranked.values(), key=lambda x: -x["rrf"])[:k]
    # A passage that only the meaning search found, and found weakly next to the
    # best match, is filler: the tutor reads every passage it's given as relevant.
    top = max((x["cos"] for x in ranked.values() if "cos" in x), default=0.0)
    best = [b for b in best if any(w.startswith("keywords") for w in b["why"])
            or b.get("cos", 0.0) >= 0.6 * top] or best[:1]
    if llm is not None and hasattr(llm, "emit"):
        files = sorted({b["row"]["name"] for b in best})
        llm.emit(kind="step", agent="find", ms=int((time.time() - t0) * 1000),
                 detail=(f"{len(best)} passage{'s' if len(best) != 1 else ''} from {len(files)} file{'s' if len(files) != 1 else ''}"
                         if best else "nothing in this notebook matches")
                 + ("  · keywords + meaning" if used_meaning else "  · keywords"))
    return [{"id": b["row"]["id"], "name": b["row"]["name"], "page": b["row"].get("page") or "",
             "text": b["row"]["text"], "why": ", ".join(b["why"]), "score": round(b["rrf"], 4)}
            for b in best]


def as_material(passages: list) -> str:
    """Passages in the form the tutor prompt expects: each prefixed [file]."""
    return "\n\n".join(f"[{p['name']}{' ' + p['page'] if p.get('page') else ''}]\n{p['text']}"
                       for p in passages)


# ── picking the lines a message needs, by number ────────────────────────────
# The passages are cut into lines (sentences, or a line of a list), each given a
# number. The small model answers with numbers only; the code puts those lines back
# together, word for word, in their own order. Nothing a model writes ever becomes
# "your notes": it can choose lines, never compose them.

# Not a sentence end: "e.g. The", "Fig. 3", "approx. 5"
_ABBREV = {"e.g", "i.e", "etc", "vs", "fig", "figs", "eq", "eqs", "approx", "no", "dr", "mr", "mrs", "ms",
           "st", "p", "pp", "ca", "cf", "al", "ch", "sec", "vol"}
_SENT_END = re.compile(r"[.!?](?=\s+[\"“'(\[]?[A-Z0-9])")
SHORT_LINE = 40         # a shorter line (a heading, "Key points:") is joined to the one after it


def _sentences(line: str) -> list:
    out, start = [], 0
    for m in _SENT_END.finditer(line):
        before = line[start:m.start()]
        word = before.rsplit(None, 1)[-1] if before.strip() else ""
        if word.lower() in _ABBREV or (len(word) == 1 and word.isupper()):   # "e.g." or "J. Smith"
            continue
        out.append(line[start:m.end()].strip())
        start = m.end()
    if line[start:].strip():
        out.append(line[start:].strip())
    return out


def split_lines(text: str) -> list:
    """`text` as [(separator, line)]: its sentences and list lines, in order, each with the
    whitespace that came before it ("\\n" or " "), so joining them gives the text back."""
    units = []
    for raw in str(text or "").split("\n"):
        for i, s in enumerate(_sentences(raw.strip())):
            units.append(["\n" if i == 0 else " ", s])
    merged = []
    for sep, s in units:
        if merged and len(merged[-1][1]) < SHORT_LINE:
            merged[-1][1] += sep + s
        else:
            merged.append([sep, s])
    if merged:
        merged[0][0] = ""
    return [tuple(u) for u in merged]


def numbered(passages: list) -> tuple:
    """-> (the passages as numbered lines for the model, [(passage index, separator, line)])."""
    lines, text = [], []
    for pi, p in enumerate(passages):
        text.append(f"[{p['name']}{' ' + p['page'] if p.get('page') else ''}]")
        for sep, s in split_lines(p["text"]):
            lines.append((pi, sep, s))
            text.append(f"{len(lines)}. {s}")
        text.append("")
    return "\n".join(text).strip(), lines


def parse_numbers(v, n: int) -> list:
    """The line numbers in a model's answer ({"keep": [3, "5-7"]} or a bare list), in range,
    sorted, each once."""
    if isinstance(v, dict):
        v = v.get("keep", v.get("lines", []))
    if not isinstance(v, list):
        v = [v]
    got = set()
    for x in v:
        for a, b in re.findall(r"(\d+)\s*(?:[-–]\s*(\d+))?", str(x)):
            lo, hi = int(a), int(b or a)
            got.update(i for i in range(lo, min(hi, lo + 50) + 1) if 1 <= i <= n)
    return sorted(got)


def picked_material(passages: list, lines: list, keep: list) -> str:
    """The kept lines, word for word, under their file labels, in their own order;
    "…" where lines between two kept ones were left out."""
    keep = set(keep)
    blocks = []
    for pi, p in enumerate(passages):
        mine = [(i + 1, sep, s) for i, (q, sep, s) in enumerate(lines) if q == pi]
        if not any(n in keep for n, _, _ in mine):
            continue
        body, prev = "", None
        for n, sep, s in mine:
            if n not in keep:
                continue
            if prev is None:
                body = ("… " if n != mine[0][0] else "") + s
            elif n == prev + 1:
                body += (sep or " ") + s
            else:
                body += "\n… " + s
            prev = n
        if prev != mine[-1][0]:
            body += " …"
        blocks.append(f"[{p['name']}{' ' + p['page'] if p.get('page') else ''}]\n{body}")
    return "\n\n".join(blocks)
