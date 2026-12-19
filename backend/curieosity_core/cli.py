"""`curieosity` — the study tutor in a terminal, on your own models or your own keys.

    curieosity                          the home screen: arrow keys, a suggestion of what to do next
    curieosity setup                    pick local models or your API keys (no account)
    curieosity doctor                   check models, embeddings, web, and prompt sizes
    curieosity new "name"               make a notebook: a folder in ~/Curieosity for your files
    curieosity notebooks                list them (› marks the open one)
    curieosity open "name"              switch notebook
    curieosity folder                   show the open notebook's folder in Finder
    curieosity add <file|folder>...     copy notes into the open notebook (or just drop them in)
    curieosity sources                  what's in the open notebook
    curieosity teach                    a guided lesson: it picks the topics and teaches; you press buttons
    curieosity ask "question"           one question, one answer
    curieosity plan [new|today|done n]  your study plan for this notebook (--exam YYYY-MM-DD)
    curieosity diagnostic               one question per topic; rebuilds the plan around the results
    curieosity flashcards [topic]       flashcards, reviewed here, saved as .md and Anki .tsv
    curieosity fix [gap id]             re-teach a gap: explain, check, switch style if it didn't land
    curieosity review                   today's mistakes grouped into what's behind them, with fixes
    curieosity next                     what to do now
    curieosity chat                     a conversation (/quiz /gaps /web /new /debug /exit)
    curieosity quiz [topic] [-n 5]      a multiple-choice quiz from your notes
    curieosity gaps [--all] [--resolve ID]   your open misconceptions
    curieosity web "query" [--add N]    search the web, add the best N pages to your notes
    curieosity search "query"           show which passages a question would use

Finding where a bad answer came from:
    curieosity trace [N] [--full]       the last run (or N back): every step, every model call, flagged
    curieosity trace --call K           call K of it in full: the exact prompt sent and the exact output
    curieosity trace list               recent runs
    curieosity replay K [--model M]     re-send call K's exact prompt (to another model; --times 3)
    curieosity eval questions.txt       run a fixed set of questions, score them, save a report
Swap tests for one run: CURIEOSITY_SMALL=… / CURIEOSITY_LARGE=… (another model in that tier),
CURIEOSITY_SKIP=review,router_answer,gaps (turn steps off). Traces live in ~/.curieosity/traces.

While a message is answered, one line says what's happening. With /steps on (or
CURIEOSITY_STEPS=1) every step is shown live instead (route, find, write, check, remember):
which model, tokens in and out, time, rate-limit waits, and why anything failed.
--quiet hides even the status line. --debug adds the full trace.

Notebooks: Curieosity reads whatever is in the open notebook's folder, every time —
add, change or delete files there and it notices. Quizzes are saved as Markdown
in the notebook's generated/ folder. With no notebook yet, the first command
that needs one makes one for you.
"""
from __future__ import annotations

import argparse
import shutil
import os
import re
import sys
import textwrap
import time

from . import (texmath, config, flashcards as fcmod, gaps as gapmod, ingest, library, look, menu,
               notebooks as nbmod, planner, quiz as quizmod, reteach, retrieve, view, web)
from .providers import LLM, NoModel
from .steps import StepView
from .store import Store
from .tutor import Curieosity

_TTY = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(code, s):
    return f"\033[{code}m{s}\033[0m" if _TTY else s


dim = lambda s: _c("2", s)        # noqa: E731
bold = lambda s: _c("1", s)       # noqa: E731
# Roles from the look plan: blue = Curieosity did this, pink = about you, red = a real failure.
green = lambda s: look.fg("blue", s)     # noqa: E731  (✓, done — blue, not green)
red = lambda s: look.fg("error", s)      # noqa: E731
yellow = lambda s: look.fg("warn", s)    # noqa: E731
pink = lambda s: look.fg("pink", s)      # noqa: E731


def _n(count, word: str) -> str:
    """"1 passage", "2 passages", "0 passages"."""
    return f"{count} {word}{'' if count == 1 else 's'}"


def _wrap(text, indent=""):
    text = texmath.render(text)          # LaTeX → readable characters, wherever text is shown
    # The terminal's own width whenever there is a terminal (colour or not); 100 in a pipe.
    import shutil
    cols = shutil.get_terminal_size((102, 24)).columns if sys.stdout.isatty() else 102
    width = min(100, max(16, cols - 2 - 0))
    out = []
    for para in str(text).split("\n"):
        out.append(textwrap.fill(para, width, initial_indent=indent, subsequent_indent=indent,
                                 replace_whitespace=False) if para.strip() else "")
    return "\n".join(out)


def _ask_input(prompt, default="", eof=None):
    """Read a line. Enter gives `default`. Ctrl+D (end of input) gives `eof` when
    it's set: a stop, so it can't quietly say yes to a quiz or count as an answer."""
    try:
        v = input(f"{prompt}{f' [{default}]' if default else ''}: ").strip()
    except EOFError:
        print()
        return default if eof is None else eof
    return v or default


def _curieosity(need_model=True) -> Curieosity:
    """need_model=False for commands that only read files and search (no chat model)."""
    cfg = config.load()
    if cfg.get("_dropped"):
        # Gemini and OpenRouter aren't offered any more: say so once, and save the setup without them.
        print(yellow(f"{' and '.join(n.capitalize() if n != 'openrouter' else 'OpenRouter' for n in cfg['_dropped'])} "
                     "isn't supported any more, so it's been taken out of your setup. ")
              + dim("Cloud keys are Groq or OpenAI now: curieosity setup adds one."))
        config.save(cfg)
        cfg.pop("_dropped", None)
    if need_model and not cfg.get("providers"):
        sys.exit("Curieosity isn't set up yet. Run: curieosity setup")
    if cfg.get("mode") == "cloud":
        sys.exit("Cloud mode (Curieosity's own models, with sign-in) isn't built yet. "
                 "Run `curieosity setup` and pick local models or your own keys.")
    global _LAST
    _LAST = Curieosity(cfg, Store(), LLM(cfg))
    return _LAST


_LAST = None


def _steps_on(c) -> bool:
    """Whether to show the developer's view of each step (models, tokens, budgets, flags).
    Off for students; /steps turns it on (and it stays on), so does CURIEOSITY_STEPS=1."""
    env = os.environ.get("CURIEOSITY_STEPS", "").lower()
    if env in ("1", "on", "yes", "true"):
        return True
    if env in ("0", "off", "no", "false"):
        return False
    return bool((c.cfg or {}).get("show_steps"))


def _watch(c, quiet=False):
    """Show what's happening while models work. Returns the view, or None (quiet).
    /steps on: every step with its model and tokens (steps.py). Off: one friendly line."""
    if quiet:
        c.llm.on_event = None
        return None
    from .steps import QuietView
    view = StepView() if _steps_on(c) else QuietView()
    c.llm.on_event = view.on_event
    return view


_FAILED = [False]       # set by _fail(): the command didn't do what was asked -> exit status 1


def _fail(msg) -> None:
    print(red(str(msg)))
    _FAILED[0] = True


def _short_err(e) -> str:
    """A failed call, said once and readably: which models, and why, without raw JSON."""
    text = str(e).replace("Every model failed — ", "")
    parts = [p.strip() for p in text.split(";") if p.strip()]
    seen, out = set(), []
    for p in parts:
        p = re.sub(r"\{.*", "", p).strip(" :(")          # any JSON a provider sent back
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return "; ".join(out) or text[:200]


def _plain_err(e) -> str:
    """What a failed model call means for the student, in one sentence: never the
    provider's own text (model names, token counts, organisation ids). /trace has that."""
    t = str(e).lower()
    if "daily limit" in t:
        when = re.search(r"frees the next one in ([^;)]+)", str(e))
        return ("today's free allowance on your models is used up"
                + (f"; it starts coming back in {when.group(1).strip()}" if when else ""))
    if "rate limited" in t or "per minute" in t or "too big for this model" in t:
        return "the models are busy right now (the free per-minute allowance ran out, even after waiting)"
    if "refused" in t or "401" in t or "403" in t:
        return "your API key was refused — /setup to check it" if _IN_CHAT else \
            "your API key was refused — curieosity setup to check it"
    if "not reachable" in t or "timed out" in t or "connection" in t:
        return "couldn't reach the model — check your connection"
    if "no model is set up" in t:
        return "no model is set up yet"
    return "the model didn't answer"


def _model_failed(e, what="that") -> None:
    """A failed model call, said kindly and once, with where the details are."""
    why = _plain_err(e)
    print(look.fg("pink", f"✗ Couldn't write {what}: ") + why + ".")
    if "today's free allowance" in why:
        print(dim("  A backup provider (" + _hint("curieosity setup", "/setup")
                  + " → Add a backup provider) answers when this happens."))
    elif "busy" in why:
        print(dim("  Give it a minute and try again."))
    print(dim("  (" + _hint("curieosity trace", "/trace") + " shows exactly what happened)"))
    _FAILED[0] = True


def _print_trace(trace):
    if not trace:
        return
    print(dim("─" * 60))
    for r in trace:
        if r.get("error"):
            print(dim(f"  {r['agent']:<8} {r['provider']}/{r['model']}  ✗ {r['error']}"))
            continue
        print(dim(f"  {r['agent']:<8} {r['provider']}/{r['model']}  "
                  f"{r.get('in_tokens', 0)}→{r.get('out_tokens', 0) or 0} tok  {r.get('ms', 0)} ms"
                  + (f"  ({r['parse']})" if r.get("parse") else "")))
    print(dim("─" * 60))


# ── setup ───────────────────────────────────────────────────────────────────
def cmd_setup(a):
    cfg = config.load()
    if a.provider:                                   # non-interactive
        p = config.provider(a.provider, base_url=a.base_url, small=a.small, large=a.large,
                            embed=a.embed, key=a.key, vision=getattr(a, "vision", None))
        cfg["providers"] = ([q for q in cfg["providers"] if q.get("name") != p["name"]] + [p]
                            if a.add else [p])
        cfg["mode"] = "local" if a.provider in config.LOCAL_PRESETS and not a.add else (
            cfg.get("mode") or "keys")
        if a.web_url:
            cfg["web"]["base_url"] = a.web_url
        if a.web_key:
            cfg["web"]["key"] = a.web_key
        status = LLM({"providers": [p]}).ping(p)
        if status != "ok" and ("refused" in status or "not accepted" in status or "isn't allowed" in status
                               or status.startswith("no key")):
            _fail(f"Not saved: {p['name']} — {status}")
            return
        config.save(cfg)
        if status == "ok":
            print(green("✓ Saved. ") + f"{p['name']} works. Chain: {' → '.join(q['name'] for q in cfg['providers'])}")
        else:
            print(yellow(f"Saved, but {p['name']} isn't working right now: {status}"))
            print(dim("  Fix that (start it, or check the address), then run: curieosity doctor"))
            _FAILED[0] = True
        return

    from . import setup as setupmod
    setupmod.run(sys.modules[__name__])


# ── update / uninstall ──────────────────────────────────────────────────────
def _install_source():
    """(clone folder, repo, ref) that install.sh recorded, or Nones."""
    try:
        with open(os.path.join(config.HOME, "install-source"), encoding="utf-8") as f:
            here, repo, ref = (f.read().split("\n") + ["", "", ""])[:3]
        return here.strip() or None, repo.strip() or None, ref.strip() or None
    except OSError:
        return None, None, None


def cmd_update(a):
    import subprocess
    here, repo, ref = _install_source()
    if here and os.path.isfile(os.path.join(here, "install.sh")):
        print(dim(f"updating from {here}…"))
        sys.exit(subprocess.call(["bash", os.path.join(here, "install.sh")]))
    import shutil
    if not shutil.which("uv"):
        sys.exit("Can't tell how Curieosity was installed. Run install.sh again from your clone.")
    repo = repo or "https://github.com/IshanRy/curieosity-cli"
    src = f"git+{repo}@{ref or 'main'}"
    print(dim(f"updating from {repo} @ {ref or 'main'}…"))
    rc = subprocess.call(["uv", "tool", "install", "--force", f"curieosity-cli[embed] @ {src}"])
    if rc:
        rc = subprocess.call(["uv", "tool", "install", "--force", f"curieosity-cli @ {src}"])
    sys.exit(rc)


def _data_paths(c):
    """Everything Curieosity keeps: the notebook folders it knows (your files in them
    included), its own files in its data folder, and the folders the old name used.
    Only these, never a whole folder a setting pointed somewhere else."""
    roots = [os.path.realpath(r) for r in (config.NOTEBOOKS_DIR, os.path.expanduser("~/Curie"),
                                            os.path.expanduser("~/Curieosity"))]
    paths = [nb["path"] for nb in c.store.notebooks() if os.path.isdir(nb["path"])
             and any(os.path.realpath(nb["path"]).startswith(r + os.sep) for r in roots)]
    for f in ("config.json", "curieosity.db", "curieosity.db-wal", "curieosity.db-shm", "curie.db",
              "models", "traces", "install-source"):
        if os.path.exists(os.path.join(config.HOME, f)):
            paths.append(os.path.join(config.HOME, f))
    for old in ("~/.curie", "~/Curie"):
        old = os.path.expanduser(old)
        if os.path.isdir(old) and old not in paths:
            paths.append(old)
    return paths


