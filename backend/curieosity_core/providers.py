"""Calling a model: local or with your own keys, one provider after another.

Every provider is spoken to the same way — OpenAI-compatible chat completions —
except Ollama, which gets its native /api/chat. That is on purpose: Ollama's
OpenAI endpoint cannot set the context window, and its default (a few thousand
tokens) is smaller than the tutor's system prompt. Through the compatible
endpoint the start of the prompt would be cut off SILENTLY and the model would
answer without its instructions. The native API takes `num_ctx`.

A call walks the provider chain in order. Anything that says "not now" — the
server is not running, a 429, a 5xx, a timeout — moves on to the next provider;
a 400 is retried once without the optional extras (JSON mode, reasoning
switches) before giving up on that provider, because small local servers reject
parameters they do not know.

Every call is logged to `trace` (agent, provider, model, tokens in/out, time),
which `curieosity --debug` prints, the CLI's version of the web app's debug mode.
"""
from __future__ import annotations

import os
import re
import time
from typing import Optional

import httpx

from . import config
from .jsonfix import _coerce_json, _strip_reasoning

try:                                   # real token counts when tiktoken is installed
    import tokens as _tok
except Exception:  # noqa: BLE001
    _tok = None

# Models that narrate their thinking. Their working must never reach a student.
# Gemini 2.5 and later think by default too, and on the OpenAI-compatible endpoint their
# thinking comes out of max_tokens: a 700-token budget could all go on thinking.
_REASONING_HINTS = ("qwen", "gpt-oss", "deepseek-r1", "magistral", "gemma", "gemini", "o1", "o3",
                    "gpt-5")

# Thinking models spend part of max_tokens thinking, even when the thinking is
# hidden. Every max_tokens in the code is the room for the ANSWER; a thinking
# model gets this much more on top, and its thinking is turned down to "low".
THINK_HEADROOM = 1024


def thinks(model: str) -> bool:
    return any(h in str(model or "").lower() for h in _REASONING_HINTS)


EMBED_RETRY_AFTER = 30 * 60      # after a failed model download, wait this long before trying again


def _failure_path() -> str:
    return os.path.join(config.MODELS_DIR, ".download_failed")


def _embed_failed(err: str) -> None:
    try:
        os.makedirs(config.MODELS_DIR, exist_ok=True)
        with open(_failure_path(), "w", encoding="utf-8") as f:
            f.write(f"{time.time()}\n{err[:300]}")
    except OSError:
        pass


def _embed_failure() -> str:
    """Why the local embedder is paused after a failed download, or ""."""
    try:
        with open(_failure_path(), encoding="utf-8") as f:
            at, _, err = f.read().partition("\n")
        left = float(at) + EMBED_RETRY_AFTER - time.time()
    except (OSError, ValueError):
        return ""
    if left <= 0:
        return ""
    return (f"the model download failed ({err.strip()[:120]}); paused for {int(left // 60) + 1} more "
            f"min so commands don't stall — `curieosity doctor --retry-embedder` to try now")


def clear_embed_failure() -> None:
    try:
        os.remove(_failure_path())
    except OSError:
        pass


def _no_pixels(messages):
    """The messages for the trace file, with pictures replaced by their size (not megabytes of base64)."""
    out = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            c = [dict(part, image_url={"url": f"<image, {len(part['image_url']['url']) * 3 // 4 // 1024} KB>"})
                 if part.get("type") == "image_url" else part for part in c]
            m = dict(m, content=c)
        out.append(m)
    return out


def _ollama_message(m):
    """Ollama takes pictures as a separate "images" list of plain base64."""
    c = m.get("content")
    if not isinstance(c, list):
        return m
    text = " ".join(str(p.get("text", "")) for p in c if p.get("type") == "text")
    imgs = [p["image_url"]["url"].split(",", 1)[-1] for p in c if p.get("type") == "image_url"]
    return dict(m, content=text, images=imgs)


def _safe(fn, *a):
    try:
        fn(*a)
    except Exception:      # noqa: BLE001 — a display bug must never break a call
        pass


class NoModel(RuntimeError):
    """No provider in the chain could answer."""


def _count(msgs) -> int:
    if any(isinstance(m.get("content"), list) for m in msgs):     # a picture: its text + ~1,500 per image
        n = 0
        for m in msgs:
            c = m.get("content")
            parts = c if isinstance(c, list) else [{"type": "text", "text": str(c or "")}]
            for part in parts:
                n += 1500 if part.get("type") == "image_url" else len(str(part.get("text", ""))) // 4
        return n
    if _tok is not None:
        try:
            return _tok.messages(msgs)
        except Exception:  # noqa: BLE001
            pass
    return sum(len(str(m.get("content", ""))) for m in msgs) // 4


