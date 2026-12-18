# Curieosity CLI

Curieosity, the study tutor, in your terminal. It reads your notes, answers from them (and says when they don't cover something), checks its own answers, remembers what you get wrong, and plans your revision around it. Your notes, your API keys, everything stored on your machine. No account.

## Install

```bash
curl -fsSL https://raw.githubusercontent.com/IshanRy/curie-cli/main/install.sh | bash
```

That installs [uv](https://docs.astral.sh/uv) if you don't have it, which brings its own Python, so it doesn't matter what's on your machine. Then it installs Curieosity, with the local embedder, as a `curieosity` command (or `cu2`, for short). Read [`install.sh`](install.sh) first if you like; it's short. Run it again to update. `uv tool uninstall curieosity-cli` removes it (your notes in `~/Curieosity` stay).

While the repository is private, that `curl` line answers 404 (GitHub only serves raw files of a
public repo without a login). Install from a clone instead, which uses your own git login:

```bash
git clone https://github.com/IshanRy/curie-cli ~/curieosity-src && bash ~/curieosity-src/install.sh
```

After that, `curieosity update` gets the latest version and `curieosity uninstall` removes it: it
asks whether to keep your notes and settings or delete everything (notebooks and the files in them,
chats, quizzes, gaps, settings and API keys).

Already have uv or pipx?

```bash
uv tool install --python 3.12 "curieosity-cli[embed] @ git+https://github.com/IshanRy/curie-cli"
pipx install "curieosity-cli[embed] @ git+https://github.com/IshanRy/curie-cli"
```

Working on the code:

```bash
git clone https://github.com/IshanRy/curie-cli && cd curie-cli
uv tool install --editable --python 3.12 ".[embed]"   # `curieosity` now runs your working copy
# or without uv:  python3 -m venv .venv && source .venv/bin/activate && pip install -e ".[embed]"
```

Then:

```bash
curieosity setup     # pick a provider with the arrow keys, paste your key (checked on the spot),
                     # and name your first notebook; a folder opens for you to drop notes into
curieosity           # the home screen; or `curieosity chat` to go straight to asking
```

Run `curieosity setup` again any time to switch provider, add a backup, change a key or turn on
web search. For scripts: `curieosity setup --provider groq --key …` (or set `GROQ_API_KEY`) skips
the questions.

## It teaches on its own

Open `curieosity` and it asks one thing: **Start teaching?** Say yes and it works out the topics
your notes teach and starts on the first one. No typing. After every explanation the app asks with
buttons (arrow keys and Enter, or a number):

- **Did that land?** ✗ Not really → **Would you like another explanation?** Yes re-teaches the same
  idea a different way (new angle, analogy, worked example); no lets you move on, ask your own
  question, or stop.
- ✓ Yes → **Test your understanding, or move on?** A question is marked on the spot (a wrong answer
  becomes a gap, and you can have it explained again); "next topic" starts the next lesson.

A progress bar shows where you are in the notebook, and a summary card closes the lesson. Next time
it picks up at the first topic that hasn't landed yet. `/teach` (or `curieosity teach`) starts a
lesson any time, and the same "Did that land?" buttons come up after any explanation in chat.

## The easy way: just type `curieosity`

`curieosity` on its own opens a home screen you drive with the arrow keys (or 1–9 to jump,
q to go back). First time, it walks you through setup. After that it shows your
notebook, open gaps and what's left of today's plan, and a ★ suggestion at the top:
the one thing worth doing now (add notes, today's plan block, your strongest gap, the
diagnostic). Every menu item runs the same command you could type, so nothing is
hidden behind it.

- **Quiz answers**: press A–D, or arrow and Enter. q stops and saves.
- **Study plan**: pick a block of today's plan to start it (a lesson in chat, a quiz,
  flashcards), then tick it off.
- **Gaps**: pick one to re-learn it or close it.
- **In chat**: just type, including "quiz me on bonding" or "make flashcards". Type `/` and
  every command opens under the prompt; keep typing to narrow it down (fuzzy: `/fc` finds
  `/flashcards`, `/mist` finds the ones about mistakes). ↑↓ choose, Tab fills it in, Enter
  runs it, Esc hides the list. `/add`, `/open`, `/create`, `/doctor` and `/setup` work from
  chat too, so you rarely need to leave it. `/exit` goes back home.

`CURIEOSITY_PLAIN=1` swaps the arrow menus for numbered lists (for screen readers or odd terminals).

## The look

- **First run, once ever:** a supernova becomes a planet, the camera dives to the ground, a seed is
  planted and the sapling walks over to where the Cu²⁺ tile builds itself. Any key skips it.
- **First `curieosity` of each day:** the tile decays in over a cloud chamber, a cherry tree grows and
  blossoms, a pixel hits it, and the tree collapses into the menu. Leftover particles build today's
  8-bit object under the tile (flask, bulb, Saturn, book, apple). Keys work from the first frame.
- **Answers stream in** as they're written, in a blue gutter. While Curieosity works, one line shows its
  real steps (route ── find ── write ── check ── remember) and the model and tokens of the current one.
- **The red pen:** when the reviewer finds a problem and the tutor fixes it, a pen crosses out the
  wrong words and writes the fix in pink. The crossings-out stay in scrollback.
- **Colours:** blue is Curieosity, pink is you (gaps, wrong answers, fixes), red is only for real failures.
  Light or dark is detected from the terminal; `CURIEOSITY_THEME=light|dark` overrides it.
- **No motion:** `CURIEOSITY_STILL=1` keeps the colour and drops the motion. Piped output, `NO_COLOR`,
  `TERM=dumb` and `CI` get plain text.
- `curieosity look [first|daily|chat|add|gaps]` replays any of it without a model.

## Notebooks

Like sessions in the web app. Each notebook is a folder in `~/Curieosity` (or `$CURIEOSITY_NOTEBOOKS`):

```
~/Curieosity/Chem paper 2/             your files: drop them in with Finder, or `curieosity add <file>`
~/Curieosity/Chem paper 2/generated/   everything Curieosity makes or says, as Markdown:
    Chats/                  every conversation (chat and ask), updated after each message
    Explanations/           every `fix` session: each explanation, the check, your answer
    Gaps.md                 your gaps and where each is on the check-up ladder, kept current
    Quiz <date> - <topic>.md, Flashcards <date> - <topic>.md (+ .tsv for Anki)
    Study plan.md, Review <date>.md, Notes check <date>.md
```

They're copies to read, search, print or share; the app keeps its own records, so deleting one changes nothing. `/folder` shows where they are, and Curieosity never reads `generated/` back in as notes.

Curieosity reads the open notebook's folder before every command, and before every message in `chat`, so you can add, change or delete files whenever you like and it keeps up. Unchanged files are skipped, and a file it has already read in another notebook is linked instead of being read again. Searching, chatting and quizzes only use the open notebook's files. Your gaps are shared by all notebooks, because they're about you.

With no notebook yet, the first command that needs one makes one for you, named after today's date. Folders you make by hand inside `~/Curieosity` count as notebooks too.

Rename or move a notebook's folder and its chats, quizzes and plan go with it (each folder carries a small hidden `.curieosity-notebook` file that says which notebook it is; older folders are recognised by their files). If a folder is simply gone, nothing is deleted: Curieosity says so once and keeps the history in case the folder comes back. `curieosity forget "name"` deletes it for good, after asking: its passages, chats, quizzes and plan are removed from `~/.curieosity/curieosity.db` (and the file is compacted, so the text doesn't linger in it). Your gaps stay, since they're about you.

