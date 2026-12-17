"""Curieosity's study logic, without the web server — shared by the Flask app and the `curieosity` CLI.

Moved out of backend.py / critic.py (the web app imports these):
  jsonfix      repairing model JSON, stripping reasoning from replies
  quiz_items   turning draft questions into gradeable items
  grading      model-free marking; matching two descriptions of the same gap
  review       reading the reviewer's SUPPORTED / TAUGHT / CORRECTED verdict

New, for running on your own machine:
  config       ~/.curieosity/config.json: local models, your keys, or (later) cloud
  providers    calling Ollama / llama.cpp / LM Studio / Groq / Gemini / OpenAI /
               OpenRouter, in a fallback chain, with a per-call trace; and the
               local embedder (fastembed, BGE-small) for search by meaning
  store        SQLite in place of Supabase: notes, chats, quizzes, misconceptions
  ingest       reading pdf/docx/pptx/txt/md/html into passages (the browser's job
               in the web app)
  library      adding files, folders, web pages to your notes, with embeddings
  planner      a notebook's topics, your evidence per topic, the study plan, the diagnostic
  flashcards   flashcards from your notes; saved as Markdown and Anki TSV
  gaps         recording gaps (deduped by meaning), closing them carefully, the day's review
  reteach      re-teaching one gap in up to three styles, checked each time
  notebooks    a folder per notebook in ~/Curieosity, kept in step with the database;
               quizzes saved as Markdown in its generated/ folder
  retrieve     keyword (FTS5/BM25) + meaning (embeddings) search, fused; and the notes cut
               into numbered lines, so a model can pick lines by number, never rewrite them
  memory       turn-numbered chat memory: older turns recalled by meaning (embedder, no model)
  tutor        one turn: route → recall → find → pick → write → review → remember
  quiz         quizzes from your notes; wrong answers become gaps, right ones close them
  web          Firecrawl search/read, hosted with your key or self-hosted
  cli          the `curieosity` command

The prompts are not copied: they live in curieosity_core/prompts.md (read by prompts.py), and
count tokens with backend/tokens.py.
"""

import os as _os

# Curieosity was called Curie: settings made under the old names (CURIE_HOME,
# CURIE_SKIP, …) still count, unless the new name is set too.
for _k, _v in list(_os.environ.items()):
    if _k.startswith("CURIE_") and not _k.startswith("CURIEOSITY_"):
        _os.environ.setdefault("CURIEOSITY_" + _k[len("CURIE_"):], _v)
