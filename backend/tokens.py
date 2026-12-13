"""Real token counts, so every size decision is made on the number the provider bills.

Why this exists
---------------
Every budget in the app — what fits a model's minute, how much of the student's
notes a prompt can carry, how far to trim — used to be `len(text) // 4`. That is
close on English prose (within ~10%) and badly wrong on exactly what students
study. Measured against the real tokenizer:

    maths / LaTeX        57% too low      (1.7 characters per token, not 4)
    chemistry equations  66% too low
    tables of numbers    61% too low

So a maths turn "sized to fit" was really about twice the size it was booked
at: Groq answered 413 or 429, the chain walked to the next model, and the notes
packer put in twice the material it believed it had room for.

How
---
o200k_base, the tokenizer of the gpt-oss models that make up most of the Groq
chain, counted locally with tiktoken. The vocabulary ships in the repo
(curieosity_core/vendor/tiktoken/o200k_base.tiktoken, byte-identical to OpenAI's — tiktoken
checks its SHA-256 on load) because tiktoken would otherwise download 3.6 MB on
every cold start, and a failed download would take the counter with it.

Other providers tokenize differently (Gemini runs its own vocabulary), so each
model's REAL prompt_tokens, as the provider reports them after each call, are
compared with our count and the ratio is learned per model (`learn`). A model
we have not heard from yet is counted at 1.0.

If tiktoken cannot load at all, `count` falls back to a character estimate
that knows digits and symbols cost more than letters — never to plain `// 4`.
"""
from __future__ import annotations

import functools
import os
import re
import threading
from typing import Any, Optional

_VOCAB = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "curieosity_core", "vendor", "tiktoken", "o200k_base.tiktoken")
_URL = "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken"

_enc = None
_enc_failed = False
_lock = threading.Lock()

# Chat formatting the provider wraps around each message (role markers, the
# start/end tokens) — counted here so a ten-message prompt is not ten small
# undercounts. The learned per-model ratio absorbs whatever this misses.
PER_MESSAGE = 4
PER_REQUEST = 3


def _load():
    """The o200k encoder, from the vendored file. None if it cannot be had."""
    global _enc, _enc_failed
    if _enc is not None or _enc_failed:
        return _enc
    with _lock:
        if _enc is not None or _enc_failed:
            return _enc
        try:
            import tiktoken
            import tiktoken_ext.openai_public as pub
            real = pub.load_tiktoken_bpe

            # tiktoken's own constructor (pattern, special tokens), with the
            # vocabulary read from disk instead of the network. Its hash check
            # still runs against the file we ship.
            def _local(url, *a, **kw):
                return real(_VOCAB if url == _URL else url, *a, **kw)
            pub.load_tiktoken_bpe = _local
            try:
                spec = pub.o200k_base()
            finally:
                pub.load_tiktoken_bpe = real
            _enc = tiktoken.Encoding(**spec)
        except Exception as e:  # noqa: BLE001
            _enc_failed = True
            print("TOKENS: real tokenizer unavailable, estimating instead —", repr(e)[:200])
    return _enc


def warm() -> None:
    """Load the vocabulary off the request path (~0.4 s, once per instance)."""
    threading.Thread(target=_load, name="tokens-warm", daemon=True).start()


# Characters that cost about a token each: digits (o200k groups at most three),
# maths and chemistry symbols, brackets, sub/superscripts, non-Latin script.
_DENSE = re.compile(r"[0-9\\^_{}\[\]()=+\-*/<>|$%&@#~`→←⇒≤≥≠±×÷∑∫√π∞°₀-₉⁰-⁹⁻]|[^\x00-\x7F]")


def _estimate(text: str) -> int:
    dense = len(_DENSE.findall(text))
    return max(1, (len(text) - dense) // 4 + int(dense * 0.75))


def count(text: Any) -> int:
    """Tokens in `text` (str, a message dict, or a list of either)."""
    if not text:
        return 0
    if isinstance(text, (list, tuple)):
        return sum(count(t) for t in text)
    if isinstance(text, dict):
        return count(text.get("content", ""))
    return _count_str(text if isinstance(text, str) else str(text))


# The same system prompt and the same notes are measured over and over in one
# turn (every trim pass re-measures every message), so counts are remembered.
@functools.lru_cache(maxsize=1024)
def _count_str(s: str) -> int:
    enc = _load()
    if enc is None:
        return _estimate(s)
    try:
        return len(enc.encode_ordinary(s))
    except Exception:  # noqa: BLE001
        return _estimate(s)


# ── What each provider ACTUALLY bills, relative to our count ────────────────
_ratio: dict = {}
_MIN_RATIO, _MAX_RATIO = 0.6, 1.8


def _bare(model: str) -> str:
    m = re.match(r"^k\d+:(.+)$", str(model or ""))
    return m.group(1) if m else str(model or "")


def ratio(model: Optional[str]) -> float:
    return _ratio.get(_bare(model), 1.0) if model else 1.0


def messages(msgs, model: Optional[str] = None) -> int:
    """Tokens a list of chat messages will be billed as, on `model` if known."""
    msgs = msgs or []
    base = sum(count(m) for m in msgs) + PER_MESSAGE * len(msgs) + (PER_REQUEST if msgs else 0)
    r = ratio(model)
    return base if r == 1.0 else int(base * r + 0.5)


def learn(model: str, msgs, billed: int) -> None:
    """Fold one response's real prompt_tokens into `model`'s ratio.

    A moving average, so one odd response cannot swing it, clamped so a bad
    usage block cannot make every prompt look half or double its size."""
    try:
        billed = int(billed or 0)
        ours = messages(msgs)          # raw, unscaled
        if billed <= 0 or ours < 50:
            return
        seen = max(_MIN_RATIO, min(_MAX_RATIO, billed / ours))
        key = _bare(model)
        old = _ratio.get(key)
        _ratio[key] = round(seen if old is None else old * 0.8 + seen * 0.2, 4)
    except Exception:  # noqa: BLE001
        pass


def chars_per_token(text: str) -> float:
    """How many characters of THIS text make a token — to turn a token budget
    into a character budget for text that is cut by characters (the notes)."""
    s = str(text or "")
    if len(s) < 40:
        return 4.0
    n = count(s)
    return max(1.0, min(6.0, len(s) / max(1, n)))


def stats() -> dict:
    """For the admin view: which counter is live and what has been learned."""
    return {"tokenizer": "o200k_base (tiktoken)" if _load() is not None else "estimate (tiktoken unavailable)",
            "ratios": dict(_ratio)}
