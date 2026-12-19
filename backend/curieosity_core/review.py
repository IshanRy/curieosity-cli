"""Reading the reviewer's verdict: SUPPORTED / TAUGHT / NOTE / CORRECTED lines.

Moved out of critic.py unchanged so the web app and the local CLI parse the
_REVIEW_SYSTEM reply the same way. Labelled lines instead of JSON because the
corrected reply is free text (quotes, newlines, LaTeX) that broke JSON often.
"""
from __future__ import annotations

import re

_YES_NO = {"yes": True, "y": True, "true": True, "no": False, "n": False, "false": False}
_LINE = re.compile(r"^[\s>*_#-]*(SUPPORTED|TAUGHT|NOTE)[\s*_]*:[\s*_]*(.*)$", re.I | re.M)
_CORRECTED = re.compile(r"^[\s>*_#-]*CORRECTED[\s*_]*:[\s*_]*", re.I | re.M)


def parse_review(text: str):
    """{supported, taught, note, corrected} from the labelled lines, or None.

    Forgiving on purpose: case, **bold**, stray bullets and spaces are all
    accepted, and yes/no may be followed by more words. Only a reply with no
    SUPPORTED line at all is unreadable."""
    t = str(text or "").replace("\r\n", "\n")
    found = {}
    m_c = _CORRECTED.search(t)
    head = t[:m_c.start()] if m_c else t
    for m in _LINE.finditer(head):
        found.setdefault(m.group(1).upper(), m.group(2).strip())

    def yn(v):
        w = re.match(r"[a-z]+", str(v or "").strip().lower())
        return _YES_NO.get(w.group(0)) if w else None
    if "SUPPORTED" not in found or yn(found["SUPPORTED"]) is None:
        return None
    corrected = t[m_c.end():].strip() if m_c else ""
    if re.fullmatch(r"[*_\s]*(none|n/?a|-+)?[*_.\s]*", corrected, re.I):
        corrected = ""
    return {"supported": yn(found["SUPPORTED"]), "taught": yn(found.get("TAUGHT")),
            "note": str(found.get("NOTE") or "").strip(" *_"), "corrected": corrected}
