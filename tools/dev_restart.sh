#!/bin/sh
# Restart the viewer backend without the classic footgun: never `pkill -f
# server.py` (the pattern matches the shell running this script). Scan /proc
# cmdlines for python processes running THIS checkout's server.py instead.
#
#   tools/dev_restart.sh                # stop + start
#   tools/dev_restart.sh --purge-cache  # also drop extraction/playlist caches
#
# Binds 0.0.0.0:8080 by default — that is what lets the phone open
# http://<lan-ip>:8080/. Override with VIEWER_HOST / VIEWER_PORT (e.g.
# VIEWER_HOST=127.0.0.1 for this machine only).
#
# State lives in ${VIEWER_STATE_DIR:-$HOME/.viewer-state}: log, pid and the
# extraction cache. Deliberately not $TMPDIR — on Android that directory gets
# wiped under a running server, which takes the log (and the cache) with it.
set -eu
APP=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
PY=${VIEWER_PYTHON:-$APP/.venv/bin/python}
STATE=${VIEWER_STATE_DIR:-$HOME/.viewer-state}
LOG=${VIEWER_LOG:-$STATE/viewer.log}
PIDFILE=${VIEWER_PID:-$STATE/viewer.pid}
CACHE=${VIEWER_CACHE_DIR:-$STATE/cache}
mkdir -p "$STATE" "$CACHE"

killed=""
for d in /proc/[0-9]*; do
  pid=${d#/proc/}
  [ -r "$d/cmdline" ] || continue
  # shellcheck disable=SC2002
  tr '\0' ' ' < "$d/cmdline" 2>/dev/null | grep -q "$APP/server\.py" || continue
  [ "$pid" = "$$" ] && continue
  if kill "$pid" 2>/dev/null; then echo "stopped $pid"; killed="$killed $pid"; fi
done

# Wait for the old processes to actually exit. Starting the replacement while
# the previous one is still winding down makes the new server find a live owner
# in the media cache, so it silently disables caching (`_MEDIA_FOREIGN`).
tries=0
while [ -n "$killed" ] && [ "$tries" -lt 10 ]; do
  alive=0
  for pid in $killed; do
    if [ -r "/proc/$pid/cmdline" ] && \
       tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q "$APP/server\.py"; then
      alive=1
    fi
  done
  [ "$alive" -eq 0 ] && break
  sleep 1
  tries=$((tries + 1))
done

if [ "${1:-}" = "--purge-cache" ]; then
  rm -rf "${CACHE:?}"/* "${CACHE:?}"/.[!.]* 2>/dev/null || true
  echo "cache purged ($CACHE)"
fi

cd "$APP"
HOST=${VIEWER_HOST:-0.0.0.0}
PORT=${VIEWER_PORT:-8080}
export VIEWER_CACHE_DIR="$CACHE"
export VIEWER_STATE_DIR="$STATE"
export VIEWER_LOG_FILE="$LOG"
# setsid: leave this shell's process group, so a terminal/agent teardown does
# not take the backend with it. Plain nohup survives SIGHUP but not a group kill.
if command -v setsid >/dev/null 2>&1; then
  setsid nohup "$PY" "$APP/server.py" --host "$HOST" --port "$PORT" \
    >>"$LOG" 2>&1 </dev/null &
else
  nohup "$PY" "$APP/server.py" --host "$HOST" --port "$PORT" >>"$LOG" 2>&1 &
fi
echo $! > "$PIDFILE"
echo "started pid $(cat "$PIDFILE") (log: $LOG, cache: $CACHE)"
