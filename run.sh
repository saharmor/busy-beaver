#!/bin/zsh
# Busy Beaver: the service on this Mac, its checks and its tools, all from this repo.
#   ./run.sh            start the service (Claude Code hooks, Codex, plus Devin when its keys are in backend/.env)
#   ./run.sh desktop    start the service with the floating beaver on this Mac
#   ./run.sh window     open just the floating beaver for a running service
#   ./run.sh --demo     add two scripted Devin sessions (no key needed)
#   ./run.sh test       run the backend tests
#   ./run.sh open       open the Watcher and device pages (adds the token)
#   ./run.sh hooks      the real hook scripts against the service, and against an impostor on its port
#   ./run.sh away on    reach this Mac from anywhere (Tailscale Funnel, only the beaver's socket) and stay awake on power; off; status
#   ./run.sh mood-demo  every mood in under a minute, then Lunch, on the real beaver (USB; [shots_dir] saves PNGs; --lunch: Lunch only)
#   ./run.sh routing    check where 40 real phrases go (food or agents) with the real model (uses OPENAI_API_KEY)
#   ./run.sh e2e        drive the emulated device in a headless browser and check every idea
#   ./run.sh e2e-board  the firmware's screen with Claude and Codex at once (mirror screenshots)
#   ./run.sh e2e-v1     the v1 cards on a stand-in beaver: questions, control center, yes/no, voice drafts
#   ./run.sh e2e-food   DevinDash's food options as buttons: stand-in beaver and stand-in DevinDash (fixtures, no keys)
#   ./run.sh e2e-dash   DevinDash as a module, with the repo's server in replay mode (uses OPENAI_API_KEY)
#   ./run.sh e2e-tasks  voice tasks on the emulated device: card, hold, run, fix commit, easy yes (fake CLIs only)
#   ./run.sh e2e-omp    the omp extension in the real omp (must be installed) with a stand-in model: no keys, no cost
# Python: python3 from the PATH (activate backend/.venv first), or the one BEAVER_PYTHON names.
# The e2e checks also need Playwright's Chromium: python3 -m playwright install chromium.
# Voice tasks are off unless BEAVER_TASKS=true and targets.json exists (copy targets.example.json); BEAVER_EASY_YES=true
# adds the yes cards, BEAVER_TASKS_LAN=true allows both beyond this Mac.
set -eu
umask 077
ROOT="$(cd "$(dirname "$0")" && pwd)"
PY="${BEAVER_PYTHON:-python3}"
export PYTHONPATH="$ROOT/backend" PYTHONDONTWRITEBYTECODE=1
cd "$ROOT/backend"
if [[ "${1:-}" == "test" ]]; then exec "$PY" -m pytest tests -q -p no:cacheprovider; fi
if [[ "${1:-}" == "open" ]]; then  # the Watcher and the device pages, with the token, without printing it
  T=$(sed -n 's/^BEAVER_SECRET=//p' "$ROOT/backend/.env")
  P=$(PYTHONPATH="$ROOT/scripts" "$PY" -c 'from away import watch_port; print(watch_port())')
  # The token goes through two private files, never on a command line where any process listing could read it.
  mkdir -p "$ROOT/run"; W="$ROOT/run/open-watcher.html"; D="$ROOT/run/open-device.html"
  printf '<script>location.replace("http://127.0.0.1:%s/?token=%s")</script>' "$P" "$T" > "$W"
  printf '<script>location.replace("http://127.0.0.1:%s/device?token=%s")</script>' "$P" "$T" > "$D"
  open "$W"; open "$D"; (sleep 15; rm -f "$W" "$D") &; exit 0
fi
if [[ "${1:-}" == "hooks" ]]; then exec "$PY" "$ROOT/e2e/hooks_check.py"; fi
if [[ "${1:-}" == "away" ]]; then shift; exec "$PY" "$ROOT/scripts/away.py" "$@"; fi  # reach this Mac from anywhere
if [[ "${1:-}" == "mood-demo" ]]; then shift; exec "$PY" "$ROOT/scripts/mood_demo.py" "$@"; fi  # every mood in a minute
if [[ "${1:-}" == "routing" ]]; then exec "$PY" "$ROOT/e2e/routing_check.py"; fi
if [[ "${1:-}" == "e2e" ]]; then exec "$PY" "$ROOT/e2e/emulator_check.py"; fi
if [[ "${1:-}" == "e2e-board" ]]; then exec "$PY" "$ROOT/e2e/board_check.py"; fi
if [[ "${1:-}" == "e2e-v1" ]]; then exec "$PY" "$ROOT/e2e/v1_check.py"; fi
if [[ "${1:-}" == "e2e-food" ]]; then exec "$PY" "$ROOT/e2e/food_options_check.py"; fi
if [[ "${1:-}" == "e2e-dash" ]]; then exec "$PY" "$ROOT/e2e/devindash_check.py"; fi
if [[ "${1:-}" == "e2e-omp" ]]; then exec "$PY" "$ROOT/e2e/omp_check.py"; fi
if [[ "${1:-}" == "e2e-tasks" ]]; then exec "$PY" "$ROOT/e2e/tasks_check.py"; fi
if [[ "${1:-}" == "desktop" || "${1:-}" == "window" ]]; then
  WINDOW="$ROOT/scripts/beaver_desktop"
  if [[ ! -x "$WINDOW" || "$WINDOW.swift" -nt "$WINDOW" ]]; then
    command -v swiftc >/dev/null || { echo "The window needs Apple's command line tools: xcode-select --install"; exit 1; }
    swiftc -O -o "$WINDOW" "$WINDOW.swift"
  fi
  if [[ "$1" == "window" ]]; then exec "$WINDOW"; fi
  shift
  "$WINDOW" --follow-parent &
fi
# The helper that pastes a reply into its Claude Code chat in Cursor (scripts/ax_send.swift) is built here when it is
# missing or older than its source (Dec 15: a checkout without it fell back to an AppleScript that could not paste).
AX="$ROOT/scripts/ax_send"
if [[ "$(uname)" == "Darwin" && ( ! -x "$AX" || "$ROOT/scripts/ax_send.swift" -nt "$AX" ) ]] && command -v swiftc >/dev/null; then
  swiftc -O -o "$AX" "$ROOT/scripts/ax_send.swift" 2>/dev/null || echo "Could not build scripts/ax_send: replies are copied for you to paste."
fi
# Away mode keeps the Mac awake while the service runs, on power only (caffeinate -s): a laptop on battery sleeps as usual.
if grep -q '^BEAVER_KEEP_AWAKE=power' "$ROOT/backend/.env" 2>/dev/null; then exec /usr/bin/caffeinate -s "$PY" watch_serve.py "$@"; fi
exec "$PY" watch_serve.py "$@"
