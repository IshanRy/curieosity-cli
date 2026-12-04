#!/usr/bin/env bash
# Install Curie, the study tutor for your terminal.
#
#   curl -fsSL https://raw.githubusercontent.com/IshanRy/curie-cli/main/install.sh | bash
#
# What it does, so you can check before piping it into bash:
#   1. installs uv (https://docs.astral.sh/uv) if you don't have it — a Python
#      package manager that also fetches a suitable Python, so it doesn't matter
#      which Python (if any) your machine has
#   2. `uv tool install`s Curie into its own isolated environment, with the local
#      embedder; if the embedder can't install on your machine, Curie installs
#      without it (keyword search only) and says so
#   3. puts `curie` on your PATH
# Your notes and settings live in ~/Curie and ~/.curie; this never touches them.
#
# Options (environment variables):
#   CURIE_REPO    where to install from   (default: https://github.com/IshanRy/curie-cli)
#   CURIE_REF     branch, tag or commit   (default: main)
#   CURIE_PYTHON  Python version for uv   (default: 3.12)
# Update: run it again.   Remove: uv tool uninstall curie-cli
set -euo pipefail

REPO="${CURIE_REPO:-https://github.com/IshanRy/curie-cli}"
REF="${CURIE_REF:-main}"
PY="${CURIE_PYTHON:-3.12}"

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
dim()  { printf '\033[2m%s\033[0m\n' "$*"; }
fail() { printf '\033[31m%s\033[0m\n' "$*" >&2; exit 1; }

case "$(uname -s)" in
  Darwin|Linux) ;;
  *) fail "This installer is for macOS and Linux. On Windows: install uv, then run: uv tool install \"curie-cli[embed] @ git+$REPO\"" ;;
esac
command -v git >/dev/null 2>&1 || fail "Curie installs from GitHub, which needs git. On a Mac: xcode-select --install"

if ! command -v uv >/dev/null 2>&1; then
  bold "Installing uv (what installs and runs Curie's Python)…"
  curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
  command -v uv >/dev/null 2>&1 || fail "uv didn't install. See https://docs.astral.sh/uv/getting-started/installation/"
fi

SRC="git+${REPO}@${REF}"
bold "Installing Curie (Python $PY, from $REPO @ $REF)…"
if uv tool install --force --python "$PY" "curie-cli[embed] @ $SRC"; then
  EMBED=1
else
  dim "That didn't work with the local embedder included (the reason is above). Trying without it…"
  uv tool install --force --python "$PY" "curie-cli @ $SRC" || fail "Curie didn't install. The error is above."
  EMBED=0
fi
uv tool update-shell >/dev/null 2>&1 || true

echo
bold "Curie is installed."
[ "$EMBED" = 1 ] || dim "Search by meaning is off. Try later: uv tool install --force \"curie-cli[embed] @ $SRC\""
if ! command -v curie >/dev/null 2>&1; then
  dim "Open a new terminal window first, so it can find the \`curie\` command."
fi
cat <<'NEXT'

Next:
  curie setup                 pick a provider and paste your API key (Groq, Gemini, OpenAI, OpenRouter, or local Ollama)
  curie new "Chem paper 2"    make a notebook: a folder in ~/Curie you drop your notes into
  curie chat                  ask about them
NEXT
