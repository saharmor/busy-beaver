#!/bin/sh
# Blocking PreToolUse hook for Antigravity CLI (run_command): asks the Busy Beaver server and prints its signed
# decision ({"decision":"allow"} or {"decision":"deny","reason":...}). On timeout, missing server, or impostor,
# prints {"decision":"ask"} so Antigravity always falls back to its normal Mac permission prompt (never auto-allow).
DIR="$(cd "$(dirname "$0")" && pwd)"
OUT=$(/usr/bin/python3 "$DIR/beaver_hook.py" antigravity-permission)
if [ -n "$OUT" ]; then
  printf '%s\n' "$OUT"
else
  printf '{"decision":"ask"}\n'
fi
exit 0
