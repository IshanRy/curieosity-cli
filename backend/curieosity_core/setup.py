"""`curieosity setup`, the interactive way: arrow keys, one question at a time, nothing to type
but an API key (or a notebook's name).

    1. which models: Groq / Gemini / OpenAI / OpenRouter / models on this computer
    2. the key, typed hidden, checked on the spot; or, for local models, what's running
       and what's downloaded, found by looking
    3. optionally a backup provider, used when the first one fails or is rate-limited
    4. optionally web search (Firecrawl)
    5. a first notebook, if there isn't one yet

Run again when set up, it shows what's there and asks what to change. Model names
come from the presets; `curieosity setup --provider … --large …` changes them by hand.
"""
from __future__ import annotations

import os
import webbrowser

import httpx

from . import config, menu, notebooks as nbmod
from .providers import LLM

# (preset, label, what it is, where to get a key)
CLOUD = [
    ("groq", "Groq", "free, very fast · tight limits (8,000 tokens a minute): add a backup", "https://console.groq.com/keys"),
    ("gemini", "Gemini (Google)", "free tier, reads pictures well", "https://aistudio.google.com/apikey"),
    ("openai", "OpenAI", "paid", "https://platform.openai.com/api-keys"),
    ("openrouter", "OpenRouter", "one key for many models, some free", "https://openrouter.ai/keys"),
]
LOCAL = ("local", "Models on this computer", "private, no key · needs Ollama or LM Studio", "")
FIRECRAWL_KEYS = "https://www.firecrawl.dev/app/api-keys"


class _UI:
    """The CLI's colours, passed in so this file doesn't import cli (which imports it)."""
    def __init__(self, cli):
        self.bold, self.dim, self.ok, self.bad, self.warn = cli.bold, cli.dim, cli.green, cli.red, cli.yellow
        self.style = {"bold": cli.bold, "dim": cli.dim, "accent": cli.green}
        self.ask = cli._ask_input


def run(cli) -> bool:
    """The whole interactive setup. True when something usable was saved."""
    ui = _UI(cli)
    cfg = config.load()
    print()
    if cfg.get("providers"):
        return _change(ui, cfg, cli)
    print(ui.bold("Let's set up Curieosity.") + ui.dim("  It takes about a minute. ↑↓ and Enter to choose.\n"))
    p = _choose(ui, cfg, exclude=())
    if not p:
        print(ui.dim("\nNothing saved. Run `curieosity setup` whenever you're ready."))
        return False
    cfg["providers"] = [p]
    _backup(ui, cfg)
    _web(ui, cfg, first=True)
    _save(ui, cfg)
    _first_notebook(ui, cli)
    return True


# ── already set up: what to change ──────────────────────────────────────────
def _change(ui, cfg, cli) -> bool:
    llm = LLM(cfg)
    print(ui.bold("Your setup"))
    for i, p in enumerate(cfg["providers"]):
        status = llm.ping(p)
        mark = ui.ok("✓") if status == "ok" else ui.bad("✗")
        role = "main  " if i == 0 else "backup"
        print(f"  {mark} {role} {_label(p['name'])}" + ui.dim(f"  {p.get('large', '')}")
              + ("" if status == "ok" else ui.dim(f"  — {status}")))
    web = (cfg.get("web") or {}).get("base_url")
    print(f"  {ui.ok('✓') if web else ui.dim('·')} web search  " + ui.dim("on" if web else "off"))
    print()
    while True:
        i = menu.pick([("Switch to a different provider", "start the models over"),
                       ("Add a backup provider", "used when the main one fails or hits its limit"),
                       ("Change an API key", ""),
                       ("Web search", "on" if (cfg.get("web") or {}).get("base_url") else "off"),
                       ("Done", "")], style=ui.style, collapse=True)
        if i in (None, 4):
            return True
        if i == 0:
            p = _choose(ui, cfg, exclude=())
            if p:
                cfg["providers"] = [p]
                _save(ui, cfg)
        elif i == 1:
            p = _choose(ui, cfg, exclude=[q["name"] for q in cfg["providers"]])
            if p:
                cfg["providers"].append(p)
                _save(ui, cfg)
        elif i == 2:
            keyed = [q for q in cfg["providers"] if q.get("key_env")]
            if not keyed:
                print(ui.dim("  None of your providers uses a key."))
                continue
            j = 0 if len(keyed) == 1 else menu.pick([_label(q["name"]) for q in keyed], style=ui.style, collapse=True)
            if j is None:
                continue
            q = keyed[j]
            pre = next(c for c in CLOUD if c[0] == q["name"])
            new = _key(ui, q["name"], pre)
            if new:
                cfg["providers"] = [new if x is q else x for x in cfg["providers"]]
                _save(ui, cfg)
        elif i == 3:
            _web(ui, cfg, first=False)
            _save(ui, cfg)
        print()


