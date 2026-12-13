"""Flashcards from your notes, the web app's way (_FLASHCARD_GEN_SYSTEM_PROMPT), reviewed in the terminal.

generate()  passages retrieved for the topic -> the large model writes cards from
            them only. Cards about the document itself ("what's on page 3?") or
            without a self-contained back are the prompt's job to refuse; empty
            or duplicate cards are dropped here.
save()      every set goes into the notebook's generated/ folder twice:
              Flashcards <date> - <topic>.md    to read
              Flashcards <date> - <topic>.tsv   to import into Anki (front<TAB>back)
Reviewing (cli.py) is: front, Enter to flip, then y (knew it) / n (didn't). Cards you
didn't know are listed at the end and come round once more.
"""
from __future__ import annotations

import os
import re
import time

import prompts

from . import config, retrieve


def generate(curieosity, topic: str = "", n: int = 10) -> dict:
    """-> {cards: [{front, back}], topic}. Raises ValueError when the notes hold nothing on it."""
    query = topic or "key ideas"
    passages = retrieve.search(curieosity.store, curieosity.llm, query, k=8)
    if not passages:
        raise ValueError("Nothing in this notebook matches that. Drop some notes into its folder.")
    if topic and not any("keywords" in p["why"] for p in passages):
        raise ValueError(f"Your notes don't mention {topic!r}. Use the word your notes use for it.")
    material = retrieve.as_material(passages)
    cards, seen = [], set()
    for _ in range(2):                                  # one top-up if too few came back usable
        want = n - len(cards)
        if want <= 0:
            break
        obj = curieosity.llm.json("flashcards", "large", [
            {"role": "system", "content": prompts.get("_FLASHCARD_GEN_SYSTEM_PROMPT")},
            {"role": "user", "content":
                f"Write {want} flashcards" + (f" on: {topic}" if topic else " on the key ideas")
                + (f"\nDo not repeat these: {'; '.join(c['front'][:60] for c in cards)}" if cards else "")
                + f'\n\nMATERIAL:\n"""\n{material[:12000]}\n"""'}],
            max_tokens=300 + 120 * want, temperature=0.5) or {}
        for c in obj.get("cards") or []:
            if not isinstance(c, dict):
                continue
            front = re.sub(r"^\s*(?:Q:|\d+[.)])\s*", "", " ".join(str(c.get("front") or "").split()))
            back = re.sub(r"^\s*A:\s*", "", " ".join(str(c.get("back") or "").split()))
            if len(front) < 5 or len(back) < 2 or front.casefold() in seen:
                continue
            seen.add(front.casefold())
            cards.append({"front": front[:300], "back": back[:500]})
    if not cards:
        raise ValueError("The model didn't write any usable cards — try again in a minute.")
    return {"cards": cards[:n], "topic": topic or "key ideas", "passages": passages}


def save(nb, deck: dict, known: dict = None) -> str:
    """Write the set as Markdown and as an Anki-importable TSV. -> the .md path."""
    stamp = time.strftime("%Y-%m-%d %H%M")
    slug = re.sub(r'[/\\:*?"<>|]', " ", deck["topic"]).strip()[:40] or "cards"
    base = os.path.join(nb["path"], config.GENERATED, f"Flashcards {stamp} - {slug}")
    os.makedirs(os.path.dirname(base), exist_ok=True)
    known = known or {}
    md = [f"# Flashcards: {deck['topic']}", "", time.strftime("%d %b %Y, %H:%M")
          + (f" · knew {sum(1 for v in known.values() if v)}/{len(known)}" if known else ""), ""]
    for i, c in enumerate(deck["cards"]):
        mark = {True: "  ✓", False: "  ✗"}.get(known.get(i), "")
        md += [f"**{c['front']}**{mark}", "", c["back"], ""]
    with open(base + ".md", "w", encoding="utf-8") as fh:
        fh.write("\n".join(md))
    with open(base + ".tsv", "w", encoding="utf-8") as fh:
        for c in deck["cards"]:
            fh.write(c["front"].replace("\t", " ") + "\t" + c["back"].replace("\t", " ") + "\n")
    return base + ".md"
