"""End-to-end tests for curieosity_core (the local CLI's engine), against a fake model server.

    python backend/test_curieosity_core.py

No network, no real model: a small HTTP server stands in for both an
OpenAI-compatible endpoint and Ollama's native API, and answers each agent the
way a well-behaved model would — so this tests the plumbing (routing, fallback,
retrieval, review, memory, quizzes, storage), not the models' judgement.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
TMP = tempfile.mkdtemp(prefix="curieosity-test-")
os.environ["CURIEOSITY_HOME"] = TMP
os.environ["CURIEOSITY_NOTEBOOKS"] = os.path.join(TMP, "notebooks")   # never your real ~/Curieosity
os.environ["CURIEOSITY_EMBEDDER"] = "provider"   # the fake server's embeddings, never a model download

from curieosity_core import config, ingest, library, quiz, retrieve  # noqa: E402
from curieosity_core.providers import LLM, NoModel  # noqa: E402
from curieosity_core.store import Store  # noqa: E402
from curieosity_core.tutor import Curieosity, _might_assert  # noqa: E402

FAILS = []
KEY_DISAGREE = {"on": False}
KEYS_MODE = {"mode": "agree"}       # the quiz key checker: agree | reject_first | down (unreadable)
QUIZ_BUSY = {"on": False}           # the quiz writer's requests are rate limited
BUSY, WAIT_S = {}, {}
FLAKY = {}                          # model -> 503s still to send               # model -> 429s still to send, and the wait each asks for


def check(name, cond):
    print(("  ok   " if cond else "  FAIL ") + name)
    if not cond:
        FAILS.append(name)


# ── the fake model ──────────────────────────────────────────────────────────
CALLS = []
REJECT_EXTRAS = {"on": False}


def _vec(text):
    v = [0.0] * 64
    for w in re.findall(r"[a-z]+", text.lower()):
        if len(w) > 3:
            v[int(hashlib.md5(w.encode()).hexdigest(), 16) % 64] += 1.0
    return v


PICK_USERS, PICK_MODE = [], {"mode": "normal"}
REVIEW_SYSTEMS, TUTOR_SYSTEMS, TUTOR_USERS, BODIES, STREAMED, QUIZ_USERS = [], [], [], [], [], []
ROUTES = {   # message text -> what the fake router says
    "explain that more simply": {"can_answer": True, "skill": "documents",
                                 "answer": "Sure! " + "Osmosis is when water moves. " * 12},
    "make me flashcards": {"can_answer": False, "skill": "flashcards", "target": "osmosis", "count": 6},
    "10 question test": {"can_answer": False, "skill": "test", "target": "osmosis", "count": 10},
    "who will win the world cup": {"can_answer": False, "skill": "off_topic"},
    "world cup winners": {"can_answer": False, "skill": "documents", "target": "world cup"},
    "what is newton's second law": {"can_answer": True, "skill": "documents",
                                    "answer": "F = ma: force equals mass times acceleration."},
    "thanks!": {"can_answer": True, "skill": "documents", "answer": "Any time!"},
    "quiz me on enzymes please": {"can_answer": False, "skill": "quiz"},
    "draw the water potential": {"can_answer": False, "skill": "diagram", "target": "water potential"},
}


def _reply(messages):
    system = messages[0]["content"] if messages and messages[0]["role"] == "system" else ""
    user = messages[-1]["content"]
    if isinstance(user, list) or messages[-1].get("images"):      # a picture (OpenAI-style or Ollama-style)
        CALLS.append("vision")
        ask = (" ".join(p.get("text", "") for p in user if p.get("type") == "text")
               if isinstance(user, list) else user)
        if "Transcribe every word" in ask:
            return "Half-life is the time taken for half of the nuclei in a sample to decay."
        if "diagram drawn on it" in ask:
            return "A circuit diagram: a cell, two resistors in series and an ammeter."
        return "A velocity-time graph: velocity rises steadily, then stays constant."
    if "ROUTER" in system[:200]:
        CALLS.append("router")
        if user.strip().lower().startswith("why?"):    # what a real router did after an explanation
            return "SKILL: question\nTARGET: osmosis\nCOUNT: 1\nDIFFICULTY: medium\nLANGUAGE: English\nREPLY: NONE"
        if "garbled router" in json.dumps(messages).lower():   # a router that ignores its format, once
            if "wasn't in the format" not in json.dumps(messages):
                return "I think the student wants to learn about osmosis."
            return "SKILL: documents\nTARGET: osmosis\nCOUNT: NONE\nDIFFICULTY: medium\nLANGUAGE: English\nREPLY: NONE"
        if user.strip().lower() == "ok":               # what a real router did with "ok" to an offer
            return ("SKILL: off_topic\nTARGET: NONE\nCOUNT: NONE\nDIFFICULTY: easy\nLANGUAGE: English\n"
                    "REPLY: Sure thing! What specific part would you like to focus on next?")
        for k, v in ROUTES.items():
            if k in user.lower():
                if k == "thanks!":                     # one route stays JSON: the old habit is still read
                    return json.dumps(v)
                return "\n".join([f"SKILL: {v.get('skill', 'documents')}", f"TARGET: {v.get('target') or 'NONE'}",
                                  f"COUNT: {v.get('count') or 'NONE'}", f"DIFFICULTY: {v.get('difficulty', 'medium')}",
                                  "LANGUAGE: English",
                                  f"REPLY: {v['answer'] if v.get('can_answer') and v.get('answer') else 'NONE'}"])
        if "quiz me" in user.lower():
            return json.dumps({"can_answer": False, "skill": "question", "target": "osmosis", "count": 3})
        if user.strip().lower() in ("thanks", "thank you"):
            return json.dumps({"can_answer": True, "answer": "Any time!", "skill": "documents"})
        return json.dumps({"can_answer": False, "skill": "documents", "target": "", "language": "English"})
    if "Answer each multiple-choice question below as an expert examiner" in system:
        CALLS.append("keys_check")
        if KEYS_MODE["mode"] == "down":
            return "I'd rather not."
        out = []
        for n, block in re.findall(r"^Q(\d+)\. (.*?)(?=^Q\d+\. |\Z)", user.split("STUDY MATERIAL")[0], re.M | re.S):
            pick = "none"
            for ln in block.splitlines():
                m = re.match(r"^([A-D])\. (.*)$", ln)
                if m and "high water potential to low" in m.group(2).lower():
                    pick = m.group(1)
            if KEYS_MODE["mode"] == "reject_first" and n == "1":
                KEYS_MODE["mode"], pick = "agree", "none"
            out.append(f"Q{n}: {pick}")
        return "\n".join(out)
    if "A first reader flagged the statements below" in system:
        CALLS.append("notes_confirm")
        return "\n".join(f"P{n}: " + ("WRONG" if "solute" in claim.lower() else "FINE")
                         for n, claim in re.findall(r"^P(\d+)\. (.*)$", user, re.M))
    if "Answer this multiple-choice question as an expert examiner" in system:
        CALLS.append("key_check")
        if KEY_DISAGREE["on"]:
            return "ANSWER: none"
        for ln in user.splitlines():
            m = re.match(r"^([A-D])\. (.*)$", ln)
            if m and "high water potential to low" in m.group(2).lower():
                return f"ANSWER: {m.group(1)}"
        return "ANSWER: none"
    if "You check a tutor's reply" in system:
        CALLS.append("review")
        REVIEW_SYSTEMS.append(system)
        if "MOONS" in user:
            return ("SUPPORTED: no\nTAUGHT: yes\nNOTE: a different topic\n"
                    "CORRECTED:\nAlso, Jupiter has 95 MOONS. → not about osmosis; cut it")
        return "SUPPORTED: yes\nTAUGHT: yes\nNOTE: fine\nCORRECTED:\nNONE"
    if "A checker found these problems" in user:
        CALLS.append("revise")
        return "COVERED: yes\nSUGGEST: none\nANSWER:\nOsmosis is water moving across a partially permeable membrane."
    if "a message a student just sent their tutor" in system:
        CALLS.append("memory")
        if "heavier objects fall faster" in user:
            return ("WRONG: yes\nBELIEF: Thinks heavier objects fall faster in a vacuum\n"
                    "CORRECTION: All objects fall at the same rate without air resistance.")
        return "WRONG: no\nBELIEF: NONE\nCORRECTION: NONE"
    if "listing what it covers" in system:
        CALLS.append("syllabus")
        return "TOPIC: Osmosis and water potential\nTOPIC: Enzymes and catalysis\nTOPIC: Active transport"
    if "You name the MISUNDERSTANDING" in system:
        CALLS.append("diagnose")
        return ("ID: 1\nGAP: Thinks water moves from low to high water potential\n"
                "WHY: You have reversed the gradient: water moves down it.")
    if "A student just answered a quiz question correctly" in system:
        CALLS.append("gap_credit")
        return "DISPROVES: 0"
    if "Two sentences each describe a mistake" in system:
        CALLS.append("gap_match")
        return json.dumps({"same": [0]})
    if "You write study flashcards" in system:
        CALLS.append("flashcards")
        n = int(re.search(r"Write (\d+) flashcards", user).group(1))
        return "\n".join(f"FRONT: Card {i}: which way does water move in osmosis?\n"
                         "BACK: From high to low water potential."
                         for i in range(min(n, 6)))      # like a real model: fewer than asked
    if "re-teaching ONE idea" in system:
        CALLS.append("explain")
        return "Water moves from high water potential to low, like a ball rolling downhill."
    if "study coach writing the working notes" in system:
        CALLS.append("plan_notes")
        return json.dumps({"strategy": "Osmosis first: everything else leans on water potential.",
                           "notes": {"Osmosis and water potential": "Redo the potato-cylinder practical"}})
    if "speaking FIRST" in system:
        CALLS.append("kickoff")
        return json.dumps({"message": "We're starting with osmosis, because it unlocks the rest."})
    if "reviewing one student's mistakes from a single day" in system:
        CALLS.append("day_review")
        return "TOPIC: Direction of osmosis\nWHY: Reverses the gradient.\nFIX: Draw the gradient before answering."
    if "A student has just shown a wrong idea" in system:
        CALLS.append("gap_same")
        if "spaceship" in user.lower():
            for ln in user.splitlines():
                m = re.match(r"\[(\d+)\].*keep moving", ln)
                if m:
                    return f"[{m.group(1)}]"
        return "NONE"
    if "checking a student's own revision notes" in system:
        CALLS.append("notes_check")
        return ("KIND: wrong\nWHERE: osmosis.md\nSAYS: osmosis is the movement of solute\n"
                "RIGHT: osmosis is the movement of water\nBELIEF: osmosis moves solute particles\n\n"
                # a correct line the first reading wrongly flags (the tester's real case)
                "KIND: wrong\nWHERE: cells.md\nSAYS: a larger surface area to volume ratio means faster "
                "diffusion\nRIGHT: a smaller ratio means faster diffusion\nBELIEF: bigger SA:V slows diffusion")
    if "You are an exam author" in system:
        CALLS.append("quiz")
        QUIZ_USERS.append(user)
        n = int(re.search(r"Write (\d+)", user, re.I).group(1))
        asked = re.findall(r"^\d+\. (.+)$", user, re.M)   # a diagnostic lists its topics
        return "\n\n".join(
            f"QUESTION: Question {i} about osmosis: water moves from?\nA: A) High water potential to low\n"
            f"B: Low to high\nC: It does not move\nD: Only up\nCORRECT: A\n"
            f"EXPLANATION: Water moves down its water potential gradient.\n"
            f"TESTS: {asked[i % len(asked)] if asked else 'direction of osmosis'}" for i in range(n))
    if "You choose which lines of a student's notes" in system:
        CALLS.append("pick")
        PICK_USERS.append(user)
        if PICK_MODE["mode"] == "empty":
            return "KEEP: NONE"
        msg = set(w for w in re.findall(r"[a-z]{5,}", user.split("NUMBERED LINES:")[0].lower()))
        keep = [int(n) for n, line in re.findall(r"^(\d+)\. (.*)$", user, re.M)
                if msg & set(re.findall(r"[a-z]{5,}", line.lower()))]
        return "KEEP: " + ", ".join(str(k) for k in keep[:3] + [999])      # a number out of range is ignored
    if "You are Curieosity" in system:
        CALLS.append("tutor")
        TUTOR_SYSTEMS.append(system)
        TUTOR_USERS.append(user)
        if "world cup" in user.lower():
            return json.dumps({"covered": False, "answer": "Your sources don't contain anything about "
                               "the World Cup. Did that land?", "used_sources": []})
        if "STUDY MATERIAL: none" in user:
            return "COVERED: no\nSUGGEST: none\nANSWER:\n"
        if "chatter twice" in json.dumps(messages).lower():
            return "Sure! Here is some helpful information about that."
        if "chatter once" in user.lower() and "wasn't in the format" not in user:
            return "Sure! Here is some helpful information about that."
        ans = "Osmosis is water moving across a partially permeable membrane."
        if "moons" in user.lower():
            ans += " Also, Jupiter has 95 MOONS."
        if "gradient operator" in user.lower():    # LaTeX, and a line of its own that starts "Answer:"
            ans = ("Osmosis follows the water potential gradient, \\(\\nabla \\psi \\neq 0\\).\n"
                   "Worked example:\nAnswer: water moves to the lower potential.")
        if "old json habit" in user.lower():        # a small local model's habits: fenced JSON, trailing comma
            return "```json\n" + json.dumps({"covered": True, "answer": ans})[:-1] + ",}\n```"
        return f"COVERED: yes\nSUGGEST: none\nANSWER:\n{ans}"
    CALLS.append("other")
    return "{}"


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/tags":
            return self._send(200, {"models": [{"name": "small:latest"}, {"name": "large"},
                                               {"name": "emb"}]})
        if self.path.endswith("/models"):
            if self.headers.get("Authorization") == "Bearer bad-key":
                return self._send(401, {"error": {"message": "Invalid API Key"}})
            return self._send(200, {"data": []})
        self._send(404, {})

    def _send_lines(self, lines):
        data = ("\n".join(lines) + "\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        for i in range(0, len(data), 64):          # a little at a time, like a real stream
            self.wfile.write(data[i:i + 64])
            self.wfile.flush()
            time.sleep(0.004)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        if self.path == "/api/chat":
            if REJECT_EXTRAS["on"] and ("format" in body or "think" in body):
                CALLS.append("rejected-extras")
                return self._send(400, {"error": "unknown field"})
            if body.get("model") == "busy-vision":
                return self._send(429, {"error": "rate limited, try again in 90s"})
            if QUIZ_BUSY["on"] and "You are an exam author" in str(body["messages"][0].get("content")):
                return self._send(429, {"error": "rate limited, try again in 90s"})
            CALLS.append(f"num_ctx={body['options']['num_ctx']}")
            text = _reply(body["messages"])
            if body.get("stream"):
                STREAMED.append(True)
                return self._send_lines([json.dumps({"message": {"content": text[i:i + 7]}, "done": False})
                                         for i in range(0, len(text), 7)]
                                        + [json.dumps({"done": True, "done_reason": "stop",
                                                       "prompt_eval_count": 100, "eval_count": 20})])
            return self._send(200, {"message": {"content": text},
                                    "prompt_eval_count": 100, "eval_count": 20})
        if self.path == "/api/embed":
            return self._send(200, {"embeddings": [_vec(t) for t in body["input"]]})
        if self.path.endswith("/chat/completions"):
            BODIES.append(body)
            if body.get("model") == "starve" and body.get("max_tokens", 0) < 1000:   # thinks it all away
                mt = body.get("max_tokens", 0)
                return self._send(200, {"choices": [{"message": {"content": ""}, "finish_reason": "stop"}],
                                        "usage": {"prompt_tokens": 50, "completion_tokens": mt,
                                                  "completion_tokens_details": {"reasoning_tokens": mt}}})
            if BUSY.get(body.get("model"), 0) > 0:     # out of its per-minute allowance, for now
                BUSY[body["model"]] -= 1
                return self._send(429, {"error": {"message": (
                    f"Rate limit reached for model `{body['model']}` in organization `o` service tier `on_demand` "
                    "on tokens per minute (TPM): Limit 8000, Used 4374, Requested 5042. "
                    f"Please try again in {WAIT_S.get(body['model'], 15)}s.")}})
            if FLAKY.get(body.get("model"), 0) > 0:     # a server having a bad second
                FLAKY[body["model"]] -= 1
                return self._send(503, {"error": {"message": "Service Unavailable"}})
            if body.get("model") == "otpm" and body.get("max_tokens", 0) > 2000:
                return self._send(429, {"error": {"message": (
                    "Request too large for model `otpm` in organization `org_secret` service tier `on_demand` on "
                    f"output tokens per minute (OTPM): Limit 2000, Requested {body['max_tokens']}, please "
                    "reduce your message size and try again.")}})
            if body.get("model") == "capped":         # a model whose daily allowance is used up
                return self._send(429, {"error": {"message": (
                    "Rate limit reached for model `capped` in organization `o` service tier `on_demand` on "
                    "requests per day (RPD): Limit 100, Used 100, Requested 1. Please try again in 14m24s.")}})
            if body.get("model") == "tiny":              # Groq's free tier, shrunk: 3,000 tokens a request
                asked = sum(len(str(m.get("content") or "")) for m in body["messages"]) // 4 \
                    + body.get("max_tokens", 0)
                if asked > 3000:
                    return self._send(413, {"error": {"message": (
                        "Request too large for model `tiny` in organization `o` service tier `on_demand` on "
                        f"tokens per minute (TPM): Limit 3000, Requested {asked}, please reduce your "
                        "message size and try again."), "type": "tokens", "code": "rate_limit_exceeded"}})
            if body.get("model") == "cutoff" and body.get("max_tokens", 0) < 3000:
                return self._send(200, {"choices": [{"message": {"content": '{"answer": "half'},
                                                     "finish_reason": "length"}],
                                        "usage": {"prompt_tokens": 100, "completion_tokens": 1}})
            text = _reply(body["messages"])
            if body.get("stream"):
                STREAMED.append(True)
                return self._send_lines(
                    ["data: " + json.dumps({"choices": [{"delta": {"content": text[i:i + 7]}}]})
                     for i in range(0, len(text), 7)]
                    + ["data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}],
                                              "usage": {"prompt_tokens": 100, "completion_tokens": 20}}),
                       "data: [DONE]"])
            return self._send(200, {"choices": [{"message": {"content": text}}],
                                    "usage": {"prompt_tokens": 100, "completion_tokens": 20}})
        if self.path.endswith("/embeddings"):
            return self._send(200, {"data": [{"index": i, "embedding": _vec(t)}
                                             for i, t in enumerate(body["input"])]})
        self._send(404, {})


srv = HTTPServer(("127.0.0.1", 0), Fake)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
with socket.socket() as s:                  # a port nothing listens on
    s.bind(("127.0.0.1", 0))
    DEAD = s.getsockname()[1]

# ── config ──────────────────────────────────────────────────────────────────
print("config")
cfg = config.load()
cfg["mode"] = "local"
cfg["providers"] = [
    config.provider("lmstudio", base_url=f"http://127.0.0.1:{DEAD}/v1"),        # down
    config.provider("ollama", base_url=f"http://127.0.0.1:{PORT}", small="small", large="large",
                    embed="emb"),
]
config.save(cfg)
check("config is owner-only (it can hold keys)",
      stat.S_IMODE(os.stat(config.CONFIG_PATH).st_mode) == 0o600)
_cfg0 = config.load()
_saved_providers = _cfg0["providers"]
config.save(dict(_cfg0, providers=_saved_providers + [dict(name="gemini", kind="openai", base_url="https://x", key="k"),
                                                     dict(name="openrouter", kind="openai", base_url="https://y")]))
_cfg1 = config.load()
check("Gemini and OpenRouter are no longer offered, and a saved setup that has them loads without them",
      "gemini" not in config.PRESETS and "openrouter" not in config.PRESETS
      and [p["name"] for p in _cfg1["providers"]] == [p["name"] for p in _saved_providers]
      and _cfg1["_dropped"] == ["gemini", "openrouter"])
config.save(_cfg1)
check("…and once saved, they're gone from the file", "_dropped" not in config.load()
      and "gemini" not in open(config.CONFIG_PATH).read())
check("config round-trips", config.load()["providers"][1]["embed"] == "emb")
os.environ["GROQ_API_KEY"] = "env-key"
check("an environment key wins over the file",
      config.key_for(config.provider("groq", key="file-key")) == "env-key")

# ── ingest ──────────────────────────────────────────────────────────────────
print("ingest")
notes = os.path.join(TMP, "notes")
os.makedirs(os.path.join(notes, "bio"))
with open(os.path.join(notes, "bio", "osmosis.md"), "w") as fh:
    fh.write("# Osmosis\n\nOsmosis is the net movement of water molecules across a partially "
             "permeable membrane, from a region of higher water potential to lower water potential.\n\n"
             "Plant cells placed in pure water become turgid because water enters by osmosis.\n\n"
             + "\n\n".join(f"Filler paragraph {i} about cell walls and vacuoles in plant tissue." for i in range(40)))
with open(os.path.join(notes, "physics.txt"), "w") as fh:
    fh.write("Gravity. In a vacuum all objects fall with the same acceleration, 9.8 m/s^2, "
             "whatever their mass. Air resistance is what makes a feather fall slower.")
import docx  # noqa: E402
from pptx import Presentation  # noqa: E402
d = docx.Document()
d.add_paragraph("Enzymes are biological catalysts that speed up reactions without being used up.")
t = d.add_table(rows=1, cols=2)
t.rows[0].cells[0].text, t.rows[0].cells[1].text = "amylase", "breaks starch into sugars"
d.save(os.path.join(notes, "enzymes.docx"))
pr = Presentation()
sl = pr.slides.add_slide(pr.slide_layouts[1])
sl.shapes.title.text = "Diffusion"
sl.placeholders[1].text = "Diffusion is the net movement of particles from high to low concentration."
pr.save(os.path.join(notes, "diffusion.pptx"))
with open(os.path.join(notes, "broken.pdf"), "wb") as fh:
    fh.write(b"not a pdf")

files = ingest.files_under([notes])
check("folders are searched recursively", len(files) == 5)
chunks = ingest.read_file(os.path.join(notes, "bio", "osmosis.md"))
check("long notes are cut into several passages", len(chunks) >= 3)
check("no passage is far over the target", max(len(t) for _, t in chunks) <= ingest.TARGET_CHARS * 1.6)
check("docx tables are read", "amylase | breaks starch" in ingest.read_file(os.path.join(notes, "enzymes.docx"))[0][1])
check("pptx slides keep their slide number", ingest.read_file(os.path.join(notes, "diffusion.pptx"))[0][0] == "slide 1")

# ── library + retrieval ─────────────────────────────────────────────────────
print("library and search")
c = Curieosity(config.load(), Store(), LLM(config.load()))
res = [library.add_file(c, f) for f in files]
check("good files are added", sum(r["status"] == "added" for r in res) == 4)
check("a corrupt file fails with a reason, and does not stop the folder",
      any(r["status"] == "failed" and r["name"] == "broken.pdf" for r in res))
check("added files are embedded", all(r.get("embedded") for r in res if r["status"] == "added"))
check("adding the same file again is skipped",
      library.add_file(c, os.path.join(notes, "physics.txt"))["status"] == "skipped")
hits = retrieve.search(c.store, c.llm, "what makes a plant cell turgid", k=3)
check("search finds the right passage", hits and "turgid" in hits[0]["text"])
check("both searches contribute", any("keywords" in h["why"] and "meaning" in h["why"] for h in hits))
check("an FTS-hostile query does not crash", isinstance(
    retrieve.search(c.store, c.llm, 'AND OR "(* NEAR', k=3), list))
check("material is labelled with its file", retrieve.as_material(hits).startswith("[osmosis.md"))

# ── tutoring ────────────────────────────────────────────────────────────────
print("tutor")
CALLS.clear()
r = c.ask("explain osmosis in plant cells")
check("a turn runs router → pick → tutor → review", CALLS[:1] == ["num_ctx=16384"] and
      [x for x in CALLS if not x.startswith("num_ctx")] == ["router", "pick", "tutor", "review"])
check("the reply survives a fenced, trailing-comma JSON", r["answer"].startswith("Osmosis is water"))
check("sources are reported", r["sources"] == ["osmosis.md"])
check("the dead provider was skipped, and the trace says why",
      any(t.get("error", "").startswith("not reachable") for t in r["trace"]))
check("a bare question does not spend a memory call", "memory" not in CALLS)
check("Ollama gets a context window big enough for the prompt", "num_ctx=16384" in CALLS)
CALLS.clear()
r = c.ask("explain osmosis in plant cells")
# ── picking lines by number ─────────────────────────────────────────────────
_pl = c.last_pipeline
_whole = "\n".join(p["text"] for p in _pl["passages"])
_got = TUTOR_USERS[-1].split('"""')[1]
_kept_lines = [ln.lstrip("… ").rstrip(" …") for ln in _got.splitlines()
               if ln.strip() and not re.match(r"^\[[^\]]+\]$", ln.strip())]
