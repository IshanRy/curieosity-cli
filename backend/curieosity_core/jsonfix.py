"""Getting usable JSON (and clean text) out of what a model actually wrote.

Moved out of backend.py unchanged so the web app and the local CLI share one
copy. Small and local models are the worst offenders here — fenced blocks,
trailing commas, LaTeX backslashes that are not JSON escapes, a <think> block
in front — so this matters more locally than it ever did on Groq.
"""
from __future__ import annotations

import json
import re


# ── JSON repair ──────────────────────────────────────────────────────────────
# Groq's JSON mode validates the model's output and rejects the WHOLE request with
# a 400 (json_validate_failed) when it isn't quite valid — which happens regularly
# because models quote source material verbatim, leaving unescaped double quotes
# mid-string. The raw text still arrives in the error body, so instead of losing a
# whole generation we repair it. Every generation path funnels through _groq_json.
_THINK_BLOCK = re.compile(r"<think>.*?</think>\s*", re.S | re.I)


def _strip_fences(raw: str) -> str:
    """Drop reasoning blocks, ```json fences and any leading/trailing prose."""
    s = raw.strip()
    # Qwen-style reasoning models prepend <think>…</think>. Those blocks routinely
    # contain braces, so leaving them in makes _extract_json_span grab the model's
    # scratch work instead of the real object — the whole turn is then lost.
    if "<think>" in s.lower():
        s = _THINK_BLOCK.sub("", s).strip()
        if "<think>" in s.lower():            # unterminated block (truncated)
            s = re.sub(r"(?is)<think>.*$", "", s).strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"\s*```\s*$", "", s)
    return s.strip()


# ── Reasoning must never reach a student ────────────────────────────────────
# Reasoning models (qwen3, gpt-oss, deepseek-r1) narrate their thinking before
# answering: "Wait, the prompt says…", "Proceeds.", "[Output Generation]". That
# text is for the model, not the person — shipping it is the worst failure this
# app can have, so it is blocked at four independent layers:
#   1. the request asks the provider to withhold reasoning entirely
#   2. <think> blocks are stripped from the raw content
#   3. JSON is taken from the LAST object in the text, never the prose before it
#   4. anything that still smells of reasoning is refused at the response boundary
# `thought` IS GEMMA'S TAG, and leaving it out put the model's working in front
# of the student. Gemma wraps every reply — prose, JSON, image descriptions
# alike — as "<thought>…its reasoning…</thought>the actual answer", so without
# this the answer arrives with a paragraph of self-talk stapled to the front of
# it. Verified against the live endpoint, not assumed.
_THINK_BLOCK = re.compile(
    r"<(think|thinking|thought|reasoning|scratchpad)>.*?</\1>"
    r"|<(think|thinking|thought|reasoning)>.*",
    re.IGNORECASE | re.DOTALL)

_REASONING_TELLS = re.compile(
    r"(?:^|\n)\s*(?:wait[,.]|hmm[,.]|let me (?:think|reconsider|verify|check)|"
    r"the (?:prompt|schema|system) says|i (?:will|'ll) (?:output|follow|set|provide|include)|"
    r"self-correction|output generation|proceeds?\.|all set\.|ready\.|"
    r"output (?:json|matches)|matches constraints|final check|one minor adjustment)",
    re.IGNORECASE)


def _strip_reasoning(raw: str) -> str:
    """Remove <think> blocks and any narration preceding the JSON payload."""
    if not raw:
        return raw
    s = _THINK_BLOCK.sub(" ", str(raw))
    return s.strip()


def _looks_like_reasoning(text: str) -> bool:
    """True when a string is the model talking to itself rather than to the user."""
    if not text or len(text) < 24:
        return False
    t = str(text)
    # A REASONING TAG SETTLES IT, whatever the prose around it reads like. The
    # tells below match self-talk by its idioms ("wait,", "let me check"), and a
    # model that opens with a tidy numbered plan — "I need to describe the
    # provided image. **1. Overall layout:**" — has none of them. It does have
    # the tag, and that is the one signal no narration is without.
    if _THINK_BLOCK.search(t) or "<thought" in t.lower() or "<think" in t.lower():
        return True
    if _REASONING_TELLS.search(t):
        return True
    # Bare JSON fragments and prompt echoes are the other common shapes.
    return ('"is_question"' in t or '"suggest":' in t or t.lstrip().startswith('{"')
            or "No prose, no markdown fences" in t)


