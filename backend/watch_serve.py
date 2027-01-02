"""Run the Busy Beaver server: one beaver for every coding agent session.

    ./run.sh            Claude Code hooks, plus Devin when its keys are in backend/.env
    ./run.sh --demo     adds two scripted Devin sessions (no key needed)

Pages:   /         the Watcher screen (session list, type to the beaver)
         /device   the repo's own browser beaver, as a stand-in for the real device
         /desktop  the floating Mac window
Sockets: /watch/ws the Watcher page        /ws  the device protocol (what the real device connects to)

Speech uses the Mac's own `say`, so no API key is needed. Binds to 127.0.0.1 unless HOST is set;
the real device needs HOST=0.0.0.0 and this Mac's address.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from collections import deque
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Receive, Scope, Send

from agent_day import AgentDay
from approvals import SCREEN_CHARS, WAIT_SECONDS, Approvals
from commands import Commands
from router import Router
from server import _MAX_PCM_BYTES as DASH_TURN_BYTES  # DevinDash hangs up (1009) on a longer turn
from codex_limits import CodexLimits
from fed import Fed
from github_watch import GitHubWatch
from food_options import DoorDashMemory, FirstUse
from idle_views import IdleFeed
from presence import mac_idle_seconds, mac_locked
from beaver_mood import BeaverMood, lunch_label, quiet_hours
from cache_watch import CacheBeep, cache_seconds
from devin_usage import DevinUsage
from usage import CLAUDE_BRIDGE, CLAUDE_STATUS, ResetWatch, UsageMonitor, codex_usage, device_usage, reset_windows
from device_link import BOARD_ROWS, BOARD_TITLE_CHARS, SAMPLE_RATE, SAMPLE_WIDTH, DeviceLink, ascii_text, device_board, wav_pcm
from suggest import MODEL as SUGGEST_MODEL, ReplySuggester
from targets import load_targets
from task_manager import CODEX_MODEL, Pinned, TaskManager, TaskSettings
from watch import CARD_SECONDS, Suggestion, Watcher
from watch_sources import (
    AntigravityHooks, CHOOSE_ON_SCREEN, EYES, ClaudeHooks, CodexNotify, CodexSessions, DemoDevin, DevinPoller,
    has_background_work, question_in, yes_no,
)

log = logging.getLogger("beaver.watch")
LAB = Path(__file__).resolve().parents[1]
WEB = LAB / "web"
DEVICE_WEB = WEB / "device"  # the lab's copy of the repo's device client (web/device/README.md says what changed)
_WAV = re.compile(r"[0-9a-f]{16}\.wav")
_MAX_HOOK_BYTES = 5 * 1024 * 1024
_NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
FORWARDED = ("x-forwarded-for", "forwarded", "tailscale-funnel-request")


def ingress(conn) -> str:
    """Where a request came from, by its TCP peer (uvicorn runs with proxy_headers off, so this is the real peer):
    "local" is this Mac, "wss" is Tailscale's proxy on loopback carrying a request from the public name, and "lan" is
    anything else. A LAN peer that writes forwarding headers itself is still "lan" (Sol, Dec 15)."""
    peer_local = bool(conn.client) and conn.client.host in ("127.0.0.1", "::1", "testclient")
    forwarded = any(h in conn.headers for h in FORWARDED)
    return ("wss" if forwarded else "local") if peer_local else "lan"


# The device's handshake (Dec 15): its answer comes in milliseconds, even over a phone hotspot within a second or two.
HANDSHAKE_SECONDS = 3.0
HANDSHAKES_PER_PATH = 8  # at once, on the LAN and through the public name each
HANDSHAKES_PER_SOURCE = 2


SAY_RATE = 175  # words a minute: what `say` reads at when no rate is given
SAY_FASTEST = 260  # past this, speech to text starts dropping words: a longer reading is not sent


class SaySpeaker:
    """Text to a 16 kHz mono 16-bit WAV with the Mac's `say`. Returns None where `say` is missing."""

    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="beaver-tts-"))
        self._say = shutil.which("say")

    async def synth(self, text: str, rate: int | None = None) -> str | None:
        """`rate`: words a minute; None reads at `say`'s own rate (SAY_RATE)."""
        if not self._say:
            return None
        # `say` obeys embedded [[...]] commands (volume, silence) and refuses NUL: a command's text could mute its own tail.
        text = re.sub(r"\[\[.*?\]\]", " ", text)
        text = "".join(c if c.isprintable() else " " for c in text).strip() or "Done."
        name = hashlib.sha256((text if rate is None else f"{rate}\n{text}").encode()).hexdigest()[:16] + ".wav"
        path = self.dir / name
        if not path.exists():
            # Leading dashes would read as an option to `say`.
            proc = await asyncio.create_subprocess_exec(
                self._say, *(["-r", str(rate)] if rate else []), "-o", str(path), "--data-format=LEI16@16000",
                text.lstrip("- "),
            )
            try:
                await asyncio.wait_for(proc.wait(), 10)
            except asyncio.TimeoutError:
                proc.kill()
            if proc.returncode != 0 or not path.exists():
                return None
        return name


async def dash_pcm(speaker, text: str) -> bytes | None:
    """Your words in the Mac's voice, as 16 kHz PCM: how the lab hands a food request to DevinDash. DevinDash hangs up on
    a turn over 15 s, so a longer reading is read again faster; one that still does not fit is None, and nothing is sent
    (Dec 10, live: a pick from the saved list read 15.1 s, and the beaver fell back to the agents with nothing sent)."""
    name = await speaker.synth(text)
    pcm = wav_pcm(speaker.dir / name) if name else None
    if pcm is None or len(pcm) <= DASH_TURN_BYTES:
        return pcm
    rate = math.ceil(SAY_RATE * len(pcm) / DASH_TURN_BYTES * 1.15)  # a little faster than just fits: pauses don't shrink
    name = await speaker.synth(text, rate=rate) if rate <= SAY_FASTEST else None
    pcm = wav_pcm(speaker.dir / name) if name else None
    if pcm is None or len(pcm) > DASH_TURN_BYTES:
        log.warning("food: your words read longer than DevinDash takes (15 s): not sent")
        return None
    return pcm


def pick_option(question: dict, said: str) -> str:
    """A touched option as is; your reviewed words become an option only when they ARE one ("SQLite", "the second
    one", "option two"). Anything else goes as your own words, exactly: a word-overlap guess once turned "Do not
    delete" into the "Delete" option (Codex review, Dec 3)."""
    labels = [str(o.get("label")) for o in question.get("options") or [] if isinstance(o, dict) and o.get("label")]
    plain = lambda s: " ".join(re.findall(r"[\w']+", s.lower()))  # noqa: E731
    for label in labels:
        if plain(label) == plain(said):
            return label
    words = plain(said).split()
    ordinal = {"the first one": 0, "the second one": 1, "the third one": 2, "the fourth one": 3, "first": 0, "second": 1,
               "third": 2, "fourth": 3, "option one": 0, "option two": 1, "option three": 2, "option four": 3}
    n = ordinal.get(" ".join(words))
    if n is not None and n < len(labels):
        return labels[n]
    return said.strip()


class Spoken(str):
    """Words that came from your voice, not a touch: they never press a button (Codex review, Dec 3). They become a
    draft you read, then Send, Redo or Delete."""


class DirectAnswer(str):
    """Words typed on the desktop beaver's card: you wrote them there, so they go as they are, with no draft."""


# On Dec 2 a paste landed in Cursor's terminal panel (the chat link had not opened that chat) and ran as a command.
# Since then the paste only happens when the focused element is the chat's web view; otherwise: copy, open, you paste.
AUTO_SEND = os.getenv("BEAVER_AUTO_SEND", "true").lower() != "false"
# Checks set BEAVER_NO_DESKTOP=1: nothing touches this Mac's clipboard, windows or keyboard.
DESKTOP = os.getenv("BEAVER_NO_DESKTOP", "") != "1"
PASTE_AND_SEND = """
on run argv
  set expected to item 1 of argv
  set snippet to item 2 of argv
  if expected is "" then return "tab:unknown"
  tell application "System Events"
    set frontApp to name of first application process whose frontmost is true
    if frontApp is not "Cursor" and frontApp is not "Code" and frontApp is not "Visual Studio Code" then return "front:" & frontApp
    tell process frontApp
      set f to missing value
      try
        set f to value of attribute "AXFocusedUIElement"
      end try
      if f is missing value then return "focus:unknown"
      set r to role of f
      if r is not "AXWebArea" and r is not "AXTextArea" then return "focus:" & r
      -- The terminal and the code editor are text areas too. Only the chat is inside a group named after its tab
      -- (seen Dec 2), so the words go out only when that group is above the focused element.
      set e to f
      set found to false
      repeat 15 times
        set d to ""
        try
          set d to value of attribute "AXDescription" of e
        end try
        if d is missing value then set d to ""
        if d starts with expected then
          set found to true
          exit repeat
        end if
        try
          set e to value of attribute "AXParent" of e
        on error
          exit repeat
        end try
        if e is missing value then exit repeat
      end repeat
      if not found then return "tab:not the chat (" & r & ")"
    end tell
    keystroke "v" using command down
    delay 0.6
    -- When the chat's box itself reports focus, check the words landed before Enter. The chat's web view can hold the
    -- focus instead (its box then has the words but the box's value cannot be read): the lab checks the session's
    -- transcript after Enter, which is the proof it was sent (Dec 2: "sent" was said although nothing had landed).
    tell process frontApp
      set chatBox to missing value
      try
        set chatBox to value of attribute "AXFocusedUIElement"
      end try
      if chatBox is not missing value and role of chatBox is "AXTextArea" then
        set boxBefore to ""
        try
          set boxBefore to value of attribute "AXValue" of chatBox
        end try
        if boxBefore does not contain snippet then return "paste:not in the box"
      end if
    end tell
    keystroke return
    return "sent"
  end tell
end run
"""
AX_SEND = LAB / "scripts" / "ax_send"  # built from scripts/ax_send.swift (swiftc -O -o scripts/ax_send scripts/ax_send.swift)
EDITOR_SCHEME = os.getenv("BEAVER_EDITOR", "cursor")  # the editor that hosts the Claude Code extension: cursor or vscode

TERMINAL_TABS = {
    "com.apple.Terminal": """
on run argv
  set targetTTY to "/dev/" & (item 1 of argv)
  tell application id "com.apple.Terminal"
    repeat with win in windows
      repeat with t in tabs of win
        if tty of t is targetTTY then
          set selected tab of win to t
          set index of win to 1
          activate
          return
        end if
      end repeat
    end repeat
  end tell
  error "Tab closed"
end run
""",
    "com.googlecode.iterm2": """
on run argv
  set targetTTY to "/dev/" & (item 1 of argv)
  tell application id "com.googlecode.iterm2"
    repeat with win in windows
      repeat with t in tabs of win
        repeat with pane in sessions of t
          if tty of pane is targetTTY then
            select win
            select t
            select pane
            activate
            return
          end if
        end repeat
      end repeat
    end repeat
  end tell
  error "Session closed"
end run
""",
}


async def open_terminal(bundle: str, tty: str) -> None:
    if not DESKTOP:
        return
    if tty and bundle in TERMINAL_TABS:
        try:
            process = await asyncio.create_subprocess_exec("/usr/bin/osascript", "-e", TERMINAL_TABS[bundle], tty,
                                                           stderr=asyncio.subprocess.DEVNULL)
            if await process.wait() == 0:
                return
        except OSError:
            pass
    process = await asyncio.create_subprocess_exec("/usr/bin/open", "-b", bundle)
    await process.wait()


def file_size(path: str | None) -> int:
    try:
        return os.path.getsize(path) if path else 0
    except OSError:
        return 0


def codex_rollout(thread_id: str) -> Path | None:
    """The Codex thread's own history file (~/.codex/sessions/YYYY/MM/DD/rollout-...-<thread id>.jsonl)."""
    if not re.fullmatch(r"[0-9a-f-]{36}", thread_id):
        return None
    found = sorted((Path.home() / ".codex" / "sessions").glob(f"*/*/*/rollout-*{thread_id}.jsonl"))
    return found[-1] if found else None


def codex_user_texts(payload: dict) -> list[str]:
    """The user's words in one Codex history entry, whitespace-normalized. The CLI writes {"type": "user_message",
    "message"}; the Codex app writes {"type": "message", "role": "user", "content": [{"type": "input_text", "text"}]}
    and an item_completed with a UserMessage item (seen Dec 3)."""
    texts: list[str] = []
    if payload.get("type") == "user_message":
        texts.append(str(payload.get("message", "")))
    elif payload.get("type") == "message" and payload.get("role") == "user":
        texts += [str(c.get("text", "")) for c in payload.get("content") or [] if isinstance(c, dict)]
    elif payload.get("type") == "item_completed" and (payload.get("item") or {}).get("type") == "UserMessage":
        texts += [str(c.get("text", "")) for c in payload["item"].get("content") or [] if isinstance(c, dict)]
    return [" ".join(t.split()) for t in texts]


def reached_codex(path: Path | None, offset: int, text: str, wait: float = 6.0) -> bool:
    """True once the Codex thread's history has your words as a user message, written after `offset`."""
    if path is None:
        return False
    want = " ".join(text.split())  # the whole message, exactly: a stray key in the box must not pass
    deadline = time.time() + wait
    while time.time() < deadline:
        try:
            with open(path, "rb") as f:
                f.seek(offset)
                for line in f.read().splitlines():
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    payload = entry.get("payload") if isinstance(entry, dict) else None
                    if isinstance(payload, dict) and want in codex_user_texts(payload):
                        return True
        except OSError:
            return False
        time.sleep(0.3)
    return False


def reached_transcript(path: str | None, offset: int, text: str, wait: float = 4.0) -> bool:
    """True once a user message holding `text` is written to the session's transcript after `offset`: the proof that
    Enter in the chat sent it. Waits up to `wait` seconds."""
    if not path:
        return False
    wanted = " ".join(text.split())[:40]
    deadline = time.monotonic() + wait
    while True:
        try:
            with open(path, "rb") as f:
                f.seek(offset)
                for line in f.read().splitlines():
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    content = (entry.get("message") or {}).get("content") if entry.get("type") == "user" else None
                    parts = [content] if isinstance(content, str) else [
                        c.get("text", "") for c in content or [] if isinstance(c, dict) and c.get("type") == "text"]
                    if any(wanted in " ".join(str(p).split()) for p in parts):
                        return True
        except OSError:
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)


def claude_entrypoint(path: str | None) -> str:
    """Where a Claude Code session runs ("claude-vscode", "cli", "sdk-cli"), from the first lines of its transcript."""
    if not path:
        return ""
    try:
        with open(path, "rb") as f:
            for _ in range(40):
                line = f.readline()
                if not line:
                    break
                found = re.search(rb'"entrypoint"\s*:\s*"([^"]+)"', line)
                if found:
                    return found.group(1).decode()
    except OSError:
        pass
    return ""


