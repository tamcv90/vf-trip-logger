#!/usr/bin/env bash
# Started at every boot from /data/continue.sh, before openpilot. Runs the trip logger at low priority
# and, once the network is up, pulls the latest version of this repo (used from the next boot on).
# Code: this folder (a git clone). Data: /data/vf_trip_logger (telegram.env, trips.csv, state.json, log.txt).
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
HOME_DIR=/data/vf_trip_logger
mkdir -p "$HOME_DIR"
[ "$(stat -c %s "$HOME_DIR/log.txt" 2>/dev/null || echo 0)" -gt 1000000 ] && mv "$HOME_DIR/log.txt" "$HOME_DIR/log.old"
# anchored: only the logger itself, not a shell whose command line mentions it
pkill -f "^/usr/local/venv/bin/python3 /data/[a-zA-Z_/-]*trip_logger.py loop" 2>/dev/null
pkill -f "^bash -c sleep [0-9]*; exec /usr/local/venv/bin/python3 /data/[a-zA-Z_/-]*trip_logger.py loop" 2>/dev/null
# Runs before launch_openpilot.sh, which may swap /data/openpilot for a downloaded
# update. Wait for that, and keep the cwd outside /data/openpilot.
cd "$HOME_DIR" || exit 0
DELAY="${1:-60}"
PYTHONPATH=/data/openpilot nohup nice -n 19 bash -c \
  "sleep $DELAY; exec /usr/local/venv/bin/python3 $SRC_DIR/trip_logger.py loop" \
  >> "$HOME_DIR/log.txt" 2>&1 &

# self-update in the background: never holds up the boot, never restarts a drive in progress.
# Only when this folder is its own clone: vendored inside another repo, that repo updates it.
[ "${1:-}" = "" ] && [ "$(git -C "$SRC_DIR" rev-parse --show-toplevel 2>/dev/null)" = "$SRC_DIR" ] && nohup bash -c "
  for i in \$(seq 1 60); do
    if timeout 60 git -C '$SRC_DIR' pull --ff-only -q; then
      echo \"update ok \$(date '+%F %T') -> \$(git -C '$SRC_DIR' rev-parse --short HEAD)\"; exit 0
    fi
    sleep 20
  done
" </dev/null >>"$HOME_DIR/log.txt" 2>&1 &
exit 0
