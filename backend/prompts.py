"""The prompts, read from prompts.md rather than embedded in the code.

WHY THIS EXISTS. Every system prompt in this app was a triple-quoted string in
the middle of a Python file — the tutor's alone is 20,000 characters sitting
inside backend.py, which is where a person editing it has to scroll past a
thousand lines of routing to find it, read it through a syntax highlighter that
thinks it is a string literal, and diff it against a version where a single
re-wrapped line moves every following one. Prompts are the part of this system
that gets edited most and read most, by the people least interested in the
Python around them.

So they live in `prompts.md`, one `## NAME` section each, and this module hands
them to the code. The markdown is the source of truth: editing a block there
changes what the model is sent, with no corresponding edit here or anywhere else.

WHAT THIS DELIBERATELY DOES NOT DO. It does not template, interpolate, or
transform. A prompt comes back as the exact characters between its fences, and
every caller that used to concatenate a language line or a time stamp onto a
constant still does exactly that. Moving the text out of the code is the whole
change; anything more would make the two versions hard to compare.

FAILING LOUDLY IS THE POINT. A missing or misspelled prompt name raises at
import, not at the moment a student asks a question — a prompt that silently
resolves to "" is a model with no instructions answering from its own knowledge,
which is the failure mode this app spends most of its effort preventing.
"""

import os
import re
import threading

# Inside the curieosity_core package so an installed copy (pip / uv tool) ships it too.
_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "curieosity_core", "prompts.md")

# A prompt is the body of a fenced block that FOLLOWS a level-2 heading. Four
# backticks, so a prompt may itself contain an ordinary ``` example without
# ending its own block. Anything outside a fence is documentation for the human
# reading the file and never reaches a model.
# `between` may not cross another heading. Without that guard the first `##` in
# the file — the table of contents — matched as a prompt name and swallowed the
# whole gap down to the first real fence, taking the tutor prompt with it: the
# contents list parsed as a prompt and _CONVERSATION_SYSTEM_PROMPT vanished.
_SECTION = re.compile(
    r"^##[ \t]+(?P<name>[A-Za-z_][A-Za-z0-9_]*)[ \t]*$"      # ## _NAME
    r"(?P<between>(?:(?!^##[ \t])(?!^````).)*)"               # the note under it
    r"^````[ \t]*$\n"                                         # opening fence
    r"(?P<body>.*?)"
    r"^````[ \t]*$",                                          # closing fence
    re.MULTILINE | re.DOTALL)

_lock = threading.Lock()
_cache: dict = {}


def _load() -> dict:
    """Parse prompts.md once. Every later call is a dict lookup."""
    global _cache
    if _cache:
        return _cache
    with _lock:
        if _cache:                        # another thread won the race
            return _cache
        try:
            with open(_PATH, "r", encoding="utf-8") as fh:
                text = fh.read()
        except OSError as e:
            raise RuntimeError(
                f"prompts.md could not be read ({e}). Every model call in this "
                "app depends on it; refusing to start with empty prompts."
            ) from e
        found = {}
        for m in _SECTION.finditer(text):
            name = m.group("name")
            if name in found:
                # Two blocks under one name is a merge artefact, and whichever
                # one lost would be invisible — the app would run on half an
                # edit nobody could see.
                raise RuntimeError(f"prompts.md defines '{name}' more than once.")
            # Strip only the blank lines the fence adds. Indentation inside the
            # prompt is significant — several of these use it for structure.
            found[name] = m.group("body").strip("\n")
        if not found:
            raise RuntimeError(
                "prompts.md parsed to zero prompts. Check that each prompt sits "
                "in a four-backtick fenced block under a '## NAME' heading."
            )
        _cache = found
    return _cache


def get(name: str) -> str:
    """The prompt called `name`, exactly as written in prompts.md."""
    table = _load()
    try:
        return table[name]
    except KeyError:
        raise KeyError(
            f"prompts.md has no '{name}'. Known prompts: "
            + ", ".join(sorted(table))
        ) from None


def names() -> list:
    """Every prompt name the file defines. For tests and tooling."""
    return sorted(_load())


def reload() -> dict:
    """Re-read prompts.md. For a dev loop; the app never needs it."""
    global _cache
    with _lock:
        _cache = {}
    return _load()