def codex_cli() -> Path | None:
    """The Codex command line: on the PATH, or the one bundled in the ChatGPT app."""
    found = shutil.which("codex")
    bundled = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
    return Path(found) if found else bundled if bundled.exists() else None


DEVIN_ANSWER_SECONDS = 600.0  # Devin waits in the cloud: its card stays up to 10 minutes (it goes when answered elsewhere)
USAGE_REFRESH_SECONDS = 300.0  # Claude usage asked again every 5 minutes (the bridge backs off on its own)
DRAFT_SECONDS = 120.0
DRAFT_CHARS = 1200  # a spoken draft: about 3 minutes of speech, paged four lines at a time on the beaver  # a spoken draft waits this long for Send, Redo or Delete
MENU_SECONDS = 30.0
# The control center's sound tile: the mode it is in, and where a tap takes it (talk, then chime only, then silent).
SOUND_LABELS = {"talk": "Sound: Talk", "chime": "Sound: Chime", "silent": "Sound: Silent"}
NEXT_SOUND = {"talk": "chime", "chime": "silent", "silent": "talk"}
# The volume tile (Dec 15): high, then mid, then low, then high again.
VOLUME_LABELS = {"high": "Volume: High", "mid": "Volume: Mid", "low": "Volume: Low"}
NEXT_VOLUME = {"high": "mid", "mid": "low", "low": "high"}
# A permission request nobody answered in time: the Mac's own dialog has it now, and the beaver says so (Dec 4).
TIME_RAN_OUT = "Time ran out. Nothing was sent. Answer on your Mac."
TIME_RAN_OUT_SECONDS = 20.0  # that notice stays until OK, this long, or until another card waits behind it
REWAKE_DELIVERY = False
REWAKE_SECONDS = 3500.0  # a chat at rest waits this long for words from the beaver (its hook's timeout: 3600 s)
def installed_hook_seconds(script: str, default: float) -> float:
    """The timeout Claude Code gives the hook that runs `script` (~/.claude/settings.json): after it, Claude Code stops
    waiting and shows its own dialog, so a card must close before. Dec 3: the permission hook had 40 s, the card 100 s,
    and an answer at second 50 was taken as sent."""
    try:
        settings = json.loads((Path.home() / ".claude" / "settings.json").read_text())
        for groups in (settings.get("hooks") or {}).values():
            for group in groups:
                for hook in group.get("hooks", []):
                    if script in str(hook.get("command", "")) and hook.get("timeout"):
                        return float(hook["timeout"])
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return default


STOP_HOOK_SECONDS = installed_hook_seconds("claude_stop_hook.sh", 90.0)
PERMISSION_HOOK_SECONDS = installed_hook_seconds("claude_permission_hook.sh", 120.0)
# How long a card waits for your touch: under the hook's own limit, with room for the 5 s countdown and the reply.
ANSWER_SECONDS = max(10.0, min(75.0, STOP_HOOK_SECONDS - 15))  # a chat that ended on a question (Stop hook)
ASK_ANSWER_SECONDS = max(10.0, min(100.0, PERMISSION_HOOK_SECONDS - 8))  # the question tool (permission hook)
SHORT_TURN_SECONDS = 60.0  # smart silence: a turn this short ends while you are still looking
AT_MAC_SECONDS = 30.0      # smart silence: keyboard or mouse used this recently means you are at the Mac
AT_MAC_CARD_SECONDS = 10.0  # at the Mac a permission card stays this long on the beaver, then the Mac's dialog shows