check("pick: the tutor gets fewer characters of notes than were found",
      _pl["pick"]["chars"][1] < _pl["pick"]["chars"][0] and len(_got) < len(_whole))
check("pick: every line the tutor gets is copied word for word from the passages",
      _kept_lines and all(" ".join(x.split()) in " ".join(_whole.split()) for x in _kept_lines))
check("pick: a number out of range is ignored", all(1 <= n <= _pl["pick"]["lines"] for n in _pl["pick"]["kept"]))
check("pick: the reviewer still checks against the whole passages",
      " ".join(_pl["passages"][-1]["text"].split())[:200] in " ".join(c.llm.trace[-1]["messages"][-1]["content"].split()))
check("pick: the model is shown numbered lines under their file labels",
      re.search(r"^1\. ", PICK_USERS[-1], re.M) and "[osmosis.md" in PICK_USERS[-1])
PICK_MODE["mode"] = "empty"
c.ask("explain osmosis in plant cells")
check("pick: an empty pick gives the tutor the passages whole, not nothing",
      c.last_pipeline["pick"].get("fallback") and "picked_material" not in c.last_pipeline
      and " ".join(c.last_pipeline["passages"][0]["text"].split())[:150]
      in " ".join(TUTOR_USERS[-1].split()))
PICK_MODE["mode"] = "normal"
os.environ["CURIEOSITY_SKIP"] = "pick"
CALLS.clear()
c.ask("explain osmosis in plant cells")
check("pick: CURIEOSITY_SKIP=pick turns it off", "pick" not in CALLS)
os.environ.pop("CURIEOSITY_SKIP")
from curieosity_core import retrieve as _rt  # noqa: E402
check("pick: 'e.g.' and initials don't end a sentence; a real full stop does",
      [s for _, s in _rt.split_lines("Water moves by osmosis, e.g. into root hair cells from the soil. "
                                     "It was named by J. Smith in a paper long ago.")]
      == ["Water moves by osmosis, e.g. into root hair cells from the soil.",
          "It was named by J. Smith in a paper long ago."])
