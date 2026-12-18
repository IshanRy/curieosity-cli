"""Reading the models' replies when they're written as labelled lines, not JSON.

    SKILL: documents
    TARGET: osmosis in plant cells
    REPLY: NONE

Why not JSON: inside a JSON string every backslash, quote and newline has to be escaped,
and models don't always do it. LaTeX suffers most: "\\nabla" or "\\neq" written unescaped
reads back as a newline followed by "abla", "\\frac" as a form feed. One stray quote loses
the whole reply. Labelled lines need no escaping at all, a long value can run over as
many lines as it likes, and a reply cut off half-way still gives the fields before the cut.

    fields(text, keys)          -> {"skill": "documents", "target": "...", "reply": ""}
    blocks(text, keys, start)   -> [{...}, {...}]   repeated records, each opened by `start`
    yes(value)                  -> True / False / None

A key is matched case-insensitively at the start of a line ("SKILL:", "Skill :", "**SKILL:**").
A value runs until the next line that starts with one of `keys`, so free text (an answer,
an explanation) can contain anything, including lines with colons, as long as they don't
start with one of this reply's own keys. NONE, N/A and "-" mean empty.

If a model answers in JSON anyway (old habits), that is read too: the JSON's keys are
matched to `keys` the same way, so a caller never has to care which it got.
"""
from __future__ import annotations

import re

_EMPTY = {"none", "n/a", "na", "-", "—", "null", "nothing", "empty", ""}


def _key_re(keys):
    alt = "|".join(re.escape(k).replace(r"\ ", r"[ _]") for k in sorted(keys, key=len, reverse=True))
    # optional bullets / markdown bold around the label
    return re.compile(r"^[ \t>*_#-]*(?:\*\*|__)?(" + alt + r")(?:\*\*|__)?[ \t]*:[ \t]*(?:\*\*|__)?[ \t]?",
                      re.I | re.M)


def clean(v: str) -> str:
    v = str(v or "").strip()
    return "" if v.strip("*_ .").lower() in _EMPTY else v


def _strip_fence(text: str) -> str:
    t = str(text or "").strip()
    m = re.match(r"^```[a-z]*\n(.*?)\n?```$", t, re.S)
    return m.group(1) if m else t


def _from_json(text: str, keys) -> dict:
    """A JSON reply mapped onto `keys` (for a model that answers in JSON anyway)."""
    t = text.strip()
    if not t.startswith("{"):
        return {}
    try:
        from .jsonfix import _coerce_json
        obj = _coerce_json(t)
    except Exception:  # noqa: BLE001
        obj = None
    if not isinstance(obj, dict):
        return {}
    norm = {k.lower().replace(" ", "_"): k for k in keys}
    out = {}
    for k, v in obj.items():
        kk = str(k).lower()
        if kk in norm:
            out[norm[kk].lower()] = v if isinstance(v, (list, dict)) else ("" if v is None else str(v))
    return out


def fields(text: str, keys, rest: str = "") -> dict:
    """{key (lower case): value} for every key found; missing keys are absent.
    `rest`: a key whose value runs to the END of the reply, whatever lines it contains (an
    answer can have its own "Answer: 1.5 m/s²" line, and that must not cut it short)."""
    keys = list(keys)
    t = _strip_fence(text)
    if t.lstrip().startswith("{"):
        got = _from_json(t, keys)
        if got:
            return {k: (clean(v) if isinstance(v, str) else v) for k, v in got.items()}
    pat = _key_re(keys)
    out, hits = {}, list(pat.finditer(t))
    stop = len(t)
    if rest:
        first = next((m for m in hits if m.group(1).lower().replace(" ", "_") == rest.lower()), None)
        if first is not None:
            out[rest.lower()] = clean(t[first.end():].strip("\n").rstrip())
            hits = [m for m in hits if m.start() < first.start()]
            stop = first.start()                 # the field before it ends where it starts
    for i, m in enumerate(hits):
        end = hits[i + 1].start() if i + 1 < len(hits) else stop
        key = m.group(1).lower().replace(" ", "_")
        val = t[m.end():end].strip("\n").rstrip()
        if key not in out:                       # the first one wins (a model repeating itself)
            out[key] = clean(val)
    return out


def blocks(text: str, keys, start: str) -> list:
    """Repeated records: every `start` key opens a new one. -> [{key: value}]"""
    keys = list(keys)
    t = _strip_fence(text)
    if t.lstrip().startswith(("{", "[")):
        try:
            from .jsonfix import _coerce_json
            obj = _coerce_json(t)
        except Exception:  # noqa: BLE001
            obj = None
        items = obj if isinstance(obj, list) else next(
            (v for v in (obj or {}).values() if isinstance(v, list)), None) if isinstance(obj, dict) else None
        if items:
            norm = {k.lower().replace(" ", "_") for k in keys}
            out = []
            for it in items:
                if isinstance(it, dict):
                    out.append({str(k).lower(): (clean(str(v)) if not isinstance(v, (list, dict)) else v)
                                for k, v in it.items() if str(k).lower() in norm})
                elif str(it or "").strip():                      # a list of plain strings: ["Osmosis", …]
                    out.append({start.lower(): clean(str(it))})
            return [b for b in out if b]
    pat = _key_re(keys)
    hits = list(pat.finditer(t))
    out, cur = [], None
    start = start.lower()
    for i, m in enumerate(hits):
        end = hits[i + 1].start() if i + 1 < len(hits) else len(t)
        key = m.group(1).lower().replace(" ", "_")
        val = clean(t[m.end():end].strip("\n").rstrip())
        if key == start or cur is None:
            cur = {}
            out.append(cur)
        if key not in cur:
            cur[key] = val
    return [b for b in out if any(b.values())]


def yes(value):
    """'yes'/'true' -> True, 'no'/'false' -> False, anything else -> None."""
    if isinstance(value, bool):
        return value
    v = str(value or "").strip().strip("*_ .").lower()
    if v.startswith(("yes", "true", "y ")) or v == "y":
        return True
    if v.startswith(("no", "false", "n ")) or v == "n":
        return False
    return None


def number(value, default=0) -> int:
    m = re.search(r"-?\d+", str(value or ""))
    return int(m.group(0)) if m else default


def numbers(value) -> list:
    """'0, 2 and 5' / '[0, 2]' / 'NONE' -> [0, 2, 5] / [0, 2] / []."""
    if isinstance(value, list):
        out = []
        for x in value:
            try:
                out.append(int(x))
            except (TypeError, ValueError):
                continue
        return out
    return [int(x) for x in re.findall(r"-?\d+", str(value or ""))]