def create_watch_app(
    secret: str, *, speaker=None, devin_client=None, demo: bool = False, allow_dispatch: bool = False,
    transcribe=None, clock=time.time, devin_poll_seconds: float = 3.0, card_seconds: float = CARD_SECONDS,
    transcripts: Path | None = None, approvals: bool = False,
    approval_seconds: float = WAIT_SECONDS, devin_answers: bool = False, devin_exclude: frozenset[str] = frozenset(),
    codex_index: Path | None = None,
    usage_file: Path | None = CLAUDE_STATUS,
    devindash_url: str | None = None, dash_idle_exit: float = 30.0, router: Router | None = None,
    codex_sessions: Path | None = None, state_file: Path | None = None,
    smart_silence: bool = False, idle_seconds=None, codex_limits=None, agent_day=None,
    tasks: TaskSettings | None = None, github=None, orders_file: Path | None = None, meal_nudge: bool = True, v1: bool = False, refresh_usage: bool = False,
    orders_test: bool = True, doordash_file: Path | None = None, beaver: BeaverMood | None = None,
    screen_locked=None, suggester: ReplySuggester | None = None, triage: bool = True,
    approvals_beyond: bool = False, tasks_beyond: bool = False,
    antigravity_root: Path | None = None, antigravity_cli: str | Path | None = None,
) -> FastAPI:
    """`agent_day`: an agent_day.AgentDay, so today's agent time and tokens come from the agents' logs (main passes one).
    `tasks`: voice tasks (task_manager.py), off when None.
    `github` (github_watch.GitHubWatch), `orders_file` (DevinDash's orders.jsonl) and `meal_nudge` feed the idle screens.
    `beaver` (beaver_mood.BeaverMood): main passes one with quiet hours, and `screen_locked` (presence.mac_locked) so
    it also sleeps while the Mac is locked; the default never sleeps."""
    pages: set[WebSocket] = set()
    speak_id = 0

    def allowed(token: str | None) -> bool:
        return bool(token) and hmac.compare_digest(token.encode(), secret.encode())

    seen_nonces: dict[str, float] = {}

    def signed(request: Request, body: bytes) -> str | None:
        """The nonce of a hook call signed with the secret (scripts/beaver_hook.py), or None. Each nonce works once."""
        nonce, sig = request.headers.get("x-beaver-nonce", ""), request.headers.get("x-beaver-sig", "")
        try:
            stamp = float(nonce.split(".", 1)[0])
        except ValueError:
            return None
        now = time.time()
        for old in [n for n, t in seen_nonces.items() if now - t > 300]:
            del seen_nonces[old]
        expect = hmac.new(secret.encode(), nonce.encode() + body, hashlib.sha256).hexdigest()
        if abs(now - stamp) > 120 or nonce in seen_nonces or not hmac.compare_digest(expect, sig):
            return None
        seen_nonces[nonce] = now
        return nonce

    async def to_pages(msg: dict) -> None:
        for ws in list(pages):
            try:
                await ws.send_json(msg)
            except Exception:
                pages.discard(ws)

    usage = UsageMonitor(usage_file, clock=clock)
    resets = ResetWatch()  # "your tokens are back" once a well-used limit resets
    # The food page and card explain "past orders only" until the first use (Dec 4); the marker sits by the state.
    first_use = FirstUse(state_file.with_name("food_seen") if state_file is not None else None)
    # The real DevinDash only: what Devin last read from DoorDash (your past orders, or that it was signed out).
    doordash = DoorDashMemory(doordash_file) if doordash_file is not None else None
    # Food (the DevinDash page, its control-center tile, the Lunch row, food by voice) only when DevinDash runs: a beaver
    # whose owner never connected Devin and DoorDash shows none of it (Sahar, Dec 17).
    food = devindash_url is not None
    idle = IdleFeed(clock=clock, agent_day=agent_day, github=github, orders_file=orders_file, meal_nudge=meal_nudge, v1=v1,
                    first_use=first_use, doordash=doordash, food=food)

    # Devin this month (devin_usage.py), read only by the real lab: tests and the demo never list sessions for it.
    devin_usage = DevinUsage(devin_client) if refresh_usage and devin_client is not None and not demo else None
    cache_beep = CacheBeep()  # one soft beep when a Claude Code chat has 10 minutes of prompt cache left (cache_watch.py)
    mood = beaver if beaver is not None else BeaverMood(clock=clock)  # the beaver's mood is the queue (beaver_mood.py)
    fed = Fed(state_file.with_name("fed.json") if state_file is not None else None)

    def usual_place() -> str:
        """Your newest real past order's restaurant, from what live DevinDash read; "" without one."""
        orders = (doordash.read().get("orders") if doordash is not None else None) or []
        first = orders[0] if isinstance(orders[0] if orders else None, dict) else {}
        place = first.get("restaurant") if isinstance(first.get("restaurant"), str) else ""
        return re.sub(r"\s*\([^()]*\)\s*$", "", place).strip()[:24]  # only the address at the end

    meal_sent = {"row": None}  # the Lunch row's words as last sent to the beavers (a page render never counts)

    def meal_row() -> str | bool:
        """The big face's Lunch row: DevinDash's own flow, recommending a meal at mealtimes (Dec 15)."""
        return (lunch_label(time.localtime(clock()), usual_place()) or False) if food else False
    chimes = {"done": 0, "you": 0}  # chime only: the beaver plays one when its count goes up (like the cache beep)

    async def on_chime(state: str) -> None:
        if watcher.muted or mood.asleep:  # silent, and an asleep beaver never chimes
            return
        chimes["done" if state == "finished" else "you"] += 1
        await on_state(watcher.snapshot())

    def beaver_sessions() -> list[dict]:
        return watcher.snapshot(include_hidden=True)["sessions"]  # every row, not only the five shown

    def beaver_view() -> dict:
        """Read-only: only on_state and the ticker look (observe), so a page that opens never eats an answer or a
        cache death that the beaver and the saved state have not been sent."""
        mood.lunch = meal_row()
        return mood.view(beaver_sessions(), clock(), fed=fed)

    def with_usage(snapshot: dict) -> dict:
        live = codex_limits.view() if codex_limits is not None else None
        full = {**snapshot, "usage": usage.view(), "codex_usage": codex_usage(live, clock()), "orders_test": orders_test,
                "devin_usage": devin_usage.view() if devin_usage is not None else None, "beep": cache_beep.count,
                "beep2": cache_beep.count2, "beaver": beaver_view(),
                "chime": chimes["done"], "chime2": chimes["you"],
                "remote": os.getenv("BEAVER_REMOTE_HOST", ""),  # away mode: this Mac's public name, for the beaver to keep
                "tasks": task_manager.available() if task_manager is not None else []}  # the New task button's agents
        return {**full, "idle": idle.board(full, live)}  # the idle screens (idle_views.py)

    def page_state() -> dict:
        full = with_usage(watcher.snapshot(include_hidden=True))
        # The board is exactly what a lab-firmware beaver draws: the page mirrors the device screen from it.
        state = {**full, "demo": demo, "approval": gate.view(), "board": device_board(full)}
        if task_manager is not None:
            state["tasks"] = {"card": task_manager.card_view(), "list": task_manager.view()}
        return state

    def save_state() -> None:
        """Claude Code sessions survive a lab restart (Codex and Devin are read again from their sources)."""
        if state_file is None:
            return
        try:
            state_file.parent.mkdir(parents=True, exist_ok=True)  # a fresh checkout has no run/ yet: the dam would not keep
            tmp = state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"sessions": watcher.export(("claude", "antigravity")), "claude_paths": claude.paths(),
                                       "claude_closed": claude.closed_sessions(), "antigravity_paths": antigravity.paths(),
                                       "focus": watcher.focus, "muted": watcher.muted, "chime_only": watcher.chime_only,
                                       "volume": watcher.volume, "day": watcher.export_day(), "beaver": mood.export()}))
            tmp.replace(state_file)
        except OSError as exc:
            log.warning("could not save sessions (%s)", type(exc).__name__)

    async def on_state(snapshot: dict) -> None:
        mood.observe(beaver_sessions(), clock())  # answers, cache deaths and the mood, before anything is sent
        await to_pages(page_state())
        full = with_usage(snapshot)
        idle.sent(full["idle"])
        await device.state(full)
        meal_sent["row"] = full["beaver"].get("lunch", False) if full.get("beaver") else False  # what the beaver shows
        save_state()

    async def order_placed(eta: str, revised: bool) -> None:
        if orders_test:  # real orders are off: whatever DevinDash says, nothing was ordered, so no bag
            return
        if mood.hold_bag(eta, clock(), revised):  # the takeout bag, with the arrival window, on the big face
            save_state()
            await on_state(watcher.snapshot())

    async def bag_off() -> None:
        mood.drop_bag()
        save_state()  # put down for good, even if a send below fails
        await on_state(watcher.snapshot())

    async def approvals_changed() -> None:
        await to_pages(page_state())

    async def on_say(text: str, alert: bool) -> int:
        """Speak to the pages and the beavers. Returns the speech id a beaver acknowledges with speak_done."""
        nonlocal speak_id
        speak_id += 1
        this_id = speak_id
        name = await speaker.synth(text) if speaker else None
        log.info("say: %s", text)
        await to_pages({  # an asleep beaver: the words only, no chime or voice on the Mac either
            "type": "speak", "id": this_id, "text": text, "alert": alert and not mood.asleep,
            "audio_url": f"/tts/{name}" if name and not mood.asleep else None,
        })
        pcm = None
        if name:
            try:
                pcm = wav_pcm(speaker.dir / name)
            except Exception as exc:
                log.warning("Could not read speech audio (%s)", type(exc).__name__)
        if watcher.muted or mood.asleep:  # an asleep beaver is silent too (quiet hours, the Mac locked)
            # No sound, but the words still reach the screen: the beaver shows a line only while its audio plays, so a
            # muted answer ("It's 4:10 PM", "Nothing was sent") gets silence as long as it takes to read.
            log.info("muted, shown without sound")
            seconds = min(6.0, max(2.0, len(text) * 0.06))
            await device.speak(this_id, text, False, bytes(int(seconds * SAMPLE_RATE) * SAMPLE_WIDTH))
            return this_id
        await device.speak(this_id, text, alert, pcm)
        return this_id

    def at_mac() -> bool:
        """Keyboard or mouse used in the last AT_MAC_SECONDS: you are at the Mac and see its own prompts (Dec 4)."""
        idle = idle_seconds() if smart_silence and idle_seconds else None
        return idle is not None and idle < AT_MAC_SECONDS

    def speak_filter(state: str, turn: float | None) -> bool:
        """Needs you and errors are always spoken, at the Mac too: Mute is how you silence the beaver (Dec 5:
        one rule for sound, wherever you are). "Finished" is not in focus mode, and with smart silence not after a
        short turn (you were probably still looking)."""
        if state == "waiting":
            return True
        if state != "finished":
            return True
        if watcher.focus:
            return False
        if not smart_silence:
            return True
        return turn is None or turn >= SHORT_TURN_SECONDS

    async def suggest(agent: str, name: str, message: str) -> Suggestion | None:
        # Dec 15: triage shares this call. Keep read-only turns on this Mac and let them alert as usual.
        if agent in ("Claude Code", "Codex", "Antigravity") or (agent == "Devin" and devin_answers):
            return await suggester.suggest(agent, name, message)
        return None

    watcher = Watcher(on_state, on_say, clock=clock, card_seconds=card_seconds, speak_filter=speak_filter, cache_ttl=cache_seconds(),
                      on_chime=lambda state: on_chime(state),
                      suggest=suggest if suggester is not None else None, triage=triage,
                      max_shown=BOARD_ROWS, day_source=agent_day.view if agent_day is not None else None)
    claude = ClaudeHooks(watcher, transcripts,
                         owned=(lambda sid: task_manager.owns_claude(sid)) if tasks is not None else None)
    codex_files = CodexSessions(watcher, codex_sessions, codex_index, clock=clock,
                                owned=(lambda thread: task_manager.owns_thread(thread)) if tasks is not None else None)
    codex = CodexNotify(watcher, codex_index, sessions=codex_files if codex_sessions else None)
    antigravity = AntigravityHooks(watcher, antigravity_root,
                                   owned=(lambda sid: task_manager.owns_antigravity(sid)) if tasks is not None else None)
    if state_file is not None and state_file.exists():
        try:
            saved = json.loads(state_file.read_text())
            watcher.restore(saved.get("sessions"))
            claude.restore_paths(saved.get("claude_paths"))
            claude.restore_closed(saved.get("claude_closed"))
            antigravity.restore_paths(saved.get("antigravity_paths"))
            watcher.focus = False  # Focus left the control center (Dec 4): a saved one would have no way off
            watcher.muted = saved.get("muted") is True
            watcher.chime_only = saved.get("chime_only") is True and not watcher.muted
            watcher.volume = saved.get("volume") if saved.get("volume") in VOLUME_LABELS else "high"
            watcher.restore_day(saved.get("day"))
            mood.restore(saved.get("beaver"))  # the dam's logs
        except (OSError, ValueError, AttributeError):
            log.warning("could not read the saved sessions; starting empty")
    gate = Approvals(enabled=approvals, wait_seconds=approval_seconds, on_change=approvals_changed)

    async def tasks_changed() -> None:
        await to_pages(page_state())
        await device.card(task_manager.card_frame())

    task_manager = TaskManager(
        tasks, watcher, devin=devin_client, held=lambda: gate.oldest() is not None, ordering=lambda: device.ordering(),
        claude_usage=usage.view, codex_usage=lambda: codex_limits.view() if codex_limits is not None else None,
        on_change=tasks_changed, clock=clock,
    ) if tasks is not None else None
    commands = Commands(watcher, devin_client, allow_dispatch=allow_dispatch, approvals=gate, allow_answers=devin_answers,
                        tasks=task_manager)
    async def voice(text: str) -> bytes | None:
        return await dash_pcm(speaker, text) if speaker else None

    router = router or Router(None)  # no model: nothing is routed to DevinDash

    async def route(text: str) -> str:
        if commands.is_command(text):
            return "agents"
        # Only a question the beaver could answer goes along as context: a read-only Devin session's question never
        # reaches OpenAI (Sol, Dec 15). It only helps tell an answer from a food request.
        waiting = [s for s in watcher.waiting() if s.agent != "Devin" or devin_answers]
        return await router.route(text, approval_pending=gate.oldest() is not None,
                                  waiting=waiting[0].detail if waiting else "")

    async def dash_return() -> None:
        """Back from DevinDash: a request that waited meanwhile was never read out on this beaver, so say it now."""
        held = gate.oldest()
        if held is not None:
            end = "Hold the beaver and say yes or no." if held.voice_ok else "Check it on your Mac."
            line = f"Claude Code is still waiting. It wants to {held.what}. {end}"
            if watcher.chime_only:  # a chime is not a read-out: a spoken yes reads the request first
                await watcher.announce(line, "waiting")
                return
            await watcher.say(line, True)
            device.mark_heard(held.id)

    device = DeviceLink(
        # A tap on an empty spot: nothing on a lab beaver (Dec 4: no "Ask me" card; hold and ask instead).
        on_tap=lambda: asyncio.sleep(0) if device.has_boards() else watcher.tap(), on_dismiss=watcher.dismiss, on_choose=lambda i, n: on_choose(i, n), on_mute=lambda: watcher.set_muted(not watcher.muted), on_open_row=lambda key: open_row(key), on_row_text=lambda key, text: row_text(key, text),
        on_menu=lambda: show_menu(), first_use=first_use, doordash=doordash, wall=clock,
        on_food_draft=lambda text: food_draft(text),
        on_choice_text=lambda card_id, text: choice_text(card_id, Spoken(text)),
        on_answer_text=lambda card_id, text: choice_text(card_id, DirectAnswer(text)),
        # DevinDash's own voice: silent with Mute, and with Focus too; its screens still show every step (Dec 4).
        muted=lambda: watcher.muted or watcher.focus,
        on_clear_row=lambda key, since: clear_row(key, since),
        on_send_suggestion=lambda key, wait: send_suggestion(key, wait),
        on_card_hold=lambda on: card_hold(on), on_card_away=watcher.card_away,
        on_later=lambda card_id, back: later(card_id, back), on_utterance=commands.handle, say=watcher.say, transcribe=transcribe,
        devindash_url=devindash_url, route=route, voice=voice, dash_idle_exit=dash_idle_exit,
        held_id=lambda: gate.oldest().id if gate.oldest() else None, on_dash_return=dash_return,
        on_card=task_manager.from_device if task_manager is not None else None,
        # The New task screen: a hold on an agent's button is a task for it; words over the start card are its Redo.
        on_task_text=(lambda agent, text: task_manager.heard(text, agent)) if task_manager is not None else None,
        on_ordered=lambda eta, revised: order_placed(eta, revised), on_bag_off=lambda: bag_off(),
        on_task_redo=task_manager.redo if task_manager is not None else None,
    )
    commands._on_announced = device.mark_heard

    async def count_day() -> None:
        """Redraw on a new minute of agent work or a change to the Fed bar."""
        before = watcher.agent_time()["busy"] // 60
        now = clock()
        owners = {"owns_claude": task_manager.owns_claude, "owns_thread": task_manager.owns_thread} if task_manager else {}
        await asyncio.to_thread(agent_day.refresh, **owners)
        reading = watcher.agent_time()
        fed_changed = fed.update(reading.get("tokens", 0), now)
        if fed_changed or reading["busy"] // 60 != before:
            await on_state(watcher.snapshot())

    async def ticker() -> None:
        steps = 0
        if agent_day is not None:
            try:
                await count_day()  # before the first tick, so the day so far is not announced as news
            except Exception:
                log.exception("could not read today's agent time")
        while True:
            await asyncio.sleep(5)
            steps += 1
            try:
                # Check the logs each minute and when a drain falls between reads after a restart (Dec 15).
                if agent_day is not None and (steps >= 12 or fed.drain_due(clock())):
                    steps = 0
                    await count_day()
                await watcher.tick()
                if screen_locked is not None:
                    mood.note_lock(await asyncio.to_thread(screen_locked), clock())  # ioreg, off the event loop
                moved = mood.observe(beaver_sessions(), clock())  # first: an asleep beaver never beeps
                moved = moved or meal_row() != meal_sent["row"]  # a mealtime began or ended: the row's words change
                if cache_beep.tick(watcher.all_sessions(), clock(), watcher.muted or mood.asleep) or moved:  # hidden rows' caches cool too
                    await on_state(watcher.snapshot())  # a beep, hungry after a while, a cache that died, sleep or waking
                if task_manager is not None:
                    await task_manager.tick()  # a card up too long closes, Devin tasks move on, a yes card shows
                await claude.reconcile()  # Esc in Claude Code sends no Stop: the transcript says the turn ended
                await claude.poll()  # local chats whose hooks have not reported
                await codex_files.poll()  # Codex turns starting and ending, from its own session files
                await antigravity.reconcile()
                await antigravity.poll()
                if usage.changed():  # the bridge wrote a new reading
                    await on_state(watcher.snapshot())
                    for line in usage.warnings():
                        if not watcher.focus and not watcher.chime_only:  # the bar's colors still show it
                            await watcher.say(line, True)
                if devin_client is not None and devin_answers:
                    for waiting_session in watcher.waiting():
                        if waiting_session.source == "devin" and waiting_session.sid not in devin_cards \
                                and waiting_session.detail != EYES:
                            devin_cards.add(waiting_session.sid)
                            card_task = asyncio.create_task(devin_card(
                                waiting_session.sid, waiting_session.name, waiting_session.detail, waiting_session.wait))
                            background.add(card_task)
                            card_task.add_done_callback(background.discard)
                    devin_cards.intersection_update({s.sid for s in watcher.waiting() if s.source == "devin"})
                codex_windows = codex_limits.view() if codex_limits is not None else None
                for line in resets.lines(reset_windows(usage.view(), codex_windows)):
                    if not watcher.focus and not watcher.chime_only:  # good news, not something that needs you
                        await watcher.say(line)
                if idle.moved(with_usage(watcher.snapshot())["idle"]):  # idle screens start after 2 quiet minutes, or a meal
                    await on_state(watcher.snapshot())
            except Exception:
                log.exception("ticker step failed; it keeps going")

    async def refresh_claude_usage() -> None:
        """The beaver's own copy of the monitor's Claude bridge (--refresh-only, with its own backoff) writes the usage
        file every few minutes with Claude Code's own login: no other app needed (Dec 4)."""
        bridge = CLAUDE_BRIDGE
        node = os.getenv("BEAVER_NODE") or shutil.which("node") or str(Path.home() / ".nvm/versions/node/v20.20.2/bin/node")
        if not bridge.exists() or not Path(node).exists():
            return
        while True:
            process = None
            try:
                process = await asyncio.create_subprocess_exec(
                    node, str(bridge), "--refresh-only", stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, cwd=str(bridge.parent))
                await asyncio.wait_for(process.wait(), 30)
            except Exception:
                log.warning("could not refresh Claude usage")
                if process is not None and process.returncode is None:  # a hung bridge would keep its lock (Codex, Dec 4)
                    process.kill()
                    await process.wait()
            await asyncio.sleep(USAGE_REFRESH_SECONDS)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        tasks = [asyncio.create_task(ticker())]
        if refresh_usage:  # main only: tests never call the usage endpoint
            tasks.append(asyncio.create_task(refresh_claude_usage()))
        if devin_usage is not None:
            tasks.append(asyncio.create_task(devin_usage.run(lambda: on_state(watcher.snapshot()))))
        if codex_limits is not None and hasattr(codex_limits, "run"):
            async def codex_changed() -> None:
                await on_state(watcher.snapshot())
            tasks.append(asyncio.create_task(codex_limits.run(codex_changed)))
        if github is not None:  # Queue and The dam, read from GitHub every five minutes
            tasks.append(asyncio.create_task(github.run(lambda: on_state(watcher.snapshot()))))
        if devin_client is not None:
            poller = DevinPoller(watcher, devin_client, poll_seconds=devin_poll_seconds, exclude=devin_exclude,
                                 owned=task_manager.owns_devin if task_manager is not None else None)
            poller.urls = devin_pages  # Open on Mac reads the pages the poller learns
            tasks.append(asyncio.create_task(poller.run()))
        if task_manager is not None:
            await task_manager.start()
        yield
        if task_manager is not None:
            await task_manager.shutdown()  # every run the lab started ends with its process group
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task

    def on_this_mac(conn: HTTPConnection) -> bool:
        # Funnel also connects over loopback. A forwarded request never counts as this Mac (Dec 15).
        return ingress(conn) == "local"

    def local_only(app: ASGIApp) -> ASGIApp:
        async def check(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] in ("http", "websocket"):
                conn = HTTPConnection(scope)
                if not on_this_mac(conn):
                    if scope["type"] == "http":
                        await Response(status_code=404)(scope, receive, send)
                        return
                    # Only the device handshake may cross the network, even for routes added later.
                    if scope["path"] != "/ws" or "token" in conn.query_params:
                        await send({"type": "websocket.close", "code": 4403})
                        return
            await app(scope, receive, send)

        return check

    app = FastAPI(title="busy-beaver watcher", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(local_only)
    app.state.watcher = watcher
    watcher.held = device.cards_held  # whether a beaver holds cards back, read at the moment a card would go up
    app.state.commands = commands
    app.state.approvals = gate
    app.state.tasks = task_manager
    device.remote_tasks = tasks_beyond
    device.real_orders = not orders_test
    app.state.device = device  # scripts/review_screens.py puts example screens on a beaver through it
    app.state.beaver = mood  # the mood demo drives it, the tests read it

    def static(path: Path) -> FileResponse:
        if not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, headers=_NO_STORE)

    @app.get("/")
    async def page() -> FileResponse:
        return static(WEB / "watch.html")

    @app.get("/watch.js")
    async def script() -> FileResponse:
        return static(WEB / "watch.js")

    @app.get("/watch.css")
    async def style() -> FileResponse:
        return static(WEB / "watch.css")

    @app.get("/idle.{ext}")  # the idle carousel (web/idle.js and idle.css)
    async def idle_files(ext: str) -> FileResponse:
        if ext not in ("js", "css"):
            raise HTTPException(404)
        return static(WEB / f"idle.{ext}")

    # The repo's browser beaver (a lab copy that adds the agent logo): the same protocol and drawing as the device.
    @app.get("/device")
    async def device_page() -> FileResponse:
        return static(DEVICE_WEB / "index.html")

    @app.get("/app.js")
    async def device_script() -> FileResponse:
        return static(DEVICE_WEB / "app.js")

    @app.get("/style.css")
    async def device_style() -> FileResponse:
        return static(DEVICE_WEB / "style.css")

    @app.get("/desktop")
    async def desktop_page() -> FileResponse:
        return static(WEB / "desktop" / "index.html")

    @app.get("/desktop/{name}")
    async def desktop_file(name: str) -> FileResponse:
        if name in ("lock-screen.png", "needs-you.png"):
            return static(LAB / "docs" / "images" / name)
        if name in ("desktop.js", "desktop.css"):
            return static(WEB / "desktop" / name)
        raise HTTPException(404)

    # Agent logos for the card: the icons of the agents' own Mac apps (web/logos). Only known names are served.
    @app.get("/logos/{name}.png")
    async def logo(name: str) -> FileResponse:
        if name not in ("claude", "codex", "openai", "devin", "antigravity"):
            raise HTTPException(404)
        return static(WEB / "logos" / f"{name}.png")

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True}

    @app.get("/hook/hello")
    async def hook_hello(request: Request) -> Response:
        """Prove the lab knows the secret before a hook hands over any chat or tool contents (Dec 15)."""
        nonce = request.headers.get("x-beaver-nonce", "")
        if not re.fullmatch(r"[0-9a-f]{32}", nonce):
            raise HTTPException(400)
        proof = hmac.new(secret.encode(), b"hello:" + nonce.encode(), hashlib.sha256).hexdigest()
        return Response(proof, media_type="text/plain", headers=_NO_STORE)

    async def hook_payload(request: Request) -> tuple[dict, str | None]:
        """The hook's JSON, and its nonce when it came signed. Signed calls never carry the secret itself."""
        try:  # refuse a huge body before reading it (Codex review, Dec 3: anyone on the Wi-Fi can call these routes)
            if int(request.headers.get("content-length") or 0) > _MAX_HOOK_BYTES:
                raise HTTPException(413)
        except ValueError:
            raise HTTPException(400) from None
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > _MAX_HOOK_BYTES:
                raise HTTPException(413)
        nonce = signed(request, body)
        if nonce is None and not allowed(request.headers.get("x-beaver-token")):
            raise HTTPException(401)
        try:
            payload = json.loads(body)
        except ValueError:
            raise HTTPException(400) from None
        return (payload if isinstance(payload, dict) else {}), nonce

    # Routing hints live only for this run. A saved tty can belong to a different tab after a restart.
    terminals: dict[str, tuple[str, str]] = {}

    def remember_terminal(source: str, sid: object, payload: dict) -> None:
        if not isinstance(sid, str) or not sid:
            return
        key = f"{source}:{sid}"
        if payload.get("hook_event_name") == "SessionEnd":
            terminals.pop(key, None)
            return
        term = payload.get("_beaver_term")
        if not isinstance(term, dict):
            return
        bundle, tty = term.get("app"), term.get("tty")
        if not isinstance(bundle, str) or not re.fullmatch(r"[A-Za-z0-9.-]{1,100}", bundle):
            terminals.pop(key, None)
            return
        terminals[key] = (bundle, tty if isinstance(tty, str) and re.fullmatch(r"ttys[0-9]{1,4}", tty) else "")

    @app.post("/hook/claude")
    async def claude_hook(request: Request) -> dict:
        payload, _ = await hook_payload(request)
        remember_terminal("claude", payload.get("session_id"), payload)
        await claude.handle(payload)
        # The session moved on (answered on the Mac, or ended): stop holding its permission request.
        if payload.get("hook_event_name") in ("UserPromptSubmit", "PostToolUse", "Stop", "SessionEnd"):
            gate.drop_session(str(payload.get("session_id")))
        if payload.get("hook_event_name") in ("UserPromptSubmit", "SessionEnd"):
            release_waiter(str(payload.get("session_id")))  # you typed on the Mac, or it ended: no reply is waited for
        return {"ok": True}

    # Chats at rest whose background Stop hook waits for words from the beaver (scripts/claude_rewake_hook.sh):
    # session id -> (your words, whether the hook really got them).
    waiters: dict[str, tuple[asyncio.Future, asyncio.Future]] = {}

    def release_waiter(sid: str) -> None:
        """Let a waiting rewake hook go without words (exit 0, nothing happens in the chat)."""
        waiter = waiters.pop(sid, None)
        if waiter is not None and not waiter[0].done():
            waiter[0].set_result("")

    async def wake_chat(sid: str, text: str) -> bool:
        """Your words to a chat at rest through its waiting rewake hook. True only when the hook received them."""
        waiter = waiters.get(sid)
        if waiter is None or waiter[0].done():
            return False
        waiter[0].set_result(text)
        try:
            return await asyncio.wait_for(asyncio.shield(waiter[1]), 5.0)
        except asyncio.TimeoutError:
            return False

    @app.post("/hook/claude/wait-reply")
    async def claude_wait_reply(request: Request) -> Response:
        """The rewake hook after a turn: held open until you send this chat words from the beaver (the body, which the
        hook prints so Claude Code wakes the chat with them), you type on the Mac, the chat ends, or an hour passes."""
        payload, nonce = await hook_payload(request)
        sid = payload.get("session_id")
        if not isinstance(sid, str) or not sid or payload.get("agent_id"):
            return Response(status_code=200)
        release_waiter(sid)  # a newer turn ended: the older hook goes
        loop = asyncio.get_running_loop()
        words, got = loop.create_future(), loop.create_future()
        waiters[sid] = (words, got)
        try:
            text = await asyncio.wait_for(asyncio.shield(words), REWAKE_SECONDS)
        except asyncio.TimeoutError:
            text = ""
        finally:
            if waiters.get(sid, (None,))[0] is words:
                waiters.pop(sid, None)
        if not text:
            got.set_result(False)
            return Response(status_code=200)
        if await request.is_disconnected():  # the hook is gone (Claude Code closed, or timed out): not delivered
            got.set_result(False)
            return Response(status_code=200)
        body = text.encode()
        headers = {"X-Beaver-Sig": hmac.new(secret.encode(), b"response:" + nonce.encode() + body, hashlib.sha256).hexdigest()} \
            if nonce else {}
        got.set_result(True)  # the hook signs its call, so it gets a signed answer it prints; a token caller reads it as is
        log.info("woke %s with your words", sid[:8])
        return Response(content=body, media_type="text/plain", headers=headers)

    @app.post("/hook/codex")
    async def codex_hook(request: Request) -> dict:
        payload, _ = await hook_payload(request)
        remember_terminal("codex", payload.get("thread-id"), payload)
        await codex.handle(payload)
        return {"ok": True}

    @app.post("/hook/antigravity")
    async def antigravity_hook(request: Request) -> dict:
        payload, _ = await hook_payload(request)
        sid = payload.get("conversationId")
        remember_terminal("antigravity", sid, payload)
        await antigravity.handle(payload)
        if payload.get("hookEventName") in ("PreInvocation", "PostToolUse", "Stop") and isinstance(sid, str):
            gate.drop_session(sid)
        return {"ok": True}

    @app.post("/hook/antigravity/permission")
    async def antigravity_permission(request: Request) -> Response:
        """Blocking PreToolUse hook for Antigravity CLI: gates run_command (or other matched tools) through the
        Busy Beaver Approvals gate, returning signed {"decision": "allow"|"deny"|"ask"}."""
        payload, nonce = await hook_payload(request)
        sid = payload.get("conversationId")
        remember_terminal("antigravity", sid, payload)
        tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        raw_tool = tool_call.get("name")
        raw_args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
        near = gate.enabled and at_mac()
        if not gate.enabled or not isinstance(sid, str) or not sid or (near and not device.has_boards()):
            await antigravity.handle(payload)
            return Response(status_code=200)
        # Map Antigravity tool calls -> Claude equivalents so Approvals' spoken/screen safety rules apply identically.
        if raw_tool == "run_command" and isinstance(raw_args.get("CommandLine"), str):
            tool_name, tool_input = "Bash", {"command": raw_args["CommandLine"]}
        elif raw_tool in ("write_file", "write_to_file"):
            tool_name = "Write"
            tool_input = {
                "file_path": raw_args.get("Path") or raw_args.get("TargetFile") or "",
                "content": raw_args.get("Content") or raw_args.get("CodeContent") or "",
            }
        elif raw_tool in ("edit_file", "replace_file_content", "multi_replace_file_content"):
            tool_name = "Edit"
            raw_edits = raw_args.get("Edits") or raw_args.get("ReplacementChunks")
            if isinstance(raw_edits, list):
                edits = [{"old_string": str(e.get("Target") or e.get("TargetContent") or ""),
                          "new_string": str(e.get("Replacement") or e.get("ReplacementContent") or "")}
                         for e in raw_edits if isinstance(e, dict)]
                tool_input = {"file_path": raw_args.get("Path") or raw_args.get("TargetFile") or "", "edits": edits}
            else:
                tool_input = {
                    "file_path": raw_args.get("Path") or raw_args.get("TargetFile") or "",
                    "old_string": str(raw_args.get("Target") or raw_args.get("TargetContent") or ""),
                    "new_string": str(raw_args.get("Replacement") or raw_args.get("ReplacementContent") or ""),
                }
        else:
            tool_name, tool_input = raw_tool, raw_args
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ""
        pending = gate.open(sid, tool_name, tool_input, cwd, wait=AT_MAC_CARD_SECONDS if near else None)
        try:
            if task_manager is not None:
                await task_manager.permission_arrived()
            await antigravity.handle(payload, ask=pending.what, voice_ok=pending.voice_ok)
        except Exception:
            log.exception("could not announce an Antigravity permission request; the Mac answers it")
            gate.discard(pending)
            return Response(status_code=200)
        if not watcher.chime_only and watcher.card_up(f"antigravity:{sid}"):
            device.mark_heard(pending.id)
        card = asyncio.create_task(permission_card(sid, pending, source="antigravity", agent="Antigravity"))
        try:
            decision = await gate.wait(pending)
        finally:
            card.cancel()
        if decision in ("allow", "deny") and await request.is_disconnected():
            log.warning("antigravity approval %s came after its hook had gone", pending.id)
            await watcher.say("Too late. Answer it on your Mac.", True)
            return Response(status_code=200)
        log.info("antigravity approval %s: %s (%s)", pending.id, decision, pending.what)
        if task_manager is not None:
            await task_manager.offer()
        if decision == "ask":
            if pending.timed_out and pending.wait is None:
                notice = asyncio.create_task(time_ran_out(sid, card))
                background.add(notice)
                notice.add_done_callback(background.discard)
            await antigravity.set_detail(sid, "No answer here. It is waiting on your Mac.")
            return Response(status_code=200)
        result: dict = {"decision": decision}
        if decision == "deny":
            result["reason"] = "The user denied this from the Busy Beaver."
        body = json.dumps(result).encode()
        headers = {}
        if nonce:
            headers["X-Beaver-Sig"] = hmac.new(secret.encode(), b"response:" + nonce.encode() + body, hashlib.sha256).hexdigest()
        return Response(content=body, media_type="application/json", headers=headers)

    @app.post("/hook/claude/permission")
    async def claude_permission(request: Request) -> Response:
        """Blocking PermissionRequest hook: the body is the hook's own output for Claude Code.

        Empty means no decision, so Claude Code shows its normal permission dialog.
        """
        payload, nonce = await hook_payload(request)
        sid = payload.get("session_id")
        tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        near = gate.enabled and at_mac()
        if near and (payload.get("tool_name") == "AskUserQuestion" or not device.has_boards()):
            # You are at the Mac: its own dialog at once for a question (Codex, Dec 4), and for a permission when no
            # beaver can show its card. The row still turns orange.
            await claude.handle(payload)
            return Response(status_code=200)
        if (payload.get("tool_name") == "AskUserQuestion" and isinstance(sid, str) and sid
                and isinstance(tool_input.get("questions"), list) and len(tool_input["questions"]) == 1):
            # Claude Code asks with its question tool: read the question out and wait for your spoken answer, which
            # fills the tool's own "answers" (what its dialog would collect). No answer: its dialog on the Mac.
            wait = await claude.handle({**payload, "_beaver_choice": True})
            first = tool_input["questions"][0] if isinstance(tool_input["questions"][0], dict) else {}
            labels = [str(o.get("label")) for o in first.get("options") or [] if isinstance(o, dict) and o.get("label")]
            text = await ask_on_device(sid, str(first.get("question") or ""), labels or ["Yes", "No"], ASK_ANSWER_SECONDS,
                                       still=(lambda: same_wait("claude", sid, wait)) if wait is not None else None,
                                       key=f"claude:{sid}")
            if text is None:
                return Response(status_code=200)
            if await request.is_disconnected():  # Claude Code stopped waiting: its own dialog has the question now
                log.warning("the answer for %s came after its question hook had gone", sid[:8])
                await watcher.say("Too late. It was not sent. Answer it on your Mac.", True)
                return Response(status_code=200)
            chosen = {q["question"]: text if isinstance(text, DirectAnswer) else pick_option(q, text) for q in tool_input["questions"]
                      if isinstance(q, dict) and isinstance(q.get("question"), str)}
            log.info("answered a question from %s on the beaver", sid[:8])
            name = watcher.names("claude").get(sid, "the chat")
            await watcher.update("claude", sid, name=name, state="working", quiet=True)
            decision = {"behavior": "allow", "updatedInput": {**tool_input, "answers": chosen}}
            body = json.dumps({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}}).encode()
            headers = {}
            if nonce:
                headers["X-Beaver-Sig"] = hmac.new(secret.encode(), b"response:" + nonce.encode() + body, hashlib.sha256).hexdigest()
            return Response(content=body, media_type="application/json", headers=headers)
        # Claude's question tool with several questions is not a permission: its own dialog on the Mac, at once.
        if not gate.enabled or not isinstance(sid, str) or not sid or payload.get("tool_name") == "AskUserQuestion":
            await claude.handle(payload)
            return Response(status_code=200)
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ""
        # At the Mac with a beaver connected (Sahar, Dec 17: deep in one chat, a tap answers another without leaving
        # it): the card shows for AT_MAC_CARD_SECONDS, not the whole wait, then the Mac's own dialog has it.
        pending = gate.open(sid, payload.get("tool_name"), payload.get("tool_input"), cwd,
                            wait=AT_MAC_CARD_SECONDS if near else None)
        try:
            if task_manager is not None:
                await task_manager.permission_arrived()  # a task card goes, before the request is read out
            await claude.handle(payload, ask=pending.what, voice_ok=pending.voice_ok)
        except Exception:
            log.exception("could not announce a permission request; the Mac answers it")
            gate.discard(pending)
            return Response(status_code=200)
        # Only a request read out may be answered by voice (a chime says nothing, and a card that waits behind
        # another or behind what the beaver is doing has not been said yet: Sol, Dec 16).
        if not watcher.chime_only and watcher.card_up(f"claude:{sid}"):
            device.mark_heard(pending.id)  # the beavers that just read it out may answer it by voice
        # The same request as a card on the beaver (Dec 3: a permission box on the Mac had nothing on the device).
        card = asyncio.create_task(permission_card(sid, pending))
        try:
            decision = await gate.wait(pending)
        finally:
            card.cancel()
        if decision in ("allow", "deny") and await request.is_disconnected():
            log.warning("approval %s came after its hook had gone", pending.id)
            await watcher.say("Too late. Answer it on your Mac.", True)
            return Response(status_code=200)
        log.info("approval %s: %s (%s)", pending.id, decision, pending.what)
        if task_manager is not None:
            await task_manager.offer()  # a yes card that waited behind the request
        if decision == "ask":
            # Nobody answered in time (not one answered on the Mac): the beaver says so. Not after the short wait at
            # the Mac, where its dialog is in front of you.
            if pending.timed_out and pending.wait is None:
                notice = asyncio.create_task(time_ran_out(sid, card))
                background.add(notice)
                notice.add_done_callback(background.discard)
            await claude.set_detail(sid, "No answer here. It is waiting on your Mac.")
            return Response(status_code=200)
        result: dict = {"behavior": decision}
        if decision == "deny":
            result["message"] = "The user denied this from the Busy Beaver."
        body = json.dumps({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": result}}).encode()
        headers = {}
        if nonce:  # the hook prints only an answer signed for its own nonce
            headers["X-Beaver-Sig"] = hmac.new(secret.encode(), b"response:" + nonce.encode() + body, hashlib.sha256).hexdigest()
        return Response(content=body, media_type="application/json", headers=headers)

    answers: dict[str, asyncio.Future] = {}  # session id -> your spoken answer, while its Stop hook waits

    async def permission_card(sid: str, pending, *, source: str = "claude", agent: str = "Claude Code") -> None:
        """A held permission request on the beaver's screen. Yes and No when the card shows the whole request (a short
        command, an edit in the chat's folder: what a spoken yes may approve too); only No otherwise, since a touch
        cannot approve what the screen does not show. Approving those stays on the Mac."""
        if not device.has_boards():  # the repo's firmware draws no cards: voice and the Mac, as before
            return
        name = watcher.names(source).get(sid, "a chat")
        # One experience for every request (Dec 4): Yes and No, with the whole request on the screen. A long one
        # (an edit and its change) pages four lines at a time and Yes shows once its last page was seen. Only what is
        # longer than the beaver pages through stays on the Mac.
        short = pending.voice_ok and not pending.what.startswith("edit ") and bool(pending.screen)
        showable = short or 0 < len(pending.screen) <= SCREEN_CHARS
        if short:
            question, labels = f"Allow it to {pending.what}?", ["Yes", "No"]
        elif showable:
            question, labels = f"Allow it? {pending.screen}", ["Yes", "No"]
        elif not pending.screen:  # it cannot be drawn exactly (screen_text): never a Yes for words not shown
            question, labels = f"It wants to {pending.what}. It can't be shown exactly here: approve it on your Mac, or deny it.", ["No"]
        else:
            question, labels = f"It wants to {pending.what}. Too long to read here: approve it on your Mac, or deny it.", ["No"]
        # The approvals deadline goes with the card: the beaver shows "Answer within N s" and never starts an answer
        # whose undo time would end after it (Dec 4: a card ran out unannounced, mid-countdown).
        expires_at = pending.expires_at(gate.wait_seconds)
        while True:
            left = expires_at - time.time()
            if left <= 1:
                return
            said = await ask_on_device(f"perm:{pending.id}", question, labels, left, agent=agent, name=name,
                                       still=lambda: not pending.future.done(), review=False, limit=SCREEN_CHARS + 20,
                                       extra={"other": False, "expires_at": expires_at}, key=f"{source}:{sid}")
            if isinstance(said, Spoken):  # a yes or no to a permission is a touch, never a guess at your words
                await watcher.say("Tap Yes or No on the screen." if showable else "Tap No, or answer it on your Mac.")
                continue
            if said == "Yes" and showable:
                await commands.decide(pending.id, "allow")
            elif said == "No":
                await commands.decide(pending.id, "deny")
            return

    async def time_ran_out(sid: str, card: asyncio.Task) -> None:
        """A permission request ran out of time on the beaver: once its card has closed, a notice says nothing was
        sent and the Mac's own dialog has it now, instead of a card that just vanishes. It goes with OK, after
        TIME_RAN_OUT_SECONDS, or as soon as another card waits behind it."""
        await asyncio.gather(card, return_exceptions=True)  # the cancelled card's own cleanup closes it first
        if not device.has_boards():
            return
        said = await ask_on_device(f"perm:{sid}:late", TIME_RAN_OUT, ["OK"], TIME_RAN_OUT_SECONDS,
                                   name=watcher.names("claude").get(sid, "a chat"), still=lambda: len(open_cards) <= 1,
                                   review=False, extra={"other": False, "style": "refused"})
        if isinstance(said, Spoken):  # words over the notice answer nothing
            await watcher.say("Nothing was sent. Answer it on your Mac.")

    def answer_buttons(question: str) -> tuple[list[str], dict]:
        """Yes and No only for a yes-or-no question. An open one ("What should I do next?") gets one Reply button:
        hold and say your answer, which comes back as a draft to Send, Redo or Delete."""
        return (["Yes", "No"], {}) if yes_no(question) else ([], {"other_label": "Reply"})

    def answer_claude(sid: str, text: str) -> bool:
        """Your words for a chat whose turn ended on a question and still waits in its hook. The card on the beaver's
        screen wins: what you say while it is up answers that card, whatever other session waits longer."""
        if card_sid[0] and card_sid[0] in answers:
            sid = card_sid[0]
        future = answers.get(sid)
        if future is None or future.done():
            return False
        future.set_result(Spoken(text))
        return "draft" if sid.startswith(("draft:", "menu")) else True  # a draft only changed: nothing was sent

    commands.answer_claude = answer_claude
    async def clear_row(key: str, wait: int | None) -> None:
        """Hide on a row's panel. A finished or errored row leaves the list; a row that needs you is set aside until it
        asks something new (Dec 10), only for the wait the beaver showed (`wait`), and never while the beaver can
        still answer one of its permission requests. Hiding answers nothing."""
        source, _, sid = key.partition(":")
        session = watcher.session(source, sid) if sid else None
        if session is None:
            return
        if session.state in ("finished", "error"):
            await watcher.remove(source, sid)
        elif session.state == "waiting" and wait is not None and not (source == "claude" and gate.holds(sid)):
            if watcher.set_aside(source, sid, wait):  # no await until the chat's waits are forgotten too
                if source == "claude":
                    claude.forget_waits(sid)
                await watcher.publish()

    devin_pages: dict[str, str] | None = {} if devin_client is not None else None  # filled by the Devin poller

    async def open_row(key: str) -> None:
        """Open the chat or its terminal. Only an explicit tap takes keyboard focus."""
        source, _, sid = key.partition(":")
        bundle, tty = terminals.get(key, ("", ""))
        url = None
        if source == "claude":
            if re.fullmatch(r"[0-9a-f-]{36}", sid) and await asyncio.to_thread(
                    claude_entrypoint, claude.paths().get(sid)) == "claude-vscode":
                url = f"{EDITOR_SCHEME}://anthropic.claude-code/open?session={sid}"
            elif bundle:
                return await open_terminal(bundle, tty)
        elif source == "codex":
            if bundle and bundle != "com.openai.codex":
                return await open_terminal(bundle, tty)
            if re.fullmatch(r"[0-9a-f-]{36}", sid):
                url = f"codex://threads/{sid}"
        elif source == "antigravity":
            if bundle:
                return await open_terminal(bundle, tty)
        elif source == "devin" and devin_pages is not None:
            # Devin waits on you: its session page in your browser (Sahar, Dec 15). Opening a sleeping session wakes it.
            url = devin_pages.get(sid) or (f"https://app.devin.ai/sessions/{sid.removeprefix('devin-')}"
                                           if re.fullmatch(r"(devin-)?[0-9a-f]{32}", sid) else None)
            if url and not url.startswith("https://app.devin.ai/"):
                url = None
        if url is None:
            await watcher.say("I can't open that one from here. Open it on your Mac.")
            return
        if not DESKTOP:
            return
        process = await asyncio.create_subprocess_exec("/usr/bin/open", url)
        await process.wait()
        log.info("opened %s on the Mac", source)

    async def review_draft(sid: str, text: str, agent: str, name: str, *, key: str = "", source_card: str = "") -> str | None:
        """Your spoken words on the beaver's screen as a draft: Send them, Redo (hold and say it again), or Delete.
        The words to send, "" when you deleted them, None when nobody chose in time."""
        draft = text[:DRAFT_CHARS]  # what Send sends is exactly what the beaver shows (Codex, Dec 4)
        while True:
            draft_id = secrets.token_hex(6)
            extra = {"compact": True, "other_label": "Redo"}
            if source_card:
                extra["source_card"] = source_card
            choice = await ask_on_device(f"draft:{sid}", draft, ["Send", "Delete"], DRAFT_SECONDS, agent=agent,
                                         name=f"Your words for {name}" if name else "Your words",
                                         extra=extra, review=False, limit=DRAFT_CHARS, key=key, card_id=draft_id)
            source_card = draft_id  # Redo answers this draft, even if a different card is now on screen
            if isinstance(choice, Spoken):  # Redo, or words said over the draft: they replace it, nothing is sent
                draft = str(choice)[:DRAFT_CHARS]
                continue
            if choice == "Delete":
                return ""  # thrown away on purpose: whatever asked for these words is still there
            if choice is None:
                return None
            if choice == "Send":
                return draft
            draft = choice  # Redo: the new words replace the draft

    async def food_draft(text: str) -> str | None:
        """A food request is a draft first, like every spoken prompt (Dec 4): Send, Redo or Delete. A beaver
        that cannot show cards (the original firmware) has no draft to show: the request goes as before."""
        if not device.has_boards():
            return text
        return await review_draft("food", text, "DevinDash", "DevinDash")

    async def show_menu() -> None:
        """A tap on the beaver: the short commands as buttons, because short spoken words are hard to transcribe."""
        # Dec 2: no "What did I miss?" and no "Quiet alerts" (too close to Mute). Settings and pages act at once:
        # the 5 s undo is only for actions that leave the beaver (Send, Yes, Order, Open). A touch outside closes it.
        if "menu" in answers:  # a second swipe before the first card arrived: one control center, not two stacked
            return
        # "DevinDash": it orders again a past order (Dec 3); named for DevinDash, never "Reorder" (Dec 4).
        # No Focus (Dec 4: nobody can tell it from Mute): the beaver keeps quiet by itself while you are at the Mac.
        # Sound (Dec 15): three modes, one tile that moves to the next: talk, chime only, silent. The control center
        # stays on screen after it, the same card refreshed in place (Sahar, Dec 15: it went back to the last screen),
        # and closes on a touch outside. Home (Sahar, Dec 15), first and top left: the beaver's own screen.
        def labels() -> list[str]:
            tiles = ["Home", SOUND_LABELS[watcher.sound], VOLUME_LABELS[watcher.volume], "Usage"]
            return tiles + ["DevinDash"] if food else tiles

        async def again(answer: str) -> list[str] | None:
            # The sound and volume tiles act and stay; Home, Usage and DevinDash go somewhere (Dec 15).
            if answer in SOUND_LABELS.values():
                await watcher.set_sound(NEXT_SOUND[watcher.sound])
            elif answer in VOLUME_LABELS.values():
                await watcher.set_volume(NEXT_VOLUME[watcher.volume])
            else:
                return None
            return labels()

        choice = await ask_on_device("menu", "", labels(), MENU_SECONDS, agent="Busy Beaver", name="Control center",
                                     extra={"other": False, "dismissable": True, "instant": True}, review=False,
                                     again=again)
        if choice in ("Home", "Usage", "DevinDash"):
            await device.goto({"Home": "home", "Usage": "limits", "DevinDash": "hungry"}[choice])

    def limits_text() -> str:
        """The limits, said out loud: Claude's from the beaver's usage bridge, Codex's from the account."""
        view, parts = usage.view(), []
        if view:  # every number is what is used, like the screen: say so
            window = "its 5-hour limit" if view["window"] == "five hour" else "this week's limit"
            when = f", resets in {view['resets_in']}" if view["resets_in"] else ""
            parts.append(f"Claude has used {view['used']}% of {window}{when}")
            if view.get("fable") is not None:
                parts.append(f"Fable, {view['fable']}% of the week used")
        live = codex_limits.view() if codex_limits is not None else None
        if live:
            parts.append("Codex has used " + " and ".join(
                f"{int(round(w['used']))}% of {'the week' if w['label'] == 'wk' else '5 hours' if w['label'] == '5h' else w['label']}"
                for w in live))
        return ". ".join(p for p in parts if p) + "." if parts else "I don't have your limits right now."

    commands.limits_text = limits_text
    commands.reply_to = lambda key, text: row_text(key, text)
    commands.card_open = lambda: bool(card_sid[0]) and card_sid[0] != "menu"

    async def row_text(key: str, text: str) -> None:
        """"Say it" on a row's panel: your words as a draft first, then to that chat."""
        if not text:
            await watcher.say("Sorry, I did not catch that.")
            return
        source, _, sid = key.partition(":")
        session = watcher.session(source, sid)
        if session is None:
            await watcher.say("That chat is unavailable. Nothing sent.")
            return
        agent = {"claude": "Claude Code", "codex": "Codex", "devin": "Devin", "antigravity": "Antigravity"}.get(source, "the agent")
        sent = await review_draft(sid, text, agent, session.name, key=key)
        if sent:
            await deliver_text(key, sent)

    async def send_suggestion(key: str, wait: int | None) -> None:
        # The beaver already gave you time to undo. Only the Mac supplies the words (Dec 15).
        text = watcher.take_suggestion(key, wait)
        if not text:
            log.info("send_suggestion ignored for %r wait %s: stale or missing", key, wait)
            await watcher.say("That chat moved on. Nothing was sent.")  # never a silent no (Sol, Dec 16)
            return
        source, _, sid = key.partition(":")
        await deliver_text(key, text, still=lambda: (watcher.session(source, sid) is not None
                                                     and watcher.session(source, sid).wait == wait))
        await watcher.publish()

    def tab_prefix(title: str) -> str:
        """The start of the chat's tab label: Cursor cuts long titles with an ellipsis, so only the first words count."""
        return title[:14].rstrip()

    async def deliver_text(key: str, text: str, still=None) -> None:
        """Words you reviewed and sent. A chat waiting in its hook gets them; Devin gets them through its API; a chat
        at rest in Cursor is opened, and paste and Enter send them (the Codex app: copied, you paste). `still()`: the
        words are for one turn (a suggested reply): checked again right before they are typed."""
        source, _, sid = key.partition(":")
        future = answers.get(sid)
        if future is not None and not future.done():
            future.set_result(text)
            await watcher.say("Sent.")
            return
        # Not used: a rewake reaches the chat, but Claude rightly refuses it as a message from you (Claude Code marks
        # it "no human input", Dec 3 test). Kept off; the endpoint stays for that record.
        if REWAKE_DELIVERY and source == "claude" and await wake_chat(sid, text):
            # The chat's own background hook took the words and wakes it: no clipboard, no focus (Dec 3).
            name = watcher.names("claude").get(sid, "the chat")
            await watcher.update("claude", sid, name=name, state="working", quiet=True)
            await watcher.say(f"Sent to Claude Code on {name}.")
            return
        if source == "devin":
            if devin_client is None or not devin_answers:
                await watcher.say("Sending to Devin from the beaver is turned off.")
                return
            try:
                await devin_client.send_message(sid, text)
                await watcher.say("Sent to Devin.")
            except Exception:
                log.exception("could not send to Devin")
                await watcher.say("I could not reach Devin. Nothing was sent.", True)
            return
        if source == "antigravity" and antigravity_cli and re.fullmatch(r"[0-9a-f-]{36}", sid):
            if still is not None and not still():
                await watcher.say("That reply is out of date. Nothing was sent.")
                return
            await antigravity_cli_delivery(sid, text)
            return
        if not DESKTOP:
            await watcher.say("Copied. Paste it in the chat with Command V, then Enter.")
            return
        async with desktop_lock:  # one at a time: two deliveries would share the clipboard and the keyboard
            if still is not None and not still():  # the chat moved on while another delivery held the keyboard (Sol)
                await watcher.say("That reply is out of date. Nothing was sent.")
                return
            await desktop_delivery(key, source, sid, text)

    async def antigravity_cli_delivery(sid: str, text: str) -> None:
        """Resume an idle Antigravity conversation directly via `agy --conversation <id> -p=...`."""
        name = watcher.names("antigravity").get(sid, "Antigravity")
        await watcher.update("antigravity", sid, name=name, state="working", detail="", quiet=True)
        await watcher.say(f"Sent to Antigravity on {name}.")

        async def run_followup() -> None:
            try:
                proc = await asyncio.create_subprocess_exec(
                    str(antigravity_cli), "--conversation", sid, "--output-format", "stream-json",
                    "--disable-slash-commands", f"-p={text}",
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                stdout, stderr = await asyncio.wait_for(proc.communicate(), 600)
            except asyncio.TimeoutError:
                with suppress(ProcessLookupError):
                    proc.kill()
                await watcher.update("antigravity", sid, name=name, state="error", detail="Follow-up timed out")
                return
            except Exception:
                log.exception("could not resume Antigravity %s", sid[:8])
                await watcher.update("antigravity", sid, name=name, state="error", detail="Could not reach agy")
                return
            result = None
            for line in stdout.decode(errors="replace").splitlines():
                try:
                    evt = json.loads(line)
                except ValueError:
                    continue
                if isinstance(evt, dict) and evt.get("event") == "result" and isinstance(evt.get("result"), dict):
                    result = evt["result"]
            if proc.returncode == 0 and result and result.get("status") == "SUCCESS":
                reply = str(result.get("response") or "").strip()
                q = question_in(reply, context=True)
                if q:
                    await watcher.update("antigravity", sid, name=name, state="waiting", detail=q, fresh=True, message=reply)
                else:
                    await watcher.update("antigravity", sid, name=name, state="finished", detail="", message=reply)
            else:
                err = str((result or {}).get("error") or stderr.decode(errors="replace").strip() or "Follow-up failed")
                await watcher.update("antigravity", sid, name=name, state="error", detail=err[:120])

        task = asyncio.create_task(run_followup())
        background.add(task)
        task.add_done_callback(background.discard)

    desktop_lock = asyncio.Lock()

    async def desktop_delivery(key: str, source: str, sid: str, text: str) -> None:
        """Copy, open the chat, and (Claude Code in Cursor) type it into that chat's own box and press Return."""
        copy = await asyncio.create_subprocess_exec("/usr/bin/pbcopy", stdin=asyncio.subprocess.PIPE)
        await copy.communicate(text.encode())
        if source == "codex" and AUTO_SEND and AX_SEND.exists() and re.fullmatch(r"[0-9a-f-]{36}", sid):
            await codex_app_delivery(sid, text)
            return
        await open_row(key)
        # The chat's tab is open in Cursor now. scripts/ax_send (Swift, from Codex's review on Dec 3) finds that tab's own
        # "Message input" box, puts the cursor in it, pastes, checks the box holds exactly your words, then presses
        # Return; anything unsure and it refuses before typing. The old AppleScript (PASTE_AND_SEND) only when the
        # helper is not built. Both need macOS Accessibility for the app that runs the lab, once.
        if source == "claude" and AUTO_SEND:
            size_before = await asyncio.to_thread(file_size, claude.paths().get(sid))
            await asyncio.sleep(0.5)  # ax_send itself waits up to 8 s for the chat's box to load
            prefix = watcher.names("claude").get(sid, "")  # the full title: ax_send matches all Cursor shows of it
            if AX_SEND.exists():
                process = await asyncio.create_subprocess_exec(
                    str(AX_SEND), "send", prefix, text.strip(),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            else:
                process = await asyncio.create_subprocess_exec(
                    "/usr/bin/osascript", "-e", PASTE_AND_SEND, tab_prefix(prefix), text.strip()[:24],
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            try:
                out, err = await asyncio.wait_for(process.communicate(), 20)
            except asyncio.TimeoutError:
                process.kill()
                out, err = b"refused: timed out", b""
            result = out.decode().strip()
            if result == "sent":
                name = watcher.names("claude").get(sid, "the chat")
                if await asyncio.to_thread(reached_transcript, claude.paths().get(sid), size_before, text):
                    await watcher.say(f"Sent to Claude Code on {name}.")
                    return
                log.warning("auto send: pasted and Enter pressed, but the words are not in the session's transcript")
                await watcher.say("I pasted it, but it was not sent. Press Enter in the chat.")
                return
            log.warning("auto send did not run (%s)", (result or err.decode().strip())[:120])
        await watcher.say("Copied. Paste it in the chat with Command V, then Enter.")

    async def codex_app_delivery(sid: str, text: str) -> None:
        """The Codex app (Dec 3): its own link codex://threads/<id>?prompt=... opens the thread with your words already
        in its box. Its box cannot be read from outside, so Return is pressed only with the Codex app in front, and
        "Sent" only once the thread's history file has your words as a user message."""
        name = watcher.names("codex").get(sid, "the chat")
        rollout = await asyncio.to_thread(codex_rollout, sid)
        size_before = await asyncio.to_thread(file_size, str(rollout) if rollout else None)
        process = await asyncio.create_subprocess_exec(
            "/usr/bin/open", f"codex://threads/{sid}?prompt={urllib.parse.quote(text, safe='')}")
        await process.wait()
        await asyncio.sleep(3.0)  # the thread loads and the box gets its words and the cursor (2 s was too soon, Dec 3)
        result = ""
        for attempt in range(2):
            # A second Return only if the first did not arrive: had it sent, the box is empty and Return does nothing.
            press = await asyncio.create_subprocess_exec(str(AX_SEND), "enter", "com.openai.codex", name,
                                                         stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            out, _ = await press.communicate()
            result = out.decode().strip()
            if result != "sent":
                break
            if await asyncio.to_thread(reached_codex, rollout, size_before, text, 5.0 if attempt == 0 else 6.0):
                await watcher.say(f"Sent to Codex on {name}.")
                return
        log.warning("codex app delivery not confirmed (%s)", result[:80])
        await watcher.say("Not confirmed. Check the Codex chat on your Mac: if your words are in its box, press Enter.")

    devin_cards: set[str] = set()  # Devin sessions whose question has (or had) a decision card
    background: set[asyncio.Task] = set()  # cards being waited on, kept so they are not collected

    def same_wait(source: str, sid: str, wait: int) -> bool:
        """Still waiting on the question this card asked, not a newer one from the same session (Sol, Dec 16)."""
        session = watcher.session(source, sid)
        return session is not None and session.state == "waiting" and session.wait == wait

    async def devin_card(sid: str, name: str, question: str, wait: int) -> None:
        """A Devin session waits on you: Yes / No / Other on the beaver, and your answer goes to Devin's API."""
        try:
            labels, extra = answer_buttons(question)
            text = await ask_on_device(sid, question or "Devin is waiting for your answer.",
                                       labels, DEVIN_ANSWER_SECONDS, agent="Devin", name=name, extra=extra, wait=wait,
                                       still=lambda: same_wait("devin", sid, wait), key=f"devin:{sid}")
            if text:
                await devin_client.send_message(sid, text)
                await watcher.say(f"Sent to Devin on {name}.")
        except Exception:
            log.exception("could not send the answer to Devin")
            await watcher.say("I could not reach Devin. Nothing was sent.", True)
    choices: dict[str, tuple[asyncio.Future, list[str]]] = {}  # card id -> (the answer, its options)
    stills: dict[str, Callable[[], bool]] = {}  # card id -> is its question still waiting (Sol, Dec 16)
    card_sid: list[str] = [""]  # the session whose decision card is on the beaver now

    def choice_text(card_id: str, text: Spoken | DirectAnswer) -> bool:
        # Just like a button, answer this exact card, even if another one came to the front before the hold.
        future, _ = choices.get(card_id, (None, []))
        still = stills.get(card_id)
        if future is None or future.done() or (still is not None and not still()):
            return False  # answered or ended elsewhere since the hold began: "moved on", never a late reply
        if isinstance(text, DirectAnswer):
            _, card = open_cards[card_id]
            if not card.get("answer_limit") or not text.strip():
                return False
            text = DirectAnswer(text.strip()[:card["answer_limit"]])
        future.set_result(text)
        return True

    async def on_choose(card_id: str, index: int) -> None:
        future, labels = choices.get(card_id, (None, []))
        if future is not None and not future.done() and index == -1:
            future.set_result("")  # closed without a choice (a touch outside the control center's buttons)
        elif future is not None and not future.done() and 0 <= index < len(labels):
            future.set_result(labels[index])

    open_cards: dict[str, tuple[str, dict]] = {}  # cards waiting for an answer, oldest first
    aside: set[str] = set()  # cards put aside with Later: still waiting, but not on the screen (Dec 5 review)

    def on_top(sid: str) -> bool:
        """Cards you opened yourself: a draft of your words, the control center."""
        return sid.startswith("draft:") or sid == "menu"

    def next_card() -> tuple[str, dict] | None:
        """What goes on the screen when a card leaves it: your own card still open, else the oldest question that
        was not put aside. While the beaver is in the middle of something, questions wait (Dec 16)."""
        waiting = [c for cid, c in open_cards.items() if cid not in aside]
        own = next((c for c in reversed(waiting) if on_top(c[0])), None)
        return own if own is not None or watcher.cards_held() else waiting[0] if waiting else None

    async def card_hold(on: bool) -> None:
        """A beaver in the middle of something holds cards back, the questions here and the Watcher's cards. Let go,
        the oldest waiting question goes up first, then the next status card (Sol, Dec 16)."""
        if on or device.cards_held():
            return
        if device.current_choice_id() is None:
            under = next_card()
            if under is not None:
                card_sid[0] = under[0]
                await device.choice(under[1])
        await watcher.release_cards()

    async def later(card_id: str, back: bool) -> None:
        """Later on a card: it leaves the screen and the lab, so the next question shows and what you say on the board
        goes to a new task, not to it. Its row brings it back (back=True). Its answer still comes the same way."""
        if card_id not in open_cards:
            return
        if back:
            aside.discard(card_id)
            card_sid[0] = open_cards[card_id][0]
            await device.choice(open_cards[card_id][1])
            return
        aside.add(card_id)
        if device.current_choice_id() == card_id:
            under = next_card()
            card_sid[0] = under[0] if under is not None else ""
            await device.choice(under[1] if under is not None else None)

    async def hook_gone(request: Request, key: str, text: str) -> bool:
        """The hook that waited for this answer gave up (Claude Code ends it at 90 s): your words cannot go back that
        way. They are not dropped (Dec 3: four tries with Redo took longer than that): they go the way "Hold to reply"
        does, into the open chat, and the beaver says whether they arrived."""
        if not await request.is_disconnected():
            return False
        log.warning("the answer for %s came after its hook had gone: sending it like a reply", key[:15])
        task = asyncio.create_task(deliver_text(key, text))  # this request is over; the delivery is not
        background.add(task)
        task.add_done_callback(background.discard)
        return True

    async def ask_on_device(sid: str, question: str, labels: list[str], seconds: float,
                            agent: str = "Claude Code", name: str = "", still=None, extra: dict | None = None,
                            review: bool = True, limit: int = 300, key: str = "", wait: int | None = None,
                            again=None, card_id: str = "") -> str | None:
        """A decision card on the beaver: the question and its options as buttons. Your touch, or your spoken words,
        is the answer; None when nobody answered in time. `key`: the chat's row on the board ("claude:<id>"), for an
        agent's own question: the beaver's Later puts the card aside until that row is tapped (Dec 5 review).
        `again(answer)`: new labels when that answer acts and the card stays open (the control center's sound tile),
        refreshed in place under the same id so the screen never leaves it; None ends the card with that answer."""
        card_id = card_id or secrets.token_hex(6)
        future = asyncio.get_running_loop().create_future()
        answers[sid], choices[card_id] = future, (future, labels)
        if still is not None:
            stills[card_id] = still
        name = name or watcher.names("claude").get(sid, "a chat")
        # Dec 16: a row reply has no source card. Send its whole board title after "Your words for ".
        title_limit = len("Your words for ") + BOARD_TITLE_CHARS if extra and extra.get("compact") else 60
        card = {"type": "choice", "id": card_id, "agent": agent, "title": ascii_text(name)[:title_limit],
                "question": ascii_text(question)[:limit], "options": [ascii_text(l)[:40] for l in labels[:6]],  # six: the control center
                "other": True, **({"key": key} if key else {}), **(extra or {})}  # "other": hold to speak, your own words
        # A permission and a draft can also carry a row key. Only an agent's question takes free text.
        if key and review:
            card["answer_limit"] = limit
        if wait is not None and suggester is not None:
            card["wait"] = wait  # the device link adds a ready suggestion at show time (Dec 15)
        open_cards[card_id] = (sid, card)
        # A question never covers another question (a touch aimed at one would land on the other, and the older one
        # would run out unseen): it waits its turn. Your own cards (a draft, the control center) go on top.
        if on_top(sid):
            card_sid[0] = sid
            await device.choice(card)
        elif device.current_choice_id() is None and not watcher.cards_held():
            under = next_card()  # the oldest waiting question, which may be an older one than this (Sol, Dec 16)
            if under is not None:
                card_sid[0] = under[0]
                await device.choice(under[1])
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        try:
            while True:  # `still()` false: it was answered elsewhere (the Mac, Devin's site), so the card goes quietly
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                try:
                    result = await asyncio.wait_for(asyncio.shield(future), min(2.0, remaining))
                    if review and isinstance(result, Spoken):
                        # Spoken words are never sent blind (Dec 2): you see them, then Send, Redo or Delete.
                        sent = await review_draft(sid, result, agent, name, key=key, source_card=card_id)
                        if sent and still is not None and not still():
                            # The question ended while its draft was up (answered on the Mac or on Devin's site).
                            await watcher.say("That question moved on. Nothing sent.")
                            return None
                        if sent != "":
                            return sent
                        # Deleted: only the words go. The question is back on the screen (the draft's card closed
                        # onto it) and waits for a touch or new words, for the time it has left.
                        future = loop.create_future()
                        answers[sid], choices[card_id] = future, (future, labels)
                        if device.current_choice_id() == card_id:  # a newer card may be on top of it (Sol, Dec 16)
                            card_sid[0] = sid
                        continue
                    fresh = await again(result) if again is not None and isinstance(result, str) else None
                    if fresh is not None:  # Sahar, Dec 15: the card stays, with its new labels, for the next touch
                        labels = fresh
                        card["options"] = [ascii_text(l)[:40] for l in labels[:6]]
                        future = loop.create_future()
                        answers[sid], choices[card_id] = future, (future, labels)
                        if device.current_choice_id() == card_id:
                            await device.choice(card)
                        deadline = loop.time() + seconds
                        continue
                    return result
                except asyncio.TimeoutError:
                    if still is not None and not still():
                        return None
        except asyncio.TimeoutError:
            if agent == "Claude Code" and not on_top(sid) and not sid.startswith("perm:"):
                # The card goes, the question stays on the chat's row: tap it to read what it asked, then Reply
                # (Dec 3: the row said only "No answer here", so you could not tell what to answer).
                await claude.set_detail(sid, question)
            elif agent == "Codex" and watcher.state_of("codex", sid) == "waiting":
                await watcher.update("codex", sid, name=name, state="waiting", detail=question)
            elif agent == "Antigravity" and watcher.state_of("antigravity", sid) == "waiting":
                await antigravity.set_detail(sid, question)
            return None
        finally:
            choices.pop(card_id, None)
            stills.pop(card_id, None)
            if card_sid[0] == sid:
                card_sid[0] = ""
            if answers.get(sid) is future:
                answers.pop(sid, None)
            open_cards.pop(card_id, None)
            if card_id in aside:  # it closed while put aside: the beaver forgets it, and nothing on screen changes
                aside.discard(card_id)
                await device.later_gone(card_id)
            # Only the card on screen closes. Next: your own card still open under it, else the oldest question.
            shown = device.current_choice_id()
            if shown in (card_id, None):
                under = next_card()
                if under is not None:
                    card_sid[0] = under[0]
                await device.choice(under[1] if under is not None else None)

    @app.post("/hook/claude/stop")
    async def claude_stop(request: Request) -> Response:
        """Blocking Stop hook: a turn that ends on a question waits up to ANSWER_SECONDS for your spoken answer, which
        goes back to the same chat as {"decision": "block", "reason": ...}. Empty means the turn ends as usual."""
        payload, nonce = await hook_payload(request)
        question = question_in(payload.get("last_assistant_message"), context=True)
        sid = payload.get("session_id")
        if request.query_params.get("agent") == "codex":  # Codex's own Stop hook, in the same format as Claude's
            remember_terminal("codex", sid, payload)
            if not isinstance(sid, str) or not sid or not question or question == EYES:
                return Response(status_code=200)
            name = watcher.names("codex").get(sid) or os.path.basename(str(payload.get("cwd") or "").rstrip("/")) or "Codex"
            wait = await watcher.update("codex", sid, name=name, state="waiting", detail=CHOOSE_ON_SCREEN, fresh=True,
                                        message=payload.get("last_assistant_message"))
            labels, extra = answer_buttons(question)
            text = await ask_on_device(sid, question, labels, ANSWER_SECONDS, agent="Codex", name=name, extra=extra, wait=wait,
                                       still=lambda: same_wait("codex", sid, wait), key=f"codex:{sid}")
            if text is None or await hook_gone(request, f"codex:{sid}", text):
                return Response(status_code=200)
            await watcher.update("codex", sid, name=name, state="working", quiet=True)
            return signed_block(nonce, text)
        remember_terminal("claude", sid, payload)
        readable = bool(question) and question != EYES  # a question gets its card, background work or not
        wait = await claude.handle({**payload, "_beaver_choice": readable})
        if not isinstance(sid, str) or not sid or payload.get("agent_id") or not readable \
                or watcher.state_of("claude", sid) != "waiting":
            return Response(status_code=200)
        # Answered on the Mac meanwhile, or the chat ended: the card goes by itself.
        labels, extra = answer_buttons(question)
        text = await ask_on_device(sid, question, labels, ANSWER_SECONDS, extra=extra, wait=wait,
                                   still=lambda: same_wait("claude", sid, wait), key=f"claude:{sid}")
        if text is None:
            return Response(status_code=200)
        if await hook_gone(request, f"claude:{sid}", text):
            await claude.set_detail(sid, question)
            return Response(status_code=200)
        log.info("answered %s from the beaver", sid[:8])
        release_waiter(sid)  # the chat goes on with these words: its rewake hook from this turn is not needed
        name = watcher.names("claude").get(sid, "the chat")
        await watcher.update("claude", sid, name=name, state="working", quiet=True)  # it goes on with your words
        return signed_block(nonce, text)

    def signed_block(nonce: str | None, text: str) -> Response:
        """The Stop hook's answer, {"decision": "block", "reason": ...}: the same chat goes on with your words."""
        # reason: just your answer, for the chat to go on with. systemMessage: the same words shown to you in Claude Code,
        # labeled as the beaver's, since hook feedback is not drawn as your message (Dec 4: "it doesn't show up").
        body = json.dumps({"decision": "block", "reason": text, "systemMessage": f"From the beaver: {text}"}).encode()
        headers = {}
        if nonce:  # the hook prints only an answer signed for its own nonce
            headers["X-Beaver-Sig"] = hmac.new(secret.encode(), b"response:" + nonce.encode() + body, hashlib.sha256).hexdigest()
        return Response(content=body, media_type="application/json", headers=headers)

    def signed_antigravity_continue(nonce: str | None, text: str) -> Response:
        """Antigravity Stop hook output: strict protojson {"decision": "continue", "reason": ...}."""
        body = json.dumps({"decision": "continue", "reason": text}).encode()
        headers = {}
        if nonce:
            headers["X-Beaver-Sig"] = hmac.new(secret.encode(), b"response:" + nonce.encode() + body, hashlib.sha256).hexdigest()
        return Response(content=body, media_type="application/json", headers=headers)

    @app.post("/hook/antigravity/stop")
    async def antigravity_stop(request: Request) -> Response:
        """Blocking Stop hook for Antigravity CLI: waits up to ANSWER_SECONDS for your answer when a turn ends
        on a question, returning {"decision": "continue", "reason": ...} so the same session continues."""
        payload, nonce = await hook_payload(request)
        sid = payload.get("conversationId")
        remember_terminal("antigravity", sid, payload)
        last_message = await antigravity.last_message(payload)
        question = question_in(last_message, context=True)
        readable = bool(question) and question != EYES
        wait = await antigravity.handle({**payload, "_beaver_choice": readable, "_beaver_message": last_message})
        if not isinstance(sid, str) or not sid or not readable or watcher.state_of("antigravity", sid) != "waiting":
            return Response(status_code=200)
        name = watcher.names("antigravity").get(sid, "Antigravity")
        labels, extra = answer_buttons(question)
        text = await ask_on_device(sid, question, labels, ANSWER_SECONDS, agent="Antigravity", name=name, extra=extra,
                                   wait=wait, still=lambda: same_wait("antigravity", sid, wait), key=f"antigravity:{sid}")
        if text is None:
            return Response(status_code=200)
        if await hook_gone(request, f"antigravity:{sid}", text):
            await antigravity.set_detail(sid, question)
            return Response(status_code=200)
        log.info("answered antigravity %s from the beaver", sid[:8])
        await watcher.update("antigravity", sid, name=name, state="working", quiet=True)
        return signed_antigravity_continue(nonce, text)

    @app.get("/tts/{filename}")
    async def tts(filename: str, request: Request, token: str = "") -> FileResponse:
        if not allowed(request.headers.get("x-beaver-token") or token):
            raise HTTPException(401)
        if speaker is None or not _WAV.fullmatch(filename) or not (speaker.dir / filename).exists():
            raise HTTPException(404)
        return FileResponse(speaker.dir / filename, media_type="audio/wav")

    @app.websocket("/watch/ws")
    async def page_socket(ws: WebSocket, token: str = "") -> None:
        if not allowed(token):
            await ws.close(code=4401)
            return
        await ws.accept()
        pages.add(ws)
        try:
            await ws.send_json(page_state())
            while True:
                msg = await ws.receive_json()
                kind = msg.get("type") if isinstance(msg, dict) else None
                if kind == "tap":
                    await watcher.tap()
                elif kind == "brief":
                    await watcher.brief()
                elif kind == "say" and isinstance(msg.get("text"), str):
                    await commands.handle(msg["text"][:500])
                elif kind == "approval" and isinstance(msg.get("id"), str):
                    await commands.decide(msg["id"], str(msg.get("decision")))
                elif kind == "task_card" and task_manager is not None:
                    # Typed text never starts anything.
                    if msg.get("action") == "start":
                        await task_manager.accept(msg.get("id"))
                    elif msg.get("action") == "cancel" and task_manager.card and msg.get("id") == task_manager.card.id:
                        await task_manager.cancel()
                elif kind == "task" and task_manager is not None and isinstance(msg.get("id"), int):
                    if msg.get("action") == "stop":
                        await task_manager.stop_task(msg["id"])
                    elif msg.get("action") == "remove":
                        await task_manager.remove_worktree(msg["id"])
        except WebSocketDisconnect:
            pass
        except Exception:
            log.exception("watch page error")
        finally:
            pages.discard(ws)

    def proof(*parts: str) -> bytes:
        return hmac.digest(secret.encode(), ":".join(parts).encode(), "sha256")

    async def device_proves(ws: WebSocket) -> DeviceLink.Session | None:
        """The lab firmware never sends the secret (Dec 3: it rode in the URL, readable on the Wi-Fi). The lab sends a
        random challenge; the beaver answers with an HMAC of it under the secret and its own nonce; the lab answers
        with its HMAC, so the beaver also knows it found the real lab and not something else on the network."""
        server_nonce = secrets.token_hex(16)
        # Away mode (Dec 15): both proofs name the path. A device on the LAN proves "lan"; one through the public name
        # (Tailscale's proxy adds forwarding headers) proves "wss". A handshake relayed from one path to the other fails.
        path = "wss" if ingress(ws) == "wss" else "lan"
        await ws.send_json({"type": "challenge", "nonce": server_nonce})
        try:
            frame = await asyncio.wait_for(ws.receive(), HANDSHAKE_SECONDS)
            text = frame.get("text")
            if not isinstance(text, str) or len(text) > 1024 or len(text.encode()) > 1024:
                return None
            msg = json.loads(text)
            if not isinstance(msg, dict) or msg.get("type") != "auth":
                return None
            device_nonce, sent = msg.get("nonce"), msg.get("proof")
            if not isinstance(device_nonce, str) or not 16 <= len(device_nonce) <= 64:
                return None
            if not isinstance(sent, str) or not sent.isascii() or len(sent) != 64:
                return None
            if not hmac.compare_digest(sent, proof("device", path, server_nonce, device_nonce).hex()):
                return None
        except Exception:  # a timeout, bad JSON or a socket gone before it answered
            return None
        await ws.send_json({"type": "welcome", "proof": proof("server", path, device_nonce, server_nonce).hex()})
        return DeviceLink.Session(proof("session", path, server_nonce, device_nonce), path)

    handshake_slots = {"lan": asyncio.Semaphore(HANDSHAKES_PER_PATH), "wss": asyncio.Semaphore(HANDSHAKES_PER_PATH)}
    pending: dict[str, int] = {}  # handshakes in progress per sender

    def handshake_source(ws: WebSocket) -> tuple[str, str]:
        """The path, and who is knocking: the LAN peer, or through Funnel the address Tailscale's proxy appended last
        to X-Forwarded-For (anything before it the sender can write itself)."""
        if ingress(ws) != "wss":
            return "lan", f"lan:{getattr(ws.client, 'host', '?')}"
        chain = [part.strip() for part in ws.headers.get("x-forwarded-for", "").split(",") if part.strip()]
        return "wss", f"wss:{chain[-1] if chain else '?'}"

    @app.websocket("/ws")
    async def device_socket(ws: WebSocket, token: str = "") -> None:
        if token:  # the browser beaver on this Mac: the secret in the URL, as before
            # Only from this Mac: over the Wi-Fi a reusable secret in a URL is what the handshake replaced (Codex, Dec 3).
            if not allowed(token) or not on_this_mac(ws):
                await ws.close(code=4401)
                return
            await device.serve(ws, with_usage(watcher.snapshot()))
            return
        await ws.accept()
        # Refuse excess handshakes at once. Each path has its own slots, so strangers knocking on the public name
        # never lock out the beaver at home, and one sender holds at most 2 of them. A proved socket frees its slot
        # before serving (Dec 15, security review).
        path, source = handshake_source(ws)
        if handshake_slots[path].locked() or pending.get(source, 0) >= HANDSHAKES_PER_SOURCE:
            await ws.close(code=1013)
            return
        pending[source] = pending.get(source, 0) + 1
        try:
            async with handshake_slots[path]:
                auth = await device_proves(ws)
        finally:
            pending[source] -= 1
            if not pending[source]:
                del pending[source]
        if auth is None:
            log.warning("a device on %s did not prove the secret", source)
            await ws.close(code=4401)
            return
        if auth.remote and gate.enabled and not approvals_beyond:
            # Away mode was turned on after the service started with approvals: the start-up rule did not see it.
            # A beaver on the public path never answers a permission request without BEAVER_APPROVALS_LAN (Sol, Dec 15).
            gate.disable()
            print("Approvals are off now: a beaver connected through away mode. Set BEAVER_APPROVALS_LAN=true only "
                  "if you want approvals from anywhere, then restart.", flush=True)
        await device.serve(ws, with_usage(watcher.snapshot()), auth)

    return app


def start_devindash(mode: str, secret: str) -> str | None:
    """Run the DevinDash server (the repo, unchanged) next to the lab, on this Mac only. Returns its socket URL.

    replay: the repo's synthetic burrito conversation stands in for the DevinDash Bot: no Devin, no DoorDash.
            DEVINDASH_FIXTURE picks another fixture (a path, relative to the lab), e.g. e2e/data/devindash_replay_reorder.json.
    live:   the real DevinDash Bot on DEVIN_BOT_SESSION_ID.
    Only live with DEVINDASH_REAL_ORDERS=true can place real orders.
    It always starts its own server on a free port: an older one left running could be in another mode.
    Both run through the lab launcher (devindash_lab.py): the code, patched in memory so the beaver only reorders
    (Dec 3: past orders as buttons, a cart gets Order only as a checked reorder); nothing in the repo is written.
    The repo's own burrito fixture is not a reorder, so its cart now gets no Order button.
    """
    import atexit
    import subprocess

    # Dec 15: keep the secret argument for the demo scripts, but never put the device secret in a child URL.
    token = secrets.token_urlsafe(32)
    repo = LAB  # DevinDash is this repo's backend/serve.py
    run_dir = Path(os.getenv("BEAVER_RUN_DIR", LAB / "run"))  # checks use their own, never the live lab's
    run_dir.mkdir(exist_ok=True)
    args = [sys.executable, str(Path(__file__).with_name("devindash_lab.py")), str(repo / "backend")]
    if mode == "replay":
        fixture = Path(os.getenv("DEVINDASH_FIXTURE") or repo / "backend/tests/fixtures/burrito.json")
        args += ["--replay", str(fixture if fixture.is_absolute() else LAB / fixture)]
    real = mode == "live" and os.getenv("DEVINDASH_REAL_ORDERS", "").lower() == "true"
    # Only what DevinDash needs: its own .env supplies the keys, and nothing inherited can switch the dry run off.
    # No bytecode: nothing is written in the repo, not even __pycache__.
    env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", ""), "LANG": "en_US.UTF-8",
           "BEAVER_SECRET": token, "ORDERS_LOG": str(run_dir / "orders.jsonl"), "DRY_RUN": "false" if real else "true",
           "PYTHONDONTWRITEBYTECODE": "1"}
    if "MAX_ORDER_TOTAL" in os.environ:
        env["MAX_ORDER_TOTAL"] = os.environ["MAX_ORDER_TOTAL"]
    pid_file = run_dir / "devindash.pid"
    try:  # a DevinDash left behind by an earlier lab or test run: stop it, it may hold the secret on an open port
        old = int(pid_file.read_text())
        cmd = subprocess.run(["ps", "-p", str(old), "-o", "command="], capture_output=True, text=True).stdout
        if "devindash_lab" in cmd or "devindash_runner" in cmd or "backend/serve.py" in cmd:
            os.kill(old, 15)
    except (OSError, ValueError):
        pass
    # Dec 15: reserve the port for the lab's lifetime, even if the child exits before us.
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    fd = listener.fileno()
    env.update(PORT=str(port), BEAVER_DEVINDASH_FD=str(fd))
    with open(run_dir / "devindash.log", "a") as out:
        proc = subprocess.Popen(args, cwd=run_dir, env=env, pass_fds=(fd,), stdout=out, stderr=subprocess.STDOUT)
    atexit.register(listener.close)
    atexit.register(proc.terminate)
    pid_file.write_text(str(proc.pid))
    print(f"DevinDash: started from the repo in {mode} mode on 127.0.0.1:{port}, "
          f"{'REAL ORDERS' if real else 'dry run'} (log: run/devindash.log).", flush=True)
    return f"ws://127.0.0.1:{port}/ws?token={token}"


def ensure_secret(env_path: Path) -> str:
    """BEAVER_SECRET from backend/.env. Creates the file with a fresh secret when there is no .env at all."""
    load_dotenv(env_path)
    secret = os.getenv("BEAVER_SECRET", "")
    if not secret and not env_path.exists():
        secret = secrets.token_urlsafe(24)
        fd = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(f"BEAVER_SECRET={secret}\n")
        print(f"Created {env_path} with a new BEAVER_SECRET.", flush=True)
    if len(secret) < 16:
        raise SystemExit("Set BEAVER_SECRET in backend/.env to at least 16 characters.")
    return secret


def cli_version(path: Path | None) -> str:
    """'2.1.257 (Claude Code)': the CLI's own --version line, read once at lab start; '' when it does not answer."""
    if path is None:
        return ""
    try:
        import subprocess

        done = subprocess.run([str(path), "--version"], capture_output=True, text=True, timeout=15,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (done.stdout.strip().splitlines() or [""])[0]


def beyond_this_mac(host: str) -> str:
    """Why the device can reach us from outside this Mac, even with a loopback listener in away mode."""
    if os.getenv("BEAVER_REMOTE_HOST"):
        return "away mode is on"
    if host not in ("127.0.0.1", "localhost", "::1"):
        return "the server listens beyond this Mac"
    return ""


def task_settings(host: str, *, allow_dispatch: bool, devin_answers: bool) -> TaskSettings | None:
    """Voice tasks from the environment, or None (the default). BEAVER_TASKS turns them on, BEAVER_EASY_YES the
    yes cards; beyond this Mac both also need BEAVER_TASKS_LAN, like approvals. The CLIs are pinned now."""
    on = os.getenv("BEAVER_TASKS", "").lower() == "true"
    easy_yes = os.getenv("BEAVER_EASY_YES", "").lower() == "true"
    if easy_yes and not on:
        print("Easy yes is off: it answers tasks the lab started, so it needs BEAVER_TASKS=true too.", flush=True)
    if not on:
        return None
    reason = beyond_this_mac(host)
    if reason and os.getenv("BEAVER_TASKS_LAN", "").lower() != "true":
        print(f"Voice tasks and Easy yes are off because {reason}. Set BEAVER_TASKS_LAN=true only on a trusted network.",
              flush=True)
        return None
    if not (LAB / "targets.json").exists():
        print("Voice tasks are off: there is no targets.json (copy targets.example.json and list your repos).",
              flush=True)
        return None
    targets, default = load_targets(LAB / "targets.json")
    found = shutil.which("claude")
    claude = Pinned.at(found, cli_version(Path(found)) if found else "")
    codex_path = codex_cli()
    codex = Pinned.at(codex_path, cli_version(codex_path))
    agy_found = shutil.which("agy")
    antigravity = Pinned.at(agy_found, cli_version(Path(agy_found)) if agy_found else "")
    for name, pinned in (("Claude Code", claude), ("Codex", codex), ("Antigravity", antigravity)):
        log.info("tasks: %s %s", name, f"{pinned.path} {pinned.version}" if pinned else "not found")
    model = None
    if os.getenv("OPENAI_API_KEY"):
        from openai import AsyncOpenAI

        model = AsyncOpenAI(api_key=os.environ["OPENAI_API_KEY"], timeout=10.0, max_retries=0)
    print(f"Voice tasks: on, {len(targets)} repos, default {default or 'none'}. Easy yes: {'on' if easy_yes else 'off'}.",
          flush=True)
    return TaskSettings(
        run_dir=Path(os.getenv("BEAVER_RUN_DIR", LAB / "run")), targets=targets, default_alias=default, claude=claude,
        codex=codex, antigravity=antigravity, codex_model=os.getenv("BEAVER_CODEX_MODEL", CODEX_MODEL), model=model,
        easy_yes=easy_yes, allow_devin=allow_dispatch, devin_answers=devin_answers,
    )


V1 = os.getenv("BEAVER_V1", "true").lower() != "false"


PROBE_PORT = 8789
# IPv4Address.is_private includes loopback and reserved ranges too (Dec 15).
PROBE_NETWORKS = tuple(ipaddress.IPv4Network(net) for net in
                       ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16"))


def answer_probes(port: int) -> None:
    """Reply "busy-beaver-server <port>" to each "busy-beaver?" broadcast from a beaver on this network."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("0.0.0.0", PROBE_PORT))
    except OSError as exc:
        log.warning("cannot answer beavers looking for the lab (%s)", exc)
        return
    replies = deque(maxlen=5)  # one rolling second across all senders
    while True:
        try:
            data, sender = sock.recvfrom(64)
            if data.strip() != b"busy-beaver?":
                continue
            now = time.monotonic()
            if len(replies) == replies.maxlen and now - replies[0] < 1:
                continue
            address = ipaddress.IPv4Address(sender[0])
            if any(address in net for net in PROBE_NETWORKS):
                sock.sendto(f"busy-beaver-server {port}".encode(), sender)
                replies.append(now)
        except OSError:
            continue


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--demo", action="store_true", help="add two scripted Devin sessions")
    args = parser.parse_args()
    secret = ensure_secret(Path(__file__).resolve().parent / ".env")
    # Files made before the umask rule, or by hand, keep their mode: tighten them once at start (Sol, Dec 15).
    for path, mode in ((Path(__file__).resolve().parent / ".env", 0o600), (Path(os.getenv("BEAVER_RUN_DIR", LAB / "run")), 0o700)):
        with suppress(OSError):
            if path.resolve().stat().st_mode & 0o077:
                path.resolve().chmod(mode)
                print(f"Made {path.name} private to you.", flush=True)
    host, port = os.getenv("HOST", "127.0.0.1"), int(os.getenv("WATCH_PORT", "8788"))

    devin_client = None
    if args.demo:
        devin_client = DemoDevin()
    elif os.getenv("DEVIN_API_KEY") and os.getenv("DEVIN_ORG_ID"):
        from devin import DevinClient

        devin_client = DevinClient(
            os.getenv("DEVIN_BASE_URL", "https://api.devin.ai"), os.environ["DEVIN_API_KEY"], os.environ["DEVIN_ORG_ID"],
        )
    transcribe, router, suggester = None, None, None
    if os.getenv("OPENAI_API_KEY"):
        from openai import AsyncOpenAI
        from stt import LabSpeechToText

        stt = LabSpeechToText(
            AsyncOpenAI(api_key=os.environ["OPENAI_API_KEY"], timeout=20.0, max_retries=1),  # phone hotspots are slow
            os.getenv("STT_MODEL", "gpt-transcribe"), language=os.getenv("BEAVER_STT_LANGUAGE", "en"),
        )
        transcribe = stt.transcribe
        client = AsyncOpenAI(api_key=os.environ["OPENAI_API_KEY"], timeout=10.0, max_retries=0)
        router = Router(client)
        if os.getenv("BEAVER_SUGGEST", "true").strip().lower() != "false":
            suggester = ReplySuggester(client, model=os.getenv("BEAVER_SUGGEST_MODEL") or SUGGEST_MODEL)
    # Starting a real Devin session costs money, so voice dispatch stays off unless asked for.
    allow_dispatch = args.demo or os.getenv("ALLOW_DISPATCH", "").lower() == "true"
    # Devin's questions can be answered from the beaver unless ALLOW_DEVIN_ANSWERS=false (Sahar, Dec 17: answering
    # with a tap works from the first run). A reply can resume paid work, and it is always your own tap or words.
    devin_answers = args.demo or os.getenv("ALLOW_DEVIN_ANSWERS", "true").strip().lower() != "false"
    devin_exclude = frozenset(os.getenv("DEVIN_BOT_SESSION_ID", "").split(",")) - {""}
    # Approving Claude Code permission requests from the beaver: on unless BEAVER_APPROVALS=false (Sahar, Dec 17: a
    # tap on Yes works from the first run, on this Mac and on your own Wi-Fi, where the device has to be). Away mode
    # puts the device's socket on a public address, so there approvals still need BEAVER_APPROVALS_LAN=true.
    approvals = os.getenv("BEAVER_APPROVALS", "true").strip().lower() != "false"
    if approvals and os.getenv("BEAVER_REMOTE_HOST") and os.getenv("BEAVER_APPROVALS_LAN", "").lower() != "true":
        print("Approvals are off because away mode is on. Set BEAVER_APPROVALS_LAN=true only if you want approvals "
              "from anywhere.", flush=True)
        approvals = False
    approval_seconds = float(os.getenv("BEAVER_APPROVAL_SECONDS", str(WAIT_SECONDS)))

    logging.basicConfig()
    log.setLevel(logging.INFO)
    tasks = task_settings(host, allow_dispatch=allow_dispatch, devin_answers=devin_answers)
    sources = "Claude Code hooks and transcripts, Codex notify and rollouts, Antigravity hooks" + (
        ", Devin demo" if args.demo else ", Devin" if devin_client else "")
    print(
        f"Watcher  http://{host}:{port}/   Device  http://{host}:{port}/device   (./run.sh open adds the token)\n"
        f"Sources: {sources}. Voice in: {'on' if transcribe else 'off (no OPENAI_API_KEY), type instead'}.\n"
        f"Approvals from the beaver: {f'on, {approval_seconds:g} s to answer' if approvals else 'off'}. "
        f"Devin: {'answers on' if devin_answers else 'read-only'}, {len(devin_exclude)} session(s) never tracked (DevinDash Bot).",
        flush=True,
    )
    # DevinDash as a module: off by default (Dec 17: no food screens for someone who never connected Devin and DoorDash);
    # "live" uses the real Bot, still in dry run; "replay" (and the demo) simulates it with no Devin and no DoorDash.
    dash_mode = "replay" if args.demo else os.getenv("DEVINDASH", "off").lower()
    devindash_url = start_devindash(dash_mode, secret) if dash_mode in ("replay", "live") else None
    transcripts = Path(os.getenv("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser() / "projects"
    codex_home = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex").expanduser()
    app = create_watch_app(
        secret, speaker=SaySpeaker(), devin_client=devin_client, demo=args.demo, devindash_url=devindash_url,
        orders_test=not (dash_mode == "live" and os.getenv("DEVINDASH_REAL_ORDERS", "").lower() == "true"),
        doordash_file=Path(os.getenv("BEAVER_RUN_DIR", LAB / "run")) / "doordash.json" if dash_mode == "live" else None,
        allow_dispatch=allow_dispatch, transcribe=transcribe, approvals=approvals, approval_seconds=approval_seconds,
        approvals_beyond=os.getenv("BEAVER_APPROVALS_LAN", "").lower() == "true",
        tasks_beyond=os.getenv("BEAVER_TASKS_LAN", "").lower() == "true",
        devin_answers=devin_answers, devin_exclude=devin_exclude, router=router, suggester=suggester,
        triage=os.getenv("BEAVER_TRIAGE", "true").strip().lower() != "false",
        state_file=Path(os.getenv("BEAVER_RUN_DIR", LAB / "run")) / "sessions.json",
        transcripts=transcripts, codex_sessions=codex_home / "sessions", codex_index=codex_home / "session_index.jsonl",
        antigravity_root=Path.home() / ".gemini", antigravity_cli=shutil.which("agy"),
        smart_silence=os.getenv("BEAVER_SMART_SILENCE", "true").lower() != "false", idle_seconds=mac_idle_seconds,
        codex_limits=CodexLimits(codex_cli()),
        agent_day=AgentDay(transcripts, codex_home / "sessions", antigravity_root=Path.home() / ".gemini"),
        tasks=tasks,
        # v1 (Dec 1): no GitHub screens; BEAVER_V1=false brings Queue, The dam, Today and Night back.
        v1=V1, refresh_usage=True, github=GitHubWatch() if shutil.which("gh") and not V1 else None,
        orders_file=Path(os.getenv("BEAVER_RUN_DIR", LAB / "run")) / "orders.jsonl",
        meal_nudge=not V1 and os.getenv("BEAVER_MEAL_NUDGE", "true").lower() != "false",
        beaver=BeaverMood(quiet=quiet_hours()), screen_locked=mac_locked,
    )
    # Answer "where is the lab?" on the local network (UDP 8789) so a beaver finds this Mac when its address changes
    # (Dec 3). The answer is only the port: the beaver trusts a lab only after it proves the secret (device_proves).
    advertise = None
    if host not in ("127.0.0.1", "localhost", "::1"):
        threading.Thread(target=answer_probes, args=(port,), daemon=True).start()
        print(f"Answering beavers that look for the lab on UDP {PROBE_PORT}.")
    # Uvicorn's INFO logs include the WebSocket URL and its token.
    try:
        with suppress(KeyboardInterrupt):
            # Dec 15: both mics send 3,200 bytes, even 200 ms of PCM is 6,400. Watcher sends at most 500 characters.
            # proxy_headers off: the peer address stays the real one, so only Tailscale's proxy on loopback counts as
            # the public path (ingress), and a LAN peer cannot claim it with headers of its own (Sol, Dec 15).
            uvicorn.run(app, host=host, port=port, log_level="warning", ws_max_size=64 * 1024, proxy_headers=False)
    finally:
        if advertise is not None:
            advertise.terminate()


if __name__ == "__main__":
    main()
