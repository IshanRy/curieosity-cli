"""Where Curieosity keeps its settings and data on this machine, and how it is set up.

Three ways to run, picked once in `curieosity setup`:

  local  Models on this machine (Ollama, llama.cpp, LM Studio). No account,
         no keys, nothing leaves the computer except web search, if switched on.
  keys   Your own API keys (Groq or OpenAI). No account; keys stay on this machine.
  cloud  Curieosity's hosted models, behind a Firebase sign-in. NOT BUILT YET:
         it needs a device-login page on the website. Choosing it says so.

Everything Curieosity keeps for itself lives in ~/.curieosity (override with CURIEOSITY_HOME):
  config.json   this file's settings (mode 600 — it can hold API keys)
  curieosity.db your notes, chats, quizzes and misconceptions (SQLite)
  models/       the local embedding model, downloaded once (~67 MB)

Your notebooks are ordinary folders in ~/Curieosity (override with CURIEOSITY_NOTEBOOKS;
an existing ~/Curie, from when this was called Curie, keeps being used):
  ~/Curieosity/<notebook>/            drop your files here; Curieosity reads them itself
  ~/Curieosity/<notebook>/generated/  what Curieosity makes for you: quizzes, as Markdown

Keys can also come from the environment (GROQ_API_KEY, OPENAI_API_KEY,
FIRECRAWL_API_KEY); the environment wins,
so a key never has to be written to disk at all.
"""
from __future__ import annotations

import copy
import json
import os
import stat


def _home() -> str:
    """~/.curieosity. Curieosity used to be Curie and kept its data in ~/.curie:
    that folder is moved here the first time (nothing in it points at its own
    path), and used where it is if it can't be moved."""
    if os.environ.get("CURIEOSITY_HOME"):
        return os.path.expanduser(os.environ["CURIEOSITY_HOME"])
    new, old = os.path.expanduser("~/.curieosity"), os.path.expanduser("~/.curie")
    empty = not any(os.path.exists(os.path.join(new, f)) for f in ("config.json", "curieosity.db"))
    if os.path.isdir(old) and (not os.path.exists(new) or empty):
        try:
            if not os.path.exists(new):
                os.rename(old, new)
            else:                       # made already (install.sh notes where it came from): move in
                for f in os.listdir(old):
                    if not os.path.exists(os.path.join(new, f)):
                        os.rename(os.path.join(old, f), os.path.join(new, f))
                os.rmdir(old)
        except OSError:
            return old if not os.path.exists(os.path.join(new, "curieosity.db")) else new
    if (os.path.exists(os.path.join(new, "curie.db"))          # the database had the old name too
            and not os.path.exists(os.path.join(new, "curieosity.db"))):
        for ext in ("", "-wal", "-shm"):
            try:
                os.rename(os.path.join(new, "curie.db" + ext), os.path.join(new, "curieosity.db" + ext))
            except OSError:
                pass
    return new


def _notebooks_dir() -> str:
    """~/Curieosity. An existing ~/Curie (from when this was Curie) is NOT moved: the
    database knows each notebook by its full path, so it is kept where it is."""
    if os.environ.get("CURIEOSITY_NOTEBOOKS"):
        return os.path.expanduser(os.environ["CURIEOSITY_NOTEBOOKS"])
    new, old = os.path.expanduser("~/Curieosity"), os.path.expanduser("~/Curie")
    return old if not os.path.exists(new) and os.path.isdir(old) else new


HOME = _home()
CONFIG_PATH = os.path.join(HOME, "config.json")
DB_PATH = os.path.join(HOME, "curieosity.db")
if not os.path.exists(DB_PATH) and os.path.exists(os.path.join(HOME, "curie.db")):
    DB_PATH = os.path.join(HOME, "curie.db")      # the old name, where it couldn't be renamed
MODELS_DIR = os.path.join(HOME, "models")
NOTEBOOKS_DIR = _notebooks_dir()
GENERATED = "generated"            # the subfolder of each notebook Curieosity writes into

# The local embedder: runs on this machine through fastembed (ONNX, no PyTorch,
# native on Apple Silicon). BGE-small: 384 dimensions, ~67 MB, English.
LOCAL_EMBED_MODEL = "BAAI/bge-small-en-v1.5"

