"""Every model call and every pipeline step, saved to a file so a bad answer can be traced.

Each `curieosity ask`, chat turn, quiz, plan… writes one JSON file to ~/.curieosity/traces/:

  calls     every model call: agent, model, the exact messages sent, the exact
            output, max_tokens, why it stopped (finish), token usage, errors
  pipeline  for tutor turns: what the router decided, the search query, every
            passage retrieved (with why and score), the gaps given, the tutor's
            own answer, the reviewer's verdict, and where the turn ended

`curieosity trace` reads them back with the suspicious things flagged. Nothing leaves
your machine; set CURIEOSITY_TRACE=0 to stop writing them. The newest KEEP are kept.
"""
from __future__ import annotations

import glob
import json
import os
import re
import time

from . import config

KEEP = 300
WEAK_COS = 0.55   # a rough line for bge-small: on-topic passages usually score above it


def folder() -> str:
    return os.path.join(config.HOME, "traces")


def enabled() -> bool:
    return os.environ.get("CURIEOSITY_TRACE", "1") not in ("0", "false", "off", "no")


def save(llm, label: str, **extra) -> str:
    """Write the calls made since the last save (plus `extra`) to a new file. -> its path, or ""."""
    if llm is None or not enabled():
        return ""
    done = getattr(llm, "_saved", 0)
    calls = llm.trace[done:]
    if not calls and not extra.get("pipeline"):
        return ""
    llm._saved = len(llm.trace)
    os.makedirs(folder(), exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(folder(), f"{stamp}-{int(time.time() * 1000) % 1000:03d}-{label}.json")
    body = {"label": label, "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "models": {p.get("name"): {"small": p.get("small"), "large": p.get("large")}
                       for p in getattr(llm, "chain", [])},
            "knobs": {k: v for k, v in os.environ.items() if k.startswith("CURIEOSITY_")},
            **extra, "calls": calls}
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(body, f, ensure_ascii=False, indent=1, default=str)
    except OSError:
        return ""
    for old in sorted(glob.glob(os.path.join(folder(), "*.json")))[:-KEEP]:
        try:
            os.remove(old)
        except OSError:
            pass
    return path


def recent(n: int = 20) -> list:
    return sorted(glob.glob(os.path.join(folder(), "*.json")))[-n:][::-1]


def load(which="1") -> tuple:
    """`which`: 1 = newest, 2 = the one before…, or a path. -> (path, data)"""
    if which and os.path.exists(str(which)):
        path = str(which)
    else:
        files = recent(KEEP)
        i = int(which or 1)
        if not files:
            raise FileNotFoundError(
                "No traces yet. Tracing only started with this update, so older runs weren't "
                "recorded. Ask something first (e.g. curieosity ask \"what is half-life?\"), then run curieosity trace.")
        if i < 1 or i > len(files):
            raise FileNotFoundError("no such trace — run something first, or see `curieosity trace list`")
        path = files[i - 1]
    with open(path, encoding="utf-8") as f:
        return path, json.load(f)


# ── what looks wrong ────────────────────────────────────────────────────────
def call_flags(c: dict) -> list:
    """Things about one model call that are known to produce bad output."""
    f = []
    if c.get("error"):
        return [f"FAILED: {c['error']}"]
    out = c.get("output") or ""
    if not out.strip():
        f.append("EMPTY output — the model returned nothing usable")
    if c.get("first_try"):
        f.append(f"first try ran out of room at {c['first_try'].get('max_tokens')} tokens; "
                 f"retried with {c.get('max_tokens')}")
    if c.get("finish") == "length":
        f.append(f"CUT OFF — hit max_tokens={c.get('max_tokens')} before finishing")
    if c.get("parse"):
        f.append("JSON couldn't be read — the caller got nothing (or a fallback)")
    u = c.get("usage") or {}
    det = u.get("completion_tokens_details") or {}
    reasoning = det.get("reasoning_tokens") or 0
    if reasoning and c.get("max_tokens") and reasoning >= 0.5 * c["max_tokens"]:
        f.append(f"thinking used {reasoning} of the {c['max_tokens']} max_tokens — little left for the answer")
    if c.get("finish") not in (None, "stop", "length", "end_turn"):
        f.append(f"stopped because: {c.get('finish')}")
    return f