def cmd_uninstall(a):
    import shutil
    import subprocess
    here, _, _ = _install_source()
    print(bold("Uninstall Curieosity"))
    i = menu.pick([("Remove the app, keep my notes and settings", "reinstall later and carry on"),
                   ("Remove the app AND delete everything", "notebooks and the files in them, chats, "
                                                          "quizzes, gaps, settings, API keys"),
                   ("Cancel", "")], style=_MENU_STYLE) if not a.everything else 1
    if i not in (0, 1):
        print(dim("Nothing removed."))
        return
    if i == 1:
        c = _curieosity(need_model=False)
        paths = _data_paths(c)
        c.store.db.close()
        print("\nThis deletes, for good:")
        for p in paths:
            print("  " + p)
        if not a.yes and _ask_input(red("\nType delete to confirm"), "", eof="") != "delete":
            print(dim("Nothing removed."))
            return
        for p in paths:
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p, ignore_errors=True)
            else:
                try:
                    os.remove(p)
                except OSError:
                    pass
        for d in (config.HOME, config.NOTEBOOKS_DIR):    # the folders themselves, once empty
            try:
                junk = os.path.join(d, ".DS_Store")
                if os.path.exists(junk):
                    os.remove(junk)
                os.rmdir(d)
            except OSError:
                pass
        print(green("✓ Your data is deleted."))
    if shutil.which("uv"):
        for tool in ("curieosity-cli", "curie-cli"):
            subprocess.call(["uv", "tool", "uninstall", tool], stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
        print(green("✓ The app is removed.") + dim("  (open a new terminal for it to disappear from this one)"))
    else:
        print(yellow("uv isn't on this PATH, so remove the app yourself: uv tool uninstall curieosity-cli"))
    if here and os.path.isdir(here):
        print(dim(f"The copy it was installed from is still at {here}. To remove that too: rm -rf \"{here}\""))


# ── doctor ──────────────────────────────────────────────────────────────────
def cmd_doctor(a):
    import prompts
    try:
        import tokens
        tok = tokens.stats()["tokenizer"]
        count = tokens.count
    except Exception:  # noqa: BLE001
        tok, count = "estimate", (lambda s: len(s) // 4)
    cfg = config.load()
    if getattr(a, "retry_embedder", False):
        from .providers import clear_embed_failure
        clear_embed_failure()
    print(bold("Config ") + config.CONFIG_PATH + f"  mode={cfg.get('mode') or 'not set up'}")
    llm = LLM(cfg)
    for p in cfg.get("providers") or []:
        print(f"  {p['name']:<10} small={p.get('small')} large={p.get('large')} "
              f"embed={p.get('embed') or '-'}  →  {llm.ping(p)}")
    st = Store()
    print(bold("Notes  ") + f"{_n(len(st.sources()), 'source')}, {_n(st.chunk_count(), 'passage')}  ({config.DB_PATH})")
    nb = nbmod.current(cfg, st)
    print(bold("Notebook ") + (f"{nb['name']}  ({nb['path']})" if nb else "none open")
          + dim(f"   all notebooks live in {nbmod.root()}"))
    emb = llm.embed_model()
    kind = (cfg.get("embedder") or {}).get("kind", "local")
    why = llm.local_embed_status() if kind == "local" else ""
    have = st.embedded_count(emb) if emb else 0
    total = st.chunk_count()
    if emb and total and have == 0:
        line = yellow(f"keywords only for now — {emb} is set up but 0 of {total} passages have been "
                      "embedded (they are on the next `curieosity sources` or question)")
    elif emb:
        line = f"keywords + meaning ({emb}, {have} of {total} passages embedded)"
    else:
        line = "keywords only"
    print(bold("Search ") + line + (red(f"  — local embedder: {why}") if why and why != "ok" else ""))
    from . import figures as _fig
    vis = [f"{p.get('name')} {p.get('vision')}" for p in LLM(cfg).chain if p.get("vision")]
    print(bold("Pictures ") + ("OCR: Apple Vision" if _fig.ocr_available() else
                               dim("OCR: off (Mac only: pip install ocrmac)"))
          + " · " + ("vision: " + ", ".join(vis) if vis else
                     yellow("vision: none — diagrams won't be read (`curieosity setup` with Groq or OpenAI)"))
          + ("" if cfg.get("read_images", True) else dim("  (turned off: read_images false)")))
    print(bold("Web    ") + (config.web_url(cfg) or "off")
          + ("" if not config.web_url(cfg) else "  key=" + ("set" if config.web_key(cfg) else "none")))
    tutor = count(prompts.get("_CONVERSATION_SYSTEM_PROMPT")) + sum(
        count(prompts.get(n)) for n in ("_NOTATION", "_READABILITY", "_TEACH_ANYWAY", "_UNTRUSTED_SOURCE"))
    print(bold("Prompts") + f" tutor system prompt ≈ {tutor:,} tokens ({tok}); "
          f"with notes and history a turn is ≈ {tutor + 4500:,}.")
    from . import providers as _pv
    llm_ = LLM(cfg)
    small = sorted({(n, m, cap) for (n, m), cap in llm_._cap.items() if cap and cap <= _pv.SMALL_ALLOWANCE})
    if small:
        compact = count(prompts.get("_CONVERSATION_SYSTEM_PROMPT_COMPACT")) + sum(
            count(prompts.get(n)) for n in ("_NOTATION", "_TEACH_ANYWAY"))
        per = small[0][2]
        print(dim(f"        {small[0][0]} allows {per:,} tokens a minute per model, answer room included, so there "
                  f"the tutor sends its compact prompt (≈ {compact:,}) and keeps at least "
                  f"{_pv.NOTES_FLOOR:,} characters of notes. Asking quickly still means short waits;"
                  " a backup provider (curieosity setup) takes over then."))
    for p in cfg.get("providers") or []:
        if p.get("kind") == "ollama" and int(p.get("num_ctx") or 0) < tutor + 6000:
            print(red(f"  {p['name']}: num_ctx {p.get('num_ctx')} is too small — the start of the "
                      f"prompt would be cut off. Set it to at least {tutor + 6000:,} in config.json."))


# ── notebooks ───────────────────────────────────────────────────────────────
def _show_event(e):
    k, name = e["kind"], e["name"]
    if k in ("added", "updated"):
        print(green("  + " if k == "added" else "  ~ ") + f"{name}  {e.get('chunks') or 0} passage" + ("" if e.get('chunks') == 1 else "s")
              + ("" if e.get("embedded") else dim("  (keywords only)"))
              + dim(f"  {e.get('secs', 0)}s" + ("  re-read, it changed" if k == "updated" else "")))
        if e.get("pictures"):
            bad = e.get("pictures_failed") or 0
            print(dim(f"    read {e.get('pictures_read', 0)} of {e['pictures']} pictures")
                  + (yellow(" — no vision model set up (`curieosity setup` with Groq or OpenAI)") if bad and e.get("no_vision")
                     else yellow(f" — {bad} later (rate limit)") if bad else ""))
    elif k == "figures":
        print(green("  + ") + name + dim(f"  {_n(e['chunks'], 'more passage')} from its pictures"))
    elif k == "linked":
        print(green("  + ") + name + dim(f"  (the same file as {e['twin']}, already read)" if e.get("twin")
                                         else "  (already read in another notebook)"))
    elif k == "removed":
        print(dim(f"  - {name}  gone from the folder, removed"))
    elif k == "failed":
        print(red("  ✗ ") + f"{name}  {e.get('error')}")
    elif k == "skipped":
        print(yellow("  ! ") + f"{name}  " + dim(e.get("error", "skipped")))
    elif k == "embedded":
        print(dim(f"  embedded {_n(e['chunks'], 'older passage')} for search by meaning"))


_WARNED = []


def _embedder_warning(c):
    """Say when search by meaning is off because the local embedder can't load: once a
    week for the same reason (not on every command), with the fix for THAT reason."""
    if _WARNED:
        return
    _WARNED.append(1)
    if (c.llm._embedder().get("kind") or "local") != "local":     # what's in use, env included
        return
    why = c.llm.local_embed_status()
    if why == "ok" or c.llm.embed_model():
        return
    cfg = config.load()
    seen = cfg.get("embed_warned") or {}
    if seen.get("why") == why and time.time() - float(seen.get("at") or 0) < 7 * 86400:
        return
    cfg["embed_warned"] = {"why": why, "at": time.time()}
    config.save(cfg)
    print(yellow("Search by meaning is OFF — keywords only. ") + dim(f"The local embedder can't load: {why}."))
    here, _, _ = _install_source()
    if "isn't installed" in why and "onnxruntime" not in why:
        fix = ("curieosity update   (reinstalls it with the embedder)" if here or shutil.which("uv")
               else f"{sys.executable} -m pip install fastembed")
    elif "onnxruntime" in why:
        fix = (f"{sys.executable} -m pip install onnxruntime   (if there's no build for this Python, "
               "reinstall with Python 3.12: curieosity update)")
    else:
        fix = "nothing to install: it tries again next time; curieosity doctor shows the details"
    print(dim(f"  Fix: {fix}   (this note shows once a week)"))


def _sync(c, nb):
    """Catch up with the notebook folder, saying what changed (nothing, usually)."""
    _embedder_warning(c)
    if c.llm.embed_model().startswith("local/") and not (
            os.path.isdir(config.MODELS_DIR) and os.listdir(config.MODELS_DIR)):
        if nbmod._files(nb["path"]):
            print(dim("First time: downloading the local embedding model (~67 MB, once)…"))
    av = view.AddView()

    def show(e):
        if not av.on_event(e) and e["kind"] not in ("reading", "progress"):
            _show_event(e)
    out = nbmod.sync(c, nb, on_event=show)
    av.summary()
    return out


def _notebook(c, create=True):
    """The open notebook, synced and scoping every search. With none open, make one."""
    rec = nbmod.reconcile(c.store)
    for old, new, old_path, new_path in rec["moved"]:
        print(dim(f"notebook {old} is now {new}: its chats, quizzes and plan came with it"))
        if c.cfg.get("notebook") == old_path:
            c.cfg["notebook"] = new_path
            config.save(c.cfg)
    for nb_ in rec["missing"]:
        h = c.store.history_counts(nb_["id"])
        print(yellow(f"notebook {nb_['name']}'s folder is gone. ") + dim(
            f"Its {h['chats']} chats, {h['quizzes']} quizzes" + (" and plan" if h["plan"] else "")
            + " are kept: put the folder back (or rename it back) and they're there again. To delete them: "
            + _hint(f'curieosity forget "{nb_["name"]}"', f'/forget {nb_["name"]}')))
    nb = nbmod.current(c.cfg, c.store)
    if nb is None:
        # None open (or its folder was moved): reopen the most recent one there is
        # before making a new empty one.
        existing = nbmod.discover(c.store)
        if existing:
            nb = sorted(existing, key=lambda x: x.get("opened_at") or 0, reverse=True)[0]
            nbmod.use(c.cfg, c.store, nb)
            print(dim(f"opened notebook {nb['name']}"))
            _sync(c, nb)
            return nb
        if not create:
            return None
        nb = nbmod.create(c.store)
        nbmod.use(c.cfg, c.store, nb)
        _announce_new(nb)
    else:
        nbmod.use(c.cfg, c.store, nb, save=False)
    _sync(c, nb)
    return nb


def _announce_new(nb, reveal=True):
    print(bold("Notebook: ") + nb["name"])
    print("  " + nb["path"])
    print(dim("  Drop your notes in that folder (pdf, docx, pptx, txt, md, html). "
              f"Quizzes go in {config.GENERATED}/."))
    if reveal and nbmod.reveal(nb["path"]):
        print(dim("  (opened it in Finder)"))


def cmd_new(a):
    c = _curieosity(need_model=False)
    name = " ".join(a.name)
    existed = bool(name) and os.path.isdir(os.path.join(nbmod.root(), nbmod._safe_name(name)))
    nb = nbmod.create(c.store, name)
    nbmod.use(c.cfg, c.store, nb)
    if existed:
        print(dim("That notebook already exists — opened it."))
    _announce_new(nb, reveal=not a.no_finder)


def cmd_forget(a):
    """Delete a notebook's history for good: only one whose folder is gone, and only on a yes."""
    c = _curieosity(need_model=False)
    gone = nbmod.missing(c.store)
    want = " ".join(a.name).strip().lower()
    hits = [nb for nb in gone if nb["name"].lower() == want] or [nb for nb in gone if nb["name"].lower().startswith(want)]
    if not want or len(hits) != 1:
        if not gone:
            print("No notebook has lost its folder, so there's nothing to forget.")
        else:
            print("Notebooks whose folder is gone: " + ", ".join(nb["name"] for nb in gone))
            print(dim("  " + _hint('curieosity forget "name"', "/forget name") + " deletes one's chats, quizzes and plan"))
        return 1 if want else 0
    nb = hits[0]
    h = c.store.history_counts(nb["id"])
    what = f"{h['chats']} chats, {h['quizzes']} quizzes" + (" and the plan" if h["plan"] else "")
    if not a.yes:
        k = _buttons(f"Delete {nb['name']}'s {what}? This can't be undone.",
                     [("✗  No, keep them", ""), ("🗑  Yes, delete them", "your gaps stay")])
        if k != 1:
            print(dim("kept"))
            return 0
    n = c.store.forget_notebook(nb["id"])
    print(f"Deleted {nb['name']}: {_n(n['chats'], 'chat')}, {_n(n['quizzes'], 'quiz').replace('quizs', 'quizzes')}, "
          f"{_n(n['passages'], 'passage')}. Your gaps stay.")


def cmd_notebooks(a):
    c = _curieosity(need_model=False)
    nbmod.discover(c.store)                          # picks up folders made in Finder
    cur = str(c.cfg.get("notebook") or "")
    rows = [nb for nb in c.store.notebooks() if os.path.isdir(nb["path"])]
    if not rows:
        print('No notebooks yet. Make one: curieosity new "Chem paper 2"')
    for nb in rows:
        here = nb["path"] == cur
        print((bold("› ") if here else "  ") + (bold(nb["name"]) if here else nb["name"])
              + dim(f"  {nb['n_files']} files  {nb['path']}"))


def cmd_open(a):
    c = _curieosity(need_model=False)
    name = " ".join(a.name)
    try:
        nb = nbmod.find(c.store, name)
    except nbmod.NotebookError as e:
        sys.exit(str(e))
    if not nb:
        sys.exit(f'No notebook called {name!r}. Make it: curieosity new "{name}"   (or: curieosity notebooks)')
    nbmod.use(c.cfg, c.store, nb)
    print(bold("Notebook: ") + nb["name"] + dim(f"  {nb['path']}"))
    _sync(c, nb)


def cmd_folder(a):
    c = _curieosity(need_model=False)
    nb = _notebook(c)
    if not nbmod.reveal(nb["path"]):
        print(nb["path"])


# ── notes ───────────────────────────────────────────────────────────────────
def cmd_add(a):
    c = _curieosity(need_model=False)
    nb = _notebook(c)
    if not c.llm.embed_model():
        print(dim("No embedder — these will be found by keywords only. (`curieosity doctor` says why.)"))
    for src, dest, why in nbmod.import_paths(nb, a.paths):
        if why == "already in this notebook":
            continue
        if why:
            print(red("  ✗ ") + f"{src}  {why}")
            _FAILED[0] = True                 # a file that couldn't be added: exit 1, not 0
    events = _sync(c, nb) or []
    if any(e.get("kind") == "failed" and e.get("name") in {os.path.basename(p) for p in a.paths}
           for e in events):
        _FAILED[0] = True


def cmd_sources(a):
    if getattr(a, "reread", False):
        c = _curieosity()
        nb = _notebook(c, create=False)
        if nb is None:
            sys.exit("No notebook open.")
        n = nbmod.forget_reads(c.store, nb)
        print(dim(f"reading {n} file{'s' if n != 1 else ''} again, pictures included…"))
        _sync(c, nb)
        return
    c = _curieosity(need_model=False)
    nb = _notebook(c, create=False)
    if nb is None:
        rows = c.store.sources()
        if not rows:
            print('No notebook yet. Make one: curieosity new "a name"')
            return
        print(dim("No notebook open. Notes added before notebooks existed:"))
        for s in rows:
            print(f"  {s['id']:>3}  {s['name']}  " + dim(f"{_n(s['n_chunks'], 'passage')}, {s['n_embedded']} embedded"))
        print(dim('\nThese aren\'t in any notebook. To study from notebooks: curieosity new "a name"'))
        return
    print(bold(nb["name"]) + dim(f"  {nb['path']}"))
    rows = c.store.notebook_files(nb["id"])
    if not rows:
        print(dim("  empty — drop files into the folder above"))
    for f in rows:
        if not f["source_id"]:
            print(f"  {f['rel_path']}  " + red("couldn't read it") + dim("  (change or replace the file to retry)"))
            continue
        print(f"  {f['rel_path']}  " + dim(f"{_n(f['n_chunks'], 'passage')}, {f['n_embedded']} embedded"))
    gen = os.path.join(nb["path"], config.GENERATED)
    made = sorted(x for x in os.listdir(gen) if not x.startswith(".")) if os.path.isdir(gen) else []
    if made:
        print(dim(f"  {config.GENERATED}/: {len(made)} file{'s' if len(made) != 1 else ''}, latest {made[-1]}"))


def cmd_search(a):
    c = _curieosity(need_model=False)
    _notebook(c)
    for p in retrieve.search(c.store, c.llm, a.query, k=a.k):
        print(bold(f"[{p['name']} {p['page']}]".replace(" ]", "]")) + dim(f"  {p['why']}"))
        print(_wrap(p["text"][:400] + ("…" if len(p["text"]) > 400 else ""), "  ") + "\n")


# ── tutoring ────────────────────────────────────────────────────────────────
def _show_turn(c, r, debug, tv=None):
    """The rest of a turn: the answer (if it wasn't streamed), the red pen if the
    reviewer's problems were fixed, sources, notes about you."""
    from . import pen
    styled = look.depth() > 0
    lines_up = tv.answer_lines if tv else 0
    if r.get("error"):
        # Said once, in plain words: never the provider's own text. /trace has that.
        _model_failed(r["error"], "an answer")
        if debug:
            _print_trace(r.get("trace"))
        return None
    if r.get("discard_stream") and lines_up:
        _wipe_answer(lines_up, "↑ that draft didn't come from your notes, so it was withdrawn")
        lines_up = 0
    first, answer = r.get("first_answer") or "", r.get("answer") or ""
    rv = r.get("review") or {}
    corrected = bool(rv.get("applied") and first and answer != first)
    if r.get("streamed") and first:
        if corrected:
            _show_correction(first, answer, rv.get("note"), lines_up)
    elif corrected:
        # Not streamed: only the fixed answer is ever shown, but say it was checked and fixed.
        _show_correction(first, answer, rv.get("note"), 0)
    elif answer:
        if not styled:
            print()
            print(_wrap(answer))
        else:
            print()
            view.print_answer(answer)
    if r.get("sources"):
        print((look.fg("dim", "└─ ") + look.fg("blue", ", ".join(r["sources"]))) if styled
              else dim("\nfrom: " + ", ".join(r["sources"])))
    if rv and rv.get("supported") is False:
        if corrected:
            _correction_summary(first, answer)
        elif not rv.get("applied"):
            print(look.fg("pink", "✎ Heads up: part of that isn't backed by your notes"
                          + (f" — {rv['note']}" if rv.get("note") else "")))
    for claim, right in (rv or {}).get("notes_wrong") or []:
        print(look.fg("pink", f"✎ your notes may be wrong here: they say \"{claim}\" — {right}"))
    if rv and rv.get("taught") is False and _steps_on(c):
        print(look.fg("pink", "✎ reviewer: that reply didn't really teach it — ask again, or try a quiz"))
    g = r.get("gap")
    if g:
        print(look.fg("pink", ("✗ noted a gap: " if g["new"] else "✗ seen this gap again: ") + g["description"]))
    if debug:
        _print_trace(r.get("trace"))
    from . import tracefile
    n = len(tracefile.pipeline_flags(c.last_pipeline or {})) + sum(
        len(tracefile.call_flags(x)) for x in r.get("trace") or [])
    if n and _steps_on(c):
        print(look.fg("dim", f"⚑ {n} thing{'s' if n != 1 else ''} looked off in that turn — /trace to see"))
    return r.get("action")


def _wipe_answer(lines_up, why):
    """Take the streamed draft off the screen. Lines already scrolled up out of
    the window can't be taken back, so then a marker says the draft above is void."""
    room = look.height() - 3
    k = min(lines_up, max(0, room))
    if k and sys.stdout.isatty():
        sys.stdout.write(f"\x1b[{k}A\r\x1b[J")
        sys.stdout.flush()
    if lines_up > k or not sys.stdout.isatty():
        print(look.fg("pink", _wrap("✎ " + why)))


def _show_correction(first, answer, note, lines_up):
    """The reviewer caught a problem and the tutor rewrote its answer. The draft is
    replaced, not left above the fix: when the change is small the red pen shows
    it being crossed out first, then the clean answer takes its place, under one
    line that says what happened."""
    from . import pen
    marked = 0
    if lines_up:
        marked = pen.animate(first, answer, lines_up) or 0
        if marked:
            time.sleep(1.4)                       # long enough to see what was crossed out
        _wipe_answer(marked or lines_up, "↑ that first draft had a mistake — the corrected answer is below")
    why = (note or "part of it wasn't supported by your notes").strip().rstrip(".")
    head = _wrap(f"✎ Corrected answer — the checker caught a problem in the first draft ({why}), "
                 "so it was rewritten:").split("\n")
    first_line = head[0][len("✎ Corrected answer"):]
    print(look.fg("pink", "✎ Corrected answer") + look.fg("dim", first_line))
    for ln in head[1:]:
        print(look.fg("dim", ln))
    view.print_answer(answer) if look.depth() > 0 else print(_wrap(answer))


def _correction_summary(first, answer):
    """What changed between the draft and the corrected answer, in a few lines."""
    from . import pen
    ops, share = pen.changes(first, answer)
    if share > pen.MAX_SHARE:
        print(look.fg("dim", "  (most of it was rewritten, so there's no word-by-word list)"))
        return
    for ln in pen.summary(first, answer):
        print(look.fg("dim", "  " + ln.replace("fix: ", "changed: ")))


def _keep(c, r):
    """Copy the conversation (and the gaps, if this turn touched one) into the notebook's
    generated/ folder, as files to read: see records.py."""
    from . import records
    nb = records.notebook_of(c.store, c.store.notebook_id)
    records.chat(c.store, nb, r.get("session_id"))
    if r.get("gap"):
        records.gaps(c.store, nb)


def _turn(c, msg, sid, quiet, debug):
    """Ask one message with the live chain and the streamed answer (in a terminal),
    or the step log (piped). -> the turn's result"""
    if look.depth() > 0 and sys.stdout.isatty():
        tv = view.TurnView(show_chain=not quiet and _steps_on(c), simple=not quiet)
        old = c.llm.on_event
        c.llm.on_event, c.on_answer = tv.on_event, tv.on_text
        print()
        tv.begin()
        try:
            r = c.ask(msg, sid)
        finally:
            tv.end()
            c.llm.on_event, c.on_answer = old, None
        _keep(c, r)
        return r, tv
    view_ = getattr(c.llm.on_event, "__self__", None)
    if view_:
        view_.begin()
    r = c.ask(msg, sid)
    if view_:
        view_.end()
    _keep(c, r)
    return r, None


def _run_action(c, action, session_debug):
    """What the turn handed off: a quiz, flashcards or a web search. Asked for
    outright ("quiz me on bonding") it starts; only suggested, it asks first."""
    if not action:
        return
    asked = action.get("asked")
    kind = action["type"]
    if kind in ("quiz", "flashcards"):
        n, topic = action.get("count") or (5 if kind == "quiz" else 10), action.get("topic") or ""
        what = (f"{n}-question quiz" if kind == "quiz" and n > 1 else
                "practice question" if kind == "quiz" else f"{n} flashcards")
        if not asked and _buttons(f"Want a {what} on {topic}?",
                                  [("✓  Yes, go", ""), ("✗  Not now", "")]) != 0:
            return
        if kind == "quiz":
            diff = action.get("difficulty") if action.get("difficulty") in quizmod.DIFFICULTY else "medium"
            if action.get("gaps"):
                _quiz(c, "your gaps", n, diff, session_debug,
                      make=lambda: quizmod.generate(c, "", n, diff, from_gaps=True))
            else:
                _quiz(c, topic, n, diff, session_debug)
        else:
            main(["flashcards", *topic.split(), "-n", str(n)])
    elif kind == "notes_check":
        _check_notes(c, action.get("about") or "")
    elif kind == "web":
        if not config.web_url(c.cfg):
            print(dim("(web search isn't set up — `curieosity setup` to add Firecrawl)"))
        elif asked or _buttons(f"Search the web for {action['query']}?",
                               [("⌕  Yes, search", "and add the best pages"), ("✗  No", "")], default=1) == 0:
            _web(c, action["query"], add=2)


def cmd_ask(a):
    c = _curieosity()
    _notebook(c)
    _watch(c, a.quiet)
    r, tv = _turn(c, " ".join(a.question), None, a.quiet, a.debug)
    _run_action(c, _show_turn(c, r, a.debug, tv), a.debug)
    if r.get("error"):
        return 1


def cmd_teach(a):
    """A lesson straight away, then the chat prompt to carry on from."""
    a.teach, a.start, a.app = True, None, False
    return cmd_chat(a)


def _buttons(title, options, default=0, typing=False):
    """A choice as buttons when there's a terminal, a typed number when there isn't.
    options: [label] or [(label, detail)]. -> index, or None (Esc / q).
    typing: the buttons sit where a question could be typed, so typing one closes them
    and comes back as menu.Typed(text) for the prompt to carry on with."""
    if menu.interactive():
        print()
        return menu.pick(options, title=look.fg("blue", "◆ ") + bold(title) if look.depth() else title,
                         hint=("↑↓ · Enter · number · Esc · or just type a question" if typing
                               else "↑↓ · Enter · number · Esc"),
                         style=_MENU_STYLE, collapse=True, typing=typing)
    labels = [o if isinstance(o, str) else o[0] for o in options]
    ans = _ask_input("\n" + title + "  " + " / ".join(f"{n}={x.strip()}" for n, x in enumerate(labels, 1)),
                     str(default + 1), eof="")
    if ans.isdigit() and 1 <= int(ans) <= len(labels):
        return int(ans) - 1
    return menu.Typed(ans) if typing and ans.strip() and ans.lower() not in ("q", "n", "no") else None


def cmd_chat(a):
    global _IN_CHAT
    was, _IN_CHAT = _IN_CHAT, True
    try:
        return _chat(a)
    finally:
        _IN_CHAT = was


def _chat(a):
    c = _curieosity()
    nb = _notebook(c)
    sid = c.store.new_session()
    debug = a.debug
    view = _watch(c, a.quiet)
    from . import opening
    if opening.fits() and not getattr(a, "start", None):
        for ln in opening.left_art()[:6]:          # the still tile; the animation is the home screen's
            print(ln)
    from . import teach
    if getattr(a, "app", False):
        _welcome(c, nb)
    elif not getattr(a, "teach", False):
        print(dim(f"Curieosity · {nb['name']} — ask anything about the notes in this notebook.\n"
                  "  Just type. Say \"quiz me on X\" or \"make flashcards\" and it does it.\n"
                  "  /teach for a guided lesson · / for every command · /exit goes back"))
    from .prompt import Prompt
    line = Prompt(("cu > ", bold("cu > ")), SLASH, style=_MENU_STYLE)
    pending = getattr(a, "start", None)
    prefill = ""                 # typed into buttons that handed over to the prompt
    if getattr(a, "teach", False):
        teach.run(c, nb, sid, debug, view is None)
        print(dim("\nback at the prompt — ask anything, /teach to carry on, / for commands"))
    elif getattr(a, "app", False) and not pending and menu.interactive():
        # One prompt, and the lesson starts on its own.
        if c.store.notebook_files(nb["id"]):
            k = _buttons("Start teaching?", typing=True, options=[("▶  Yes, start teaching", teach.start_detail(c, nb)),
                                             ("✎  No, I'll ask my own question", ""),
                                             ("☰  Open the menu", "plan, quizzes, gaps, notebooks")])
            if isinstance(k, menu.Typed):       # they started typing a question instead
                prefill = str(k)
            elif k == 0:
                teach.run(c, nb, sid, debug, view is None)
                print(dim("\nback at the prompt — ask anything, /teach to carry on, / for commands"))
            elif k == 2:
                return "home"
    while True:
        if pending:
            msg, pending = pending, None
            print(bold("\ncu > ") + msg)
        else:
            try:
                msg, prefill = line.read(initial=prefill).strip(), ""
            except (EOFError, KeyboardInterrupt):
                print()
                return
        if not msg:
            continue
        if msg == "/" and menu.interactive():
            k = menu.pick([(n, what) for n, _a, what in SLASH], title=look.fg("blue", "◆ ") + bold("Commands"),
                          hint="↑↓ · Enter run · Esc close", style=_MENU_STYLE, collapse=True, numbers=False)
            if k is None:
                continue
            name, need, _ = SLASH[k]
            if need.startswith("<"):
                extra = _ask_input(look.fg("pink", f"  {need.strip('<>')}"), eof="").strip()
                if not extra:
                    continue
                name += " " + extra
            pending = name
            continue
        if msg == "/" or msg in ("/help", "/?"):
            _slash_help()
            continue
        if msg.lower() in _BARE:                 # "doctor", "trace", "exit"…: plainly a command
            msg = "/" + msg.lower()
        word, rest = (msg.split(None, 1) + [""])[:2] if msg.startswith("/") else ("", "")
        if word in ("/menu", "/home"):
            return "home"
        if word in ("/exit", "/quit", "/q"):
            return None
        if word == "/update":
            main(["update"])
            continue
        if word == "/history":
            from . import traceview
            back = traceview.history(c.store)
            if back:
                sid = back
                for m in c.store.recent_messages(sid, limit=2):
                    who = "you" if m["role"] == "user" else "cu"
                    print(dim(f"  {who}: " + " ".join(str(m["content"]).split())[:100]))
                print(dim("continuing that conversation — ask away"))
            continue
        if word in ("/teach", "/lesson", "/learn"):
            teach.run(c, nb, sid, debug, view is None, start=rest.strip() or None)
            print(dim("\nback at the prompt — ask anything, /teach to carry on, / for commands"))
            continue
        if word == "/new":
            sid = c.store.new_session()
            print(dim("new conversation"))
            continue
        if word == "/steps":
            cfg = config.load()
            cfg["show_steps"] = c.cfg["show_steps"] = not _steps_on(c)
            config.save(cfg)
            view = _watch(c)
            print(dim("steps on: each model call, with its model, tokens and timing (/steps again hides them)"
                      if cfg["show_steps"] else "steps off"))
            continue
        if word == "/debug":
            debug = not debug
            print(dim(f"debug {'on' if debug else 'off'}"))
            continue
        if word == "/gaps":
            _gaps(c.store, False)
            continue
        if word == "/quiz":
            if rest.strip().lower() in ("gaps", "--gaps", "my gaps", "checkups", "check-ups"):
                _quiz(c, "your gaps", 5, "medium", debug,
                      make=lambda: quizmod.generate(c, "", 5, "medium", from_gaps=True))
            else:
                _quiz(c, rest.strip(), 5, "medium", debug)
            continue
        if word == "/web":
            if not rest.strip():
                print(dim("what to search for? e.g. /web osmosis in plant cells"))
                continue
            _web(c, rest.strip(), add=2)
            continue
        if word in _SLASH_RUNS:
            import shlex
            sub = _SLASH_RUNS[word]
            try:
                args = shlex.split(rest)
            except ValueError:
                args = rest.split()
            if word in ("/open", "/create", "/add", "/search") and not args:
                need = [x for x in SLASH if x[0] == word][0][1]
                print(dim(f"{word} needs {need.strip('<>')} after it, e.g. {word} " + {
                    "/open": "Chem", "/create": '"Chem paper 2"', "/add": "~/Downloads/notes.pdf",
                    "/search": "what is osmosis"}[word]))
                continue
            if word == "/search":
                args = [" ".join(args)]
            # only the commands that make model calls take --quiet
            quiet = ["--quiet"] if not view and sub in ("plan", "diagnostic", "flashcards", "fix",
                                                         "review", "check") else []
            try:
                main([sub] + args + quiet)
            except SystemExit as e:
                if e.code not in (None, 0):
                    print(red(str(e.code)))
            if sub in ("open", "new", "setup", "add"):
                # Another notebook, new files or new models: pick them up from here on.
                c = _curieosity()
                nb = _notebook(c)
                sid = c.store.new_session()
                view = _watch(c, quiet=view is None)
            continue
        if msg.startswith("/"):
            from .prompt import matches
            close = matches(word[1:], SLASH)[:3]
            print(dim(f"no command {word}" + (" — did you mean " + ", ".join(x[0] for x, _ in close) + "?"
                                               if close else " — type / to see them all")))
            continue
        if os.path.isdir(nb["path"]):
            _sync(c, nb)                 # files dropped in mid-chat count from this message on
        r, tv = _turn(c, msg, sid, view is None, debug)
        _run_action(c, _show_turn(c, r, debug, tv), debug)
        typed = teach.after_reply(c, nb, r, sid, debug, view is None, asked=msg)
        if typed:
            prefill = str(typed)


# Every command chat knows: (name, what goes after it, what it does). The list
# that opens under the prompt when you type "/" is this, filtered as you type.
SLASH = [
    ("/teach", "[topic]", "a guided lesson: it picks each topic and teaches it"),
    ("/quiz", "[topic|gaps]", "a 5-question quiz; 'gaps' = your gaps and check-ups"),
    ("/flashcards", "[topic]", "flashcards, reviewed here"),
    ("/plan", "[today|new|done <n>]", "your study plan"),
    ("/next", "", "what to do now"),
    ("/diagnostic", "", "one question per topic, then a plan"),
    ("/gaps", "", "your open misconceptions"),
    ("/fix", "[id]", "re-learn a gap"),
    ("/review", "", "today's mistakes, explained"),
    ("/check", "[topic]", "read your notes for mistakes"),
    ("/add", "<file or folder>", "add notes to this notebook"),
    ("/sources", "", "what's in this notebook"),
    ("/search", "<question>", "the passages a question would use"),
    ("/web", "<query>", "search the web, add pages"),
    ("/notebooks", "", "list your notebooks"),
    ("/open", "<notebook>", "switch to another notebook"),
    ("/create", "<name>", "make a new notebook and switch to it"),
    ("/folder", "", "where this notebook's files are"),
    ("/forget", "<notebook>", "delete the history of a notebook whose folder is gone"),
    ("/new", "", "start a fresh conversation"),
    ("/steps", "", "show or hide the live steps"),
    ("/debug", "", "show every model call"),
    ("/trace", "[n]", "how the last answer was made, step by step"),
    ("/history", "", "your past conversations; read or continue one"),
    ("/doctor", "", "check everything works"),
    ("/setup", "", "change models or API keys"),
    ("/home", "", "the menu screen"),
    ("/update", "", "get the latest version"),
    ("/help", "", "list every command"),
    ("/exit", "", "quit (or back to the menu, if you came from it)"),
]
# Words that are commands even without the "/" when sent on their own.
_BARE = {"teach", "doctor", "trace", "history", "setup", "update", "help", "exit", "quit", "home", "menu", "notebooks",
         "sources", "folder", "gaps", "next", "review"}
# Commands chat runs exactly as the terminal does: /plan today == curieosity plan today
_SLASH_RUNS = {"/plan": "plan", "/diagnostic": "diagnostic", "/flashcards": "flashcards", "/fix": "fix",
               "/review": "review", "/next": "next", "/check": "check", "/add": "add",
               "/sources": "sources", "/search": "search", "/notebooks": "notebooks", "/open": "open",
               "/create": "new", "/folder": "folder", "/forget": "forget", "/trace": "trace", "/doctor": "doctor",
               "/setup": "setup"}
_MENU_STYLE = {"bold": bold, "dim": dim, "accent": lambda x: look.fg("blue", x)}


def _welcome(c, nb):
    """The prompt's first lines: where you are, and the one thing worth doing next."""
    n_files = len(c.store.notebook_files(nb["id"]))
    n_gaps = c.store.open_count()
    plan, done, _ = planner.current(c, nb)
    todo = _today_blocks(plan, done) if plan else []
    status = (f"{nb['name']} · {n_files} file{'s' if n_files != 1 else ''} · {n_gaps} open gap"
              f"{'s' if n_gaps != 1 else ''}"
              + (f" · {len(todo)} plan block{'s' if len(todo) != 1 else ''} left today" if plan else ""))
    checks = c.store.due_checkups()
    never = [g for g in c.store.open_misconceptions(limit=200) if not (g["step"] or 0)]
    if not n_files:
        tip = ("add your notes", "/add <file or folder>   or /folder to drop them in")
    elif checks:
        tip = (f"{len(checks)} gap check-up{'s' if len(checks) != 1 else ''} due", "/quiz gaps")
    elif todo:
        tip = (f"today's plan: {todo[0][1]['activity']} {todo[0][1]['topic']}", "/plan today")
    elif never:
        tip = (f"re-learn a gap: {never[0]['description']}", f"/fix {never[0]['id']}")
    elif not plan:
        tip = ("find your weak spots and get a study plan", "/diagnostic")
    else:
        tip = ("test yourself", "/quiz")
    print(look.fg("blue", "◆ ", bold=True) + bold("Curieosity") + dim("  " + status))
    print(look.fg("blue", "★ ") + _wrap(tip[0] + "  →  " + tip[1], "  ").lstrip())
    if not menu.interactive() or not n_files:
        print(dim("Ask anything about your notes · /teach a lesson · / commands · /home menu · /exit"))


def _app():
    """`curieosity` on its own: the prompt, with /home for the menu screen."""
    from . import home
    try:
        if not home._first_run(sys.modules[__name__]):
            return 0
        where = "prompt"
        while True:
            if where == "prompt":
                if cmd_chat(argparse.Namespace(debug=False, quiet=False, start=None, app=True)) != "home":
                    return 0
                where = "home"
            else:
                home.run(embedded=True)
                where = "prompt"
    except KeyboardInterrupt:
        print()
        return 0


def _slash_help():
    w = max(len(n + (" " + a if a else "")) for n, a, _ in SLASH)
    print()
    for n, a, what in SLASH:
        label = n + (" " + a if a else "")
        print("  " + bold(n) + (" " + dim(a) if a else "") + " " * (w - len(label) + 2) + dim(what))


# ── quizzes ─────────────────────────────────────────────────────────────────
def _pick(letters):
    """Read one answer letter. None means stop (q or an empty line)."""
    while True:
        pick = _ask_input("   answer", eof="Q").upper()[:1]
        if pick in letters:
            return letters.index(pick)
        if pick == "Q" or pick == "":
            return None
        print(dim(f"   type {', '.join(letters)} (or q to stop)"))


def _quiz(c, topic, n, difficulty, debug, make=None, kind="quiz"):
    """Run a quiz. `make` builds it (default: quiz.generate on `topic`)."""
    print(dim(f"\nwriting {'the diagnostic' if kind == 'diagnostic' else 'a question' if n == 1 else f'{n} questions'}"
              f"{' on ' + topic if topic and kind == 'quiz' else ''}…"))
    start = len(c.llm.trace)
    view = getattr(c.llm.on_event, "__self__", None)     # the StepView already watching, if any
    if view:
        view.begin()
    try:
        q = make() if make else quizmod.generate(c, topic, n, difficulty)
    except NoModel as e:
        if view:
            view.end()
        _model_failed(e, "the question" if n == 1 else "the questions")
        return
    except (ValueError, planner.PlanError) as e:
        if view:
            view.end()
        _fail(str(e))
        return
    if view:
        view.end()
    if debug:
        _print_trace(c.llm.trace[start:])
    if not q["items"]:
        _fail("None of the questions written passed the answer check, so none are shown. Try again."
              if q.get("dropped") else "The model didn't write any usable questions. Try again, or a larger model.")
        return
    if q.get("dropped"):
        print(dim(f"  ({q['dropped']} question{'s' if q['dropped'] != 1 else ''} dropped: a second model didn't "
                  "agree with the answer key)"))
    if q.get("unchecked"):
        print(yellow("  ! the answers couldn't be double-checked this time; a wrong answer here won't be saved as a gap"))
    qid = c.store.add_quiz(q["topic"], q["items"])
    if kind != "quiz":
        c.store.mark_quiz_kind(qid, kind)
    score, answers = 0, {}

    def save():
        nb = nbmod.current(c.cfg, c.store)
        if nb is None or not answers:
            return
        try:
            path = nbmod.write_quiz(nb, q["topic"], difficulty, q["items"], answers, score)
        except OSError as e:
            _fail(f"couldn't save the quiz: {e}")
            return
        c.store.set_quiz_file(qid, path)
        print(dim(f"saved: {os.path.relpath(path, nb['path'])}"))

    for it in q["items"]:
        print("\n" + bold(f"{it['id']}. ") + (dim(f"[{it['topic']}] ") if kind == "diagnostic" else "")
              + _wrap(it["question"]))
        letters = "ABCD"[:len(it["options"])]
        if menu.interactive():
            pick = menu.pick([texmath.render(o) for o in it["options"]], keys=letters.lower(),
                             style=_MENU_STYLE, wrap=True,
                             hint="A–D or ↑↓ + Enter · q to stop")
        else:
            for L, o in zip(letters, it["options"]):
                print(f"   {L}  {texmath.render(o)}")
            pick = _pick(letters)
        if pick is None:
            c.store.finish_quiz(qid, score)
            print(dim(f"stopped — {score} right so far"))
            save()
            q["score"], q["answers"] = score, answers
            return q
        answers[it["id"]] = pick
        m = quizmod.mark(c, qid, it, pick)
        if m["correct"]:
            score += 1
            print(green("   ✓ right") + (dim("  — " + m["explanation"]) if m["explanation"] else ""))
        else:
            print(pink(f"   ✗ it's {letters[it['correct_index']]}: {texmath.render(m['answer'])}"))
            if m["why"]:
                print(_wrap(m["why"], "     "))
            elif m["explanation"]:
                print(_wrap(m["explanation"], "     "))
            if m["gap"] and m["gap"].get("pending"):
                print(dim("     (no model could name the mistake behind this right now — it's kept, and "
                          "named the next time one answers)"))
            elif m["gap"]:
                g = m["gap"]
                print(pink(f"     saved to your gaps: #{g['id']} {g['description']}"
                          + ("  (came back — re-opened)" if g.get("reopened") else
                             "" if g.get("new") else "  (seen before)")))
        for closed in m["closed"]:
            print(green(f"   gap closed: {closed}"))
    c.store.finish_quiz(qid, score)
    total = len(q["items"])
    if total > 1:
        print("\n" + bold(f"{score}/{total}  ") + look.fg("blue" if score * 2 >= total else "pink",
                                                         _bar(score / total, 20))
              + dim("  wrong answers are saved as gaps (/gaps)" if _IN_CHAT else
                    "  wrong answers are saved as gaps (curieosity gaps)"))
    save()
    q["score"], q["answers"] = score, answers
    return q


def cmd_quiz(a):
    c = _curieosity()
    _notebook(c)
    _watch(c, a.quiet)
    if getattr(a, "gaps", False):
        _quiz(c, "your gaps", a.n, a.difficulty, a.debug,
              make=lambda: quizmod.generate(c, "", a.n, a.difficulty, from_gaps=True))
        return
    _quiz(c, " ".join(a.topic), a.n, a.difficulty, a.debug)


def _bar(x, width=10):
    n = int(round(max(0.0, min(1.0, x)) * width))
    return "█" * n + "░" * (width - n)


def _gaps(st, show_all):
    rows = st.all_misconceptions() if show_all else st.open_misconceptions(limit=100)
    if not rows:
        print("No gaps on record. Wrong quiz answers and mistakes you state in chat land here.")
        return
    names = {nb["id"]: nb["name"] for nb in st.notebooks()}
    rows = sorted(rows, key=Store.urgency)
    for g in rows:
        done = g["resolved_at"] is not None
        status = Store.status(g)
        tint = (yellow if "due" in status else dim if done else (lambda x: x))
        # Header, then the whole gap, wrapped to the terminal: nothing cut off.
        print(bold(f"\n  #{g['id']}  ") + tint(status) + dim(f" · seen {g['seen']}×"))
        print(_wrap(g["description"], "      "))
        meta = []
        if g["notebook_id"] in names:
            meta.append(names[g["notebook_id"]])
        if g["origin"]:
            meta.append(f"from {g['origin']}")
        if meta:
            print(dim(_wrap(" · ".join(meta), "      ")))
        if g["correction"]:
            print(dim(_wrap("right idea: " + g["correction"], "      ")))
    print(dim("\n  Each right answer books the next check: 2 days, then 7, 21 and 60; pass that and it retires."
              "\n  Wrong again starts it over. At most 3 check-ups a day, in `curieosity quiz --gaps`."
              "\n  Re-teach one: curieosity fix <id>   Close one by hand: curieosity gaps --resolve <id>"))


def cmd_gaps(a):
    st = Store()
    if st.pending_misconceptions(1):
        try:
            c = _curieosity()
            gapmod.rediagnose(c)
            c.store.db.commit()
        except SystemExit:
            pass
    if a.resolve:
        print("Closed." if st.resolve_misconception(a.resolve) else "No open gap with that id.")
        return
    _gaps(st, a.all)


# ── study plan ──────────────────────────────────────────────────────────────
_PRI = {"high": lambda x: red(x), "medium": lambda x: yellow(x), "low": lambda x: dim(x)}


def _show_plan(plan, done, days_ahead=7, fresh=False):
    print(bold(f"\nStudy plan") + dim(f"  · {plan.get('days')} days from {plan.get('start_date')}"
                                     + (f" · exam {plan['exam_date']}" if plan.get("exam_date") else "")
                                     + f" · {plan.get('daily_minutes')} min a day"))
    print(_wrap(plan.get("notes", ""), "  "))
    if plan.get("strategy"):
        print(_wrap("Strategy: " + plan["strategy"], "  "))
    print()
    for t in plan.get("topics", []):
        n, r = t.get("answered") or 0, t.get("right")
        if not n or t.get("mastery") is None:
            known = dim("not tested")
        elif n < 5 and r is not None:      # too few to make a percentage mean anything
            known = f"{r} of {n} right"
        else:
            known = f"{round(t['mastery'])}% right" + dim(f" ({n} answered)")
        print(f"  {t['order']:>2}. {bold(t['topic'])}  " + _PRI[t["priority"]](t["priority"])
              + f"  {known}  " + dim(f"{t['minutes']} min over {t['sessions']} session"
                                   + ("s" if t["sessions"] != 1 else "")))
        if t.get("note"):
            print(dim(f"      → {t['note']}"))
    late = planner.overdue(plan, done)
    if late:
        print(yellow(f"\n  {len(late)} block{'s' if len(late) != 1 else ''} from earlier days not done yet "
                     "(curieosity plan today shows them first)"))
    print()
    today_iso = time.strftime("%Y-%m-%d")
    shown = 0
    for day in plan.get("schedule", []):
        if day["date"] < today_iso or not day["blocks"]:
            continue
        label = "today" if day["date"] == today_iso else f"{day['day']} {day['date'][5:]}"
        print(bold(f"  {label}") + dim(f"  {day['minutes']} min"))
        for b in day["blocks"]:
            tick = green("✓") if planner.block_key(day, b) in done else "·"
            print(f"    {tick} {b['activity']:<10} {b['topic']}" + dim(f"  {b['minutes']} min"))
        shown += 1
        if shown >= days_ahead:
            break
    if fresh and plan.get("kickoff"):
        print("\n" + _wrap(plan["kickoff"]))


def _today_blocks(plan, done):
    """Overdue blocks first, then today's (or the next planned day's). -> [(day, block)]"""
    out = planner.overdue(plan, done)
    day = planner.today(plan)
    if day:
        out += [(day, b) for b in day["blocks"] if planner.block_key(day, b) not in done]
    return out


_SHELL_CMD = {"learn": 'curieosity chat   (ask: "teach me {t}")', "quiz": 'curieosity quiz "{t}"',
              "flashcards": 'curieosity flashcards "{t}"', "review": 'curieosity quiz "{t}"',
              "test": "curieosity diagnostic"}
# The same, said inside chat, where "run curieosity chat" makes no sense.
_CHAT_CMD = {"learn": 'just ask: "teach me {t}"', "quiz": "/quiz {t}", "flashcards": "/flashcards {t}",
             "review": "/quiz {t}", "test": "/diagnostic"}
_IN_CHAT = False         # True while the chat prompt is running, so hints name /commands


class _ActivityCmd(dict):
    def get(self, k, default=None):
        table = _CHAT_CMD if _IN_CHAT else _SHELL_CMD
        return table.get(k, ('just ask about it' if _IN_CHAT else default))


_ACTIVITY_CMD = _ActivityCmd()


def _hint(shell: str, slash: str) -> str:
    """How to run something, said the way that works where the student is."""
    return slash if _IN_CHAT else shell


def cmd_plan(a):
    c = _curieosity()
    nb = _notebook(c)
    _watch(c, a.quiet)
    what = (a.what or ["show"])
    verb, rest = what[0].lower(), " ".join(what[1:])
    plan, done, row = planner.current(c, nb)
    try:
        if verb in ("new", "rebuild", "make", "build") or (verb == "show" and plan is None):
            print(dim("reading this notebook's topics and your quiz history…"))
            view = getattr(c.llm.on_event, "__self__", None)
            if view:
                view.begin()
            plan = planner.build(c, nb, exam=a.exam, days=a.days, minutes=a.minutes, notes=not a.no_notes)
            if view:
                view.end()
            done = planner.current(c, nb)[1]
            _show_plan(plan, done, fresh=True)
            print(dim(f"\nsaved: {config.GENERATED}/Study plan.md"))
            return
        if plan is not None:
            planner.refresh(c, nb, plan)     # quizzes taken since it was built count too
            if plan.get("changed") and verb in ("show", "today"):
                # New results: the plan is rebuilt around them (ticked blocks stay ticked),
                # rather than shown as it was with a hint that it's out of date.
                n = len(plan["changed"])
                try:
                    plan = planner.build(c, nb, exam=plan.get("exam_date"), days=plan.get("days") or 14,
                                         minutes=plan.get("daily_minutes") or 60, notes=not a.no_notes)
                    plan, done, row = planner.current(c, nb)
                    print(dim(f"rebuilt around your latest quiz results ({n} topic{'s' if n != 1 else ''} changed)"))
                except planner.PlanError:
                    pass                          # e.g. the exam is now too close: keep the plan as it is
        if verb == "show":
            _show_plan(plan, done, days_ahead=a.days_ahead)
            return
        if verb == "today":
            todo = _today_blocks(plan, done)
            if not todo:
                print(green("Nothing left for today. ") + dim(_hint("curieosity plan", "/plan")
                                                               + " shows the days ahead."))
                return
            for i, (day, b) in enumerate(todo, 1):
                late = day["date"] < time.strftime("%Y-%m-%d")
                print(f"  {i}. {bold(b['activity'])} {b['topic']}" + dim(f"  {b['minutes']} min")
                      + (yellow("  (from " + day["date"][5:] + ")") if late else ""))
                print(dim("     " + _ACTIVITY_CMD.get(b["activity"], "curieosity chat").format(t=b["topic"])))
            print(dim("\n  Mark one done: " + _hint("curieosity plan done <number>   (or: curieosity plan done all)",
                                                    "/plan done <number>   (or: /plan done all)")))
            return
        if verb == "done":
            todo = _today_blocks(plan, done)
            if not todo:
                print("Nothing open today.")
                return
            picks = range(1, len(todo) + 1) if rest.strip() in ("", "all") else \
                [int(x) for x in rest.replace(",", " ").split() if x.isdigit()]
            bad = [i for i in picks if not 1 <= i <= len(todo)]
            if bad or not picks:
                print(red(f"There's no block {', '.join(map(str, bad)) or rest.strip()!s} today")
                      + dim(f" — today has {len(todo)}: " + _hint("curieosity plan today", "/plan today")
                            + " lists them."))
                return 1
            for i in picks:
                day, b = todo[i - 1]
                done.append(planner.block_key(day, b))
                print(green("  ✓ ") + f"{b['activity']} {b['topic']}")
            c.store.set_plan_done(row["id"], done)
            planner.write_markdown(nb, plan, done)
            return
        if verb in ("drop", "exclude", "remove"):
            hit = planner.exclude(c, nb, rest)
            print(f"Dropped {bold(hit)} from this notebook's plan for good. Rebuilding…")
            plan = planner.build(c, nb, exam=plan.get("exam_date") if plan else None,
                                 days=a.days, minutes=a.minutes, notes=not a.no_notes)
            _show_plan(plan, planner.current(c, nb)[1])
            return
        sys.exit("curieosity plan [show | new | today | done <n> | drop <topic>]")
    except planner.PlanError as e:
        print(red(str(e)))
        return 1
    except NoModel as e:
        _model_failed(e, "the plan")
        return 1


def cmd_diagnostic(a):
    try:                      # a bad date is said now, not after ten questions
        planner.check_inputs(a.exam, a.days, a.minutes)
    except planner.PlanError as e:
        print(red(str(e)))
        return 1
    c = _curieosity()
    nb = _notebook(c)
    _watch(c, a.quiet)
    print(dim("One question on each topic this notebook teaches. Your answers decide the plan."))
    q = _quiz(c, "", 0, "medium", a.debug, make=lambda: planner.diagnostic(c, nb, per_topic=a.per_topic),
              kind="diagnostic")
    if not q:
        return 1
    print(dim("\nrebuilding your study plan from that…"))
    try:
        plan = planner.build(c, nb, exam=a.exam, days=a.days, minutes=a.minutes)
        _show_plan(plan, planner.current(c, nb)[1], fresh=True)
    except planner.PlanError as e:
        print(red(str(e)))
        return 1
    except NoModel as e:
        _model_failed(e, "the plan")
        return 1


# ── flashcards ──────────────────────────────────────────────────────────────
def cmd_flashcards(a):
    c = _curieosity()
    nb = _notebook(c)
    _watch(c, a.quiet)
    topic = " ".join(a.topic)
    print(dim(f"\nwriting {a.n} flashcards{' on ' + topic if topic else ''}…"))
    view = getattr(c.llm.on_event, "__self__", None)
    if view:
        view.begin()
    try:
        deck = fcmod.generate(c, topic, a.n)
    except NoModel as e:
        if view:
            view.end()
        _model_failed(e, "the flashcards")
        return
    except ValueError as e:
        if view:
            view.end()
        _fail(str(e))
        return
    if view:
        view.end()
    if deck.get("short"):
        print(yellow(f"Only {len(deck['cards'])} of the {a.n} cards you asked for: {deck['short']}."))
    known = {}
    if not a.no_review:
        print(dim("Enter to flip · then y if you knew it, n if not · q to stop"))
        order = list(range(len(deck["cards"])))
        again = []
        for rnd in (order, None):
            queue = rnd if rnd is not None else again
            if rnd is None and again:
                print(bold(f"\nOnce more: the {len(again)} you didn't know"))
            for i in queue:
                card = deck["cards"][i]
                print("\n" + bold(f"{i + 1}. ") + _wrap(card["front"]))
                if _ask_input(dim("   (Enter to flip)")).lower() == "q":
                    break
                print(green("   → ") + _wrap(card["back"], "     ").lstrip())
                k = _ask_input("   knew it? y/n").lower()[:1]
                if k == "q":
                    break
                if rnd is not None:
                    known[i] = k == "y"
                    if k != "y":
                        again.append(i)
            if rnd is None or not again:
                break
        if known:
            print(bold(f"\nknew {sum(known.values())}/{len(known)}"))
    path = fcmod.save(nb, deck, known)
    print(dim(f"saved: {os.path.relpath(path, nb['path'])}  (+ .tsv for Anki: File → Import)"))


# ── re-teaching a gap ───────────────────────────────────────────────────────
def cmd_fix(a):
    c = _curieosity()
    nb = _notebook(c)
    _watch(c, a.quiet)
    gapmod.rediagnose(c)
    if a.id:
        gap = c.store.misconception(a.id)
        if not gap or gap["resolved_at"] is not None:
            sys.exit(f"No open gap #{a.id}. See them with: curieosity gaps")
        if gap["pending"] or gap["description"].startswith("Picked “"):
            sys.exit(f"Gap #{a.id} hasn't been named yet (no model could, when it happened), so there's "
                     "nothing to re-teach yet. Try again once a model is answering.")
    else:
        open_ = [g for g in c.store.open_misconceptions(limit=200)
                 if not g["pending"] and not g["description"].startswith("Picked “")]
        if not open_:
            print("No open gaps — nothing to fix.")
            return
        # The most urgent, this notebook's first.
        open_.sort(key=lambda g: (Store.urgency(g)[0], g["notebook_id"] != nb["id"], Store.urgency(g)[1:]))
        gap = open_[0]
    print(bold(f"\nGap #{gap['id']}: ") + _wrap(gap["description"]))
    from . import records
    log = records.Explanation(nb, gap)
    if log.path:
        print(dim(f"saving this to {config.GENERATED}/Explanations/{os.path.basename(log.path)}"))
    state = reteach.start(c, gap)
    qid = c.store.add_quiz(f"re-teach: {gap['description'][:60]}", [])
    c.store.mark_quiz_kind(qid, "reteach")
    while True:
        tag = state["tried"][-1]
        view = getattr(c.llm.on_event, "__self__", None)
        if view:
            view.begin()
        try:
            text = reteach.explain(c, state)
            item = reteach.check_question(c, state, text)
        except NoModel as e:
            if view:
                view.end()
            _model_failed(e, "the explanation")
            return
        if view:
            view.end()
        print(dim(f"\n— {reteach.STYLE_NAME.get(tag, tag)} —\n") + _wrap(text))
        log.add(f"## {reteach.STYLE_NAME.get(tag, tag).capitalize()}", "", text, "")
        if not item:
            print(dim("\n(no check question came back that a second model agreed was right, so this one isn't "
                      "marked — ask about it in chat instead)"))
            return
        print("\n" + bold("Check: ") + _wrap(item["question"]))
        letters = "ABCD"[:len(item["options"])]
        for L, o in zip(letters, item["options"]):
            print(f"   {L}  {texmath.render(o)}")
        log.add("**Check:** " + item["question"], "", *[f"- {L}. {o}" for L, o in zip(letters, item["options"])], "")
        pick = _pick(letters)
        if pick is None:
            print(dim("stopped — the gap stays open"))
            log.add("*Stopped here; the gap stays open.*", "")
            return
        r = reteach.answered(c, state, item, pick, qid)
        log.add(f"You answered **{letters[pick]}**: " + ("right." if r["correct"] else
                f"not quite; it's **{letters[item['correct_index']]}** ({r['answer']}).")
                + (f" {r['explanation']}" if r.get("explanation") else ""), "")
        if r["correct"]:
            print(green("   ✓ right") + (dim("  — " + r["explanation"]) if r["explanation"] else ""))
            print(green(f"   gap #{gap['id']} closed.") if r["closed"] else
                  dim(f"   one more right answer on this closes it (it'll come up in quizzes, or: curieosity fix {gap['id']})"))
            return
        print(red(f"   ✗ it's {letters[item['correct_index']]}: {texmath.render(r['answer'])}"))
        if r["next_tag"] is None:
            print("\n" + _wrap(reteach.rem.exhausted_message(gap["topic"] or "")))
            return
        print(dim(f"   trying {reteach.STYLE_NAME.get(r['next_tag'], r['next_tag'])} instead…"))


# ── the day's review, and what to do next ───────────────────────────────────
def cmd_review(a):
    c = _curieosity()
    nb = _notebook(c)
    _watch(c, a.quiet)
    since = gapmod.start_of_today() - 86400 * max(0, a.days - 1)
    try:
        gapmod.rediagnose(c)
        r = gapmod.review_day(c, since)
    except NoModel as e:
        _model_failed(e, "the review")
        return 1
    if not r["mistakes"]:
        print("No mistakes on record " + ("today." if a.days == 1 else f"in the last {a.days} days."))
        return
    if not r["areas"]:
        print(yellow(f"{r['mistakes']} mistakes on record, but the model didn't send back anything usable "
                     "to group them. Nothing was saved — try again in a minute."))
        return 1
    print(bold(f"\n{r['mistakes']} mistakes, ") + f"{len(r['areas'])} thing{'s' if len(r['areas']) != 1 else ''} behind them:\n")
    lines = [f"# Review: {time.strftime('%d %b %Y')}", "", f"{r['mistakes']} mistakes.", ""]
    for i, ar in enumerate(r["areas"], 1):
        print(f"  {i}. {bold(ar['topic'])}")
        print(_wrap(ar["why"], "     "))
        print(green("     fix: ") + _wrap(ar["fix"], "          ").lstrip())
        lines += [f"## {i}. {ar['topic']}", "", ar["why"], "", f"**Fix:** {ar['fix']}", ""]
    path = os.path.join(nb["path"], config.GENERATED, f"Review {time.strftime('%Y-%m-%d')}.md")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    print(dim(f"\nsaved: {os.path.relpath(path, nb['path'])}"))


def cmd_next(a):
    c = _curieosity(need_model=False)
    nb = _notebook(c)
    gapmod.rediagnose(c)
    plan, done, _ = planner.current(c, nb)
    tips = []
    if plan:
        todo = _today_blocks(plan, done)
        if todo:
            day, b = todo[0]
            tips.append((f"{b['activity']} {b['topic']} ({b['minutes']} min, from your plan)",
                         _ACTIVITY_CMD.get(b["activity"], "curieosity chat").format(t=b["topic"])))
    checks = c.store.due_checkups()
    if checks:
        tips.append((f"{len(checks)} gap check-up{'s' if len(checks) != 1 else ''} due — a quick question each",
                     _hint("curieosity quiz --gaps", "/quiz gaps")))
    never = sorted((g for g in c.store.open_misconceptions(limit=200) if not (g["step"] or 0)),
                   key=lambda g: (Store.urgency(g)[0], g["notebook_id"] != nb["id"], Store.urgency(g)[1:]))
    if never:
        g = never[0]
        tips.append((f"re-learn gap #{g['id']}: {g['description']}", _hint(f"curieosity fix {g['id']}", f"/fix {g['id']}")))
    if not plan:
        has_evidence = any(at for _q, at in c.store.quizzes_for(nb["id"]))
        tips.append(("take the diagnostic, so the plan knows your weak spots" if not has_evidence
                     else "make a study plan from your notes and quiz results",
                     _hint("curieosity diagnostic", "/diagnostic") if not has_evidence else _hint("curieosity plan new", "/plan new")))
    if not c.store.notebook_files(nb["id"]):
        tips = [("put some notes in this notebook", _hint("curieosity folder   (then drop files in)", "/folder   (then drop files in), or /add <file>"))]
    if not tips:
        tips.append(("you're on top of it — test yourself on something", _hint("curieosity quiz", "/quiz")))
    for i, (what, how) in enumerate(tips[:3], 1):
        print(f"  {i}. " + _wrap(what, "     ").lstrip() + "\n" + dim(_wrap(how, "     ")))


# ── web ─────────────────────────────────────────────────────────────────────
def _web(c, query, add=0):
    if not query:
        print("What should I search for?")
        return
    try:
        results = web.search(c.cfg, query)
    except web.WebError as e:
        _fail(str(e))
        return
    if not results:
        print("Nothing found.")
        return
    for i, r in enumerate(results, 1):
        print(f"  {i}. {bold(r['title'])}\n     {dim(r['url'])}")
    if not add:
        return
    nb = nbmod.current(c.cfg, c.store)
    for r in results[:add]:
        try:
            page = web.read(c.cfg, r["url"])
        except web.WebError as e:
            print(red(f"  ✗ {e}"))
            _FAILED[0] = True
            continue
        if nb is None:                       # no notebook: the old way, straight into the database
            res = library.add_text(c, f"{page['title']} [web]", page["text"], origin=page["url"])
            print((green("  + ") if res["status"] == "added" else dim("  = ")) + f"{page['title']}"
                  + (f"  {_n(res.get('chunks') or 0, 'passage')}" if res["status"] == "added" else "  already added"))
            continue
        # A notebook: the page becomes a Markdown file in its folder, like anything you drop in.
        fname = (nbmod._safe_name(page["title"])[:70] or "web page") + " [web].md"
        path = os.path.join(nb["path"], fname)
        if os.path.exists(path):
            print(dim(f"  = {fname}  already in the notebook"))
            continue
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(f"# {page['title']}\n\nSource: {page['url']}\n\n{page['text']}\n")
    if nb is not None:
        _sync(c, nb)


def cmd_web(a):
    c = _curieosity()
    _notebook(c)
    _web(c, " ".join(a.query), add=a.add)


# ── entry ───────────────────────────────────────────────────────────────────
# ── finding where a bad answer came from ────────────────────────────────────
def cmd_trace(a):
    from . import tracefile
    if a.which == "list":
        files = tracefile.recent(25)
        if not files:
            print("No traces yet — run `curieosity ask` or anything else that uses a model.")
        for i, f in enumerate(files, 1):
            try:
                with open(f, encoding="utf-8") as fh:
                    d = __import__("json").load(fh)
            except (OSError, ValueError):
                continue
            n = len(tracefile.pipeline_flags(d.get("pipeline") or {})) + sum(
                len(tracefile.call_flags(c)) for c in d.get("calls") or [])
            print(f"{i:>3}. {d.get('at')}  {d.get('label'):<10} {len(d.get('calls') or []):>2} calls  "
                  + (red(f"{n} flag{'s' if n != 1 else ''}") if n else dim("clean")) + "  "
                  + dim((d.get("message") or "")[:60]))
        print(dim(f"\nfolder: {tracefile.folder()}"))
        return
    if a.which == "folder":
        print(tracefile.folder())
        return
    from . import traceview
    if a.call is None and not a.full and traceview.trace(a.which or "1"):
        return                                   # the full-screen viewer did it
    try:
        path, data = tracefile.load(a.which or "1")
    except (FileNotFoundError, ValueError) as e:
        sys.exit(str(e))
    calls = data.get("calls") or []
    if a.call is not None and not 1 <= a.call <= len(calls):
        sys.exit(f"That run made {len(calls)} model calls; pick --call 1 to {len(calls)}.")
    tracefile.render(data, full=a.full, only_call=a.call, red=red, dim=dim, bold=bold)
    print(dim(f"\n{path}"))


def cmd_replay(a):
    from . import tracefile
    try:
        path, data = tracefile.load(a.trace)
    except (FileNotFoundError, ValueError) as e:
        sys.exit(str(e))
    calls = data.get("calls") or []
    if not 1 <= a.call <= len(calls):
        sys.exit(f"That run made {len(calls)} model calls; pick 1 to {len(calls)}.")
    old = calls[a.call - 1]
    if not old.get("messages"):
        sys.exit("That call has no saved prompt (it was traced before prompts were saved).")
    c = _curieosity()
    llm = c.llm
    tier = old.get("tier") or "large"
    if a.provider:
        llm.chain = [p for p in llm.chain if p.get("name") == a.provider]
        if not llm.chain:
            sys.exit(f"No provider called {a.provider!r} in your setup.")
    if a.model:
        llm.chain = [dict(p, **{tier: a.model}) for p in llm.chain]
    print(bold(f"replaying call {a.call}: {old.get('agent')}  (was {old.get('model')})"))
    print(dim("── before " + "─" * 50))
    print(old.get("output") or old.get("error") or "")
    for x in tracefile.call_flags(old):
        print(red("⚑ " + x))
    for i in range(a.times):
        try:
            llm._call(old.get("agent") or "replay", tier, old["messages"],
                      json_mode=bool(old.get("json_mode")),
                      max_tokens=a.max_tokens or old.get("max_tokens") or 900,
                      temperature=old.get("temperature") if a.temperature is None else a.temperature)
        except NoModel as e:
            sys.exit(str(e))
        new = llm.trace[-1]
        print(dim(f"── after #{i + 1}: {new.get('model')}  finish={new.get('finish')}  "
                  f"{new.get('out_tokens')} tok " + "─" * 20))
        print(new.get("output") or "")
        for x in tracefile.call_flags(new):
            print(red("⚑ " + x))
    tracefile.save(llm, "replay", replayed=path, call=a.call)


_EVAL_TEMPLATE = """# Curieosity eval questions. One block per question, blank line between blocks.
#   Q:       the question, as a student would type it
#   expect:  words or phrases a correct answer MUST contain, comma-separated
#   avoid:   (optional) words that mean it's wrong
#   source:  (optional) part of the file name the answer should come from
# Lines starting with # are ignored. Write 15–25 of these from your own notes.

Q: What is the half-life of a radioactive isotope?
expect: half, nuclei, time
source: Nuclear Physics

Q: Which type of radiation is the most ionising?
expect: alpha
avoid: gamma is the most ionising
source: Nuclear Physics
"""


def _read_evals(path):
    items, cur = [], {}
    for line in open(path, encoding="utf-8").read().splitlines() + [""]:
        t = line.strip()
        if t.startswith("#"):
            continue
        if not t:
            if cur.get("q"):
                items.append(cur)
            cur = {}
            continue
        k, _, v = t.partition(":")
        k = k.strip().lower()
        if k == "q":
            cur["q"] = v.strip()
        elif k in ("expect", "avoid"):
            cur[k] = [x.strip().lower() for x in v.split(",") if x.strip()]
        elif k == "source":
            cur["source"] = v.strip().lower()
    return items


def cmd_eval(a):
    from . import tracefile
    if not os.path.exists(a.file):
        with open(a.file, "w", encoding="utf-8") as f:
            f.write(_EVAL_TEMPLATE)
        print(f"Wrote a template to {a.file} — fill it with questions from your notes, then run this again.")
        return
    items = _read_evals(a.file)
    if not items:
        sys.exit("No questions in that file (each needs a `Q:` line).")
    c = _curieosity()
    _notebook(c)
    rows = []
    for i, it in enumerate(items, 1):
        print(dim(f"[{i}/{len(items)}] ") + it["q"][:70])
        r = c.ask(it["q"])
        pl = c.last_pipeline or {}
        ans = (r.get("answer") or "").lower()
        names = [str(p.get("name") or "").lower() for p in pl.get("passages") or []]
        tutor_ans = str(pl.get("tutor_answer") or "").lower()
        row = {
            "q": it["q"],
            # Where did it go wrong? Each column is one stage, in pipeline order.
            "found": (None if not it.get("source") else any(it["source"] in n for n in names)),
            "tutor": (None if not it.get("expect") or not tutor_ans else
                      all(e in tutor_ans for e in it["expect"])),
            "shown": (all(e in ans for e in it.get("expect") or []) and
                      not any(x in ans for x in it.get("avoid") or [])),
            "missing": [e for e in it.get("expect") or [] if e not in ans],
            "flags": tracefile.pipeline_flags(pl) + [f"{x} ({cc.get('agent')})" for cc in r.get("trace") or []
                                                     for x in tracefile.call_flags(cc)],
            "trace": r.get("trace_file", ""),
        }
        rows.append(row)
        mark = green("✓") if row["shown"] else red("✗")
        print(f"   {mark} " + dim("found=" + str(row["found"]) + " tutor=" + str(row["tutor"])
                              + (f"  missing: {', '.join(row['missing'])}" if row["missing"] else "")))
        for x in row["flags"]:
            print(red("     ⚑ " + x))

    ok = sum(r["shown"] for r in rows)
    def rate(key):
        v = [r[key] for r in rows if r[key] is not None]
        return f"{sum(v)}/{len(v)}" if v else "—"
    print(bold(f"\n{ok}/{len(rows)} answers passed") + dim(
        f"   retrieval found the right file: {rate('found')}   tutor's own answer passed: {rate('tutor')}"))
    out_dir = os.path.join(config.HOME, "evals")
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, time.strftime("%Y%m%d-%H%M%S") + ".md")
    knobs = {k: v for k, v in os.environ.items() if k.startswith("CURIEOSITY_")}
    with open(out, "w", encoding="utf-8") as f:
        f.write(f"# Eval {time.strftime('%Y-%m-%d %H:%M')}  ·  {os.path.basename(a.file)}\n\n")
        f.write(f"Models: {[(p.get('name'), p.get('small'), p.get('large')) for p in c.llm.chain]}  \n")
        f.write(f"Knobs: {knobs or 'none'}\n\n")
        f.write(f"**{ok}/{len(rows)} passed** · right file found {rate('found')} · "
                f"tutor's own answer passed {rate('tutor')}\n\n")
        f.write("| # | question | found file | tutor ok | shown ok | missing | flags | trace |\n")
        f.write("|---|---|---|---|---|---|---|---|\n")
        for i, r in enumerate(rows, 1):
            f.write(f"| {i} | {r['q'][:80]} | {r['found']} | {r['tutor']} | {r['shown']} | "
                    f"{', '.join(r['missing'])} | {'; '.join(r['flags'])[:300]} | "
                    f"{os.path.basename(r['trace'])} |\n")
    print(dim(f"report: {out}"))


# ── curieosity check: read the notes for mistakes ────────────────────────────────
def _check_notes(c, about=""):
    from . import notes_check
    print(dim("\nreading your notes" + (f" on {about}" if about else "") + " for mistakes…"))
    try:
        r = notes_check.check(c, about)
    except NoModel as e:
        _model_failed(e, "the notes check")
        return
    if not r["total"]:
        print("There are no notes in this notebook yet.")
        return
    from . import records
    saved = records.notes_check(records.notebook_of(c.store, c.store.notebook_id), r, about)
    if saved:
        print(dim(f"saved: {config.GENERATED}/{os.path.basename(saved)}"))
    part = "" if r["checked"] >= r["total"] else f" ({r['checked']} of {r['total']} passages)"
    if not r.get("confirmed", True) and r.get("unconfirmed"):
        print(yellow("? ") + f"{r['unconfirmed']} possible mistake{'s' if r['unconfirmed'] != 1 else ''} found, "
              "but no second model could double-check them, so none are shown or saved. Try again in a minute.")
        return
    if r.get("unconfirmed"):
        print(dim(f"  ({r['unconfirmed']} more flagged by the first reading weren't confirmed by a second one, "
                  "so they're left out)"))
    if not r["problems"]:
        print(green("✓ ") + f"Nothing wrong found in your notes{part}, and no two files disagree.")
        print(dim("  (a model read them: it can miss things, so it's a check, not a guarantee)"))
        return
    n = len(r["problems"])
    print(pink(f"✎ {n} thing{'s' if n != 1 else ''} in your notes to look at{part}:"))
    for p in r["problems"]:
        tag = "these disagree" if p["kind"] == "disagree" else "this looks wrong"
        print("\n" + pink(f"  {tag} · ") + dim(p["where"] or ""))
        print(_wrap(f"your notes: {p['says']}", "    "))
        print(look.fg("blue", "    actually: ") + _wrap(p["right"], "    ").lstrip())
    new = [g for g in r["gaps"] if g.get("new")]
    if r["gaps"]:
        print(dim(f"\n{len(r['gaps'])} saved to your gaps" + (f" ({len(new)} new)" if len(new) != len(r["gaps"]) else "")
                  + " — `curieosity fix` to re-learn them, or fix the files themselves."))


def cmd_check(a):
    c = _curieosity()
    _notebook(c)
    _watch(c, a.quiet)
    _check_notes(c, " ".join(a.topic))


# ── curieosity look: replay every moment of the look, no model needed ────────────
_DEMO_Q = "why does a plant cell go turgid?"
_DEMO_A = ("Water enters the cell by osmosis because the cell sap is more dilute than the water outside. "
           "As it fills, the vacuole pushes the cytoplasm against the cell wall.\n"
           "The wall is strong enough to stop it bursting, so the cell becomes firm: that's turgid.")
_DEMO_FIX = _DEMO_A.replace("more dilute than", "more concentrated than")


def _demo_chat():
    import time as _t
    print(look.fg("blue", "cu > ") + _DEMO_Q)
    tv = view.TurnView()
    print()
    tv.begin()
    steps = [("router", "groq", "openai/gpt-oss-20b", 2061, 0.7), ("find", None, None, 0, 0.25),
             ("tutor", "groq", "openai/gpt-oss-120b", 5174, 0.6)]
    for agent, prov, model, tin, secs in steps:
        if agent == "find":
            tv.on_event({"kind": "step", "agent": "find", "detail": "3 passages from 1 file · keywords + meaning"})
            _t.sleep(secs)
            continue
        tv.on_event({"kind": "start", "agent": agent, "provider": prov, "model": model, "in_tokens": tin})
        _t.sleep(secs)
        if agent != "tutor":
            tv.on_event({"kind": "done", "agent": agent})
    for i in range(0, len(_DEMO_A), 3):
        tv.on_text(_DEMO_A[i:i + 3])
        _t.sleep(0.012)
    tv.on_event({"kind": "done", "agent": "tutor"})
    tv.on_event({"kind": "start", "agent": "review", "provider": "groq", "model": "openai/gpt-oss-20b",
                 "in_tokens": 1480})
    _t.sleep(0.8)
    tv.on_event({"kind": "done", "agent": "review"})
    tv.end()
    from . import pen
    _show_correction(_DEMO_A, _DEMO_FIX, "the notes say the sap is more concentrated", tv.answer_lines)
    print(look.fg("dim", "└─ ") + look.fg("blue", "osmosis.md"))
    _correction_summary(_DEMO_A, _DEMO_FIX)


def _demo_add():
    import time as _t
    av = view.AddView()
    for name, n, secs in (("osmosis.md", 9, 0.5), ("active_transport.md", 6, 0.4), ("enzymes.docx", 14, 0.8),
                          ("cell_division.pdf", 23, 1.2)):
        av.on_event({"kind": "reading", "name": name})
        done = 0
        import random as _r
        while done < n:
            done = min(n, done + _r.randint(1, 4))
            av.on_event({"kind": "progress", "name": name, "done": done, "total": n})
            _t.sleep(secs / n * _r.uniform(0.5, 2))
        av.on_event({"kind": "added", "name": name, "chunks": n, "embedded": True})
    av.summary()


def _demo_gaps():
    print(bold("2. ") + "Which way does water move in osmosis?")
    print(pink("   ✗ it's A: high water potential to low"))
    print(pink("     saved to your gaps: #1 water moves from low to high water potential"))
    print()
    for desc, status in (("osmosis moves solute, not water", yellow("check-up due")),
                         ("heavier things fall faster in a vacuum", "right once — check in 2 days"),
                         ("cations go to the anode", dim("closed — check-up in 3 weeks"))):
        print(f"  {desc:<44}  " + status)


def cmd_look(a):
    from . import opening
    what = (a.what or "all").lower()
    if look.still():
        print("Motion is off here (piped output, NO_COLOR, TERM=dumb, CI or CURIEOSITY_STILL), so there's nothing to play.")
        return
    labels = ["★ Today's plan: learn Osmosis  (30 min)", "Chat with Curieosity", "Quiz me", "Study plan", "Flashcards",
              "My gaps", "Today's mistakes, explained", "Notebook", "Settings", "Quit"]
    hint = "↑↓ move · Enter choose · 1–9 jump · q quit"
    moments = {
        "first": lambda: opening.first(setup_next=False),
        "daily": lambda: opening.daily(labels, hint, "Biology · 4 files · 3 open gaps", opening.pick_object()),
        "chat": _demo_chat, "add": _demo_add, "gaps": _demo_gaps,
    }
    order = ["first", "daily", "chat", "add", "gaps"] if what == "all" else [what]
    for name in order:
        if name not in moments:
            sys.exit("curieosity look [first | daily | chat | add | gaps | all]")
        if name in ("first", "daily") and not opening.fits():
            print(dim(f"({name}: needs a terminal at least 68 columns wide and 20 rows tall)"))
            continue
        print(dim(f"\n── {name} ──"))
        moments[name]()
        if name != order[-1]:
            time.sleep(0.6)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="curieosity", description="Curieosity, the study tutor, in your terminal.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__.split("\n", 2)[2])
    sub = ap.add_subparsers(dest="cmd")

    s = sub.add_parser("setup", help="choose local models or your own API keys")
    s.add_argument("--provider", choices=list(config.PRESETS))
    s.add_argument("--base-url")
    s.add_argument("--small")
    s.add_argument("--large")
    s.add_argument("--embed")
    s.add_argument("--vision", help="the model that reads pictures (default: the provider's own)")
    s.add_argument("--key", help="API key (better: set the provider's environment variable)")
    s.add_argument("--add", action="store_true", help="append to the chain instead of replacing it")
    s.add_argument("--web-url")
    s.add_argument("--web-key")
    s.set_defaults(fn=cmd_setup)

    sub.add_parser("update", help="update Curieosity to the latest version").set_defaults(fn=cmd_update)
    s = sub.add_parser("uninstall", help="remove Curieosity (and, if you choose, all your data)")
    s.add_argument("--everything", action="store_true", help="also delete all notebooks, notes and settings")
    s.add_argument("--yes", action="store_true", help="don't ask to confirm (with --everything)")
    s.set_defaults(fn=cmd_uninstall)

    s = sub.add_parser("doctor", help="check that everything is working")
    s.add_argument("--retry-embedder", action="store_true",
                   help="forget an earlier failed embedder download and try again")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("new", help="make a notebook (a folder in ~/Curieosity for your files)")
    s.add_argument("name", nargs="*")
    s.add_argument("--no-finder", action="store_true", help="don't open the folder in Finder")
    s.set_defaults(fn=cmd_new)

    sub.add_parser("notebooks", help="list your notebooks").set_defaults(fn=cmd_notebooks)
    s = sub.add_parser("forget", help="delete the history of a notebook whose folder is gone (asks first)")
    s.add_argument("name", nargs="*")
    s.add_argument("--yes", action="store_true", help="don't ask")
    s.set_defaults(fn=cmd_forget)

    s = sub.add_parser("open", help="switch to another notebook")
    s.add_argument("name", nargs="+")
    s.set_defaults(fn=cmd_open)

    sub.add_parser("folder", help="show the open notebook's folder").set_defaults(fn=cmd_folder)

    s = sub.add_parser("add", help="copy files or folders into the open notebook")
    s.add_argument("paths", nargs="+")
    s.set_defaults(fn=cmd_add)

    s = sub.add_parser("sources", help="what's in the open notebook")
    s.add_argument("--reread", action="store_true",
                   help="read every file again (e.g. to pick up the pictures in ones read before)")
    s.set_defaults(fn=cmd_sources)

    s = sub.add_parser("search", help="show the passages a question would use")
    s.add_argument("query")
    s.add_argument("-k", type=int, default=6)
    s.set_defaults(fn=cmd_search)

    for name, fn, h in (("ask", cmd_ask, "ask one question"), ("chat", cmd_chat, "have a conversation")):
        s = sub.add_parser(name, help=h)
        if name == "ask":
            s.add_argument("question", nargs="+")
        else:
            s.add_argument("--start", help=argparse.SUPPRESS)   # a first message (from the home screen)
            s.add_argument("--teach", action="store_true", help=argparse.SUPPRESS)  # start with a lesson
        s.add_argument("--debug", action="store_true")
        s.add_argument("--quiet", action="store_true", help="don't show the live steps")
        s.set_defaults(fn=fn)

    s = sub.add_parser("teach", help="a guided lesson: Curieosity picks each topic and teaches it")
    s.add_argument("--debug", action="store_true")
    s.add_argument("--quiet", action="store_true", help="don't show the live steps")
    s.set_defaults(fn=cmd_teach)

    s = sub.add_parser("quiz", help="a quiz from your notes")
    s.add_argument("topic", nargs="*")
    s.add_argument("-n", type=int, default=5)
    s.add_argument("--difficulty", choices=quizmod.DIFFICULTY, default="medium")
    s.add_argument("--debug", action="store_true")
    s.add_argument("--quiet", action="store_true", help="don't show the live steps")
    s.add_argument("--gaps", action="store_true", help="one question on each of your open gaps")
    s.set_defaults(fn=cmd_quiz)

    s = sub.add_parser("plan", help="your study plan: show | new | today | done <n> | drop <topic>")
    s.add_argument("what", nargs="*")
    s.add_argument("--exam", help="exam date, YYYY-MM-DD: plan to it, last day a mock (needs the diagnostic)")
    s.add_argument("--days", type=int, default=14, help="length of the plan (default 14; an exam date overrides)")
    s.add_argument("--minutes", type=int, default=60, help="minutes a day (default 60)")
    s.add_argument("--days-ahead", type=int, default=7, help="how many days of the schedule to show")
    s.add_argument("--no-notes", action="store_true", help="skip the model's one-line note per topic")
    s.add_argument("--quiet", action="store_true", help="don't show the live steps")
    s.set_defaults(fn=cmd_plan)

    s = sub.add_parser("diagnostic", help="one question per topic; builds your plan from the results")
    s.add_argument("--per-topic", type=int, default=1)
    s.add_argument("--exam", help="exam date for the plan it builds, YYYY-MM-DD")
    s.add_argument("--days", type=int, default=14)
    s.add_argument("--minutes", type=int, default=60)
    s.add_argument("--debug", action="store_true")
    s.add_argument("--quiet", action="store_true", help="don't show the live steps")
    s.set_defaults(fn=cmd_diagnostic)

    s = sub.add_parser("flashcards", help="flashcards from your notes, reviewed here, saved for Anki")
    s.add_argument("topic", nargs="*")
    s.add_argument("-n", type=int, default=10)
    s.add_argument("--no-review", action="store_true", help="just write and save them")
    s.add_argument("--quiet", action="store_true", help="don't show the live steps")
    s.set_defaults(fn=cmd_flashcards)

    s = sub.add_parser("fix", help="re-teach a gap until it lands (three styles, checked each time)")
    s.add_argument("id", nargs="?", type=int)
    s.add_argument("--quiet", action="store_true", help="don't show the live steps")
    s.set_defaults(fn=cmd_fix)

    s = sub.add_parser("review", help="today's mistakes, grouped into what's behind them, with fixes")
    s.add_argument("--days", type=int, default=1, help="look back this many days (default: today)")
    s.add_argument("--quiet", action="store_true", help="don't show the live steps")
    s.set_defaults(fn=cmd_review)

    sub.add_parser("next", help="what to do now: your plan, your strongest gap").set_defaults(fn=cmd_next)

    s = sub.add_parser("gaps", help="your misconceptions")
    s.add_argument("--all", action="store_true")
    s.add_argument("--resolve", type=int)
    s.set_defaults(fn=cmd_gaps)

    s = sub.add_parser("web", help="search the web and add pages to your notes")
    s.add_argument("query", nargs="+")
    s.add_argument("--add", type=int, default=0, help="add the top N pages to your notes")
    s.set_defaults(fn=cmd_web)

    s = sub.add_parser("trace", help="the last run step by step, with what looks wrong flagged")
    s.add_argument("which", nargs="?", default="1", help="1 = newest, 2 = the one before…, list, or folder")
    s.add_argument("--call", type=int, help="show model call K in full (exact prompt and output)")
    s.add_argument("--full", action="store_true", help="don't shorten passages and answers")
    s.set_defaults(fn=cmd_trace)

    s = sub.add_parser("replay", help="re-send one recorded model call, to the same or another model")
    s.add_argument("call", type=int, help="the call number, from `curieosity trace`")
    s.add_argument("--trace", default="1", help="which run (1 = newest)")
    s.add_argument("--model", help="send it to this model instead")
    s.add_argument("--provider", help="only this provider from your chain")
    s.add_argument("--max-tokens", type=int)
    s.add_argument("--temperature", type=float)
    s.add_argument("--times", type=int, default=1, help="send it N times to see how much it varies")
    s.set_defaults(fn=cmd_replay)

    s = sub.add_parser("eval", help="run a fixed set of questions and score each pipeline stage")
    s.add_argument("file", help="a questions file (made for you if it doesn't exist)")
    s.set_defaults(fn=cmd_eval)

    if argv is None:
        argv = sys.argv[1:]
    if not argv and sys.stdin.isatty():
        return _app()                          # `curieosity` on its own: the prompt (numbered menus in plain mode)
    s = sub.add_parser("check", help="read your notes for mistakes, and files that disagree")
    s.add_argument("topic", nargs="*", help="only the notes on this (default: the whole notebook)")
    s.add_argument("--quiet", action="store_true")
    s.set_defaults(fn=cmd_check)

    s = sub.add_parser("look")             # hidden: replays every moment of the look
    s.add_argument("what", nargs="?", default="all")
    s.set_defaults(fn=cmd_look)

    a = ap.parse_args(argv)
    if not getattr(a, "fn", None):
        ap.print_help()
        return 0
    was, _FAILED[0] = _FAILED[0], False
    try:
        rc = a.fn(a)
        if isinstance(rc, int) and rc:
            return rc
        if _FAILED[0]:
            return 1
    except KeyboardInterrupt:
        print()
        return 130
    finally:
        # Whatever ran, its model calls are kept for `curieosity trace` (turns save their own).
        # Not after uninstall: the data folder (and maybe the package itself) is gone by
        # now, so writing a trace there ended every uninstall with a traceback.
        if _LAST is not None and a.cmd not in ("trace", "uninstall"):
            from . import tracefile
            tracefile.save(_LAST.llm, a.cmd)
        if _LAST is not None and a.cmd not in ("trace", "uninstall", "look"):
            from . import records          # the gaps, as a file in the notebook, kept current
            records.gaps(_LAST.store, records.notebook_of(_LAST.store, _LAST.store.notebook_id))
        _FAILED[0] = was        # a failed /command inside chat is not the chat failing
    return 0


if __name__ == "__main__":
    sys.exit(main())
