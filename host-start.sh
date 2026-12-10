#!/usr/bin/env bash
# Lite Bot watchdog for hosts WITHOUT systemd (cPanel / shared hosting).
#
# cPanel -> Cron Jobs, add this line (runs once a minute):
#   * * * * * cd /home/USER/litebot && ./host-start.sh >> watchdog.log 2>&1
#
# If the panel stops answering, the bot is started again: in a `screen`
# session when the host has screen, otherwise with nohup.
set -u
cd "$(dirname "$(readlink -f "$0")")" || exit 1

# the port the panel answers on: .env wins, 8090 is the default
WEB_PORT="${WEB_PORT:-}"
if [[ -z "$WEB_PORT" && -f .env ]]; then
    WEB_PORT="$(grep -m1 '^WEB_PORT=' .env | cut -d= -f2- | tr -d ' \"')" || WEB_PORT=""
fi
WEB_PORT="${WEB_PORT:-8090}"

# bot up and answering? nothing to do
if curl -sf -m 5 -o /dev/null "http://127.0.0.1:${WEB_PORT}/admin"; then
    exit 0
fi

# one start at a time, even if cron fires while the previous start is mid-flight
exec 9>>.watchdog.lock
if command -v flock >/dev/null 2>&1; then
    flock -n 9 || exit 0
fi

if [[ ! -f .env ]]; then
    echo "$(date '+%F %T') no .env next to host-start.sh; fill it first (cp .env.example .env)" >&2
    exit 1
fi

echo "$(date '+%F %T') panel not answering on 127.0.0.1:${WEB_PORT}; starting the bot"
if command -v screen >/dev/null 2>&1; then
    screen -dmS litebot ./start.sh --with-bot
else
    setsid nohup ./start.sh --with-bot >> litebot.log 2>&1 < /dev/null &
fi
