#!/usr/bin/env bash
# One-command launcher: creates a venv, installs deps, starts the UI.
set -euo pipefail

cd "$(dirname "$0")"

PYTHON="${PYTHON:-python3}"
VENV=".venv"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8000}"

if [ ! -d "$VENV" ]; then
  echo "==> Creating virtualenv in $VENV"
  "$PYTHON" -m venv "$VENV"
fi

# shellcheck disable=SC1091
source "$VENV/bin/activate"

echo "==> Installing dependencies"
pip install --quiet --upgrade pip
pip install --quiet -r requirements.txt

if [ ! -f .env ] && [ -z "${GITHUB_TOKEN:-}" ]; then
  echo
  echo "!! No .env file and no GITHUB_TOKEN in the environment."
  echo "   cp .env.example .env  and fill in GITHUB_TOKEN, or paste a token in the UI."
  echo
fi

echo "==> Starting on http://$HOST:$PORT"
exec uvicorn app.main:app --host "$HOST" --port "$PORT" "$@"
