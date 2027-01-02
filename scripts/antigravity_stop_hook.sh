#!/bin/sh
# Blocking Stop hook for Antigravity CLI (~/.gemini/config/hooks.json): when a turn ends on a question,
# the Busy Beaver server shows Yes / No / Reply on the beaver and prints your answer as
# {"decision":"continue","reason":...}, so the same conversation continues with your words.
# Only an answer signed with the shared secret is printed; otherwise prints {} and exits 0.
DIR="$(cd "$(dirname "$0")" && pwd)"
OUT=$(/usr/bin/python3 "$DIR/beaver_hook.py" antigravity-stop)
if [ -n "$OUT" ]; then
  printf '%s\n' "$OUT"
else
  printf '{}\n'
fi
exit 0