check("pick: ranges are read, junk is ignored", _rt.parse_numbers({"keep": [1, "3-5", "x", 40]}, 10) == [1, 3, 4, 5])
# ── turn-numbered memory ────────────────────────────────────────────────────
from curieosity_core import memory as _mem  # noqa: E402
_sid = c.store.new_session()
_talk = [("user", "how does photosynthesis use chlorophyll and sunlight energy"),
         ("assistant", "Photosynthesis: chlorophyll absorbs sunlight energy to make glucose from carbon dioxide."),
         ("user", "what are enzymes"), ("assistant", "Enzymes are biological catalysts."),
         ("user", "what does amylase digest"), ("assistant", "Amylase breaks starch into sugars."),
         ("user", "is diffusion passive"), ("assistant", "Yes, diffusion needs no energy from respiration."),
         ("user", "what is turgor pressure"), ("assistant", "Turgor pressure is water pushing on the cell wall.")]
for _r, _t in _talk:
    c.store.add_message(_sid, _r, _t)
check("memory: every message gets its turn number, in order",
      [m["turn"] for m in c.store.turns_with_vectors(_sid)] == list(range(1, 11)))
CALLS.clear()
_rec = _mem.recall(c.store, c.llm, _sid, "go back to photosynthesis chlorophyll sunlight energy")
check("memory: an older turn the message is about is recalled, with the other half of its exchange",
      [t["turn"] for t in _rec["turns"]] == [1, 2])
check("memory: recall calls no chat model", not [x for x in CALLS if not x.startswith("num_ctx")])
check("memory: each message is embedded once and kept",
      all(r["embedding"] for r in c.store.turns_with_vectors(_sid)))
_rec2 = _mem.recall(c.store, c.llm, _sid, "turgor pressure water pushing cell wall")
check("memory: nothing is recalled when the last few turns already cover it", _rec2["turns"] == [])
_rec3 = _mem.recall(c.store, c.llm, _sid, "plate tectonics volcano eruption")
check("memory: nothing is recalled when nothing earlier matches", _rec3["turns"] == [])
_short_sid = c.store.new_session()
c.store.add_message(_short_sid, "user", "photosynthesis chlorophyll sunlight energy")
check("memory: a conversation that fits the window has nothing to recall",
      _mem.recall(c.store, c.llm, _short_sid, "photosynthesis chlorophyll sunlight")["turns"] == [])
c.ask("go back to photosynthesis chlorophyll sunlight energy", _sid)
check("memory: the tutor gets recalled turns, labelled with their turn numbers",
      "EARLIER IN THIS CONVERSATION" in TUTOR_USERS[-1] and "[turn 1] Student:" in TUTOR_USERS[-1]
      and "[turn 2] You (the tutor):" in TUTOR_USERS[-1] and "this message is turn 11" in TUTOR_USERS[-1])
check("memory: the recall is in the trace", c.last_pipeline.get("recall", {}).get("turns"))
check("memory: the new message and reply are numbered after the rest",
      [m["turn"] for m in c.store.turns_with_vectors(_sid)][-2:] == [11, 12])
os.environ["CURIEOSITY_EMBEDDER"] = "none"
_none = Curieosity(config.load(), c.store, LLM(config.load()))
check("memory: with no embedder, nothing is recalled and nothing breaks",
      _mem.recall(_none.store, _none.llm, _sid, "photosynthesis chlorophyll")["turns"] == [])
os.environ["CURIEOSITY_EMBEDDER"] = "provider"

r2 = c.ask("tell me about osmosis and moons", r["session_id"])
check("a problem the reviewer finds is fixed by the tutor, not rewritten by the reviewer",
      "MOONS" not in r2["answer"] and r2["review"]["applied"] and "revise" in CALLS)
check("the reviewer is told the tutor may teach standard knowledge (default mode)",
      "ALLOWED to teach ordinary" in REVIEW_SYSTEMS[-1])

CALLS.clear()
r3 = c.ask("I reckon heavier objects fall faster in a vacuum", r["session_id"])
check("a stated belief is checked", "memory" in CALLS)
check("a wrong belief becomes a gap", r3["gap"] and r3["gap"]["new"])
r4 = c.ask("but surely heavier objects fall faster in a vacuum", r["session_id"])
check("the same belief again is counted, not duplicated",
      r4["gap"] and not r4["gap"]["new"] and len(c.store.open_misconceptions()) == 1)
check("a gap related to the message is given to the tutor",
      "heavier objects" in c.student_state("do heavier objects fall faster without air?"))
check("an unrelated gap is left out", c.student_state("explain how enzymes work") == "")
for i, w in enumerate(["photosynthesis needs no light", "enzymes are alive and die when heated",
                       "ions move to the electrode with the same charge", "sound travels fastest in a vacuum",
                       "mitochondria make glucose", "osmosis moves solute not water"]):
    c.record_gap("Thinks " + w, origin="chat")
st = c.student_state("why does sound need a medium? can it travel in a vacuum")
check("with many gaps open, only the related ones are sent (at most 3)",
      "sound travels fastest" in st and "mitochondria" not in st and st.count("\n- ") <= 3)
check("asking about your gaps gets all of them", c.student_state(every=True).count("\n- ") == 7)
from curieosity_core import gaps as _g  # noqa: E402
c.store._x("UPDATE misconceptions SET embedding = NULL, embed_model = NULL")
_g.relevant(c, "sound in a vacuum")
check("gaps saved without an embedding get one the first time they're searched",
      not c.store._all("SELECT 1 FROM misconceptions WHERE embedding IS NULL AND resolved_at IS NULL"))
c.store._x("DELETE FROM misconceptions WHERE description NOT LIKE '%heavier%'")   # leave the tests after as they were

check("a small talk turn is answered by the router alone", c.ask("thanks")["answer"] == "Any time!")
r5 = c.ask("quiz me on this")
check("asking for practice hands over to the quiz",
      r5["action"]["type"] == "quiz" and r5["action"]["topic"] == "osmosis"
      and r5["action"]["count"] == 3 and r5["action"]["asked"])
r = c.ask("make me flashcards")
check("flashcards are built by the flashcard generator, not written as text",
      r["action"]["type"] == "flashcards" and r["action"]["count"] == 6 and not r["answer"])
check("a test is a 10-question quiz", c.ask("10 question test")["action"]["count"] == 10)
r = c.ask("who will win the world cup")
check("off_topic gets one line back to studying", "studying" in r["answer"] and not r.get("action"))
CALLS.clear()
r = c.ask("explain that more simply")
check("a long router answer is not shown: the tutor writes it, from the notes",
      "tutor" in CALLS and r["answer"].startswith("Osmosis is water"))
r = c.ask("world cup winners")
check("covered:false is never shown as written; the app says so plainly",
      "Did that land" not in r["answer"] and "don't cover" in r["answer"] and r["action"]["type"] == "web")
c.ask("draw the water potential")
check("a diagram request gets the terminal-diagram rules", "THIS IS A TERMINAL" in TUTOR_SYSTEMS[-1])
c.ask("can you do Q3 for me")
check("a numbered question gets the homework rule", "stop before the final value" in TUTOR_SYSTEMS[-1])
sid = c.ask("explain osmosis in plant cells")["session_id"]
c.ask("why?", sid)
check("a vague follow-up is searched with the question before it",
      c.last_pipeline["search_query"].startswith("why?") and "osmosis" in c.last_pipeline["search_query"])
c.ask("what is this about")
check("'what is this about' reads the opening of each file",
      c.last_pipeline.get("search_mode", "").startswith("overview") and c.last_pipeline["passages"])
check("keyword search stems: 'enzyme' finds 'Enzymes'",
      any("enzymes" in h["name"] for h in c.store.keyword_search('"enzyme"')))
check("conversation is stored", len(c.store.recent_messages(r2["session_id"], 20)) >= 8)

oai = LLM({"providers": [config.provider("lmstudio", base_url=f"http://127.0.0.1:{PORT}/v1",
                                         small="openai/gpt-oss-20b", large="cutoff")]})
BODIES.clear()
oai.json("router", "small", [{"role": "user", "content": "hi"}], max_tokens=500)
check("gpt-oss is asked to think 'low', and gets room to think on top of the answer",
      BODIES[-1].get("reasoning_effort") == "low" and BODIES[-1]["max_tokens"] == 500 + 1024)
BODIES.clear()
out = oai.text("tutor", "large", [{"role": "user", "content": "hi"}], max_tokens=500)
check("an answer cut off at max_tokens is tried again with twice the room",
      [b["max_tokens"] for b in BODIES] == [500, 1000] and oai.trace[-1].get("first_try"))
got = []
raw = oai.text("tutor", "small", [{"role": "system", "content": "You are Curieosity"},
                                  {"role": "user", "content": "explain osmosis"}],
               max_tokens=500, stream=got.append)
check("a streamed call arrives in pieces and adds up to the whole answer",
      len(got) > 3 and raw and "Osmosis" in "".join(g for g in got if g)
      and "response_format" not in BODIES[-1] and BODIES[-1].get("stream"))
from curieosity_core.tutor import AnswerStream  # noqa: E402
seen = []
c.on_answer = seen.append
r = c.ask("explain osmosis")
c.on_answer = None
check("the tutor's answer is streamed as plain text, pulled out of its JSON",
      r["streamed"] and "".join(x for x in seen if x).startswith("Osmosis is water"))
from curieosity_core import providers as _pv  # noqa: E402
_pv._embed_failed("connection reset")
check("a failed embedder download is remembered, so commands don't stall on it",
      "download failed" in _pv._embed_failure() and "paused" in _pv._embed_failure())
check("…and stays quiet once it's been cleared", (_pv.clear_embed_failure(), not _pv._embed_failure())[1])

check("_might_assert: questions no, claims yes",
      not _might_assert("what is osmosis?") and not _might_assert("ok")
      and _might_assert("I think osmosis needs energy from ATP"))

REJECT_EXTRAS["on"] = True
CALLS.clear()
r6 = c.llm.json("quiz", "small", [{"role": "user", "content": "anything"}], max_tokens=200)
check("a server that rejects JSON mode is retried without it", "rejected-extras" in CALLS and r6 is not None)
CALLS.clear()
r6 = c.ask("explain osmosis again")
check("a question asks for no JSON mode at all (labelled lines need none)",
      "rejected-extras" not in CALLS and r6["answer"].startswith("Osmosis"))
REJECT_EXTRAS["on"] = False

_s = c.ask("explain osmosis")["session_id"]
r = c.ask("why?", _s)
check("'why?' after an explanation is taught, not turned into a quiz (the router's guess is overruled)",
      not r.get("action") and r["answer"] and c.last_pipeline.get("practice_overruled"))
r = c.ask("garbled router")
check("a router reply off format is asked for again, and its subject used",
      c.last_pipeline["route"].get("target") == "osmosis")
r = c.ask("osmosis, chatter twice")
check("a tutor reply off format twice is never shown; a plain error instead",
      not r["answer"] and r.get("error") and "Sure!" not in str(r.get("answer")))
r = c.ask("osmosis, chatter once")
check("a tutor reply off format once is asked for again, and the proper one is used",
      r["answer"].startswith("Osmosis") and "Sure!" not in r["answer"])

# ── quizzes ─────────────────────────────────────────────────────────────────
print("quiz")
q = quiz.generate(c, "osmosis", n=3)
check("a quiz of the size asked for", len(q["items"]) == 3)
check("option labels the model added are stripped",
      all(not re.match(r"^[A-D]\)", o) for it in q["items"] for o in it["options"]))
check("the right answer is still marked right after shuffling",
      all(it["options"][it["correct_index"]] == it["answer"] for it in q["items"]))
qid = c.store.add_quiz(q["topic"], q["items"])
it = q["items"][0]
wrong = (it["correct_index"] + 1) % 4
m = quiz.mark(c, qid, it, wrong)
check("a wrong answer is recorded as a gap", not m["correct"] and m["gap"]["new"])
n_open = len(c.store.open_misconceptions())
m1 = quiz.mark(c, qid, q["items"][1], q["items"][1]["correct_index"])
m2 = quiz.mark(c, qid, q["items"][2], q["items"][2]["correct_index"])
check("two right answers in one sitting don't close a gap",
      m1["correct"] and not m2["closed"] and len(c.store.open_misconceptions()) == n_open)
c.store._x("UPDATE misconceptions SET last_right_at = last_right_at - 86400 WHERE id = ?", (m["gap"]["id"],))
m3 = quiz.mark(c, qid, q["items"][1], q["items"][1]["correct_index"])
check("right again on another day closes it",
      m3["closed"] and len(c.store.open_misconceptions()) == n_open - 1)
try:
    quiz.generate(c, "xylophone chromodynamics", n=2)
    refused = False
except ValueError:
    refused = True
check("a topic the notes never mention is refused, not quizzed from the nearest notes", refused)

# ── no models at all ────────────────────────────────────────────────────────
print("failure")
dead = Curieosity({"providers": [config.provider("ollama", base_url=f"http://127.0.0.1:{DEAD}")]},
             Store(":memory:"), None)
