#!/usr/bin/env bash
# Run Lite locally from THIS folder only: ./.venv, ./.env, ./bot.db, ./backups, ./litebot.log
# Usage: ./start.sh            web panel only (no Telegram)
#        ./start.sh --with-bot web panel + Telegram polling (needs BOT_TOKEN in .env)
set -Eeuo pipefail
cd "$(dirname "$(readlink -f "$0")")"

if [[ ! -x .venv/bin/python ]]; then
    echo "Creating .venv (first run)..."
    python3 -m venv .venv
    .venv/bin/python -m pip install -q --disable-pip-version-check -r requirements.txt
fi
[[ -f .env ]] || { echo "Missing .env next to start.sh (copy .env.example and fill it in)." >&2; exit 1; }

# Everything the app writes stays in this directory.
export DATABASE_FILE="$PWD/bot.db"
# Status lines are printed with print(); without this they sit in a buffer when
# stdout is redirected to litebot.log and the log looks like the bot never started.
export PYTHONUNBUFFERED=1

WITH_BOT="${1:-}"
if [[ "$WITH_BOT" == "--with-bot" ]]; then
    export WEB_ONLY=0 WEB_WITH_BOT=1
    echo "Starting Lite: web panel + Telegram bot"
else
    export WEB_ONLY=1 WEB_WITH_BOT=0
    echo "Starting Lite: web panel only (run ./start.sh --with-bot to also poll Telegram)"
fi

# The venv's bin/ scripts have a shebang pointing at this path, which contains
# a space on this machine, so they are always invoked through 'python -m'.
exec .venv/bin/python bot.py