def pipeline_flags(pl: dict) -> list:
    f = []
    if not pl:
        return f
    if isinstance(pl.get("route"), str):
        f.append("ROUTER output unreadable — fell back to 'documents'")
    end = str(pl.get("ended_at") or "")
    if end and not end.startswith(("handed to", "router answered by itself")):
        f.append(end)
    if pl.get("router_answer_ignored"):
        f.append("router tried to answer by itself (long reply or a re-explain request) — the tutor answered instead")
    ps = pl.get("passages")
    if ps is not None:
        if not ps:
            f.append("SEARCH found nothing — the tutor wrote with no notes")
        elif not any("meaning" in (p.get("why") or "") for p in ps):
            f.append("SEARCH by meaning was OFF — keywords only (is fastembed installed? `curieosity doctor`)")
        elif not any("keywords" in (p.get("why") or "") and "meaning" in (p.get("why") or "") for p in ps):
            f.append("no passage was found by BOTH keywords and meaning — retrieval may be off-topic")
        weak = [p for p in ps or [] if "keywords" not in (p.get("why") or "")
                and max([float(x) for x in re.findall(r"\((\d\.\d+)\)", p.get("why") or "")] or [0]) < WEAK_COS]
        if ps and weak:
            f.append(f"{len(weak)} of {len(ps)} passages are weak (no keyword match, meaning < {WEAK_COS}) "
                     "— filler in the tutor's prompt")
    if pl.get("tutor_parsed") is False:
        f.append("TUTOR's JSON was unreadable — raw text was used instead")
    rv = pl.get("review") or {}
    if rv.get("supported") is False and not rv.get("applied"):
        f.append("REVIEWER said the answer isn't supported by the notes (shown anyway)")
    return f


# ── showing a trace ─────────────────────────────────────────────────────────
def _short(s, n):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def render(data: dict, full: bool = False, only_call=None, pr=print, red=str, dim=str, bold=str) -> None:
    calls = data.get("calls") or []
    if only_call is not None:
        c = calls[only_call - 1]
        pr(bold(f"call {only_call}: {c.get('agent')}  {c.get('provider')}/{c.get('model')}  "
                f"max_tokens={c.get('max_tokens')} temp={c.get('temperature')} json={c.get('json_mode')}"))
        for m in c.get("messages") or []:
            pr(bold(f"\n── {m.get('role')} ──"))
            pr(str(m.get("content")))
        pr(bold("\n── OUTPUT ──"))
        pr(c.get("output") or c.get("error") or "")
        pr(dim(f"\nfinish={c.get('finish')}  usage={c.get('usage')}"))
        for x in call_flags(c):
            pr(red("⚑ " + x))
        return

    pr(bold(f"{data.get('label')}  ·  {data.get('at')}"))
    if data.get("message"):
        pr("you: " + _short(data["message"], 200))
    if data.get("knobs"):
        pr(dim("knobs: " + ", ".join(f"{k}={v}" for k, v in data["knobs"].items())))
    pl = data.get("pipeline") or {}
    if pl:
        pr(bold("\npipeline"))
        r = pl.get("route")
        pr(f"  route     {_short(json.dumps(r, ensure_ascii=False) if isinstance(r, dict) else r, 160)}")
        if pl.get("gaps_given"):
            pr(f"  gaps      {_short(pl['gaps_given'], 160)}")
        if "search_query" in pl:
            pr(f"  query     {_short(pl['search_query'], 160)}")
            for i, p in enumerate(pl.get("passages") or [], 1):
                pr(f"  #{i} {_short(p.get('name'), 40)} {p.get('page') or ''}  " + dim(f"{p.get('why')}"))
                pr(dim("      " + _short(p.get("text"), 220 if not full else 4000)))
        if pl.get("recall"):
            pr(f"  recall    {_short(pl['recall'].get('why'), 160)}")
        if pl.get("pick"):
            pk = pl["pick"]
            pr(f"  pick      " + (pk.get("fallback") or f"kept {len(pk.get('kept') or [])} of {pk.get('lines')} "
                                  f"lines ({' → '.join(str(x) for x in pk.get('chars') or [])} chars)"))
        if "tutor_answer" in pl:
            pr(f"  tutor     covered={pl.get('covered')}  " + _short(pl["tutor_answer"], 220 if not full else 8000))
        if pl.get("review"):
            rv = pl["review"]
            pr(f"  review    supported={rv.get('supported')} taught={rv.get('taught')} "
               f"applied={bool(rv.get('applied'))}  " + _short(rv.get("note"), 160))
        if pl.get("revised_answer"):
            pr(f"  revised   " + _short(pl["revised_answer"], 220 if not full else 8000))
        if data.get("answer") is not None:
            pr(f"  SHOWN     " + _short(data.get("answer"), 220 if not full else 8000))
    pr(bold("\nmodel calls") + dim("   (curieosity trace --call N shows one in full)"))
    for i, c in enumerate(calls, 1):
        line = (f"  {i:>2}. {c.get('agent', '?'):<12} {c.get('model', '?'):<26} "
                f"{c.get('in_tokens', 0)}→{c.get('out_tokens') or 0} tok  max {c.get('max_tokens')}  "
                f"{c.get('ms', 0)} ms  finish={c.get('finish')}")
        pr(line)
        pr(dim("      → " + _short(c.get("output") or c.get("error"), 200 if not full else 6000)))
        for x in call_flags(c):
            pr(red("      ⚑ " + x))
    flags = pipeline_flags(pl)
    if flags:
        pr(bold("\nsuspicious"))
        for x in flags:
            pr(red("  ⚑ " + x))