r7 = dead.ask("explain osmosis")
check("when no model answers, the turn says so instead of crashing", "No model answered" in r7["answer"])
try:
    LLM({"providers": []}).text("x", "small", [{"role": "user", "content": "hi"}])
    check("no providers raises NoModel", False)
except NoModel:
    check("no providers raises NoModel", True)

# ── rate limits, read the way Groq reports them ─────────────────────────────
print("rate limits")
from curieosity_core import providers as prov  # noqa: E402


class _Resp:
    def __init__(self, msg, headers=None):
        self._m, self.headers, self.text = msg, headers or {}, msg

    def json(self):
        return {"error": {"message": self._m}}


e = prov._rate_limited(_Resp("Rate limit reached for model `openai/gpt-oss-120b` in organization `o` service tier "
                             "`on_demand` on tokens per minute (TPM): Limit 8000, Used 7200, Requested 2400. "
                             "Please try again in 7.66s. Need more tokens?"))
check("a per-minute token limit is read, with its wait", "tokens per minute" in str(e)
      and "7,200 of 8,000" in str(e) and abs(e.wait - 7.66) < 0.01 and not e.never_fits)
e = prov._rate_limited(_Resp("Rate limit reached ... on tokens per minute (TPM): Limit 8000, Used 0, "
                             "Requested 9174. Please try again in 1m8.8s."))
check("a request bigger than the whole limit is flagged as never fitting", e.never_fits and "9,174" in str(e))
e = prov._rate_limited(_Resp("Rate limit reached ... on requests per day (RPD): Limit 1000, Used 1000, "
                             "Requested 1. Please try again in 2h1m3s.", {"retry-after": "7263"}))
check("a daily limit says so, and is not waited out in the turn", "daily limit used up" in str(e)
      and "1,000 requests a day" in str(e) and e.wait > prov.MAX_RATE_WAIT and "2 h" in e.detail)
check("durations parse", prov._duration("1m2.5s") == 62.5 and prov._duration("450ms") == 0.45
      and prov._duration("7") == 7)
check("rate-limit headers are read", prov._limits_from({"x-ratelimit-limit-tokens": "8000",
      "x-ratelimit-remaining-tokens": "1200", "x-ratelimit-reset-tokens": "6.5s"})
      == {"tpm_limit": 8000, "tpm_left": 1200, "tpm_reset": 6.5})
e = prov._too_large(_Resp("Request too large for model `openai/gpt-oss-120b` in organization `o` service tier "
                         "`on_demand` on tokens per minute (TPM): Limit 8000, Requested 9174, please reduce "
                         "your message size and try again."))
check("a 413 is read: its limit and size, and never waited for", e.never_fits and e.limit == 8000
      and e.asked == 9174 and not e.wait)
tiny = LLM({"providers": [config.provider("lmstudio", base_url=f"http://127.0.0.1:{PORT}/v1",
                                          small="tiny", large="tiny")]})
big = [{"role": "system", "content": "SYSTEM PROMPT " * 300}]
for i in range(6):
    big += [{"role": "user", "content": f"old question {i} " * 150},
            {"role": "assistant", "content": f"old answer {i} " * 300}]
big.append({"role": "user", "content": "STUDY MATERIAL\n\"\"\"\n" + "\n\n".join(
    f"passage {i}: " + "osmosis moves water " * 60 for i in range(8)) + "\n\"\"\"\n\nTHE STUDENT'S MESSAGE:\nwhat is osmosis?"})
n0 = len(BODIES)
out = tiny.text("tutor", "large", big, max_tokens=600)
sent = BODIES[-1]["messages"]
check("a request too big for the model's whole limit is trimmed to fit and answered", bool(out)
      and tiny.trace[-1].get("trimmed") and not tiny.trace[-1].get("error"))
check("trimming keeps the system prompt and the student's message whole",
      sent[0] == big[0] and sent[-1]["content"].endswith("THE STUDENT'S MESSAGE:\nwhat is osmosis?")
      and len(sent) < len(big))
n1 = len(BODIES)
tiny.text("tutor", "large", big, max_tokens=600)
check("once the limit is known, the next request is trimmed before it is sent (no second 413)",
      len(BODIES) - n1 == 1)
two = LLM({"providers": [config.provider("lmstudio", base_url=f"http://127.0.0.1:{PORT}/v1",
                                         small="capped", large="m2")]})
out1 = two.text("router", "small", [{"role": "user", "content": "hi"}], max_tokens=50)
out2 = two.text("router", "small", [{"role": "user", "content": "hi"}], max_tokens=50)
check("a model at its daily limit hands over to the provider's other model", bool(out1) and bool(out2)
      and two.trace[0]["model"] == "capped" and two.trace[1]["model"] == "m2")
# Groq's free tier, as the tester measured it: the full tutor prompt alone ate the allowance and the
# notes were cut to 0-211 characters. Now: the compact prompt, then less answer room, notes kept.
import prompts as _prm  # noqa: E402
g8 = LLM({"providers": [config.provider("lmstudio", base_url=f"http://127.0.0.1:{PORT}/v1",
                                        small="m8k", large="m8k")]})
g8._cap[("lmstudio", "m8k")] = 8000
_notes = "\n\n".join(f"passage {i}: osmosis is the movement of water across a partially permeable membrane "
                      "from high to low water potential. " * 3 for i in range(14))
_msgs = [{"role": "system", "content": _prm.get("_CONVERSATION_SYSTEM_PROMPT") + "\n\n" + _prm.get("_READABILITY")}]
for i in range(4):
    _msgs += [{"role": "user", "content": f"earlier question {i} " * 40},
              {"role": "assistant", "content": f"earlier answer {i} " * 120}]
_msgs.append({"role": "user", "content": f'STUDY MATERIAL\n"""\n{_notes}\n"""\n\nTHE STUDENT\'S MESSAGE:\nwhy does water move?'})
g8.text("tutor", "large", _msgs, max_tokens=1600, compact=_prm.get("_CONVERSATION_SYSTEM_PROMPT_COMPACT"))
_sent = BODIES[-1]
_body = _sent["messages"][-1]["content"]
_kept = _body[_body.find('"""') + 3:_body.rfind('"""')]
check("small allowance: the compact tutor prompt is sent instead of the full one",
      _sent["messages"][0]["content"] == _prm.get("_CONVERSATION_SYSTEM_PROMPT_COMPACT") and g8.trace[-1].get("compact"))
check("small allowance: the notes keep at least the floor (they were cut to almost nothing before)",
      len(_kept) >= prov.NOTES_FLOOR and _body.endswith("why does water move?"))
check("small allowance: the whole request fits the 8,000 a minute, answer room included",
      prov._count(_sent["messages"]) + _sent["max_tokens"] <= 8000)
big = LLM({"providers": [config.provider("lmstudio", base_url=f"http://127.0.0.1:{PORT}/v1",
                                         small="m8k", large="m8k")]})
big._cap[("lmstudio", "m8k")] = 250000
big.text("tutor", "large", _msgs, max_tokens=1600, compact="COMPACT")
check("a big allowance keeps the full prompt and everything else",
      BODIES[-1]["messages"][0]["content"] != "COMPACT" and len(BODIES[-1]["messages"]) == len(_msgs))
check("Groq's free-tier allowance is known before the first request",
      LLM({"providers": [config.provider("groq", key="x")]})._cap.get(("groq", "openai/gpt-oss-120b")) == 8000)

FLAKY["flaky"] = 2
fl = LLM({"providers": [config.provider("lmstudio", base_url=f"http://127.0.0.1:{PORT}/v1",
                                        small="flaky", large="flaky")]})
_slept = []
_real_sleep = prov.time.sleep
prov.time.sleep = lambda x: _slept.append(x)
out = fl.text("tutor", "small", [{"role": "user", "content": "hi"}], max_tokens=50)
prov.time.sleep = _real_sleep
check("two 503s in a row: backs off (1.5s, 3s) and the same model answers, instead of failing the turn",
      bool(out) and _slept[:2] == [1.5, 3.0] and FLAKY["flaky"] == 0)

BUSY.update({"busy1": 1, "busy2": 1})
WAIT_S.update({"busy1": 15, "busy2": 12})
both = LLM({"providers": [config.provider("lmstudio", base_url=f"http://127.0.0.1:{PORT}/v1",
                                          small="busy1", large="busy2")]})
both._models = lambda p, tier: ["busy1", "busy2"]
WAITED = []
both._wait = lambda agent, name, e: WAITED.append((name, e.wait))
out = both.text("quiz", "small", [{"role": "user", "content": "hi"}], max_tokens=50)
check("every model out of its per-minute allowance: wait for the soonest, then answer (not fail)",
      bool(out) and WAITED == [("lmstudio", 12)] and both.trace[-1]["model"] == "busy2")
BUSY.update({"busy1": 1, "busy2": 1})
WAITED.clear()
try:
    both.text("diagnose", "small", [{"role": "user", "content": "hi"}], max_tokens=50)
except NoModel:
    pass
check("naming a quiz mistake never sits out a rate limit (it's kept as pending instead)", WAITED == [])
BUSY.update({"busy1": 9, "busy2": 9})
WAITED.clear()
try:
    both.text("quiz", "small", [{"role": "user", "content": "hi"}], max_tokens=50)
    check("still limited after the wait: it fails, once", False)
except NoModel:
    check("still limited after the wait: it fails (a few bounded waits, never endless)", len(WAITED) <= 3)
BUSY.clear()
oc = LLM({"providers": [config.provider("lmstudio", base_url=f"http://127.0.0.1:{PORT}/v1",
                                        small="otpm", large="otpm")]})
out = oc.text("quiz", "small", [{"role": "user", "content": "hi"}], max_tokens=3000)
check("an output-per-minute cap (Groq's OTPM) is met by asking for less room, not failed",
      bool(out) and BODIES[-1]["max_tokens"] <= 2000)
e = prov._rate_limited(_Resp("Request too large for model `q` in organization `org_x` service tier `on_demand` "
                             "on output tokens per minute (OTPM): Limit 6000, Requested 9216, please reduce"))
check("the OTPM message is read", e.never_fits and e.out_limit == 6000 and "org_x" not in str(e))
from curieosity_core import cli as _cl  # noqa: E402
_raw = ("Every model failed — groq · openai/gpt-oss-120b: rate limited: tokens per minute (4,374 of 8,000 used, "
        "this needs 5,042); groq · qwen/qwen3.8-27b: rate limited (Request too large for model `qwen` in "
        "organization `org_01kgsjzdk2` service tier `on_demand` on output tokens per minute (OTPM): Lim)")
check("a rate limit is said in plain words: no model names, token counts or organisation ids",
      "busy" in _cl._plain_err(_raw) and not any(x in _cl._plain_err(_raw) for x in ("org_", "gpt-oss", "4,374")))
check("only that model is paused, not the whole provider, and it says why",
      "daily limit used up" in two._paused("lmstudio", "capped") and not two._paused("lmstudio", "m2")
      and "min" in two._paused("lmstudio", "capped"))
seen = []
from curieosity_core.steps import StepView  # noqa: E402
import io  # noqa: E402
buf = io.StringIO()
sv = StepView(stream=buf)
for ev in ({"kind": "start", "agent": "tutor", "provider": "groq", "model": "m", "in_tokens": 9000},
           {"kind": "error", "agent": "tutor", "provider": "groq", "model": "m", "error": "too big", "detail": "x"}):
    sv.on_event(ev)
sv.end()
check("the step view prints a failed step and the summary", "✗ write" in buf.getvalue()
      and "1 failed" in buf.getvalue())

# ── the command line ────────────────────────────────────────────────────────
print("cli")
env = dict(os.environ, CURIEOSITY_HOME=TMP, NO_COLOR="1")
root = os.path.dirname(HERE)


def run(*args):
    return subprocess.run([sys.executable, os.path.join(root, "curieosity.py"), *args],
                          capture_output=True, text=True, env=env, timeout=60)


check("curieosity --help", run("--help").returncode == 0)
out = run("sources").stdout
check("with no notebook, curieosity sources still lists notes added the old way",
      "osmosis.md" in out and "enzymes.docx" in out)
out = run("doctor").stdout
check("curieosity doctor reports models, notes and prompt size",
      "ollama" in out and "sources" in out and "tutor system prompt" in out)

# notebooks: a folder you drop files into, scoped search, quizzes saved in generated/
nbroot = os.environ["CURIEOSITY_NOTEBOOKS"]
out = run("new", "Bio", "revision", "--no-finder")
bio = os.path.join(nbroot, "Bio revision")
check("curieosity new makes the folder and its generated/ folder",
      out.returncode == 0 and os.path.isdir(os.path.join(bio, "generated")))
import shutil  # noqa: E402
shutil.copytree(os.path.join(notes, "bio"), os.path.join(bio, "bio"))       # "dropped in"
out = run("sources").stdout
check("files dropped into the folder are picked up by themselves", "bio/osmosis.md" in out)
out = run("add", os.path.join(notes, "enzymes.docx")).stdout
check("curieosity add copies a file into the notebook",
      os.path.exists(os.path.join(bio, "enzymes.docx")) and "enzymes.docx" in run("sources").stdout)
check("a file read in the old library is linked, not read again", "already read" in out)
out = run("ask", "--debug", "explain", "osmosis")
check("curieosity ask answers from the notebook and shows the trace",
      "Osmosis is water" in out.stdout and "tutor" in out.stdout and out.returncode == 0)
out = run()
check("curieosity with no arguments and no terminal prints the help (scripts never hang)",
      out.returncode == 0 and "usage" in out.stdout.lower())