## Pictures: scans, photos, diagrams

Notes aren't only text, so Curieosity reads the pictures in them too:

- **Scanned pages and photos of notes** (a PDF page with no text layer, or a .png/.jpg/.webp
  dropped in the folder): Apple's own text recognition reads them, on your Mac, offline (`ocrmac`).
  Off a Mac, or if that finds little text, the vision model reads them instead.
- **Diagrams, graphs and figures** (pictures in PDFs, Word and PowerPoint files, and pages drawn
  with lots of lines, like circuit diagrams made in the PDF): a vision model from your provider chain
  describes each one, and the description becomes a passage tagged with its page ("p.3 figure"), so
  search, the tutor and quizzes can use it.

The vision model is your provider's own: Groq's (`qwen/qwen3.6-27b`) or Gemini's. Change it with
`curieosity setup --provider groq --vision <model>`. Logos, headers and anything repeated on several pages
are skipped, as are pictures too small to be a diagram. Each picture is described once, ever (cached by
its bytes), and if a rate limit gets in the way the text goes in now and the pictures are read on a
later run. `curieosity doctor` shows what's on. Set `"read_images": false` in `~/.curieosity/config.json` to
turn it off. The figures go to your provider like everything else you ask; the OCR doesn't leave the Mac.

## Studying: plans, the diagnostic, flashcards, gaps

