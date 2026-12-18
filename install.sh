#!/usr/bin/env bash
# Install Curieosity, the study tutor for your terminal.
#
#   curl -fsSL https://raw.githubusercontent.com/IshanRy/curie-cli/main/install.sh | bash
#
# or, from a clone (the way while the repository is private; it uses your own git login):
#
#   git clone https://github.com/IshanRy/curie-cli ~/curieosity-src && bash ~/curieosity-src/install.sh
#
# Run from a clone, it installs that clone's branch (pulling first). Afterwards
# `curieosity update` does this again, and `curieosity uninstall` removes it.
#
# What it does, so you can check before piping it into bash:
#   1. installs uv (https://docs.astral.sh/uv) if you don't have it — a Python
#      package manager that also fetches a suitable Python, so it doesn't matter
#      which Python (if any) your machine has
#   2. `uv tool install`s Curieosity into its own isolated environment, with the local
#      embedder; if the embedder can't install on your machine, Curieosity installs
#      without it (keyword search only) and says so
#   3. puts `curieosity` on your PATH
# Your notes and settings live in ~/Curieosity and ~/.curieosity; this never touches them.
#
# Options (environment variables):
#   CURIEOSITY_REPO    where to install from   (default: https://github.com/IshanRy/curie-cli)
#   CURIEOSITY_REF     branch, tag or commit   (default: main)
#   CURIEOSITY_PYTHON  Python version for uv   (default: 3.12)
# Update: curieosity update (or run this again).   Remove: curieosity uninstall
set -euo pipefail

# Run from a clone (not piped from curl)? Then install that clone, at its own branch.
HERE=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  d="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  [ -f "$d/pyproject.toml" ] && [ -d "$d/.git" ] && HERE="$d"
fi
if [ -n "$HERE" ] && [ -z "${CURIEOSITY_REPO:-}" ]; then
  # up to date first (fine if offline; a tag or detached checkout stays exactly where it is)
  git -C "$HERE" symbolic-ref -q HEAD >/dev/null && { git -C "$HERE" pull --ff-only -q 2>/dev/null || true; }
  REPO="file://$HERE"
  # A branch by name; a tag or detached checkout has none ("HEAD"), so its exact commit.
  BRANCH="$(git -C "$HERE" rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
  if [ -z "$BRANCH" ] || [ "$BRANCH" = "HEAD" ]; then BRANCH="$(git -C "$HERE" rev-parse HEAD)"; fi
  REF="${CURIEOSITY_REF:-$BRANCH}"
else
  REPO="${CURIEOSITY_REPO:-https://github.com/IshanRy/curie-cli}"
  REF="${CURIEOSITY_REF:-main}"
fi
PY="${CURIEOSITY_PYTHON:-3.12}"

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
dim()  { printf '\033[2m%s\033[0m\n' "$*"; }
fail() { printf '\033[31m%s\033[0m\n' "$*" >&2; exit 1; }

case "$(uname -s)" in
  Darwin|Linux) ;;
  *) fail "This installer is for macOS and Linux. On Windows: install uv, then run: uv tool install \"curieosity-cli[embed] @ git+$REPO\"" ;;
esac
command -v git >/dev/null 2>&1 || fail "Curieosity installs from GitHub, which needs git. On a Mac: xcode-select --install"

if ! command -v uv >/dev/null 2>&1; then
  bold "Installing uv (what installs and runs Curieosity's Python)…"
  curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
  command -v uv >/dev/null 2>&1 || fail "uv didn't install. See https://docs.astral.sh/uv/getting-started/installation/"
fi

SRC="git+${REPO}@${REF}"
bold "Installing Curieosity (Python $PY, from $REPO @ $REF)…"
if uv tool install --force --python "$PY" "curieosity-cli[embed] @ $SRC"; then
  EMBED=1
else
  dim "That didn't work with the local embedder included (the reason is above). Trying without it…"
  uv tool install --force --python "$PY" "curieosity-cli @ $SRC" || fail "Curieosity didn't install. The error is above."
  EMBED=0
fi
uv tool update-shell >/dev/null 2>&1 || true
# It used to be called Curie (the `curie` command, package curie-cli): take the old one away.
# Your notes and settings are not touched; Curieosity picks them up from ~/Curie and ~/.curie.
uv tool uninstall curie-cli >/dev/null 2>&1 || true
# Remember where this came from, for `curieosity update`.
STATE="${CURIEOSITY_HOME:-$HOME/.curieosity}"
mkdir -p "$STATE" && printf '%s\n%s\n%s\n' "${HERE:-}" "$REPO" "$REF" > "$STATE/install-source"

echo
bold "Curieosity is installed."
[ "$EMBED" = 1 ] || dim "Search by meaning is off. Try later: uv tool install --force \"curieosity-cli[embed] @ $SRC\""
if ! command -v curieosity >/dev/null 2>&1; then
  dim "Open a new terminal window first, so it can find the \`curieosity\` (or \`cu2\`) command."
fi
cat <<'NEXT'

Next:
  curieosity setup                pick a provider and paste your API key (Groq, Gemini, OpenAI, OpenRouter, or local Ollama)
  curieosity new "Chem paper 2"   make a notebook: a folder in ~/Curieosity you drop your notes into
  curieosity chat                 ask about them
NEXT