from curieosity_core import menu as _menu  # noqa: E402
import builtins as _b  # noqa: E402
_real_input = _b.input
for typed, keys, want in (("2", "", 1), ("c", "abcd", 2), ("", "", None), ("9", "", None)):
    _b.input = lambda *_a, t=typed: t
    got = _menu.pick(["one", "two", "three"], keys=keys)
    check(f"menu without a terminal: typing {typed!r} picks {want}", got == want)
_b.input = _real_input
out = run("trace")
check("curieosity trace shows the last turn: route, passages, tutor, calls",
      out.returncode == 0 and "pipeline" in out.stdout and "query" in out.stdout
      and "model calls" in out.stdout and "tutor" in out.stdout)
out = run("trace", "--call", "1")
check("curieosity trace --call shows the exact prompt and output",
      out.returncode == 0 and "── system ──" in out.stdout and "OUTPUT" in out.stdout)
check("curieosity trace list", "calls" in run("trace", "list").stdout)
out = run("replay", "2")
check("curieosity replay re-sends a recorded call", out.returncode == 0 and "after #1" in out.stdout)
out = subprocess.run([sys.executable, os.path.join(root, "curieosity.py"), "ask", "explain", "osmosis"],
                     capture_output=True, text=True, timeout=60,
                     env=dict(env, CURIEOSITY_SKIP="review", CURIEOSITY_LARGE="large"))
check("CURIEOSITY_SKIP=review turns the reviewer off for a run",
      out.returncode == 0 and "review" not in run("trace").stdout.split("model calls")[1])
evf = os.path.join(TMP, "evals.txt")
run("eval", evf)
with open(evf, "w") as f:
    f.write("Q: explain osmosis\nexpect: water, membrane\nsource: osmosis\n\n"
            "Q: what is osmosis\nexpect: photosynthesis\n")
out = run("eval", evf)
check("curieosity eval scores each question by stage and writes a report",
      out.returncode == 0 and "1/2 answers passed" in out.stdout and "report:" in out.stdout)
out = run("search", "gravity in a vacuum").stdout
check("search only sees the open notebook (physics.txt isn't in it)", "physics.txt" not in out)
os.remove(os.path.join(bio, "enzymes.docx"))
out = run("sources").stdout
check("a file deleted from the folder is noticed", "enzymes.docx  gone from the folder" in out)
check("and is no longer listed", "enzymes.docx" not in run("sources").stdout)
run("new", "Physics", "--no-finder")
shutil.copy(os.path.join(notes, "physics.txt"), os.path.join(nbroot, "Physics"))
out = run("search", "gravity in a vacuum").stdout
check("a second notebook has its own notes", "physics.txt" in out and "osmosis" not in out)
out = run("notebooks").stdout
check("curieosity notebooks lists both, marking the open one", "› Physics" in out and "Bio revision" in out)
check("curieosity open switches by name prefix", "Bio revision" in run("open", "bio").stdout
      and "osmosis" in run("search", "osmosis").stdout)
out = subprocess.run([sys.executable, os.path.join(root, "curieosity.py"), "quiz", "osmosis", "-n", "2"],
                     input="A\nB\n", capture_output=True, text=True, env=env, timeout=60)
made = [f for f in os.listdir(os.path.join(bio, "generated")) if f.startswith("Quiz ")]
check("a quiz is saved as Markdown in generated/", out.returncode == 0 and len(made) == 1
      and made[0].endswith(".md") and "## 1." in open(os.path.join(bio, "generated", made[0])).read())
check("and Gaps.md is kept in the notebook alongside it",
      os.path.exists(os.path.join(bio, "generated", "Gaps.md")))
check("generated/ is never read back in as notes", "Quiz" not in run("sources").stdout.split("generated/")[0])

# ── what came over from the web app: plans, the diagnostic, flashcards, re-teaching ──
def feed(*args, stdin=""):
    return subprocess.run([sys.executable, os.path.join(root, "curieosity.py"), *args], input=stdin,
                          capture_output=True, text=True, env=env, timeout=90)


out = run("plan").stdout
check("curieosity plan builds a plan from the notebook's topics",
      "Study plan" in out and "Osmosis and water potential" in out and "Enzymes and catalysis" in out)
check("the plan is weighted by the quizzes already taken in this notebook",
      re.search(r"\d+ of \d+ right|\d+% right", out) is not None)
check("no topic is shown with a made-up score", "(0 answered)" not in out and "60%" not in out)
check("the plan gets its notes and an opening line", "potato-cylinder" in out and "starting with osmosis" in out)
check("the plan is saved into generated/", os.path.exists(os.path.join(bio, "generated", "Study plan.md")))
calls_before = CALLS.count("syllabus")
run("plan")
check("the notebook's topics are read once and cached", CALLS.count("syllabus") == calls_before)
out = run("plan", "today").stdout
check("curieosity plan today lists what to do and how", "1." in out and "curieosity " in out)
# ── guided teaching: one prompt, then buttons ──────────────────────────────
# Piped, the buttons are numbered answers: 1 = the first button.
#   lesson 1: landed (1) → move on (2)
#   lesson 2: didn't land (2) → another explanation (1) → re-taught → landed (1) → stop (3)
TUTOR_USERS.clear()
r = feed("teach", stdin="1\n2\n2\n1\n1\n3\n")
out = r.stdout
check("curieosity teach starts on the notes' first topic with no question typed",
      "LESSON 1 OF 3" in out and "Osmosis and water potential" in out and r.returncode == 0)
check("after an explanation the app asks 'Did that land?' itself", out.count("Did that land?") >= 3)
check("yes → a question to test it, or the next topic",
      "Test your understanding, or move on?" in out and "Move on to the next topic" in out)
check("moving on teaches the next topic", "LESSON 2 OF 3" in out and "Enzymes and catalysis" in out)
check("no → 'Would you like another explanation?'", "Would you like another explanation?" in out)
check("yes to another explanation re-teaches it a different way",
      any("different way" in u and "Enzymes and catalysis" in u for u in TUTOR_USERS))
check("the lesson ends with a summary", "Lesson over" in out and "topics taught      2" in out)
out = feed("teach", stdin="").stdout
check("the next lesson picks up at the first topic that hasn't landed",
      "LESSON 3 OF 3" in out and "Active transport" in out)
# The question can't be written (rate limited): say so plainly, and never as if they got it right.
#   landed (1) → test me (1) → [no question] → try again (1) → [no question] → stop (3)
QUIZ_BUSY["on"] = True
out = feed("teach", stdin="1\n1\n1\n3\n").stdout
QUIZ_BUSY["on"] = True
q1 = feed("quiz", "osmosis", "-n", "1").stdout
QUIZ_BUSY["on"] = False
check("no question written: a plain 'couldn't', never the provider's own words",
      "Couldn't write the question" in q1 and "busy" in q1 and "Every model failed" not in q1
      and "try again in 90s" not in q1)
check("no question written: not treated as a right answer", out.count("No question this time") == 2
      and "Spot on" not in out and out.count("Nice. Test your understanding") == 1)
check("'Try again' asks the question again straight away", out.count("writing a question") == 2)
import prompts as _pr  # noqa: E402
check("the tutor is told not to end on its own check-in",
      "did that land, and would they like a question" not in _pr.get("_CONVERSATION_SYSTEM_PROMPT")
      and "The app asks \"Did that land?\" itself" in _pr.get("_READABILITY")
      and "NEVER end with \"did that land?\"" in _pr.get("_CONVERSATION_SYSTEM_PROMPT"))

import datetime as _dtm  # noqa: E402
for _args, _why in ((["--exam", "2020-01-01"], "isn't in the future"),
                    (["--exam", (_dtm.date.today() + _dtm.timedelta(days=1)).isoformat()], "too soon"),
                    (["--exam", "tomorrow"], "isn't a date"),
                    (["--days", "0"], "1 to 60 days"), (["--minutes", "-5"], "between 10 and 360")):
    _r = run("plan", "new", *_args)
    check(f"plan refuses {' '.join(_args)} (and exits 1) instead of building something untrue",
          _why in _r.stdout and _r.returncode == 1)
_r = run("add", "/no/such/file.pdf")
check("curieosity add of a file that isn't there exits 1", _r.returncode == 1)
_r = run("plan", "done", "99")
check("plan done 99 says there's no such block, and exits 1", "no block 99" in _r.stdout and _r.returncode == 1)
out = run("plan", "new").stdout
check("a plan built from quizzes (no diagnostic taken) never says it was built from a diagnostic",
      "Built from your diagnostic" not in out and "quiz results so far" in out)

out = run("plan", "done", "1").stdout
check("curieosity plan done ticks a block off", "✓" in out
      and "[x]" in open(os.path.join(bio, "generated", "Study plan.md")).read())
out = run("plan", "drop", "active transport").stdout
check("curieosity plan drop removes a topic and it stays removed",
      "Dropped" in out and "Active transport" not in run("plan").stdout.split("Strategy")[-1])
run("open", "Physics")
out = feed("plan", "new", "--exam", "2099-01-01").stdout
check("an exam plan with no evidence asks for the diagnostic", "curieosity diagnostic" in out)
run("open", "Bio")
out = feed("diagnostic", stdin="B\nB\nB\n").stdout
check("curieosity diagnostic asks one question per topic, labelled", out.count("[Osmosis and water potential]") == 1
      and "[Enzymes and catalysis]" in out)
check("and rebuilds the plan from the result", "rebuilding your study plan" in out and "Study plan" in out)
check("a wrong answer is diagnosed into a real belief, not 'Picked X'",
      "reversed the gradient" in out or "Thinks water moves" in run("gaps").stdout)
out = run("gaps").stdout
check("gaps show where they are on the check-up ladder", "not got right yet" in out and "seen" in out)
check("the same belief from three questions is one gap, counted three times",
      out.count("Thinks water moves from low to high") == 1)
out = feed("flashcards", "osmosis", "-n", "3", stdin="\ny\n\nn\n\ny\n\ny\n").stdout
made = os.listdir(os.path.join(bio, "generated"))
check("curieosity flashcards reviews the cards and counts what you knew", "knew 2/3" in out)
check("and saves them as Markdown and an Anki .tsv",
      any(f.startswith("Flashcards") and f.endswith(".md") for f in made)
      and any(f.startswith("Flashcards") and f.endswith(".tsv") for f in made))
out = feed("fix", stdin="A\nB\nC\nD\n").stdout
check("curieosity fix re-teaches the strongest gap and checks it", "Gap #" in out and "Check:" in out
      and "ball rolling downhill" in out)
check("a wrong check switches style; a right one credits the gap",
      ("trying" in out) or ("✓ right" in out))
out = run("review").stdout
check("curieosity review groups today's mistakes and saves the fixes", "Direction of osmosis" in out
      and "fix:" in out and any(f.startswith("Review ") for f in os.listdir(os.path.join(bio, "generated"))))
out = run("next").stdout
check("curieosity next suggests something to do", "1." in out and "curieosity " in out)
out = feed("chat", stdin="/plan today\n/next\n/exit\n").stdout
check("plan and next work as slash commands in chat, and say /commands, not shell ones",
      "1." in out and "/" in out and "curieosity chat" not in out and "curieosity quiz" not in out)
from curieosity_core.prompt import matches as _slash_matches  # noqa: E402
from curieosity_core.cli import SLASH  # noqa: E402


def _top(q):
    m = _slash_matches(q, SLASH)
    return m[0][0][0] if m else None


check("the slash list filters fuzzily", _top("fc") == "/flashcards" and _top("qz") == "/quiz"
      and _top("nxt") == "/next" and _top("diag") == "/diagnostic" and _top("") == "/teach")
check("a prefix beats letters scattered through another command", _top("s") == "/sources"
      and _top("se") == "/search" and _top("fo") == "/folder")
check("words in what a command does count too", _top("mistakes") in ("/review", "/check")
      and _top("zzz") is None)
out = feed("chat", stdin="/notebooks\n/sources\n/zzz\n/nxt\n/open\n/help\n/exit\n").stdout
check("the new slash commands run in chat", "/flashcards" in out and "no command /zzz" in out
      and "/open needs notebook after it" in out and "did you mean /next" in out)
out = feed("chat", stdin="notebooks\ntrace\n/home\n").stdout
check("command words work without the slash, and /home leaves chat", "Notebook" in out or "notebook" in out)
saved_cfg = open(config.CONFIG_PATH).read() if os.path.exists(config.CONFIG_PATH) else None
out = feed("setup", stdin="").stdout
check("setup when already set up shows what's there", "Your setup" in out and "Done" in out)
if saved_cfg is not None:
    open(config.CONFIG_PATH, "w").write(saved_cfg)

# a file that failed is retried once the reader has been improved
open(os.path.join(bio, "broken.pdf"), "wb").write(b"%PDF-1.4 not really a pdf")
first = run("sources").stdout
again = run("sources").stdout
c.store.cache_put("reader_version", 1, ttl=0)          # as if it failed under the old reader
after_upgrade = run("sources").stdout
check("an unreadable PDF is reported once, then left quiet",
      "broken.pdf" in first and "✗" in first and "✗ broken.pdf" not in again)
check("after a reader upgrade, files that failed are tried again", "✗" in after_upgrade
      and "broken.pdf" in after_upgrade)