class LLM:
    def __init__(self, cfg: Optional[dict] = None, *, timeout: float = 180.0):
        self.cfg = cfg if cfg is not None else config.load()
        self.chain = [p for p in self.cfg.get("providers") or [] if p.get("enabled", True)]
        # A provider set up before vision existed gets its preset's vision model.
        self.chain = [dict(p, vision=config.PRESETS.get(p.get("name"), {}).get("vision", ""))
                      if "vision" not in p else p for p in self.chain]
        # Models a provider has since retired, swapped for their replacement in saved setups.
        self.chain = [dict(p, **{k: config.RETIRED.get(p.get(k), p.get(k))
                                 for k in ("small", "large", "vision") if p.get(k)}) for p in self.chain]
        # Swap tests: CURIEOSITY_SMALL / CURIEOSITY_LARGE put another model in that tier for this
        # run only (config.json is untouched), e.g. CURIEOSITY_SMALL=openai/gpt-oss-120b.
        for tier in ("small", "large"):
            m = os.environ.get(f"CURIEOSITY_{tier.upper()}")
            if m:
                self.chain = [dict(p, **{tier: m}) for p in self.chain]
        self._saved = 0                 # how much of trace tracefile.save has written
        self.timeout = timeout
        self.trace: list = []           # one dict per call, for --debug
        self._no_extras: set = set()    # (provider, model) that rejected optional params
        self._down: dict = {}           # (provider, model or "*") -> time it may be retried
        self._why: dict = {}            # the same key -> why it's paused, in words
        self._cap: dict = {}            # (provider, model) -> most tokens one request may be
        self._scale: dict = {}          # (provider, model) -> its token count / ours, seen in a 413
        self._out_cap: dict = {}        # (provider, model) -> most output room one request may ask for
        self.on_event = None            # callback for live events (the CLI's step view)
        for p in self.chain:            # allowances known in advance (Groq's free tier: 8,000/min)
            tpm = p.get("tpm") or config.PRESETS.get(p.get("name"), {}).get("tpm")
            if tpm:
                for m in self._models(p, "small") + self._models(p, "large"):
                    self._cap.setdefault((p.get("name", "?"), m), int(tpm))

    # ── chat ────────────────────────────────────────────────────────────────
    def text(self, agent: str, tier: str, messages: list, *, max_tokens: int = 900,
             temperature: float = 0.2, stream=None, compact: str = "") -> str:
        """`compact`: a shorter system prompt to send instead where the model's per-minute
        allowance is small, so the notes, not the instructions, get the room."""
        return self._call(agent, tier, messages, json_mode=False,
                          max_tokens=max_tokens, temperature=temperature, stream=stream, compact=compact)

    def json(self, agent: str, tier: str, messages: list, *, max_tokens: int = 900,
             temperature: float = 0.2, stream=None) -> Optional[dict]:
        """A JSON object from the model, repaired if need be; None if unreadable.

        stream: called with each piece of the raw output as it arrives, and with
        None when what came so far must be thrown away (a retry, another provider)."""
        raw = self._call(agent, tier, messages, json_mode=True,
                         max_tokens=max_tokens, temperature=temperature, stream=stream)
        obj = _coerce_json(raw)
        if obj is None and self.trace:
            self.trace[-1]["parse"] = "unreadable JSON"
        return obj

    def fields(self, agent: str, tier: str, messages: list, keys, *, rest: str = "", max_tokens: int = 900,
               temperature: float = 0.2, stream=None) -> dict:
        """A reply of labelled lines ("SKILL: documents"), read into {key: value} (see fields.py).
        {} when nothing readable came back."""
        from . import fields as fx
        raw = self._call(agent, tier, messages, json_mode=False, max_tokens=max_tokens,
                         temperature=temperature, stream=stream)
        got = fx.fields(raw, keys, rest=rest)
        if not got and self.trace:
            self.trace[-1]["parse"] = "no labelled lines in the reply"
        return got

    def blocks(self, agent: str, tier: str, messages: list, keys, start: str, *, max_tokens: int = 900,
               temperature: float = 0.2) -> list:
        """A reply of repeated labelled blocks (FRONT / BACK, FRONT / BACK…) -> [{key: value}]."""
        from . import fields as fx
        raw = self._call(agent, tier, messages, json_mode=False, max_tokens=max_tokens,
                         temperature=temperature)
        got = fx.blocks(raw, keys, start)
        if not got and self.trace and str(raw or "").strip() and "NONE" not in str(raw).upper():
            self.trace[-1]["parse"] = "no labelled blocks in the reply"
        return got

    def _call(self, agent, tier, messages, *, json_mode, max_tokens, temperature, stream=None,
              _only=None, compact: str = "") -> str:
        if not self.chain:
            raise NoModel("No model is set up. Run `curieosity setup` first.")
        errors = []
        waits = []          # (seconds, provider, model, error): per-minute limits worth waiting out
        targets = [(p, m) for p in self.chain for m in self._models(p, tier)]
        if _only:
            targets = [(p, m) for p, m in targets if (p.get("name", "?"), m) == _only]
        for ti, (p, model) in enumerate(targets):
            name = p.get("name", "?")
            paused = self._paused(name, model)
            if paused:
                errors.append(f"{name} · {model}: {paused}")
                self.emit(kind="skip", agent=agent, provider=name, model=model, reason=paused)
                continue
            # Is there another model to go to if this one is rate-limited? Then a long wait
            # isn't worth it: switch instead.
            more = any(not self._paused(q.get("name", "?"), m) for q, m in targets[ti + 1:])
            t0 = time.time()
            room = max_tokens + (THINK_HEADROOM if thinks(model) else 0)
            out_cap = self._out_cap.get((name, model))
            if out_cap:
                room = min(room, out_cap)
            rec = {"agent": agent, "provider": name, "model": model, "tier": tier,
                   "in_tokens": _count(messages), "messages": _no_pixels(messages),
                   "max_tokens": room, "answer_budget": max_tokens,
                   "temperature": temperature, "json_mode": json_mode}
            # A model whose whole per-minute allowance we already know (from its rate-limit
            # headers or an earlier 413) gets a request trimmed to fit it BEFORE sending,
            # instead of a 413 first.
            sent = messages
            cap = self._cap.get((name, model))
            if compact and cap and cap <= SMALL_ALLOWANCE and messages and messages[0].get("role") == "system":
                # A small allowance: the long instructions would leave no room for the notes.
                sent = [dict(messages[0], content=compact)] + list(messages[1:])
                rec["compact"] = True
            if cap:
                sent, room = self._fit(agent, name, sent, model, room, cap, rec)
                rec["max_tokens"] = room
            self.emit(kind="start", agent=agent, provider=name, model=model, in_tokens=rec["in_tokens"])
            out = usage = None
            trims = flaky = 0
            for attempt in range(MAX_RATE_RETRIES + MAX_TRIMS + SERVER_RETRIES + 1):
                try:
                    out, usage = self._once(p, model, sent, json_mode, room, temperature,
                                            self._streamer(stream))
                    break
                except _Skip as e:
                    # Bigger than the model's whole per-minute allowance (Groq's 413, or a 429
                    # that says so): it can never be sent as is. Remember the limit, cut the
                    # history and the notes down to fit, and send it again.
                    # A 503 or a dropped connection is usually gone a moment later: back off and
                    # try the same model again before moving on (three in a row used to fail the
                    # whole turn within a second).
                    if e.server_error and flaky < SERVER_RETRIES:
                        flaky += 1
                        if stream is not None:
                            _safe(stream, None)
                        pause = SERVER_BACKOFF * (2 ** (flaky - 1))
                        self.emit(kind="wait", agent=agent, provider=name, seconds=int(pause + 0.99),
                                  reason=f"{e} — trying again", detail="")
                        time.sleep(pause)
                        continue
                    if e.out_limit and room > e.out_limit * 0.9 and trims < MAX_TRIMS:
                        trims += 1
                        room = self._out_cap[(name, model)] = int(e.out_limit * 0.9)
                        rec["max_tokens"] = room
                        continue
                    if e.never_fits and e.limit and trims < MAX_TRIMS:
                        trims += 1
                        self._cap[(name, model)] = e.limit
                        smaller, room = self._fit(agent, name, sent, model, room, e.limit, rec, asked=e.asked)
                        if smaller is not sent:
                            sent = smaller
                            continue
                    # A short rate-limit wait is cheaper than failing the turn: wait it
                    # out, visibly, and try the same call again. A prompt bigger than the
                    # model's whole per-minute allowance can never fit, so never wait for that.
                    if (e.wait and e.wait <= (SHORT_WAIT if more else MAX_RATE_WAIT) and not e.never_fits
                            and attempt - trims - flaky < MAX_RATE_RETRIES and not _only
                            and agent not in NO_WAIT_AGENTS):
                        self._wait(agent, name, e)
                        continue
                    if stream is not None:
                        _safe(stream, None)          # whatever arrived from this one is void
                    rec.update(ms=int((time.time() - t0) * 1000), error=str(e), detail=e.detail)
                    self.trace.append(rec)
                    self.emit(kind="error", agent=agent, provider=name, model=model,
                              ms=rec["ms"], error=str(e), detail=e.detail)
                    errors.append(f"{name} · {model}: {e}" + (f" ({e.detail})" if e.detail else ""))
                    # skipped for another model, not waited for yet: maybe worth one wait at the end
                    if (not e.never_fits and attempt == trims + flaky
                            and e.pause_why in ("per-minute limit reached", "rate limited")):
                        waits.append((e.wait or 20.0, name, model, e))
                    if e.cool:
                        key = (name, "*" if e.whole_provider else model)
                        self._down[key] = time.time() + e.cool
                        self._why[key] = e.pause_why or str(e)
                    if more:
                        self.emit(kind="retry", agent=agent, provider=name,
                                  reason=f"{model} unavailable — trying another model")
                    break
            if out is None and usage is None:
                continue
            # Ran out of room: a half answer is worse than a slower whole one. Try
            # once more with twice the room; never show the cut-off one if it works.
            # Also when it came back empty after thinking through most of its room: some
            # providers report that as an ordinary stop.
            thought = int((((usage or {}).get("completion_tokens_details") or {}).get("reasoning_tokens")) or 0)
            starved = not str(out or "").strip() and thought >= 0.6 * room
            if (usage or {}).get("_finish") == "length" or starved:
                self.emit(kind="retry", agent=agent, provider=name,
                          reason=f"ran out of room at {room} tokens — trying again with {room * 2}")
                try:
                    if stream is not None:
                        _safe(stream, None)
                    again = sent
                    cap = self._cap.get((name, model))
                    if cap:                          # twice the room may not fit the allowance
                        again, _r = self._fit(agent, name, sent, model, room * 2, cap, {})
                    out2, usage2 = self._once(p, model, again, json_mode, room * 2, temperature,
                                              self._streamer(stream))
                    rec["first_try"] = {"output": out, "finish": "length", "max_tokens": room}
                    out, usage, rec["max_tokens"] = out2, usage2, room * 2
                except _Skip:
                    pass
            out = _strip_reasoning(out or "").strip()
            rec.update(ms=int((time.time() - t0) * 1000), output=out,
                       out_tokens=(usage or {}).get("completion_tokens")
                       or (_tok.count(out) if _tok else len(out) // 4),
                       billed_in=(usage or {}).get("prompt_tokens"),
                       limits=(usage or {}).get("_limits"),
                       finish=(usage or {}).get("_finish"),
                       usage={k: v for k, v in (usage or {}).items() if not k.startswith("_")},
                       raw_len=len(out or ""))
            self.trace.append(rec)
            self.emit(kind="done", agent=agent, provider=name, model=model, ms=rec["ms"],
                      in_tokens=rec.get("billed_in") or rec["in_tokens"], out_tokens=rec["out_tokens"],
                      limits=rec.get("limits"))
            if _tok is not None and rec.get("billed_in"):
                _tok.learn(model, sent, rec["billed_in"])
            tpm = (rec.get("limits") or {}).get("tpm_limit")
            if tpm:
                self._cap[(name, model)] = tpm      # the allowance, from its own headers
            return out
        # Every model was only out of its per-minute allowance: that comes back within the
        # minute, so wait for the soonest one (visibly) rather than fail what the student asked for.
        if waits and not _only and agent not in NO_WAIT_AGENTS:
            secs, name, model, e = min(waits, key=lambda w: w[0])
            if secs <= MAX_RATE_WAIT:
                e.wait = secs
                self._wait(agent, name, e)
                self._down.pop((name, model), None)
                try:
                    return self._call(agent, tier, messages, json_mode=json_mode, max_tokens=max_tokens,
                                      temperature=temperature, stream=stream, _only=(name, model),
                                      compact=compact)
                except NoModel as again:
                    errors.append(str(again).replace("Every model failed — ", ""))
        raise NoModel("Every model failed — " + "; ".join(errors[-4:]))

    def _fit(self, agent, provider, messages, model, room, limit, rec, asked=0):
        """-> (messages, room) that fit in `limit` tokens between them.

        The order things give way in: older chat first, then the room kept for the answer
        (down to MIN_ROOM), then the notes, but never below NOTES_FLOOR characters. Only if
        nothing else works are the notes cut further (the old behaviour, and what used to
        happen first: a turn on Groq's free tier was sent with 0-211 characters of notes).
        `asked`, when the provider said how big the request was, corrects our count."""
        margin = max(200, limit // 20)
        have = _count(messages)
        theirs = (asked - room) if asked > room else 0       # the provider's count of the input
        if theirs and have:
            scale = theirs / have
            self._scale[(provider, model)] = scale           # how it counts, for next time
        else:
            scale = self._scale.get((provider, model)) or (_tok.ratio(model) if _tok is not None else 1.0)
        def target_for(r):
            t = int((limit - margin - r) / max(scale, 0.1))
            return min(t, int(have * 0.85)) if asked else t   # it said no: shrink for real
        if have <= target_for(room) and not asked:
            return messages, room
        rooms = [room] + [r for r in (int(room * 0.75), MIN_ROOM) if r < room]
        smaller = None
        for r in rooms:
            smaller = _shrink(messages, target_for(r), floor=NOTES_FLOOR)
            if smaller is not None:
                room = r
                break
        if smaller is None:
            room = rooms[-1]
            smaller = _shrink(messages, target_for(room))
        if smaller is None:
            return messages, room
        cut = have - _count(smaller)
        rec.update(trimmed={"from": have, "to": have - cut, "limit": limit},
                   in_tokens=have - cut, messages=_no_pixels(smaller))
        self.emit(kind="retry" if asked else "trim", agent=agent, provider=provider,
                  reason=f"too big for {model}'s {limit:,} tokens/min — trimmed older chat "
                         f"and notes by ~{cut:,} tokens")
        return smaller, room

    def _models(self, p, tier) -> list:
        """The models of one provider to try for `tier`, in order: the tier's own, then the
        provider's other text models (each has its own rate limits, so when one is used up
        the next can still answer). Pictures only ever go to a model that can see."""
        if tier == "vision":
            return [p["vision"]] if p.get("vision") else []
        first = p.get(tier) or p.get("large") or p.get("small")
        spare = p.get("spare")
        if spare is None:
            spare = config.PRESETS.get(p.get("name"), {}).get("spare", [])
        out = []
        for m in [first, p.get("large"), p.get("small"), *spare]:
            if m and m not in out:
                out.append(m)
        return out

    def _paused(self, name, model) -> str:
        """Why this provider/model is paused right now, in words, or ""."""
        now = time.time()
        for key in ((name, "*"), (name, model)):
            until = self._down.get(key, 0)
            if until > now:
                return f"{self._why.get(key) or 'paused after an earlier failure'} ({_in(until - now)})"
        return ""

    # ── pictures ────────────────────────────────────────────────────────────
    def can_see(self) -> bool:
        return any(p.get("vision") for p in self.chain)

    def see(self, data_url: str, system: str, ask: str, max_tokens: int = 900) -> str:
        """What a vision model reads in one picture (a data: URL). Raises NoModel if none can."""
        if not self.can_see():
            raise NoModel("No vision model is set up (`curieosity setup` with Gemini or Groq adds one).")
        out = self._call("vision", "vision", [
            {"role": "system", "content": system},
            {"role": "user", "content": [{"type": "text", "text": ask},
                                         {"type": "image_url", "image_url": {"url": data_url}}]}],
            json_mode=False, max_tokens=max_tokens, temperature=0.0)
        if not str(out or "").strip():
            raise NoModel("the vision model returned nothing")
        return out

    def _streamer(self, stream):
        """Wrap the caller's stream callback so a bug in it can't break the call;
        the first piece also tells the step view the answer has started."""
        if stream is None:
            return None
        first = [True]

        def on(piece):
            if first[0]:
                first[0] = False
                self.emit(kind="first_token")
            _safe(stream, piece)
        return on

    # ── telling the CLI what is happening, as it happens ────────────────────
    def emit(self, **ev):
        """Send a live event to whoever is watching (the CLI's step view). Never raises."""
        cb = getattr(self, "on_event", None)
        if cb:
            ev.setdefault("t", time.time())
            try:
                cb(ev)
            except Exception:  # noqa: BLE001 — a display bug must never break a turn
                pass

    def _wait(self, agent, provider, e):
        end = time.time() + e.wait
        while True:
            left = end - time.time()
            if left <= 0:
                break
            self.emit(kind="wait", agent=agent, provider=provider, seconds=int(left + 0.99),
                      reason=str(e), detail=e.detail)
            time.sleep(min(1.0, left))
        self.emit(kind="retry", agent=agent, provider=provider)

    def _once(self, p, model, messages, json_mode, max_tokens, temperature, stream=None):
        """One request to one provider. Retries once without extras on a 400."""
        extras = (p.get("name"), model) not in self._no_extras
        for attempt in (0, 1):
            try:
                if p.get("kind") == "ollama":
                    return self._ollama(p, model, messages, json_mode, max_tokens,
                                        temperature, extras, stream)
                return self._openai(p, model, messages, json_mode, max_tokens, temperature, extras,
                                    stream)
            except httpx.HTTPStatusError as e:
                code = e.response.status_code
                if code == 400 and extras and attempt == 0:
                    self._no_extras.add((p.get("name"), model))
                    extras = False
                    continue
                if code == 429:
                    raise _rate_limited(e.response)
                if code == 413:
                    raise _too_large(e.response)
                if code in (401, 403):
                    raise _Skip(_refused(code, e.response), cool=3600, whole_provider=True,
                                pause_why="the key was refused")
                if code == 404:
                    if p.get("kind") == "ollama":
                        raise _Skip(f"model {model!r} isn't downloaded — run: ollama pull {model}"
                                    "   (`ollama list` shows what you have)")
                    raise _Skip(f"model {model!r} not found ({code})")
                raise _Skip(f"HTTP {code}" + (f": {_provider_says(e.response)}" if _provider_says(e.response) else ""),
                            cool=10 if code >= 500 else 0, pause_why="the server had an error",
                            server_error=code >= 500)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                raise _Skip("not reachable — is it running?", cool=60, whole_provider=True,
                            pause_why="not reachable")
            except httpx.TimeoutException:
                raise _Skip("timed out", cool=0)
            except httpx.TransportError as e:            # the connection dropped mid-answer
                raise _Skip(f"connection dropped ({type(e).__name__})", cool=0, server_error=True)
        raise _Skip("rejected the request")

    def _openai(self, p, model, messages, json_mode, max_tokens, temperature, extras, stream=None):
        body = {"model": model, "messages": messages, "max_tokens": max_tokens,
                "temperature": temperature}
        if stream is not None:
            body["stream"] = True
        if extras:
            # JSON mode and streaming don't mix on every provider (Groq validates the
            # whole object first). Streamed calls ask for JSON in the prompt only, and
            # jsonfix reads what comes back.
            if json_mode and stream is None:
                body["response_format"] = {"type": "json_object"}
            if stream is not None:
                body["stream_options"] = {"include_usage": True}
            if "gpt-oss" in model or "gemini" in model:
                # Hiding the thinking does not stop it, or its cost: turn it down.
                body["reasoning_effort"] = "low"
            if "groq.com" in p.get("base_url", "") and thinks(model):
                if "gpt-oss" in model:
                    body["include_reasoning"] = False
                else:
                    body["reasoning_format"] = "hidden"
        headers = {"Content-Type": "application/json"}
        key = config.key_for(p)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        url = p["base_url"].rstrip("/") + "/chat/completions"
        if stream is not None:
            return self._openai_stream(url, body, headers, stream)
        r = httpx.post(url, json=body, headers=headers, timeout=self.timeout)
        r.raise_for_status()
        data = r.json()
        choice = (data.get("choices") or [{}])[0]
        usage = dict(data.get("usage") or {})
        usage["_limits"] = _limits_from(r.headers)
        usage["_finish"] = choice.get("finish_reason")
        return (choice.get("message") or {}).get("content") or "", usage

    def _openai_stream(self, url, body, headers, stream):
        """Server-sent events: one `data: {...}` line per piece, then `data: [DONE]`."""
        import json as _json
        parts, usage, finish = [], {}, None
        with httpx.stream("POST", url, json=body, headers=headers, timeout=self.timeout) as r:
            if r.status_code >= 400:
                r.read()
                r.raise_for_status()
            limits = _limits_from(r.headers)
            for line in r.iter_lines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = _json.loads(data)
                except ValueError:
                    continue
                if obj.get("error"):
                    raise _Skip(f"error mid-answer: {str(obj['error'])[:160]}")
                u = obj.get("usage") or (obj.get("x_groq") or {}).get("usage")
                if u:
                    usage = dict(u)
                for ch in obj.get("choices") or []:
                    piece = (ch.get("delta") or {}).get("content")
                    if piece:
                        parts.append(piece)
                        stream(piece)
                    if ch.get("finish_reason"):
                        finish = ch["finish_reason"]
        usage["_limits"] = limits
        usage["_finish"] = finish
        return "".join(parts), usage

    def _ollama(self, p, model, messages, json_mode, max_tokens, temperature, extras, stream=None):
        messages = [_ollama_message(m) for m in messages]
        body = {"model": model, "messages": messages, "stream": stream is not None,
                "options": {"num_ctx": int(p.get("num_ctx") or 16384),
                            "temperature": temperature, "num_predict": max_tokens}}
        if extras:
            if json_mode:
                body["format"] = "json"
            if thinks(model):
                # gpt-oss cannot switch thinking off, only down; the rest can.
                body["think"] = "low" if "gpt-oss" in model else False
        url = p["base_url"].rstrip("/") + "/api/chat"
        if stream is not None:
            import json as _json
            parts, data = [], {}
            with httpx.stream("POST", url, json=body, timeout=self.timeout) as r:
                if r.status_code >= 400:
                    r.read()
                    r.raise_for_status()
                for line in r.iter_lines():
                    try:
                        obj = _json.loads(line)
                    except ValueError:
                        continue
                    piece = (obj.get("message") or {}).get("content")
                    if piece:
                        parts.append(piece)
                        stream(piece)
                    if obj.get("done"):
                        data = obj
            return "".join(parts), {"prompt_tokens": data.get("prompt_eval_count"),
                                    "completion_tokens": data.get("eval_count"),
                                    "_finish": data.get("done_reason")}
        r = httpx.post(url, json=body, timeout=self.timeout)
        r.raise_for_status()
        data = r.json()
        usage = {"prompt_tokens": data.get("prompt_eval_count"),
                 "completion_tokens": data.get("eval_count"),
                 "_finish": data.get("done_reason")}
        return (data.get("message") or {}).get("content") or "", usage

    # ── embeddings ──────────────────────────────────────────────────────────
    # Stored vectors are tagged with embed_model(), and search only compares
    # vectors with the same tag, so switching embedder never mixes two spaces:
    # passages embedded by the old one just stop counting until re-embedded.
    def _embedder(self) -> dict:
        e = self.cfg.get("embedder") or {}
        e = dict(e) if isinstance(e, dict) else {"kind": str(e)}
        if os.environ.get("CURIEOSITY_EMBEDDER"):          # local | provider | none (tests use this)
            e["kind"] = os.environ["CURIEOSITY_EMBEDDER"]
        return e

    def local_embed_status(self) -> str:
        """'ok', or why the local embedder can't run, for doctor and add."""
        import importlib.util
        if importlib.util.find_spec("fastembed") is None:
            return "fastembed isn't installed in this Python"
        if importlib.util.find_spec("onnxruntime") is None:
            return "fastembed is installed but onnxruntime (what runs the model) isn't"
        failed = _embed_failure()
        if failed:
            return failed
        return "ok"

    def embed_model(self) -> str:
        """The tag of the embedder in use (`local/<model>` or `provider/model`), or ""."""
        e = self._embedder()
        kind = e.get("kind") or "local"
        if kind == "none":
            return ""
        if kind == "local":
            if self.local_embed_status() == "ok":
                return "local/" + str(e.get("model") or config.LOCAL_EMBED_MODEL).split("/")[-1]
            # not installed: fall through to a provider's embeddings, if any
        for p in self.chain:
            if p.get("embed"):
                return f"{p.get('name')}/{p['embed']}"
        return ""

    def _local_model(self):
        if getattr(self, "_fastembed", None) is None:
            from fastembed import TextEmbedding
            name = str(self._embedder().get("model") or config.LOCAL_EMBED_MODEL)
            os.makedirs(config.MODELS_DIR, exist_ok=True)
            self._fastembed = TextEmbedding(model_name=name, cache_dir=config.MODELS_DIR)
        return self._fastembed

    def embed(self, texts: list, query: bool = False) -> Optional[list]:
        """One vector per text from the embedder in use. None when there is none,
        or it failed — search then runs on keywords alone. `query` marks a search
        question rather than a passage (BGE embeds the two slightly differently)."""
        tag = self.embed_model()
        if not tag:
            return None
        if tag.startswith("local/"):
            t0 = time.time()
            try:
                m = self._local_model()
                vecs = list(m.query_embed(list(texts)) if query else m.embed(list(texts)))
                return [[float(x) for x in v] for v in vecs]
            except Exception as e:  # noqa: BLE001
                self.trace.append({"agent": "embed", "provider": "local", "model": tag[6:],
                                   "error": str(e)[:200], "ms": int((time.time() - t0) * 1000)})
                # Remember it, so the next commands don't each sit through the same
                # failed download (about a minute of retries every time).
                if getattr(self, "_fastembed", None) is None:
                    _embed_failed(str(e))
                return None
        for p in self.chain:
            m = p.get("embed")
            if not m or self._paused(p.get("name"), "*"):
                continue
            try:
                if p.get("kind") == "ollama":
                    r = httpx.post(p["base_url"].rstrip("/") + "/api/embed",
                                   json={"model": m, "input": texts}, timeout=self.timeout)
                    r.raise_for_status()
                    return r.json().get("embeddings")
                headers = {"Content-Type": "application/json"}
                key = config.key_for(p)
                if key:
                    headers["Authorization"] = f"Bearer {key}"
                r = httpx.post(p["base_url"].rstrip("/") + "/embeddings",
                               json={"model": m, "input": texts}, headers=headers,
                               timeout=self.timeout)
                r.raise_for_status()
                return [d["embedding"] for d in sorted(r.json()["data"], key=lambda d: d["index"])]
            except Exception as e:  # noqa: BLE001
                self.trace.append({"agent": "embed", "provider": p.get("name"), "model": m,
                                   "error": str(e)[:200], "ms": 0})
                continue
        return None

    # ── health ──────────────────────────────────────────────────────────────
    def ping(self, p: dict) -> str:
        """'ok' or why not, for `curieosity doctor` and setup."""
        try:
            if p.get("kind") == "ollama":
                r = httpx.get(p["base_url"].rstrip("/") + "/api/tags", timeout=5)
                r.raise_for_status()
                have = {m.get("name") for m in r.json().get("models", [])}
                have |= {n.split(":")[0] for n in have if n.endswith(":latest")}
                missing = [m for m in {p.get("small"), p.get("large"), p.get("embed")}
                           if m and m not in have]
                return "ok" if not missing else "running, but not pulled: " + ", ".join(
                    sorted(missing)) + "  (ollama pull <name>)"
            headers = {}
            key = config.key_for(p)
            if key:
                headers["Authorization"] = f"Bearer {key}"
            elif p.get("key_env"):
                return f"no key (set {p['key_env']} or run `curieosity setup`)"
            r = httpx.get(p["base_url"].rstrip("/") + "/models", headers=headers, timeout=8)
            if r.status_code in (401, 403):
                return _refused(r.status_code, r)
            if r.status_code >= 400:
                said = _provider_says(r)
                return f"the server said no (HTTP {r.status_code}" + (f": {said[:160]}" if said else "") + ")"
            return "ok"
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return "not reachable — is it running?"
        except httpx.TimeoutException:
            return "no answer in time — is the address right?"
        except Exception as e:  # noqa: BLE001
            return f"couldn't check it ({type(e).__name__}: {' '.join(str(e).split())[:100]})"


def _provider_says(resp) -> str:
    """The provider's own error message, short and on one line ("" if none)."""
    try:
        err = resp.json().get("error")
        msg = err.get("message") if isinstance(err, dict) else err
    except Exception:  # noqa: BLE001 — an HTML error page (a firewall), or nothing
        msg = re.sub(r"<[^>]+>", " ", resp.text or "")
    return " ".join(str(msg or "").split())[:220]


def _refused(code: int, resp) -> str:
    """Why a provider said no, in words — 401 and 403 mean different things."""
    said = _provider_says(resp)
    low = said.lower()
    if code == 401:
        why = "key not accepted — check it's the whole key, with no quotes or spaces around it"
    elif "network" in low or "access denied" in low or "country" in low or "region" in low:
        why = ("refused because of where the request comes from (network or country), not the key — "
               "turn off any VPN or try another network")
    elif "permission" in low or "model" in low:
        why = "this key isn't allowed to use that model (check the project's model settings)"
    else:
        why = "access refused"
    return f"{why} ({code}" + (f": {said}" if said else "") + ")"


def _in(secs: float) -> str:
    """'back in about 14 min' style, for a pause."""
    secs = max(1, int(secs))
    if secs < 90:
        return f"back in {secs}s"
    if secs < 5400:
        return f"back in about {round(secs / 60)} min"
    return f"back in about {round(secs / 3600)} h"


class _Skip(Exception):
    def __init__(self, msg, cool=0, wait=0.0, detail="", never_fits=False, limit=0, asked=0,
                 whole_provider=False, pause_why="", out_limit=0, server_error=False):
        super().__init__(msg)
        self.server_error = server_error  # a 5xx or a dropped connection: often gone a moment later
        self.out_limit = out_limit    # most output tokens one request may ask for (Groq's OTPM), 0 = n/a
        self.whole_provider = whole_provider  # the key or the server is the problem, not one model
        self.pause_why = pause_why    # how a later skip should say why it's paused
        self.limit = limit            # the allowance it is too big for, in tokens (0 = unknown)
        self.asked = asked            # how big the provider says the request was
        self.cool = cool              # seconds to leave this provider alone afterwards
        self.wait = wait              # seconds the provider asked us to wait (rate limits)
        self.detail = detail          # the provider's own explanation, shortened
        self.never_fits = never_fits  # the request is bigger than the whole allowance


# A model whose whole per-minute allowance is this small (Groq's free tier: 8,000) gets the
# compact system prompt, when the caller has one.
SMALL_ALLOWANCE = 16000
# What a request gives way before its notes do: the answer room down to this, and the notes
# never below this many characters (about 600 tokens: a few passages).
MIN_ROOM = 1400
NOTES_FLOOR = 2400

# Rate limits: wait out anything up to MAX_RATE_WAIT seconds (with a visible
# countdown), at most MAX_RATE_RETRIES times per call; longer waits fail the call.
MAX_RATE_WAIT = 60
SHORT_WAIT = 10         # a per-minute wait this short is waited out even when another model could answer
MAX_RATE_RETRIES = 2
# Book-keeping after a quiz answer (naming the mistake, matching it to a gap on record):
# each has a safe fallback (kept as pending, filed new, left open), so they never sit out a
# rate limit while the student waits. That wait was up to 77s after a quiz.
NO_WAIT_AGENTS = {"diagnose", "gap_same", "gap_match"}
# A server error (5xx) or dropped connection: the same model is tried again this often,
# after SERVER_BACKOFF seconds, then twice that.
SERVER_RETRIES = 2
SERVER_BACKOFF = 1.5
# A request too big for a model's whole allowance is trimmed and resent at most this often.
MAX_TRIMS = 2

_GROQ_LIMIT = re.compile(r"on (tokens|requests) per (minute|day)[^:]*:\s*Limit (\d+), Used (\d+), Requested (\d+)",
                         re.I)
# "Request too large for model `x` … on output tokens per minute (OTPM): Limit 6000, Requested 9216"
_OTPM = re.compile(r"output tokens per minute[^:]*:\s*Limit (\d+)(?:,\s*Used (\d+))?(?:,\s*Requested (\d+))?", re.I)
_TRY_AGAIN = re.compile(r"try again in (?:(\d+)m)?([\d.]+)(ms|s)", re.I)


def _duration(s) -> float:
    """'7.66s', '1m2.5s', '450ms', '2' -> seconds."""
    s = str(s or "").strip()
    if not s:
        return 0.0
    try:
        return float(s)
    except ValueError:
        pass
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m(?!s))?(?:([\d.]+)(ms|s))?", s)
    if not m:
        return 0.0
    h, mi, num, unit = m.groups()
    secs = int(h or 0) * 3600 + int(mi or 0) * 60
    if num:
        secs += float(num) / (1000 if unit == "ms" else 1)
    return secs


def _limits_from(headers) -> dict:
    """The provider's rate-limit headers (Groq and OpenAI send these), or {}."""
    out = {}
    for key, name in (("x-ratelimit-limit-tokens", "tpm_limit"),
                      ("x-ratelimit-remaining-tokens", "tpm_left"),
                      ("x-ratelimit-limit-requests", "rpd_limit"),
                      ("x-ratelimit-remaining-requests", "rpd_left")):
        v = headers.get(key)
        if v is not None:
            try:
                out[name] = int(float(v))
            except ValueError:
                pass
    if headers.get("x-ratelimit-reset-tokens"):
        out["tpm_reset"] = _duration(headers.get("x-ratelimit-reset-tokens"))
    return out


def _rate_limited(resp) -> "_Skip":
    """Turn a 429 into a readable reason: which limit, how long to wait, and
    whether this request could ever fit."""
    try:
        msg = str((resp.json().get("error") or {}).get("message") or "")
    except Exception:  # noqa: BLE001
        msg = resp.text or ""
    wait = _duration(resp.headers.get("retry-after"))
    m = _TRY_AGAIN.search(msg)
    if m and not wait:
        wait = int(m.group(1) or 0) * 60 + float(m.group(2)) / (1000 if m.group(3) == "ms" else 1)
    o = _OTPM.search(msg)
    if o:
        limit, asked = int(o.group(1)), int(o.group(3) or 0)
        if asked > limit or "too large" in msg.lower():
            # max_tokens alone is over the cap: asking for less room fixes it, waiting never does
            return _Skip(f"asks to write more than this model may per minute ({limit:,} tokens)",
                         never_fits=True, out_limit=limit, detail="sent again with less room")
        return _Skip(f"rate limited: output tokens per minute ({limit:,})", cool=int(wait) + 1 if wait else 30,
                     wait=wait, pause_why="per-minute limit reached")
    g = _GROQ_LIMIT.search(msg)
    if g:
        what, per, limit, used, asked = g.group(1).lower(), g.group(2).lower(), *map(int, g.groups()[2:])
        unit = "tokens" if what == "tokens" else "requests"
        if what == "tokens" and asked > limit:
            return _Skip(f"too big for this model: it asks for {asked:,} {unit} but the limit is "
                         f"{limit:,} per {per}", cool=0, never_fits=True, limit=limit, asked=asked,
                         detail="use a model with a bigger limit, or a paid tier")
        if per == "day":
            return _Skip(f"daily limit used up ({limit:,} {unit} a day for this model)",
                         cool=int(wait) + 1 if wait else 3600, wait=wait,
                         detail=(f"the provider frees the next one in {_in(wait)[8:]}; the whole allowance "
                                 "comes back over 24 hours" if wait else "it comes back over 24 hours"),
                         pause_why="daily limit used up")
        return _Skip(f"rate limited: {unit} per {per} ({used:,} of {limit:,} used, this needs {asked:,})",
                     cool=int(wait) + 1 if wait else 30, wait=wait, pause_why="per-minute limit reached")
    return _Skip("rate limited" + (f" (wait {wait:.0f}s)" if wait else ""),
                 cool=int(wait) + 1 if wait else 30, wait=wait, detail=_provider_says(resp)[:160],
                 pause_why="rate limited")


_TOO_LARGE = re.compile(r"Limit (\d+)\D+?(?:Used \d+\D+?)?Requested (\d+)", re.I)


def _too_large(resp) -> "_Skip":
    """A 413: the request is bigger than the model allows at once (on Groq's free tier,
    bigger than the whole tokens-per-minute allowance). Never worth waiting for."""
    said = _provider_says(resp)
    m = _TOO_LARGE.search(said)
    limit, asked = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
    if limit:
        return _Skip(f"too big for this model: it asks for {asked:,} tokens but the limit is "
                     f"{limit:,} per minute", never_fits=True, limit=limit, asked=asked,
                     detail="use a model with a bigger limit, or a paid tier")
    return _Skip("request too large (413)", never_fits=True, detail=said[:160])


_TRIMMED = "\n[… cut here to fit the model's limit …]\n"


def _shrink(messages: list, target: int, floor: int = 0):
    """`messages` made to count at most `target` tokens, or None if they can't be.

    What goes, in order: the oldest earlier turns (never the system prompt or the
    message being answered), then the longest remaining text, cut from inside a
    triple-quoted block when it has one (the study material) so that what comes
    after it, the student's own message, survives whole. `floor`: the notes are never cut
    below this many characters (None instead: the caller gives way somewhere else)."""
    if any(isinstance(m.get("content"), list) for m in messages):
        return None                                     # pictures: leave those alone
    msgs = [dict(m) for m in messages]
    if _count(msgs) <= target:
        return msgs
    # 1. Earlier turns, oldest first, but keep the last exchange if at all possible.
    while _count(msgs) > target:
        middle = [i for i, m in enumerate(msgs[:-1]) if m.get("role") != "system"]
        if len(middle) <= 2:
            break
        del msgs[middle[0]]
    # 2. Then the longest text, a little at a time, until it fits.
    for _ in range(40):
        over = _count(msgs) - target
        if over <= 0:
            return msgs
        cands = [i for i, m in enumerate(msgs) if m.get("role") != "system"]
        if not cands:
            return None
        i = max(cands, key=lambda j: len(str(msgs[j].get("content") or "")))
        text = str(msgs[i].get("content") or "")
        cpt = _tok.chars_per_token(text) if _tok is not None else 4.0
        cut = int((over + 40) * cpt * 1.1)
        a, b = text.find('"""'), text.rfind('"""')
        if floor and 0 <= a < b and (b - a - 3) - cut < floor:
            if len(cands) > 1:                          # an earlier turn goes before the notes do
                del msgs[cands[0]]
                continue
            return None
        if len(text) - cut < 600:
            if len(cands) > 1:                          # drop the oldest earlier turn whole instead
                del msgs[cands[0]]
                continue
            return None                                 # nothing left worth sending
        msgs[i]["content"] = _cut(text, cut)
    return msgs if _count(msgs) <= target else None


def _cut(text: str, n: int) -> str:
    """`text` without about `n` characters: from the end of its triple-quoted block
    (the notes) if it has one, else from the middle."""
    a = text.find('"""')
    b = text.rfind('"""')
    if 0 <= a < b and b - a - 3 > n + 200:
        body = text[a + 3:b]
        body = body.replace(_TRIMMED, "")
        keep = body[:max(0, len(body) - n)]
        nl = keep.rfind("\n\n")
        if nl > len(keep) * 0.7:                          # end at a passage break
            keep = keep[:nl]
        return text[:a + 3] + keep + _TRIMMED + text[b:]
    keep = max(0, len(text) - n)
    head = text[:keep * 2 // 3]
    tail = text[len(text) - (keep - len(head)):] if keep > len(head) else ""
    return head + _TRIMMED + tail