These are the web app's study features, working on the open notebook.

**Study plan.** `curieosity plan` reads what the notebook's notes teach (one small-model call, cached until the files change), weighs each topic by how you've done on it in quizzes, and lays out a schedule. Weak topics get more time, come first, and come back for review. With no quiz history yet every topic gets an equal share. The scheduling itself is plain arithmetic in `backend/study_plan.py`, the same planner the web app uses. One optional small-model call adds a one-line "do this" note per topic and an opening lesson.

```bash
curieosity plan                          # show it (builds one the first time)
curieosity plan new --days 21 --minutes 45
curieosity plan new --exam 2027-05-20    # squeeze it into the days left; last day is a mock (needs the diagnostic)
curieosity plan today                    # what's on today, plus anything overdue, and the command for each
curieosity plan done 1                   # tick a block off (or: done all)
curieosity plan drop "Active transport"  # take a topic out for good
```

It's saved in the notebook as `generated/Study plan.md`, with ticks for what's done.

**Diagnostic.** `curieosity diagnostic` asks one question on each topic the notes teach, then rebuilds the plan around the results. An exam plan needs this first, as on the web app.

**Flashcards.** `curieosity flashcards [topic] [-n 10]` writes cards from your notes and runs through them: Enter flips, `y`/`n` for whether you knew it, and the ones you didn't come round once more. They're saved as Markdown and as a `.tsv` you can import into Anki.

**Gaps.** A wrong quiz answer is no longer filed as "Picked X for: …". The small model names the belief behind it and how it led you there. A gap is stored as the general wrong idea, not the example it came up in, and matched against every gap on file by meaning and by wording; close calls go to the small model ("is this the same wrong principle?"). So "the car needs a forward force" and "the spaceship will stop" are one gap counted twice. Only a near-identical one is merged without asking, and sharing a topic is never enough on its own. A gap you'd closed that comes back is re-opened. A right quiz answer only counts toward a gap once the small model confirms the answer actually disproves it.

**Check-ups.** Each right answer books the gap's next check: 2 days, then 7, 21 and 60. Right on two different days closes it; passing the 60-day check-up retires it, and it's never asked about again unless you make the mistake again by yourself. Wrong at any point starts it over. An early right answer on a closed gap doesn't move it on: only a due check-up does. At most 3 check-ups are offered a day, only in `/next`, the home screen and `curieosity quiz --gaps` (never in the middle of a chat), and skipping one just leaves it due. `curieosity gaps` shows where each one is.

**Your notes can be wrong.** They're where misconceptions live, so Curieosity doesn't treat them as gospel. When an answer touches a wrong passage, the reviewer says so ("your notes may be wrong here") and files it as a gap; the answer isn't bent to match the notes. `curieosity check [topic]` (or asking "do my notes disagree?" in chat) reads the notebook on purpose for wrong facts and files that contradict each other.

**Quizzing your gaps.** `curieosity quiz --gaps` (or "quiz me on what I get wrong") writes one question per open gap, strongest first, with the correction on record as the right answer, even where a passage disagrees. Getting it right counts toward closing that gap; wrong counts it again. Ordinary quizzes see the questions already asked in the notebook and draw a different mix of passages each time, so they don't repeat themselves.

**Maths.** A terminal can't typeset, so any LaTeX in an answer is turned into the characters you'd write by hand: `\[ a = \frac{15\ \text{N}}{10\ \text{kg}} = 1.5\ \text{m/s}^2 \]` shows as `a = (15 N)/(10 kg) = 1.5 m/s²`. That covers fractions (½, (a+b)/c), powers and indices (x², H₂O, 10⁻¹⁹), roots (√, ∛), Greek, operators (× ≤ → ⇌), vectors and hats (F⃗, x̂), `\text{units}`, `\mathbb{R}`, aligned equations (one per line) and `\ce{2H2 + O2 -> 2H2O}`. It works on streamed answers too (a formula appears once it has all arrived), and in quizzes, flashcards and the saved Markdown copies. Code, money ("$5 and $10") and file names are left alone. The `.tsv` flashcard file keeps the LaTeX, since Anki renders it itself.