os.remove(os.path.join(bio, "broken.pdf"))
from curieosity_core import ingest as _ing  # noqa: E402
check("PDFs are read by pdfminer first (word spacing), pypdf second",
      "pdfminer" in _ing._read_pdf.__code__.co_names or "_pdf_pdfminer" in _ing._read_pdf.__code__.co_names)

# gap dedup and re-opening, directly
from curieosity_core import gaps as gapmod  # noqa: E402
g1 = gapmod.record(c, "Thinks the cell wall stops water entering the cell", origin="chat")
g2 = gapmod.record(c, "Thinks the cell wall stops water entering", origin="chat")
check("a reworded gap is counted, not filed twice", g1["new"] and not g2["new"] and g2["id"] == g1["id"])
c.store.resolve_misconception(g1["id"])
g3 = gapmod.record(c, "Thinks the cell wall stops water entering the cell", origin="quiz")
check("a resolved gap that comes back is re-opened", g3["id"] == g1["id"] and g3["reopened"]
      and c.store.misconception(g1["id"])["resolved_at"] is None)
row = c.store.misconception(g1["id"])
check("a gap never answered right is open at the bottom of the ladder", (row["step"] or 0) == 0
      and "not got right yet" in Store.status(row))
c.store.credit_misconception(g1["id"])
row = c.store.misconception(g1["id"])
check("getting it right books a check in 2 days", row["step"] == 1
      and abs(row["due_at"] - row["last_right_at"] - 2 * 86400) < 5 and "check in 2 days" in Store.status(row))
check("curieosity gaps", run("gaps", "--all").returncode == 0)
check("curieosity web without setup explains itself", "isn't set up" in run("web", "osmosis").stdout)

# ── the audit: B1–B5 ────────────────────────────────────────────────────────
print("audit fixes")
from curieosity_core import tutor as _tutor  # noqa: E402
import prompts  # noqa: E402
CALLS.clear()
r = c.ask("what is newton's second law")
check("B1: a short FACTUAL router answer is not shown; the tutor answers from the notes",
      "tutor" in CALLS and "F = ma" not in r["answer"])
check("B1: a social message still gets the router's quick reply", c.ask("thanks!")["answer"] == "Any time!")
check("B1: practice without a router subject keeps the subject, not the asking words",
      c.ask("quiz me on enzymes please")["action"]["topic"] == "enzymes")
fixes, nw = _tutor._sort_problems('WRONG: "Water moves to the dilute side." → it moves to the concentrated side\n'
                                  'NOTES_WRONG: "osmosis moves solute" → osmosis is the movement of water')
check("B2: typed problems are sorted: fixes for the tutor, the notes' own mistakes apart",
      fixes == ['WRONG: "Water moves to the dilute side." → it moves to the concentrated side']
      and nw == [("osmosis moves solute", "osmosis is the movement of water")])
_real_review = c._review
c._review = lambda *a, **k: {"supported": True, "taught": True, "note": "", "problems": "",
                             "fixes": [], "notes_wrong": [("osmosis moves solute", "osmosis moves water")]}
CALLS.clear()
r = c.ask("explain osmosis")
c._review = _real_review
check("B2: when only the NOTES are wrong the answer stands, nothing is rewritten, and it's filed as a gap",
      "revise" not in CALLS and r["answer"].startswith("Osmosis is water")
      and any(g["description"] == "osmosis moves solute" for g in c.store.open_misconceptions(limit=100)))
check("B2: the reviewer is told the notes can be wrong", "NOTES_WRONG" in prompts.get("_CLI_REVIEW_SYSTEM")
      and "notes win" not in prompts.get("_CLI_REVISE"))
check("B3: with no router subject, practice is about the notes' subject, not the student's sentence",
      _tutor._subject_of("isn't osmosis when salt moves in?", [{"text": "Osmosis is the movement of water"}])
      == "osmosis movement water")
import builtins as _bi  # noqa: E402
_real_in = _bi.input
def _eof(*_a):
    raise EOFError
_bi.input = _eof
from curieosity_core import cli as _cli  # noqa: E402
check("B4: Ctrl+D at a quiz answer stops the quiz (no answer, no gap)", _cli._pick("ABCD") is None)
check("B4: Ctrl+D at 'want a quiz? [y]' is a no", _cli._ask_input("y/n", "y", eof="n") == "n")
check("B4: Ctrl+D in a menu goes back", _menu.pick(["a", "b"], keys="ab") is None)
_bi.input = _real_in
ps = [{"name": "chapter4.pdf", "page": "p.2", "text": "Osmosis moves water molecules across a partially "
       "permeable membrane from high water potential to low water potential."},
      {"name": "chapter4.pdf", "page": "p.5", "text": "Turgid plant cells: the vacuole swells and the cell wall "
       "resists, so pressure builds and the cell becomes firm."},
      {"name": "chapter4.pdf", "page": "p.9", "text": "Enzymes are biological catalysts with an active site."},
      {"name": "notes.md", "page": "", "text": "Water potential is lowered by dissolving solutes in water."}]
_ans = ("Water moves by osmosis across the partially permeable membrane, from high water potential to low "
        "water potential. In the vacuole the water swells it against the cell wall, so the cell becomes turgid "
        "and firm. Dissolving solutes lowers water potential.")
check("B5: the code works out which files and pages an answer drew on (the model doesn't list them)",
      _tutor.cite(_ans, ps) == ["chapter4.pdf p.2, p.5", "notes.md"])
check("…a passage the answer never used isn't cited", "p.9" not in str(_tutor.cite(_ans, ps))
      and _tutor.cite("Hello there! Good luck.", ps) == [])

# ── the audit: B6–B11 ───────────────────────────────────────────────────────
print("audit fixes 2")
from curieosity_core import notebooks as _nbm, notes_check as _nc, quiz as _qz  # noqa: E402
from curieosity_core.store import Store as _St  # noqa: E402
g1 = c.record_gap("A moving object needs a force to keep moving", "No force is needed to keep moving.",
                  topic="forces")
CALLS.clear()
g2 = c.record_gap("Thinks the spaceship will stop when its engine is off", "", topic="forces")
check("B6: the same wrong idea in another example counts the gap again, not a second gap",
      "gap_same" in CALLS and not g2["new"] and g2["id"] == g1["id"])
check("B6: gaps are asked for as the general idea, not the story",
      "any example" in prompts.get("_CLI_BELIEF_RULE"))
c.store.credit_misconception(g1["id"])
c.record_gap("A moving object needs a force to keep moving", "", topic="forces")
row = c.store.misconception(g1["id"])
check("B7: a gap that comes back starts the ladder over", (row["step"] or 0) == 0 and row["due_at"] is None)

# ── the check-up ladder, on a simulated clock ───────────────────────────────
from curieosity_core import store as _stmod  # noqa: E402
_real_time = _stmod.time.time
_now = [_real_time()]
_stmod.time.time = lambda: _now[0]
try:
    ls = Store(":memory:")
    gid = ls.add_misconception("Thinks heavier objects fall faster")
    D = 86400
    check("ladder: first right answer -> step 1, not closed", not ls.credit_misconception(gid)
          and ls.misconception(gid)["step"] == 1)
    check("ladder: right again the same day doesn't count", not ls.credit_misconception(gid)
          and ls.misconception(gid)["step"] == 1)
    _now[0] += D
    check("ladder: right again on another day closes it", ls.credit_misconception(gid)
          and ls.misconception(gid)["resolved_at"] and ls.misconception(gid)["step"] == 2)
    _now[0] += 3 * D
    ls.credit_misconception(gid)
    check("ladder: an early right answer on a closed gap doesn't move it", ls.misconception(gid)["step"] == 2)
    check("ladder: nothing due before its check-up", ls.due_checkups() == [])
    for wait, step in ((4, 3), (21, 4)):
        _now[0] += wait * D
        check(f"ladder: due after its wait (step {step - 1})", [g["id"] for g in ls.due_checkups()] == [gid])
        ls.credit_misconception(gid)
        check(f"ladder: a due check-up passed -> step {step}", ls.misconception(gid)["step"] == step)
    _now[0] += 60 * D
    ls.credit_misconception(gid)
    row = ls.misconception(gid)
    check("ladder: passing the 60-day check-up retires it for good", row["retired_at"] and row["due_at"] is None
          and "retired" in Store.status(row))
    _now[0] += 400 * D
    check("ladder: a retired gap is never due again", ls.due_checkups() == [])
    ls.bump_misconception(gid)
    row = ls.misconception(gid)
    check("ladder: making the mistake again un-retires it, open at the start", not row["retired_at"]
          and not row["resolved_at"] and row["step"] == 0)
    many = [ls.add_misconception(f"gap {i}") for i in range(6)]
    for m in many:
        ls.credit_misconception(m)
    _now[0] += 3 * D
    check("check-ups: at most 3 offered", len(ls.due_checkups()) == 3)
    for g in ls.due_checkups():
        ls.credit_misconception(g["id"])
    check("check-ups: once 3 are done today, no more until tomorrow", ls.due_checkups() == [])
    _now[0] += D
    check("check-ups: the rest come back the next day", len(ls.due_checkups()) == 3)
finally:
    _stmod.time.time = _real_time
check("B8: a question followed by a claim is checked for a misconception",
      _tutor._might_assert("What do my notes say? I reckon heavier things fall faster")
      and not _tutor._might_assert("what is osmosis in plant cells"))
r = c.ask("Do my files disagree?")
check("notes: 'do my files disagree?' goes to the notes check, not the tutor",
      r["action"] and r["action"]["type"] == "notes_check")
res = _nc.check(c)
check("notes: the notes check reports the mistake and files it as a gap from the notes",
      res["problems"] and res["problems"][0]["right"] == "osmosis is the movement of water"
      and any(g["origin"] == "notes" and "solute" in g["description"] for g in c.store.open_misconceptions(200)))
check("notes: a correct line the first reading flags is not confirmed, so not shown or filed as a gap",
      len(res["problems"]) == 1 and res["unconfirmed"] == 1 and "notes_confirm" in CALLS
      and not any("SA:V" in g["description"] for g in c.store.open_misconceptions(200)))
KEYS_MODE["mode"] = "reject_first"
QUIZ_USERS.clear()
qk = _qz.generate(c, "osmosis", 2)
KEYS_MODE["mode"] = "agree"
check("quiz: a question whose key a second model doesn't agree with is dropped, and another written",
      qk["dropped"] >= 1 and len(qk["items"]) == 2 and len(QUIZ_USERS) >= 2
      and all(it["options"][it["correct_index"]] == it["answer"] for it in qk["items"]))
KEYS_MODE["mode"] = "down"
qu = _qz.generate(c, "osmosis", 1)
KEYS_MODE["mode"] = "agree"
_qid = c.store.add_quiz("osmosis", qu["items"])
_it = qu["items"][0]
_m = _qz.mark(c, _qid, _it, (_it["correct_index"] + 1) % 4)
check("quiz: when no model could check the keys, a wrong answer is marked but never filed as a gap",
      qu["unchecked"] and _it.get("unchecked") and not _m["correct"] and _m["gap"] is None)
q1 = _qz.generate(c, "osmosis", 2)
c.store.add_quiz("osmosis", q1["items"])
QUIZ_USERS.clear()
_qz.generate(c, "osmosis", 2)
check("quiz: questions already asked are listed so they aren't asked again",
      "ALREADY ASKED" in QUIZ_USERS[-1] and q1["items"][0]["question"][:40] in QUIZ_USERS[-1])
r = c.ask("quiz me on what I get wrong")
check("quiz: 'quiz me on what I get wrong' is a quiz on the gap store", r["action"].get("gaps") is True)
gq = _qz.generate(c, "", 2, from_gaps=True)
gid = gq["items"][0]["gap_id"]
check("quiz: a gaps quiz writes each question for one gap, with its correction as the answer",
      gid and "right idea" in QUIZ_USERS[-1] and "authoritative" in QUIZ_USERS[-1])
seen0 = c.store.misconception(gid)["seen"]
wrong = next(i for i in range(len(gq["items"][0]["options"])) if i != gq["items"][0]["correct_index"])
qid = c.store.add_quiz("your gaps", gq["items"])
_qz.mark(c, qid, gq["items"][0], wrong)
check("quiz: getting a gap's question wrong counts THAT gap again",
      c.store.misconception(gid)["seen"] == seen0 + 1)
gone_dir = os.path.join(os.environ["CURIEOSITY_NOTEBOOKS"], "Temp notes")
os.makedirs(gone_dir, exist_ok=True)
with open(os.path.join(gone_dir, "secret.md"), "w") as f:
    f.write("# Secret\nThe launch code for the school hackathon is lemon-tree-42, keep it private.\n")
tnb = _nbm.find(c.store, "Temp notes")
_nbm.sync(c, tnb)
had = c.store._all("SELECT COUNT(*) AS n FROM chunks WHERE text LIKE '%lemon-tree-42%'")[0]["n"]
import shutil as _sh  # noqa: E402
# Renamed: everything moves with it (the tester's "Science" -> "Science (Year 11)").
_tid = tnb["id"]
_sid = c.store.new_session()
c.store._x("UPDATE sessions SET notebook_id = ? WHERE id = ?", (_tid, _sid))
c.store._x("INSERT INTO quizzes(topic, items, notebook_id) VALUES ('t', '[]', ?)", (_tid,))
renamed = gone_dir + " (Year 11)"
os.rename(gone_dir, renamed)
rec = _nbm.reconcile(c.store)
check("a renamed notebook folder keeps its history: same notebook, new name",
      rec["moved"] and rec["moved"][0][:2] == ("Temp notes", "Temp notes (Year 11)") and not rec["missing"]
      and c.store.history_counts(_tid)["chats"] == 1 and c.store.history_counts(_tid)["quizzes"] == 1
      and c.store.notebook(renamed)["id"] == _tid and len(c.store._all("SELECT 1 FROM notebooks WHERE path = ?", (renamed,))) == 1)