# ── choosing a provider ─────────────────────────────────────────────────────
def _label(name: str) -> str:
    for c in CLOUD:
        if c[0] == name:
            return c[1]
    return {"ollama": "Ollama", "lmstudio": "LM Studio", "llamacpp": "llama.cpp", "mlx": "MLX"}.get(name, name)


def _choose(ui, cfg, exclude) -> dict | None:
    """Pick a provider and get it working. None = gave up."""
    options = [c for c in CLOUD if c[0] not in exclude] + [LOCAL]
    while True:
        i = menu.pick([(f"{c[1]}", c[2]) for c in options], title="Which models should Curieosity use?",
                      style=ui.style, collapse=True, hint="↑↓ move · Enter choose · q cancel")
        if i is None:
            return None
        pick = options[i]
        p = _local(ui) if pick[0] == "local" else _key(ui, pick[0], pick)
        if p:
            return p
        print()


def _key(ui, name, pre) -> dict | None:
    """Get a working key for a cloud provider. None = go back."""
    env = config.PRESETS[name].get("key_env", "")
    if env and os.environ.get(env):
        p = config.provider(name)
        status = LLM({"providers": [p]}).ping(p)
        if status == "ok":
            print(ui.ok("  ✓ ") + f"Using the key in ${env}. It works.")
            return p
        print(ui.warn(f"  The key in ${env} didn't work: {status}"))
    print(f"\n  You need a {pre[1]} API key. Get one here (free to sign up):")
    print("  " + ui.bold(pre[3]))
    print(ui.dim("  Paste it below; it won't show on screen. Type o and Enter to open that page,"
                 " or just Enter to go back."))
    while True:
        key = secret("  API key: ")
        if key is None or not key:
            return None
        if key.lower() == "o":
            try:
                webbrowser.open(pre[3])
            except Exception:  # noqa: BLE001
                pass
            continue
        key = key.strip().strip("'\"").strip()
        p = config.provider(name, key=key)
        print(ui.dim("  checking…"), end="\r", flush=True)
        status = LLM({"providers": [p]}).ping(p)
        if status == "ok":
            print(ui.ok("  ✓ ") + "That key works.        ")
            return p
        print(ui.bad("  ✗ ") + status + " " * 8)
        j = menu.pick(["Try another key", "Save it anyway", "Pick a different provider"], style=ui.style, collapse=True)
        if j == 1:
            return p
        if j != 0:
            return None


def _local(ui) -> dict | None:
    """Find a local model server that is running, and a model it has. None = go back."""
    while True:
        found = _find_local()
        if found:
            break
        print("\n  No local model server is running on this computer.")
        print("  The easiest one is Ollama: " + ui.bold("https://ollama.com") + ui.dim("  (install it, open it, then:)"))
        print("    " + ui.bold("ollama pull gpt-oss:20b") + ui.dim("   — a good teaching model, about 13 GB"))
        print("    " + ui.bold("ollama pull qwen3:4b") + ui.dim("      — a small one for quick checks, about 3 GB"))
        j = menu.pick(["Check again", "Pick a different provider"], style=ui.style, collapse=True)
        if j != 0:
            return None
    if len(found) > 1:
        j = menu.pick([(_label(n), f"{len(m)} model{'s' if len(m) != 1 else ''}") for n, m in found],
                      title="Which one?", style=ui.style, collapse=True)
        if j is None:
            return None
        name, models = found[j]
    else:
        name, models = found[0]
    print(ui.ok("  ✓ ") + f"Found {_label(name)} running.")
    pre = config.PRESETS[name]
    chat = [m for m in models if "embed" not in m.lower()]
    if not chat:
        print(ui.warn("  It has no models yet.") + " Run: " + ui.bold(f"ollama pull {pre['large']}")
              + ui.dim("   then come back to setup."))
        return None
    have = set(chat) | {m.split(":")[0] for m in chat if m.endswith(":latest")}
    large = pre["large"] if pre["large"] in have else None
    small = pre["small"] if pre["small"] in have else None
    if not large:
        j = menu.pick(chat, title="Which model should teach? (the biggest one you have is best)", style=ui.style, collapse=True)
        if j is None:
            return None
        large = chat[j]
    small = small or large
    embed = pre.get("embed", "") if pre.get("embed") and pre["embed"] in (set(models) | {
        m.split(":")[0] for m in models}) else ""
    print(ui.dim(f"  teaching: {large} · quick checks: {small}"))
    return config.provider(name, small=small, large=large, embed=embed)


