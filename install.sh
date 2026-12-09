#!/usr/bin/env bash
# Run ON THE COMMA (over SSH), from the cloned folder:
#   cd /data && git clone https://github.com/tamcv90/vf-trip-logger.git && vf-trip-logger/install.sh
# Safe to run again (for example after a factory reset, or to change the bot token).
set -euo pipefail
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
DATA=/data/vf_trip_logger
ENV_FILE=$DATA/telegram.env
PY=/usr/local/venv/bin/python3
mkdir -p "$DATA"

echo "== Telegram bot"
if [ -f "$ENV_FILE" ] && grep -q '^TELEGRAM_TOKEN=.' "$ENV_FILE"; then
  echo "Token already in $ENV_FILE (delete that file to enter a new one)"
else
  echo "Create a bot with @BotFather in Telegram (/newbot) and paste its token here."
  read -rsp "Bot token: " TOKEN; echo
  [ -n "$TOKEN" ] || { echo "No token, stopped."; exit 1; }
  read -rp "Charging price in VND per kWh, for the monthly cost (Enter to skip): " PRICE
  ( umask 077; printf 'TELEGRAM_TOKEN=%s\n%s' "$TOKEN" "${PRICE:+CHARGE_PRICE_VND_KWH=$PRICE
}" > "$ENV_FILE" )
fi

if ! grep -q '^TELEGRAM_CHAT_ID=.' "$ENV_FILE"; then
  echo "== Now send any message (for example /start) to your bot in Telegram, then press Enter"
  read -r
  PYTHONPATH=/data/openpilot $PY "$SRC_DIR/trip_logger.py" setup
  grep -q '^TELEGRAM_CHAT_ID=.' "$ENV_FILE" || { echo "No chat id yet: message the bot and run install.sh again."; exit 1; }
fi

echo "== Test message"
PYTHONPATH=/data/openpilot $PY "$SRC_DIR/trip_logger.py" test

echo "== Start at every boot (/data/continue.sh)"
f=/data/continue.sh
LINE="$SRC_DIR/start.sh"
if ! grep -qxF "$LINE" "$f"; then
  cp "$f" "$f.bak_vf_trip_logger"
  sed -i "s|^exec ./launch_openpilot.sh|$LINE\nexec ./launch_openpilot.sh|" "$f"
  grep -qxF "$LINE" "$f" || { echo "Could not add $LINE to $f: add it by hand before 'exec ./launch_openpilot.sh'"; exit 1; }
  bash -n "$f"
fi
grep -n "start.sh\|launch_openpilot" "$f"

echo "== Starting now"
"$SRC_DIR/start.sh" 5
echo "Done. Log: tail -f $DATA/log.txt"