# A folder from before the marker existed: recognised by its files.
os.remove(os.path.join(renamed, _nbm.MARKER))
c.store._x("UPDATE notebooks SET uid = NULL WHERE id = ?", (_tid,))
os.rename(renamed, gone_dir)
rec = _nbm.reconcile(c.store)
check("a renamed folder with no marker is still recognised, by its files",
      rec["moved"] and c.store.notebook(gone_dir)["id"] == _tid)
# Gone for real: kept, never deleted without a yes.
_sh.rmtree(gone_dir)
rec = _nbm.reconcile(c.store)
check("a notebook whose folder is gone is kept, history and all, not deleted",
      rec["missing"] and c.store.history_counts(_tid)["chats"] == 1
      and c.store._all("SELECT COUNT(*) AS n FROM chunks WHERE text LIKE '%lemon-tree-42%'")[0]["n"] == had)
check("…and it's only reported once", not _nbm.reconcile(c.store)["missing"])
out = run("forget", "Temp notes", "--yes")
check("deleting it is a separate, explicit command, and deletes its passages from curieosity.db",
      "Deleted Temp notes" in out.stdout
      and c.store._all("SELECT COUNT(*) AS n FROM chunks WHERE text LIKE '%lemon-tree-42%'")[0]["n"] == 0
      and not c.store._all("SELECT 1 FROM notebooks WHERE name = 'Temp notes'"))
with open(c.store.path, "rb") as f:
    check("…and the text doesn't linger in the database file", b"lemon-tree-42" not in f.read())

# ── pictures: scans, photos, diagrams ───────────────────────────────────────
print("pictures")
pic_dir = os.path.join(os.environ["CURIEOSITY_NOTEBOOKS"], "Physics pics")
os.makedirs(pic_dir, exist_ok=True)
import shutil as _sh2  # noqa: E402
_made = False
try:
    from PIL import Image as _Im, ImageDraw as _Dr  # noqa: E402
    from reportlab.pdfgen import canvas as _cv  # noqa: E402
    from reportlab.lib.pagesizes import A4 as _A4  # noqa: E402
    _made = True
except ImportError:
    print("  (skipped: needs pillow + reportlab to make test files)")
if _made:
    import math as _m  # noqa: E402
    graph = _Im.new("RGB", (500, 320), "white")
    _Dr.Draw(graph).line([(40, 280), (300, 60), (480, 60)], fill="blue", width=4)
    graph.save(os.path.join(TMP, "graph.png"))
    logo = _Im.new("RGB", (260, 100), (30, 60, 200))
    logo.save(os.path.join(TMP, "logo.png"))
    scan = _Im.new("RGB", (620, 877), (245, 245, 240))
    scan.save(os.path.join(TMP, "scan.png"))
    cv = _cv.Canvas(os.path.join(pic_dir, "motion.pdf"), pagesize=_A4)
    W_, H_ = _A4
    for page in range(3):
        cv.drawImage(os.path.join(TMP, "logo.png"), 40, H_ - 120, width=130, height=50)
        if page == 0:
            cv.drawString(60, H_ - 180, "Motion graphs. The gradient of a velocity-time graph is the acceleration, "
                                        "and the area under it is the distance travelled.")
            cv.drawImage(os.path.join(TMP, "graph.png"), 80, H_ - 520, width=400, height=256)
        elif page == 1:
            cv.drawImage(os.path.join(TMP, "scan.png"), 0, 0, width=W_, height=H_)
        else:
            cv.drawString(60, H_ - 160, "Circuit diagram: two resistors in series with a cell, see the drawing below.")
            for k in range(160):
                a = k / 160 * 2 * _m.pi
                cv.line(300, 400, 300 + 150 * _m.cos(a), 400 + 150 * _m.sin(a))
        cv.showPage()
    cv.save()
    _sh2.copy(os.path.join(TMP, "graph.png"), os.path.join(pic_dir, "whiteboard.png"))
    for p_ in c.llm.chain:
        p_["vision"] = "fake-vision"
    pnb = _nbm.find(c.store, "Physics pics")
    CALLS.clear()
    evs = _nbm.sync(c, pnb)
    texts = " ".join(r["text"] for r in c.store._all("SELECT text FROM chunks"))
    added = {e["name"]: e for e in evs if e["kind"] == "added"}
    check("a PDF's figure, scanned page and drawn diagram are all read (the repeated logo isn't)",
          added.get("motion.pdf", {}).get("pictures") == 3 and CALLS.count("vision") >= 3
          and "velocity-time graph: velocity rises" in texts and "Half-life is the time taken" in texts
          and "circuit diagram: a cell" in texts.lower())
    check("a picture file on its own becomes notes", added.get("whiteboard.png", {}).get("chunks", 0) >= 1)
    fig = c.store._all("SELECT page FROM chunks WHERE text LIKE 'Figure: A velocity-time%'")
    check("a figure's passage keeps its page", fig and fig[0]["page"] == "p.1 figure")
    CALLS.clear()
    os.utime(os.path.join(pic_dir, "motion.pdf"))
    with open(os.path.join(pic_dir, "motion.pdf"), "ab") as fh:
        fh.write(b"\n%touched\n")
    _nbm.sync(c, pnb)
    check("a picture is never described twice (cached by its bytes)", CALLS.count("vision") == 0)
    msgs = [m for t in c.llm.trace if t.get("agent") == "vision" for m in t["messages"]]
    check("trace files don't carry megabytes of picture", all("base64" not in json.dumps(m) for m in msgs))
    # A rate limit on the way in: the text goes in now, the pictures later.
    from curieosity_core import figures as _fg  # noqa: E402
    _sh2.copy(os.path.join(TMP, "graph.png"), os.path.join(pic_dir, "graph2.png"))
    _Im.open(os.path.join(TMP, "graph.png")).rotate(90, expand=True).save(os.path.join(pic_dir, "graph2.png"))
    for p_ in c.llm.chain:
        p_["vision"] = "busy-vision"
    evs = _nbm.sync(c, pnb)
    busy = [e for e in evs if e["name"] == "graph2.png"]
    check("a picture that hits a rate limit is reported as 'later', not as unreadable",
          busy and busy[0]["kind"] == "failed" and "try again" in busy[0]["error"])
    for p_ in c.llm.chain:
        p_["vision"] = "fake-vision"
    c.llm._down.clear()
    c.store._x("UPDATE cache SET value = json_set(value, '$.after', 0) WHERE key LIKE 'figpending:%'")
    _fg.retry_pending(c)
    evs = _nbm.sync(c, pnb)
    check("…and read on a later run once the limit has passed",
          any(e["name"] == "graph2.png" and e["kind"] in ("added", "updated") for e in evs)
          and not c.store._all("SELECT 1 FROM cache WHERE key LIKE 'figpending:%'"))
    n_before = len(c.store.notebook_files(pnb["id"]))
    check("sources --reread reads a notebook again from scratch",
          _nbm.forget_reads(c.store, pnb) == n_before and not c.store.notebook_files(pnb["id"])
          and any(e["kind"] == "added" for e in _nbm.sync(c, pnb)))
    for p_ in c.llm.chain:
        p_["vision"] = ""

# ── the look: colours, the pen, the openings ───────────────────────────────
print("look")
from curieosity_core import look, opening, pen  # noqa: E402
check("piped output has no colour codes at all", look.fg("blue", "x") == "x" and look.depth() == 0)
check("the 256-colour fallback rounds sensibly", look.to256(0x1a, 0x33, 0xc4) in range(16, 256)
      and look.to256(255, 255, 255) in (231, 255))
ops, share = pen.changes("the sap is more dilute than the water", "the sap is more concentrated than the water")
check("the pen finds exactly the swapped words", len(ops) == 1 and share < 0.2
      and pen.summary("the sap is more dilute than the water",
                      "the sap is more concentrated than the water") == ['fix: "dilute" → "concentrated"'])
check("a big rewrite is too much for the pen", pen.changes("a b c d", "w x y z")[1] > pen.MAX_SHARE)
look._cache.update(depth=24, theme="dark")
try:
    d = opening.Daily(["one", "two"], "hint", "status", 2)
    frames = [d.frame(t) for t in (0, 500, 1200, 2100, 2600, 3000, d.END)]
    f = opening.First(setup_next=False)
    first = [f.frame(t) for t in (100, 1000, 3000, 4200, 7000, 9000, 11000, 13500)]
    check("both openings draw every phase without errors",
          all(len(x) == opening.H for x in frames) and all(len(x) == 18 for x in first))
    check("the daily opening ends on the home menu and today's object",
          any("one" in look.re.sub(r"\x1b\[[0-9;]*m", "", ln) for ln in frames[-1]))
finally:
    look._cache.clear()

# ── the web app still sees the shared code ──────────────────────────────────
print("shared with the web app")
try:
    import critic  # noqa: E402  (web-app module; not in the CLI repo)
except ImportError:
    critic = None
from curieosity_core import review  # noqa: E402
if critic is not None:
    check("critic uses the shared parse_review", critic.parse_review is review.parse_review)

# ── the trace viewer's steps ───────────────────────────────────────────────
from curieosity_core import traceview, tracefile as _tf  # noqa: E402
_r1 = c.ask("what is osmosis?")
_r2 = c.ask("and why does it matter for plants?", _r1["session_id"])
_, _td = _tf.load(_r2["trace_file"])
_st = traceview.steps(_td)
_names = [x["name"] for x in _st]
check("a trace becomes steps in order: you, route, find, write, …, shown",
      _names[0] == "you" and "route" in _names and "find" in _names and "write" in _names
      and _names.index("find") < _names.index("write") and _names[-1] == "shown")
_w = _st[_names.index("write")]
check("the write step shows the chat history it was sent, apart from the system prompt",
      any(t.startswith("Chat history") and "what is osmosis?" in b for t, _, b in _w["sections"])
      and any(t == "System prompt" for t, _, _b in _w["sections"]))
check("the turn's own history is saved in the trace", len(_td.get("history") or []) == 2)
check("without a terminal the viewer steps aside for the text report", traceview.trace("1") is False)
# ── thinking that eats the whole budget; mistakes no model could name ──────
sv_llm = LLM({"providers": [config.provider("lmstudio", base_url=f"http://127.0.0.1:{PORT}/v1",
                                            small="starve", large="starve")]})
out = sv_llm.text("day_review", "small", [{"role": "user", "content": "hi"}], max_tokens=700)
check("a reply that spent its whole room thinking is retried with more room", bool(out)
      and sv_llm.trace[-1].get("first_try") and sv_llm.trace[-1]["max_tokens"] == 1400)
from curieosity_core import gaps as _gm  # noqa: E402
_dead = LLM({"providers": [config.provider("ollama", base_url=f"http://127.0.0.1:{DEAD}")]})
_live = c.llm
c.llm = _dead
_it = {"id": 1, "question": "Which way does water move in osmosis?", "options": ["A", "B", "C", "D"],
       "answer": "B", "correct_index": 1, "topic": "osmosis", "explanation": "Down the water potential gradient."}
_qid = c.store.add_quiz("osmosis", [_it])
_m = quiz.mark(c, _qid, _it, 0)
_g = c.store.misconception(_m["gap"]["id"])
check("with no model to name it, a mistake is kept as pending, not filed as a label",
      _m["gap"].get("pending") and _g["pending"] and "Not named yet" in _g["description"])
c.llm = _live
check("once a model answers, the pending mistake is named as a real belief",
      _gm.rediagnose(c) >= 1 and c.store.misconception(_g["id"]) is None
      and any("Thinks water moves" in r["description"] for r in c.store.open_misconceptions(200)))
_old = c.store.add_misconception("Picked “A” for: Which way does water move in osmosis?", topic="osmosis")
check("an old 'Picked X for' label is found in its quiz and named too",
      _gm.rediagnose(c) >= 1 and c.store.misconception(_old) is None)
# ── fix: an answer key a second model won't back can't credit a gap ─────────
from curieosity_core import reteach as _rt  # noqa: E402
_gid = c.store.add_misconception("Thinks any temperature above the optimum denatures an enzyme", topic="enzymes")
_st = _rt.start(c, c.store.misconception(_gid))
_n0 = len(c.llm.trace)
_txt = _rt.explain(c, _st)
_reviewed = any(t.get("agent") == "review" for t in c.llm.trace[_n0:])
KEY_DISAGREE["on"] = True
CALLS.clear()
_q = _rt.check_question(c, _st, _txt)
KEY_DISAGREE["on"] = False
check("fix: when a second model won't back the answer key, there's no question to credit the gap with",
      _q is None and CALLS.count("key_check") == 2)
_q = _rt.check_question(c, _st, _txt)
check("fix: when it agrees, the check question is used", _q is not None)
check("fix: the explanation goes through the reviewer", _reviewed)
# ── plans: day one, live results, honest numbers, dropped topics ────────────
import study_plan as _sp  # noqa: E402
_empty = [(n, d, m) for n in range(1, 13) for d in (3, 7, 14, 21) for m in (30, 60, 90)
          if not _sp.build([{"topic": f"T{i}", "mastery": None} for i in range(n)], scope="normal",
                           source="even", days=d, daily_minutes=m, subject="B")["schedule"][0]["blocks"]]