def _extract_json_span(s: str):
    """The outermost {...} / [...] span, brace-matched and string-aware so braces
    inside string values don't terminate it early. Returns None if there is none.

    Scans from the LAST opening brace backwards: a reasoning model writes its
    thinking first and the real payload last, so the first `{` in the buffer is
    usually a brace quoted inside its own commentary."""
    starts = [i for i, ch in enumerate(s) if ch in "{["]
    if not starts:
        return None
    # Of every span that parses, take the LONGEST. That single rule handles both
    # failure shapes at once: commentary wrapped around the payload (the payload
    # is the long span) and nested objects like "suggest" (the outer object is
    # longer than the one inside it). Scanning stops at 60 candidates so a huge
    # buffer can't turn this quadratic.
    best = None
    for start in starts[:60]:
        span = _span_from(s, start)
        if not span or len(span) <= 2:
            continue
        try:
            obj = json.loads(span)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, (dict, list)) and obj and (best is None or len(span) > len(best)):
            best = span
    # Nothing parsed cleanly — hand the first span to the repairer as before.
    return best or _span_from(s, starts[0])


def _span_from(s: str, start: int):
    opener = s[start]
    if opener not in "{[":
        return None
    closer = "}" if opener == "{" else "]"
    depth = 0
    in_str = esc = False
    for i in range(start, len(s)):
        ch = s[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return s[start:i + 1]
    return s[start:]      # truncated mid-object — the repairer closes it


_STRUCTURAL_AFTER_STRING = set(':,}]')


_VALID_ESCAPES = set('"\\/bfnrtu')

# LaTeX commands that collide with JSON's own escapes: "\frac" is legal JSON for
# formfeed + "rac", "\theta" for tab + "heta". The escape wins, so valid JSON can
# still hand back mangled maths. Only these four letters are ambiguous, and only
# when what follows spells a real command — \n stays a newline, because "\nStep 2"
# is far more common in prose than \nabla.
_LATEX_AFTER_ESCAPE = re.compile(
    r"^(?:"
    r"frac|forall|flat|floor|"                                        # \f
    r"beta|binom|bar|because|begin|big|boxed|bmatrix|bullet|bot|"     # \b
    r"theta|times|text|tan|tau|tilde|to|top|triangle|tfrac|"          # \t
    r"rho|rightarrow|right|rangle|rfloor|rceil|rm"                    # \r
    r")",
)
_AMBIGUOUS_ESCAPES = "fbtr"
_CTRL_TO_LETTER = {"\x0c": "f", "\x08": "b", "\t": "t", "\r": "r"}


def _is_latex_command(letter: str, rest: str) -> bool:
    """True when `letter + rest` begins a LaTeX command — i.e. the backslash before
    it was meant literally, not as a JSON escape."""
    return bool(_LATEX_AFTER_ESCAPE.match(letter + rest))


def _repair_json(s: str) -> str:
    """Fix the ways model JSON actually breaks, in one pass.

    • invalid escape sequences — LaTeX in prose ("\\frac", "\\(", "\\pi") is the
      single biggest cause: a lone backslash is not legal JSON, so the whole
      generation is rejected. Those get escaped into a literal backslash.
    • unescaped double quotes inside a string (the other usual cause)
    • raw newlines / tabs / control chars inside strings
    • trailing commas before } or ]
    • truncated output — unclosed strings and brackets get closed
    """
    out, stack = [], []
    in_str = esc = False
    i, n = 0, len(s)

    def _drop_trailing_comma():
        k = len(out) - 1
        while k >= 0 and out[k] in " \t\r\n":
            k -= 1
        if k >= 0 and out[k] == ",":
            del out[k]

    while i < n:
        ch = s[i]
        if in_str:
            if esc:
                out.append(ch); esc = False; i += 1; continue
            if ch == "\\":
                nxt = s[i + 1] if i + 1 < n else ""
                bad = nxt not in _VALID_ESCAPES
                if nxt == "u" and not re.match(r"[0-9a-fA-F]{4}", s[i + 2:i + 6]):
                    bad = True          # \u without four hex digits
                elif nxt in _AMBIGUOUS_ESCAPES and _is_latex_command(nxt, s[i + 2:i + 12]):
                    bad = True          # \frac / \theta, not formfeed / tab
                if bad:
                    out.append("\\\\"); i += 1; continue   # literal backslash
                out.append(ch); esc = True; i += 1; continue
            if ch == '"':
                # A real terminator only if the next non-space char is structural;
                # otherwise the model left a quote inside the value — escape it.
                j = i + 1
                while j < n and s[j] in " \t\r\n":
                    j += 1
                if j >= n or s[j] in _STRUCTURAL_AFTER_STRING:
                    in_str = False
                    out.append(ch)
                else:
                    out.append('\\"')
                i += 1; continue
            if ch == "\n":
                out.append("\\n"); i += 1; continue
            if ch == "\r":
                out.append("\\r"); i += 1; continue
            if ch == "\t":
                out.append("\\t"); i += 1; continue
            if ord(ch) < 0x20:
                i += 1; continue          # strip other control chars
            out.append(ch); i += 1; continue

        # outside a string
        if ch == '"':
            in_str = True; out.append(ch); i += 1; continue
        # AN UNQUOTED KEY. Observed from gemini-3.5-flash-lite in JSON mode,
        # which drops the quotes on a key several times out of ten:
        #
        #     "suggest": { "type": "none", "difficulty": "easy", count: 0 }
        #                                                       ^^^^^
        # Strict JSON refuses it, so the whole turn fell through to the text
        # salvage — which recovers the prose but throws away every structured
        # field with it, `covered` and `suggest` included. Since `covered` is
        # what decides whether the tutor is allowed to answer at all, one
        # missing pair of quotes was silently changing behaviour, not just
        # formatting. Quote it and carry on.
        if (ch.isalpha() or ch == "_") and (not stack or stack[-1] == "}"):
            j = i
            while j < n and (s[j].isalnum() or s[j] in "_-"):
                j += 1
            k = j
            while k < n and s[k] in " \t\r\n":
                k += 1
            word = s[i:j]
            if k < n and s[k] == ":" and word not in ("true", "false", "null"):
                out.append('"' + word + '"')
                i = j
                continue
            out.append(ch); i += 1; continue
        if ch in "{[":
            stack.append("}" if ch == "{" else "]"); out.append(ch); i += 1; continue
        if ch in "}]":
            if stack:
                stack.pop()
            _drop_trailing_comma()
            out.append(ch); i += 1; continue
        out.append(ch); i += 1

    if in_str:
        out.append('"')                    # close a truncated string
    _drop_trailing_comma()
    while stack:
        out.append(stack.pop())            # close truncated objects/arrays
    return "".join(out)


def _coerce_json(raw):
    """Parse model output into a dict, repairing near-miss JSON. None if hopeless.

    A bare top-level list is wrapped as {"items": [...]} so callers can treat every
    successful parse as a dict.
    """
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, list):
        return {"items": raw}
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if not isinstance(raw, str) or not raw.strip():
        return None

    stripped = _strip_fences(raw)
    span = _extract_json_span(stripped)
    candidates = [stripped]
    # WHOLE BEFORE PART. When the reply IS an object that is merely malformed —
    # a trailing comma, the commonest slip of small local models — the longest
    # span that parses CLEANLY is something nested inside it: {"used_sources":
    # ["a.pdf"], "answer": "...",} came back as {"items": ["a.pdf"]} and the
    # answer was lost. So the repaired whole is tried before any fragment.
    if stripped.lstrip()[:1] == "{":
        candidates.append(_repair_json(stripped.strip()))
    if span and span != stripped:
        candidates.append(span)
    candidates.append(_repair_json(span or stripped))

    for cand in candidates:
        try:
            obj = json.loads(cand)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict):
            return obj
        if isinstance(obj, list):
            return {"items": obj}
    return None


def _unmangle_text(text):
    """Undo LaTeX that JSON's escape rules ate on the way in.

    "\\frac" and "\\theta" are VALID JSON, so the parse succeeds and the student
    silently gets a formfeed + "rac" / a tab + "heta" instead of maths. Formfeed and
    backspace never belong in tutor prose, so those are always restored; tab and
    carriage return are only restored when a real LaTeX command follows, so genuine
    indentation survives."""
    if not isinstance(text, str) or not any(c in text for c in _CTRL_TO_LETTER):
        return text

    def repl(m):
        letter = _CTRL_TO_LETTER[m.group(1)]
        rest = m.group(2)
        if letter in "fb" or _is_latex_command(letter, rest):
            return "\\" + letter + rest
        return m.group(0)

    text = re.sub(r"([\x0c\x08])([a-zA-Z]*)", repl, text)
    return re.sub(r"([\t\r])([a-zA-Z]+)", repl, text)