# Each preset is an OpenAI-compatible endpoint plus sensible model names for
# the two tiers the pipeline uses:
#   small  routing, reviewing, spotting misconceptions (short prompts, short output)
#   large  the tutor's reply and quiz writing (the work a student reads)
# The local defaults are deliberately the smallest models that follow the
# tutor's long prompt at all; bigger is better if the machine has the memory.
PRESETS = {
    "ollama": {
        "kind": "ollama", "base_url": "http://localhost:11434",
        "small": "qwen3:4b", "large": "gpt-oss:20b", "embed": "nomic-embed-text",
        "num_ctx": 16384,
    },
    "llamacpp": {
        "kind": "openai", "base_url": "http://localhost:8080/v1",
        "small": "local", "large": "local", "embed": "",
    },
    "mlx": {        # mlx_lm.server on Apple Silicon: OpenAI-compatible, default port 8080
        "kind": "openai", "base_url": "http://localhost:8080/v1",
        "small": "default_model", "large": "default_model", "embed": "",
    },
    "lmstudio": {
        "kind": "openai", "base_url": "http://localhost:1234/v1",
        "small": "local-model", "large": "local-model", "embed": "",
    },
    "groq": {
        "kind": "openai", "base_url": "https://api.groq.com/openai/v1", "key_env": "GROQ_API_KEY",
        "small": "openai/gpt-oss-20b", "large": "openai/gpt-oss-120b", "embed": "",
        "vision": "qwen/qwen3.8-27b",       # Groq's vision model (check: console.groq.com/docs/vision)
        # A third model for when the other two hit their limits: every Groq model has its own
        # (on the free tier, 100 requests a day and 8,000 tokens a minute each).
        "spare": ["qwen/qwen3.8-27b"],
        "tpm": 8000,        # the free tier's tokens a minute per model (headers correct it on a paid key)
    },
    "openai": {
        "kind": "openai", "base_url": "https://api.openai.com/v1", "key_env": "OPENAI_API_KEY",
        "small": "gpt-5-mini", "large": "gpt-5", "embed": "text-embedding-3-small", "vision": "gpt-5-mini",
    },
}
# Models a provider has retired -> what replaced them; saved setups are updated as they load.
RETIRED = {"qwen/qwen3.6-27b": "qwen/qwen3.8-27b"}
# Providers no longer offered: a saved setup that lists one has it taken out as it loads
# (and is told once, by the CLI). Cloud keys are Groq and OpenAI only.
DROPPED_PROVIDERS = ("gemini", "openrouter")

LOCAL_PRESETS = ("ollama", "mlx", "llamacpp", "lmstudio")

DEFAULTS = {
    "mode": "",                    # local | keys | cloud ("" = not set up yet)
    # Tried in order; a provider that is down, rate-limited or refuses the
    # request hands the call to the next one.
    "providers": [],
    "web": {
        # Firecrawl: the hosted API with your key, or your own instance
        # (self-hosted needs no key — set base_url to it, e.g. http://localhost:3002).
        # Empty = off, until `curieosity setup` switches it on.
        "base_url": "",
        "key": "",
    },
    # Teach only from the notes (True), or fill gaps from general knowledge the
    # way the web app does by default (False).
    "notes_only": False,
    "language": "",                # "" = answer in the language the student writes in
    # Who turns passages into vectors for search-by-meaning:
    #   local     fastembed on this machine (default) — free, offline after one download
    #   provider  the first provider in the chain with an `embed` model
    #   none      keyword search only
    "embedder": {"kind": "local", "model": LOCAL_EMBED_MODEL},
    "notebook": "",                # path of the notebook in use ("" = none yet)
}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load() -> dict:
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            cfg = _merge(DEFAULTS, json.load(fh))
    except FileNotFoundError:
        return copy.deepcopy(DEFAULTS)
    gone = [p.get("name") for p in cfg.get("providers") or [] if p.get("name") in DROPPED_PROVIDERS]
    if gone:
        cfg["providers"] = [p for p in cfg["providers"] if p.get("name") not in DROPPED_PROVIDERS]
        cfg["_dropped"] = gone
        if not cfg["providers"]:
            cfg["mode"] = ""                # nothing left: setup runs again
    return cfg


def save(cfg: dict) -> None:
    os.makedirs(HOME, exist_ok=True)
    cfg = {k: v for k, v in cfg.items() if not k.startswith("_")}     # load-time notes stay in memory
    tmp = CONFIG_PATH + ".tmp"
    # Owner-only BEFORE anything is written: the file can hold API keys.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)
    os.replace(tmp, CONFIG_PATH)


def provider(name: str, **over) -> dict:
    """A provider entry built from a preset, with any field overridden."""
    if name not in PRESETS:
        raise KeyError(f"unknown provider {name!r} (known: {', '.join(PRESETS)})")
    p = dict(PRESETS[name], name=name, key="")
    p.update({k: v for k, v in over.items() if v is not None})
    return p


def key_for(p: dict) -> str:
    """The provider's API key: the environment first, then the config file."""
    env = p.get("key_env")
    return (os.environ.get(env, "") if env else "") or str(p.get("key") or "")


def web_key(cfg: dict) -> str:
    return os.environ.get("FIRECRAWL_API_KEY", "") or str((cfg.get("web") or {}).get("key") or "")


def web_url(cfg: dict) -> str:
    return (os.environ.get("FIRECRAWL_API_URL", "")
            or str((cfg.get("web") or {}).get("base_url") or "")).rstrip("/")