**Seeing how an answer was made.** `/trace` (or `curieosity trace`) opens a full-screen viewer, so nothing is dumped into your chat: one line per step of the last turn (route, find, write, check, revise, remember) with its model, tokens, time and a one-line summary, and ⚑ on anything that looks off. Enter opens a step: what it decided, the passages it found, the exact prompt it was sent (system prompt, the chat history, your message) and its raw output, each readable in a scrollable pager. `[` and `]` step through older and newer turns. `q` closes it from anywhere; Esc goes back one level (and closes it from the first screen). `/history` lists your past conversations: Enter reads one, `c` carries on with it. (`curieosity trace --call N` and `--full` still print the plain text report.)

**Re-teaching.** `curieosity fix [id]` takes a gap (your strongest, if you don't say) and teaches it in one style: the full mechanism, an analogy, or the simplest version. The explanation goes through the same reviewer as a chat answer first, and is rewritten if it gets anything wrong. Then it checks you with a question on what it just explained, which a second model must answer the same way from your notes before it counts: an answer key that only agrees with a mistaken explanation can't close a gap. Get it wrong and it switches style, never repeating one that failed. After three it stops and asks where it's losing you. Set `"explain_style": "analogy" | "technical" | "simple"` in `~/.curieosity/config.json` to choose where it starts.

**Review and next.** `curieosity review` groups today's mistakes into the few things behind them, with a fix for each, saved as `generated/Review <date>.md` (`--days 7` for the week). `curieosity next` says what to do now: today's plan block, your strongest gap, or the diagnostic.

All of these also work inside `chat` as `/plan`, `/diagnostic`, `/flashcards`, `/fix`, `/review` and `/next`, with the same options.

## Search by meaning: the local embedder

Curieosity turns each passage into a vector on your machine with [fastembed](https://github.com/qdrant/fastembed) running BGE-small (`BAAI/bge-small-en-v1.5`, about 67 MB, downloaded once into `~/.curieosity/models`). It uses ONNX, so no PyTorch and no Ollama, and runs natively on Apple Silicon. Nothing about your notes leaves the computer for this.

Without fastembed installed, Curieosity uses your provider's embeddings if it has them, or keyword search alone. To choose explicitly, set `"embedder": {"kind": "local" | "provider" | "none"}` in `~/.curieosity/config.json`. Passages embedded before you switch are re-embedded the next time their notebook is opened.

## Your own keys

```bash
export GROQ_API_KEY=...        # or GEMINI_API_KEY, OPENAI_API_KEY, OPENROUTER_API_KEY
curieosity setup --provider groq
curieosity setup --provider gemini --add   # a second provider, tried if the first fails
```

Keys set in the environment are never written to disk. A key typed into `setup` is stored in `~/.curieosity/config.json`, which only your user can read.

## Local models instead (Ollama)

```bash
ollama pull gpt-oss:20b        # the tutor and quizzes (~14 GB; needs ~16 GB of RAM or VRAM)
ollama pull qwen3:4b           # routing and checking
curieosity setup          # choose 1, then ollama
curieosity doctor         # checks every model is pulled, and the context window
```

The tutor's instructions alone are about 5,000 tokens, and small models follow long instructions badly, so expect noticeably worse replies than from a provider's large model.

## Web search (optional)

Firecrawl, in one of two ways:

- **Hosted:** your own `FIRECRAWL_API_KEY`, with the address `https://api.firecrawl.dev`.
- **Self-hosted:** run your own instance (`docker compose up` from the Firecrawl repo) and give `setup` its address, such as `http://localhost:3002`. No key is needed.

Pages you add from the web are saved into the open notebook as Markdown files, like anything else in it.

## Commands

| Command | What it does |
|---|---|
| `setup` | Pick your own keys or local models |
| `doctor` | Check models, notebook, embedder, web, and prompt size against the context window |
| `new "name"` | Make a notebook and open its folder (`--no-finder` to skip that) |
| `notebooks` | List notebooks; `›` marks the open one |
| `open "name"` | Switch notebook (the start of its name is enough) |
| `folder` | Show the open notebook's folder in Finder |
| `add <files/folders>` | Copy files into the open notebook |
| `sources` | What's in the open notebook, and what Curieosity couldn't read |
| `search "q"` | See which passages a question would use |
| `ask "q"` | One question, one checked answer |
| `chat` | A conversation. Inside it: `/quiz [topic]`, `/gaps`, `/web q`, `/sources`, `/new`, `/debug`, `/exit` |
| `quiz [topic] [-n 5]` | A multiple-choice quiz, saved to `generated/` when you finish or stop |
| `plan [show\|new\|today\|done n\|drop topic]` | The notebook's study plan (`--exam`, `--days`, `--minutes`) |
| `diagnostic` | One question per topic, then the plan is rebuilt around the results |
| `flashcards [topic] [-n 10]` | Flashcards, reviewed here, saved as `.md` and Anki `.tsv` |
| `fix [id]` | Re-teach a gap: explain, check, switch style if it didn't land |
| `review [--days N]` | Today's mistakes grouped into what's behind them, with fixes |
| `next` | What to do now |
| `gaps [--all] [--resolve ID]` | Your misconceptions, with how strongly each still has you |
| `web "q" [--add N]` | Search the web; `--add N` saves the top N pages into the notebook |

## Seeing what's happening

While a message is answered you see one line saying what's happening ("⠹ reading your notes… 3s"), and a plain note if it has to wait for a free tier's per-minute limit. Turn on **`/steps`** (it stays on until you turn it off; `CURIEOSITY_STEPS=1` does the same for one run) to see every step instead, one line each, as they happen:

```
  ✓ route     groq · openai/gpt-oss-20b    2,061 → 38 tok   0.8s   7,100/8,000 tok/min left
  ✓ find      3 passages from 2 files · keywords + meaning   40ms
  ⏳ write     groq · openai/gpt-oss-120b   rate limit: waiting 12s — tokens per minute (7,900 of 8,000 used, this needs 5,100)
  ✓ check     groq · openai/gpt-oss-20b    864 → 20 tok   0.4s   2,100/8,000 tok/min left
  3 model calls · 8,143 tokens in · 60 out · 14.2s
```

**route** decides what kind of message it is, **recall** brings back older turns of the chat if needed (no model, see below), **find** searches the notebook (no model), **pick** chooses which lines of what was found the message needs, **write** is the tutor's answer, **check** is the reviewer, **remember** looks for a misconception (only when you state something).

**pick.** The passages that were found are cut into numbered lines (sentences, or lines of a list), and the small model answers with line numbers only. The code copies those lines word for word into the tutor's prompt, with `…` where lines were left out, so the model can choose your notes but never rewrite them. The reviewer still checks the answer against the whole passages. If the pick comes back empty or unreadable, the tutor gets the passages whole, as before. Short notes (under ~2,500 characters) skip it, since there's nothing to save. `CURIEOSITY_SKIP=pick` turns it off.

**recall.** Every message is numbered in its conversation (turn 1, 2, 3…). The tutor always gets the last 5 word for word. When there are older turns, they're embedded (once each, with the same local embedder as your notes) and compared with your message plus the subject the router worked out. An older turn comes back only if it's close to the message *and* closer than anything in the last 5, so "why?" after an answer recalls nothing, while "go back to the osmosis thing" twenty messages later does. Up to 2 exchanges come back, each a question with its answer, labelled with their turn numbers. No chat model is called for this. Without an embedder there's no recall, only the last 5. `CURIEOSITY_SKIP=recall` turns it off. `tok/min left` is your provider's own count of your per-minute allowance, when it reports one (Groq and OpenAI do).

Rate limits: a wait of up to a minute is sat out with a countdown and the call retried. A daily limit, or a prompt bigger than the model's whole per-minute allowance, fails at once with that reason, because waiting can't fix it.

`--quiet` hides even the status line. `--debug` adds the full trace afterwards. With `/steps` on you also get ⚑ notes when something in a turn looked off (`/trace` explains them).

**Free tiers.** Groq's free tier allows each model 100 requests a day and 8,000 tokens a minute; a question takes 3–4 requests and about 8,000 tokens. When one model runs out, Curieosity moves to the provider's other models (Groq has three) before giving up, and a backup provider (`/setup` → Add a backup provider; a free Gemini key works) takes over after that.

Curieosity's own data is in `~/.curieosity/` (or `$CURIEOSITY_HOME`). The code is in `backend/curieosity_core/`; see its `__init__.py` for the map.

## Tests

```bash
python backend/test_curieosity_core.py
```

Runs everything against a fake model on your machine: no key, no network, never touches your real `~/Curieosity` or `~/.curieosity`. It checks the plumbing (that every command works and stores what it should). It can't tell you whether a prompt got *better*: for that, try the same few questions before and after the change.