def _find_local() -> list:
    """[(preset, [model names])] for each local server that answers, quickly."""
    out = []
    try:
        r = httpx.get(config.PRESETS["ollama"]["base_url"] + "/api/tags", timeout=1.5)
        if r.status_code == 200:
            out.append(("ollama", [m.get("name", "") for m in r.json().get("models", [])]))
    except Exception:  # noqa: BLE001
        pass
    for name in ("lmstudio", "llamacpp"):
        try:
            r = httpx.get(config.PRESETS[name]["base_url"] + "/models", timeout=1.5)
            if r.status_code == 200:
                out.append((name, [m.get("id", "") for m in r.json().get("data", [])]))
        except Exception:  # noqa: BLE001
            pass
    return out


# ── the optional steps ──────────────────────────────────────────────────────
def _backup(ui, cfg):
    print()
    tight = cfg["providers"][0]["name"] == "groq"
    if tight:
        print(ui.dim("  Groq's free tier allows each model 100 requests a day and 8,000 tokens a minute.\n"
                     "  A question takes 3–4 requests, so across Groq's three models that's roughly 75–100\n"
                     "  questions a day, at about one a minute. A free Gemini key as a backup takes over\n"
                     "  when Groq runs out."))
    yes = ("Yes, add a backup" + (" (recommended)" if tight else ""),
           "used when the first one fails or hits its free limit")
    no = ("No, that's it", "")
    j = menu.pick([yes, no] if tight else [no, yes], title="Add a backup provider?", style=ui.style,
                  collapse=True)
    if tight:
        j = {0: 1, 1: 0}.get(j, j)
    if j == 1:
        p = _choose(ui, cfg, exclude=[q["name"] for q in cfg["providers"]])
        if p:
            cfg["providers"].append(p)


def _web(ui, cfg, first):
    cfg.setdefault("web", {})
    print()
    on = bool(cfg["web"].get("base_url"))
    items = [("Skip" if first else "Leave it " + ("on" if on else "off"), "you can add it later in setup"),
             ("Turn it on", "with a Firecrawl key (free to start)")] + ([("Turn it off", "")] if on else [])
    j = menu.pick(items, title="Web search? (for questions your notes don't cover)", style=ui.style, collapse=True)
    if j == 2:
        cfg["web"]["base_url"] = ""
        return
    if j != 1:
        return
    print("  Get a key here: " + ui.bold(FIRECRAWL_KEYS))
    if os.environ.get("FIRECRAWL_API_KEY"):
        print(ui.ok("  ✓ ") + "Using the key in $FIRECRAWL_API_KEY.")
        key = ""
    else:
        key = (secret("  Firecrawl key (Enter to skip): ") or "").strip().strip("'\"")
        if not key:
            return
    cfg["web"]["base_url"] = "https://api.firecrawl.dev"
    if key:
        cfg["web"]["key"] = key
    print(ui.ok("  ✓ ") + "Web search is on.")


def _save(ui, cfg):
    cfg["mode"] = "local" if cfg["providers"][0]["name"] in config.LOCAL_PRESETS else "keys"
    config.save(cfg)
    chain = " → ".join(_label(p["name"]) for p in cfg["providers"])
    print("\n" + ui.ok("✓ Saved.") + ui.dim(f"  {chain}"))


def _first_notebook(ui, cli):
    c = cli._curieosity(need_model=False)
    if nbmod.discover(c.store):
        return
    print("\nLast thing: a notebook is a folder for one subject's notes (PDFs, Word, slides…).")
    name = cli._ask_input("  Name your first one, e.g. Chem paper 2 (Enter to skip)", "")
    if not name:
        return
    nb = nbmod.create(c.store, name)
    nbmod.use(c.cfg, c.store, nb)
    cli._announce_new(nb)


# ── typing a key without showing it ─────────────────────────────────────────
def secret(label: str):
    """Read a line without echoing it; a dot per character, so a paste shows it arrived.
    None on Ctrl+D / Ctrl+C."""
    import sys
    if not menu.interactive():
        try:
            import getpass
            return getpass.getpass(label) if sys.stdin.isatty() else input(label)
        except (EOFError, KeyboardInterrupt):
            print()
            return None
    import termios
    import tty
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    sys.stdout.write(label)
    sys.stdout.flush()
    chars: list = []
    try:
        tty.setcbreak(fd, termios.TCSANOW)      # NOW, not FLUSH: keep what was typed ahead
        while True:
            b = os.read(fd, 1)
            if b in (b"", b"\x04", b"\x03"):
                print()
                return None
            if b in (b"\r", b"\n"):
                print()
                return "".join(chars)
            if b in (b"\x7f", b"\x08"):
                if chars:
                    chars.pop()
                    sys.stdout.write("\b \b")
            elif b == b"\x15":                        # Ctrl+U: clear it
                sys.stdout.write("\b \b" * len(chars))
                chars = []
            elif b == b"\x1b":                        # arrow keys and the like: ignore
                import select
                while select.select([fd], [], [], 0.02)[0]:
                    os.read(fd, 1)
            elif b >= b" ":
                chars.append(b.decode("utf-8", "ignore"))
                sys.stdout.write("•")
            sys.stdout.flush()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