check("a new plan always has something on day one", _empty == [])
from curieosity_core import planner as _pl  # noqa: E402
check("a question label matches its topic by word stems",
      _pl._match_loose("Enzyme denaturation", ["Enzymes and catalysis", "Osmosis and water potential"])
      == "Enzymes and catalysis"
      and _pl._match_loose("Cell biology", ["Cell membranes", "Cell division"]) == "")
check("planning is cautious with few answers: 1 of 1 isn't 100%",
      _pl.estimate({"answered": 1, "right": 1}) < 70 and _pl.estimate({"answered": 3, "right": 0}) < 25)
out = run("plan", "drop", "Enzymes and catalysis").stdout
out = feed("diagnostic", stdin="B\nB\nB\nB\n").stdout
check("the diagnostic doesn't ask about a topic you dropped", "[Enzymes and catalysis]" not in out
      and "[Osmosis" in out)
_before = run("plan").stdout
feed("quiz", "osmosis", "-n", "1", stdin="A\n")
_after = run("plan").stdout
check("a quiz taken after the plan was made shows in it: the plan is rebuilt around it", _before != _after
      and "rebuilt around your latest quiz results" in _after)
out = feed("flashcards", "osmosis", "-n", "20", "--no-review").stdout
check("asking for more flashcards than come back says how many and why", "Only " in out and "of the 20" in out)
# ── errors a student can read, exit codes, files it can't read ─────────────
_h2 = tempfile.mkdtemp(prefix="curieosity-test-dead-")
os.makedirs(os.path.join(_h2, "nb", "Bio"))
with open(os.path.join(_h2, "nb", "Bio", "cells.md"), "w") as _f:
    _f.write("Cells are the basic unit of life. The membrane controls what enters the cell.")
with open(os.path.join(_h2, "nb", "Bio", "slides.key"), "w") as _f:
    _f.write("not something it can read")
with open(os.path.join(_h2, "config.json"), "w") as _f:
    json.dump({"mode": "local", "providers": [config.provider("lmstudio", base_url=f"http://127.0.0.1:{DEAD}/v1",
                                                               small="m", large="m")]}, _f)
_env2 = dict(env, CURIEOSITY_HOME=_h2, CURIEOSITY_NOTEBOOKS=os.path.join(_h2, "nb"))
_env2.pop("GROQ_API_KEY", None)          # an earlier test sets one, and the environment's key wins
_p = subprocess.run([sys.executable, os.path.join(root, "curieosity.py"), "ask", "what is a cell?"],
                    capture_output=True, text=True, env=_env2, timeout=90)
check("a failed ask exits with status 1", _p.returncode == 1)
check("and says why once, in plain words, with no raw JSON", _p.stdout.count("Couldn't write an answer") == 1
      and "{" not in _p.stdout and "couldn't reach the model" in _p.stdout)
check("a file it can't read is reported, not skipped silently", "slides.key" in _p.stdout
      and "can't read .key files" in _p.stdout)
_p2 = subprocess.run([sys.executable, os.path.join(root, "curieosity.py"), "sources"],
                     capture_output=True, text=True, env=_env2, timeout=90)
check("…and only once, not on every command", "slides.key" not in _p2.stdout)
_p3 = subprocess.run([sys.executable, os.path.join(root, "curieosity.py"), "setup", "--provider", "groq",
                      "--base-url", f"http://127.0.0.1:{PORT}/v1", "--key", "bad-key"],
                     capture_output=True, text=True, env=_env2, timeout=90)
check("setup with a refused key says so, doesn't save it, and exits 1", _p3.returncode == 1
      and "Not saved" in _p3.stdout and "Saved" not in _p3.stdout.replace("Not saved", "")
      and "lmstudio" in open(os.path.join(_h2, "config.json")).read())
# ── nothing cut off ───────────────────────────────────────────────────────
_long = ("Thinks that the rate of an enzyme-controlled reaction keeps increasing for every rise in temperature, "
         "with no optimum at all")
c.store.add_misconception(_long, topic="enzymes")
c.store.db.commit()
out = run("gaps").stdout
check("a long gap is shown whole in `gaps`, not cut at a fixed length", " ".join(out.split()).count(_long) == 1)
from curieosity_core import prompt as _pr  # noqa: E402
check("the popup's wrapping keeps every word, within the width",
      " ".join(_pr._wrap_w("one question per topic, then a plan, extraordinarilylongwordhere", 12)).replace(" ", "")
      == "onequestionpertopic,thenaplan,extraordinarilylongwordhere"
      and all(len(x) <= 12 for x in _pr._wrap_w("one question per topic, then a plan, extraordinarilylongwordhere", 12)))
# ── conversations and explanations, as files in the notebook ───────────────
feed("chat", stdin="what is osmosis?\nand in plants?\n/exit\n")
_chats = os.path.join(bio, "generated", "Chats")
_files = sorted(os.listdir(_chats)) if os.path.isdir(_chats) else []
_txt = open(os.path.join(_chats, _files[-1])).read() if _files else ""
check("a chat is saved as one Markdown file in generated/Chats", bool(_files) and _files[-1].endswith(".md")
      and "## You" in _txt and "what is osmosis?" in _txt and "and in plants?" in _txt and "## Curieosity" in _txt)
feed("fix", stdin="\n")
_ex = os.path.join(bio, "generated", "Explanations")
_ef = os.listdir(_ex) if os.path.isdir(_ex) else []
check("a fix session is saved in generated/Explanations", bool(_ef)
      and "# Re-learning" in open(os.path.join(_ex, _ef[0])).read())
# ── LaTeX shown as readable characters ────────────────────────────────────
from curieosity_core import texmath as _tm  # noqa: E402
_R = _tm.render
check("a display formula becomes plain characters (the example from real use)",
      _R(r"so \[ a = \frac{15\ \text{N}}{10\ \text{kg}} = 1.5\ \text{m/s}^2, \] ok").split("\n")[1]
      == "a = (15 N)/(10 kg) = 1.5 m/s²,")
check("inline maths, powers, roots, greek, vectors",
      _R(r"$E = \frac{1}{2}mv^2$") == "E = ½mv²" and _R(r"$$\Delta G = \Delta H - T\Delta S$$") == "ΔG = ΔH - TΔS"
      and _R(r"\(x = \frac{-b \pm \sqrt{b^2 - 4ac}}{2a}\)") == "x = (-b ± √(b² - 4ac))/(2a)"
      and _R(r"$\vec{F} = m\vec{a}$") == "F⃗ = ma⃗" and _R(r"$\theta = 30^\circ$") == "θ = 30°"
      and _R(r"\[ \Delta T = \frac{Q}{mc} \]") == "ΔT = Q/(mc)")
check("chemistry and aligned equations",
      _R(r"\[ \ce{2H2 + O2 -> 2H2O} \]") == "2H₂ + O₂ → 2H₂O"
      and _R(r"\begin{align} x &= 2 + 3 \\ y &= x^2 \end{align}") == "x = 2 + 3\ny = x²")
check("money, code, paths and plain prose are left alone",
      _R("It costs $5 and $10, or $20.") == "It costs $5 and $10, or $20."
      and _R(r"use `x^{2}` in C:\\Users\\me\\file_name.txt") == r"use `x^{2}` in C:\\Users\\me\\file_name.txt"
      and _R("no maths here, my_var_name") == "no maths here, my_var_name")
check("rendering twice changes nothing", all(_R(_R(x)) == _R(x) for x in (
      r"\[ \frac{a}{b} \]", r"$x^{2}$", r"\begin{align} a &= b \end{align}", "$5 and $10")))
_ans = (r"The acceleration is \[ a = \frac{F}{m} = \frac{15\ \text{N}}{10\ \text{kg}} = 1.5\ \text{m/s}^2, \] "
        r"so $v = \sqrt{2as}$ and \(\Delta x = \frac{1}{2}at^2\). Cost: $5 and $10.")
from curieosity_core import view as _vw  # noqa: E402
import io as _io  # noqa: E402
_want = _R(_ans)
for _n in (1, 3, 7, 50):                                  # arriving a few characters at a time
    _buf = _io.StringIO()
    _pr = _vw._Printer(_buf)
    for _k in range(0, len(_ans), _n):
        _pr.feed(_ans[_k:_k + _n])
    _pr.finish()
    _lines = [ln.split("\r")[-1] for ln in re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", _buf.getvalue()).split("\n")]
    _flat = " ".join(" ".join(_lines).replace(_vw.GUTTER, "").split())
    if " ".join(_want.split()) not in _flat or "\\frac" in _flat:
        check(f"streamed answer with formulas, {_n} characters at a time, comes out converted", False)
        break
else:
    check("a streamed answer with formulas comes out converted whatever size the pieces are", True)
check("the cut never lands inside an unfinished formula",
      _tm.safe_cut(r"so \[ a = \frac{1") == 3 and _tm.safe_cut(r"cost $5 and") == 5
      and _tm.safe_cut("cost $ 5 and") == len("cost $ 5 and")
      and _tm.safe_cut(r"so $v = \sqrt{2as}$") == len(r"so $v = \sqrt{2as}$")
      and _tm.safe_cut(r"x = \frac{1}{2}") == len(r"x = \frac{1}{2}") and _tm.safe_cut(r"a \fra") == 2)
# ── "ok" to an offer is a yes, not small talk ─────────────────────────────
_sid = c.store.new_session()
c.store.add_message(_sid, "user", "I don't really get osmosis")
c.store.add_message(_sid, "assistant", "Osmosis is about water moving across a membrane. "
                                       "Want me to go through how water potential decides the direction?")
_r = c.ask("ok", _sid)
check("'ok' after the tutor offered something gets the lesson, not the router's question back",
      "What specific part" not in (_r.get("answer") or "") and c.last_pipeline.get("accepted_offer")
      and "water potential" in str(c.last_pipeline.get("search_query", "")))
_sid2 = c.store.new_session()
c.store.add_message(_sid2, "assistant", "Osmosis moves water from high to low water potential.")
c.ask("ok", _sid2)
check("…but 'ok' with no offer before it isn't treated as a yes", not c.last_pipeline.get("accepted_offer"))
# ── labelled lines instead of JSON ─────────────────────────────────────────
from curieosity_core import fields as _fx  # noqa: E402
_r = c.ask("osmosis and the gradient operator")
check("the tutor's labelled reply keeps LaTeX and a line starting 'Answer:' intact",
      r"\nabla \psi \neq 0" in _r["answer"] and "Answer: water moves to the lower potential." in _r["answer"])
_r = c.ask("osmosis, old json habit")
check("a tutor that answers in JSON anyway is still read", _r["answer"].startswith("Osmosis is water moving"))
check("sources come from the code, not the model", _r["sources"] and "used_sources" not in
      prompts.get("_CONVERSATION_SYSTEM_PROMPT"))
_f = _fx.fields("COVERED: yes\nSUGGEST: quiz 5 hard\nANSWER:\nline one\nAnswer: x\nCOVERED: no", ["COVERED", "SUGGEST", "ANSWER"],
                rest="ANSWER")
check("fields: the last field runs to the end, labels inside it included",
      _f == {"covered": "yes", "suggest": "quiz 5 hard", "answer": "line one\nAnswer: x\nCOVERED: no"})
check("fields: bold labels, NONE and JSON all read",
      _fx.fields("**SKILL:** documents\nTARGET: NONE", ["SKILL", "TARGET"]) == {"skill": "documents", "target": ""}
      and _fx.fields('{"skill": "quiz", "count": 3}', ["SKILL", "COUNT"]) == {"skill": "quiz", "count": "3"})
from curieosity_core.tutor import AnswerStream as _AS  # noqa: E402
_got = []
_st2 = _AS(lambda x: _got.append(x) if x else None)
for _ch in "COVERED: yes\nSUGGEST: none\nANSWER:\nF = ma, so \\frac{F}{m}\nAnswer: done":
    _st2(_ch)
check("streaming starts right after ANSWER: and passes everything through as written",
      "".join(_got) == "F = ma, so \\frac{F}{m}\nAnswer: done")
from curieosity_core.quiz_items import _parse_quiz_questions as _pq  # noqa: E402
_qs = _pq("QUESTION: Which way does water move?\nA: High to low water potential\nB: Low to high\n"
          "C: It doesn't\nD: Up\nCORRECT: A\nEXPLANATION: Down its gradient, \\(\\nabla\\psi\\).\nTESTS: osmosis")
check("quiz questions read from QUESTION / A–D / CORRECT blocks, LaTeX intact",
      len(_qs) == 1 and _qs[0]["correct_index"] == 0 and len(_qs[0]["options"]) == 4
      and "\\nabla" in _qs[0]["explanation"] and _qs[0]["description"] == "osmosis")
check("…and the old JSON shape still reads", len(_pq('{"questions": [{"question": "Q?", "options": ["a", "b"], '
                                                     '"correct_index": 1}]}')) == 1)
CALLS.clear()
_gid = c.store.add_misconception("Thinks water moves from low to high water potential", topic="osmosis")
_got = _gm.matches(c, "Question: Which way does water move in osmosis?\nCorrect answer: high to low water potential",
                   [c.store.misconception(_gid)])
check("a right answer's credit is read from a DISPROVES line", "gap_credit" in CALLS and _got == [_gid])
print()
if FAILS:
    print(f"{len(FAILS)} FAILED: " + "; ".join(FAILS))
    sys.exit(1)
print("all passed (curieosity_core)")
