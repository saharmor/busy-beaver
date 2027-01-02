#!/bin/sh
# Forwards one Antigravity CLI hook event to the local Busy Beaver server in the background, signed (see beaver_hook.py).
# Prints {} and exits 0 immediately so synchronous hooks never block or slow down an Antigravity session.
DIR="$(cd "$(dirname "$0")" && pwd)"
parent=$PPID
IN=$(cat)
if [ -n "$IN" ]; then
  (printf '%s' "$IN" | BEAVER_NOTIFY_PARENT="$parent" /usr/bin/python3 "$DIR/beaver_hook.py" antigravity) </dev/null >/dev/null 2>&1 &
fi
printf '{}\n'
exit 0
