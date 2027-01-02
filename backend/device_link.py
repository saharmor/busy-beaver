"""Send the beaver's screen and speech and handle its replies.

The firmware authenticates each JSON or PCM frame after welcome. The loopback browser uses the same
payloads without tags. DevinDash has its own socket and its frames are tagged only on the device link.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import time
import logging
import os
import unicodedata
import wave
from array import array
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from fastapi import WebSocket

from cache_watch import cache_left, warn_seconds
from devindash import DevinDashSession
from food_options import CLOSE as CLOSE_CHOICE, WORKING, DoorDashMemory, FirstUse, FoodChoices, ListFetch  # food-options prototype (Dec 3): DevinDash's options as buttons
from usage import device_usage
from watch import STAGE_SECONDS, duration, stage_of

log = logging.getLogger("beaver.watch")

# Watcher mood -> a mood the firmware can draw. "thinking" is the beaver at its laptop.
# "waiting" is never "listening": the firmware draws that mood as "Listening..." (its recording screen) and hides
# the caption, so the beaver looked like it was recording when a session only needed you. Idle shows "X needs you".
DEVICE_MOOD = {"working": "thinking", "waiting": "idle", "finished": "idle", "error": "error", "idle": "idle"}
SAMPLE_RATE, SAMPLE_WIDTH = 16_000, 2
FRAME_BYTES = SAMPLE_RATE * SAMPLE_WIDTH // 10  # 100 ms
MAX_PTT_BYTES = 15 * SAMPLE_RATE * SAMPLE_WIDTH
NO_EARS = "I can't hear yet. Voice needs a speech key on the Mac."
CARD_GONE = "That question moved on. Nothing sent."
DASH_BUSY = "DevinDash is open. Nothing sent. Try again after you close it."
SEND_SECONDS = 5.0
_FOLD = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", "…": "..."})


def ascii_text(text: str) -> str:
    """The device font has ASCII glyphs only: accents fold to the plain letter (cafe, not caf)."""
    plain = unicodedata.normalize("NFKD", text.translate(_FOLD))
    return "".join(c for c in plain if not unicodedata.combining(c)).encode("ascii", "ignore").decode()


def device_caption(snapshot: dict) -> str:
    card = snapshot.get("card")
    if card:
        # Status first: the caption is three short lines and a long tab title gets cut at the end.
        return f"{card['agent']} {card['status']}: {card['title']}"
    sessions = snapshot["sessions"]
    waiting = [s for s in sessions if s["state"] == "waiting"]
    if len(waiting) == 1:
        # The firmware has no impatient face, so the wait shows in the one line it does draw.
        stage = stage_of(snapshot["now"] - waiting[0]["since"])
        if stage >= 2:
            return f"{waiting[0]['tag']} waiting {int(STAGE_SECONDS[stage - 1] // 60)}+ min"
        return f"{waiting[0]['tag']} needs you"
    if waiting:
        return f"{len(waiting)} need you: {', '.join(s['tag'] for s in waiting[:3])}"
    errors = [s["tag"] for s in sessions if s["state"] == "error"]
    if errors:
        return f"{errors[0]} hit an error"
    if not sessions and snapshot.get("usage"):
        return device_usage(snapshot["usage"])  # nothing running: the beaver shows how much of the plan is left
    return ascii_text(snapshot["caption"]) or "No sessions"


def device_state(snapshot: dict) -> dict:
    return {
        "type": "state", "mood": DEVICE_MOOD[(snapshot.get("card") or {}).get("state") or snapshot["mood"]],
        "caption": ascii_text(device_caption(snapshot)),
        "items_count": 0, "total": None, "eta": None, "store": None, "items": [], "dry_run": False,
    }


ROW_TARGET_SECONDS = 30.0  # a "Say it" press is for the very next utterance only
BOARD_ROWS = 5  # two beside the beaver, three under it (each row is two lines: what, then where and who)
BOARD_TITLE_CHARS = 80


@dataclass(frozen=True)
class _Press:
    """Where this hold began. A later press and a slow transcription cannot change it."""
    held: str | None = None
    card: str | None = None
    task_card: str | None = None
    row: str | None = None
    agent: str | None = None
    presented: str | None = None  # the device's choice id, independent of the lab's current card
    food: FoodChoices | None = None
    rejection: str = ""


def board_footer(view: dict | None) -> str:
    """The usage line under the rows: 'Claude 29% of 5h | week 55% | Fable 79%'."""
    if not view:
        return ""
    short = {"five hour": "5h", "weekly": "the week"}[view["window"]]
    parts = [f"Claude {view['used']}% of {short}"]
    if view.get("week") is not None and view["window"] != "weekly":
        parts.append(f"week {view['week']}%")
    if view.get("fable") is not None:
        parts.append(f"Fable {view['fable']}%")
    return " | ".join(parts) + (" (old)" if view.get("stale") else "")


def board_usage(view: dict | None) -> list[dict]:
    """The usage bar: one group per agent, drawn with its logo. Claude for now (5h, week, Fable)."""
    if not view:
        return []
    tones = view.get("tones") or {}
    if view["window"] == "five hour":
        items = [{"label": "5h", "pct": view["used"], "tone": tones.get("used", "normal")}]
        if view.get("week") is not None:
            items.append({"label": "wk", "pct": view["week"], "tone": tones.get("week", "dim")})
    else:
        items = [{"label": "wk", "pct": view["used"], "tone": tones.get("used", "dim")}]
    if view.get("fable") is not None:
        items.append({"label": "Fable", "pct": view["fable"], "tone": tones.get("fable", "dim")})
    return [{"logo": "claude", "items": items, "stale": bool(view.get("stale"))}]


def codex_group(view: dict | None) -> list[dict]:
    """Codex in the usage bar, with its logo, when its session files recorded its limits."""
    if not view or not view.get("items"):
        return []
    return [{"logo": "codex", "items": view["items"][:2], "stale": bool(view.get("stale"))}]


def devin_group(view: dict | None) -> list[dict]:
    """Devin this month in the usage bar (devin_usage.DevinUsage.view): the amount, or a percent with DEVIN_LIMIT."""
    if not isinstance(view, dict) or not isinstance(view.get("used"), (int, float)):
        return []
    used, unit, limit = float(view["used"]), str(view.get("unit") or "acu"), view.get("limit")
    if isinstance(limit, (int, float)) and limit > 0:
        pct = max(0, min(100, round(used / limit * 100)))
        item = {"label": "month", "pct": pct, "tone": "over" if pct >= 90 else "ahead" if pct >= 70 else "normal"}
    else:  # no plan size: the amount itself, with no meter
        item = {"label": "month", "pct": 0, "tone": "normal",
                "value": f"${used:,.2f}" if unit == "usd" else f"{used:,.1f} ACUs"}
    return [{"logo": "devin", "items": [item], "stale": bool(view.get("stale"))}]


# The longest a beaver's card hold lasts, should its "let go" never arrive (a lost frame, a stuck screen).
HOLD_SECONDS = 60.0


def device_board(snapshot: dict) -> dict:
    """The lab firmware's screen: a headline, up to four session rows, the usage line and the finished card.

    Only a beaver that says {"board": true} in its hello gets this; the repo's firmware never sees it.
    `age` is in seconds when sent; the device keeps counting from there.
    """
    card = snapshot.get("card")
    # Agent time today: beside the beaver when nothing runs, else a small line under the rows when there is room.
    worked = snapshot.get("agent_time") or {}
    busy, peak = int(worked.get("busy", 0)), int(worked.get("peak", 0))
    today = (f"Today: {duration(busy)} of agent work" + (f", up to {peak} at once" if peak > 1 else "")) if busy >= 60 else ""
    headline = ascii_text(snapshot.get("caption") or "") or "No sessions"
    if not snapshot["sessions"] and busy >= 60:
        headline = f"{duration(busy)} agent work today"
    usage = board_usage(snapshot.get("usage")) + codex_group(snapshot.get("codex_usage")) + devin_group(snapshot.get("devin_usage"))
    if len(usage) > 1:  # two agents share one 320-pixel line: one-letter labels for the weekly limits
        short = {"Fable": "F"}  # "wk" stays "wk": a lone "W" was unclear (Dec 4)
        usage = [{**g, "items": [{**i, "label": short.get(i["label"], i["label"])} for i in g["items"]]} for g in usage]
    return {
        "type": "board", "show": True, "focus": bool(snapshot.get("focus")), "muted": bool(snapshot.get("muted")),
        "orders_test": bool(snapshot.get("orders_test")),  # food orders are a dry run: the cart says so before Order
        # Holds may name their target (ptt_start origin, card_id). A beaver that never saw this sends plain turns,
        # which an older service and the DevinDash relay behind it accept (Sol, Dec 16).
        "ptt_targets": True,
        # Cards wait their turn (Dec 16): the beaver says card_hold while you are in the middle of something and
        # card_away when a touch puts a card away. A beaver that never saw this sends neither.
        "card_queue": True,
        "beep": int(snapshot.get("beep") or 0),  # goes up when a chat's cache has 10 minutes left: one soft beep
        "beep2": int(snapshot.get("beep2") or 0),  # ... and at 5 minutes left: two beeps (cache_watch.py)
        # Chime only (Dec 15): the beaver plays its done chime when `chime` goes up, its needs-you chime on `chime2`.
        # Away mode (Dec 15): the Mac's public name, "" when off; the beaver keeps it for when no Mac answers on the LAN.
        "remote": ascii_text(snapshot.get("remote") or "")[:200],
        "sound": snapshot.get("sound") or "talk", "volume": snapshot.get("volume") or "high",
        "chime": int(snapshot.get("chime") or 0),
        "chime2": int(snapshot.get("chime2") or 0),
        "cache_warn": warn_seconds(),  # rows turn orange with this many seconds of cache left
        "headline": headline,
        "today": today,
        "rows": [
            {"title": ascii_text(s["name"])[:BOARD_TITLE_CHARS], "tag": ascii_text(s["tag"])[:14], "agent": s["agent"],
             # The project only (Dec 15, Sahar): the row's logo already says which agent.
             "where": ascii_text(s.get("repo") or s["tag"].lower())[:40],
             "state": s["state"], "age": max(0, int(snapshot["now"] - s["since"])),
             "cache": cache_left(s, snapshot["now"]),  # seconds of Claude's prompt cache left; 0: none to watch
             "detail": ascii_text(s.get("detail") or "")[:160], "key": s["id"],
             "wait": int(s.get("wait") or 0),  # Hide and Send both name the wait they saw (Dec 15)
             **({"suggestion": s["suggestion"]} if s.get("suggestion") else {})}
            for s in snapshot["sessions"][:BOARD_ROWS]
        ],
        "footer": ascii_text(board_footer(snapshot.get("usage"))),
        "usage": usage,
        "card": {
            "agent": ascii_text(card["agent"]), "title": ascii_text(card["title"])[:90],
            "key": card.get("key", ""), "where": ascii_text(card.get("where", ""))[:40],
            "status": ascii_text(card["status"]), "state": card["state"], "id": int(card["id"]),
        } if card else None,
        "idle": snapshot.get("idle"),  # the idle screens, built by idle_views.idle_board (already ASCII and trimmed)
        # The agents a new task may go to: the main screen's New task button and its agent buttons. Empty: tasks off.
        "tasks": [agent for agent in snapshot.get("tasks") or [] if agent in TASK_AGENTS],
        # The beaver's mood, the dam and the chomp count (beaver_mood.py). A firmware without it ignores the key.
        **({"beaver": snapshot["beaver"]} if snapshot.get("beaver") else {}),
    }


TASK_CHOICE = "task:"  # a task card shown as a decision card on a lab-firmware beaver: its choice id starts with this
TASK_AGENTS = ("claude", "codex", "devin", "antigravity")  # what a beaver's {"type": "task_agent", "agent": ...} may name


def task_choice(card: dict | None, under: dict | None) -> dict:
    """The lab's task card as the v1 firmware's decision card. A start card is the New task confirmation: the agent in
    the header, "New task - <repo>", the readback without its hold as the question, Start (its 3 s undo, like every
    answer that reaches an agent), Cancel (at once) and a Redo talk button. A commit or yes card: Yes and Not now.
    With the card gone, the card that was under it comes back, if any."""
    if not card:
        return under or {"type": "choice", "id": None}
    if card.get("kind") == "start":
        alias = card.get("alias") or ""
        return {"type": "choice", "id": TASK_CHOICE + str(card["id"]), "agent": card.get("agent") or "Busy Beaver",
                "title": f"New task - {alias}" if alias else "New task",
                "question": card.get("question") or card.get("text") or card.get("detail") or "",
                "options": ["Start", card.get("cancel") or "Cancel"], "other": True, "other_label": "Redo"}
    return {"type": "choice", "id": TASK_CHOICE + str(card["id"]), "agent": "Busy Beaver",
            "title": card.get("title") or "New task", "question": card.get("text") or card.get("detail") or "",
            "options": ["Yes", card.get("cancel") or "Cancel"], "other": False}


FOOD_OPEN_SHOWN = "Your past orders"  # what the working screen says was asked for, on the DevinDash page
FIRST_STATE_SECONDS = 3.0  # DevinDash sends its state first on a new socket; none by then: the page stays as it is
FOOD_WORKING = WORKING  # until DevinDash says how it is going
HIDE_BOARD = {"type": "board", "show": False}  # DevinDash owns the screen: the lab firmware draws its captions


def speak_header(speak_id: int, text: str, alert: bool) -> dict:
    return {
        "type": "speak", "id": speak_id, "text": ascii_text(text), "audio_url": None,
        "stream": True, "source": "agent", "alert": alert,
    }


def speech_volume() -> float:
    """BEAVER_VOLUME from 0 to 1 scales the lab's speech on the device (1, the default, is the repo's loudness)."""
    try:
        return min(1.0, max(0.0, float(os.getenv("BEAVER_VOLUME", "1"))))
    except ValueError:
        return 1.0


def wav_pcm(path: Path) -> bytes:
    """16 kHz mono 16-bit PCM from a WAV, made louder for the device speaker when the repo helper is there,
    then scaled by BEAVER_VOLUME."""
    with wave.open(str(path), "rb") as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (SAMPLE_RATE, 1, SAMPLE_WIDTH):
            raise ValueError("expected 16 kHz mono 16-bit audio")
        samples = array("h", wav.readframes(wav.getnframes()))
    try:
        from speech import _louder  # the repo's own loudness boost
        samples = _louder(samples)
    except ImportError:
        pass
    volume = speech_volume()
    if volume < 1.0:
        samples = array("h", (int(s * volume) for s in samples))
    return samples.tobytes()


class DeviceLink:
    class Session:
        """One proved socket (Dec 15). Text and PCM share a sequence in each direction."""

        def __init__(self, key: bytes, path: str):
            self.key = key
            self.remote = path == "wss"
            self.sent = self.received = 0

        def _tag(self, direction: bytes, counter: int, payload: str | bytes) -> bytes:
            text = isinstance(payload, str)
            prefix = direction + (b"t" if text else b"b") + counter.to_bytes(8, "big")
            mac = hmac.new(self.key, prefix, "sha256")
            mac.update(payload.encode() if text else payload)
            return mac.digest()[:16]

        async def send(self, ws: WebSocket, frame: dict | bytes) -> None:
            payload = frame if isinstance(frame, bytes) else json.dumps(frame, separators=(",", ":"), ensure_ascii=False)
            tag = self._tag(b"s", self.sent, payload)
            if isinstance(payload, bytes):
                await ws.send_bytes(tag + payload)
            else:
                await ws.send_text(tag.hex() + payload)
            self.sent += 1

        def verify(self, wire: str | bytes) -> str | bytes | None:
            text = isinstance(wire, str)
            size = 32 if text else 16
            if len(wire) < size:
                return None
            sent, payload = wire[:size], wire[size:]
            tag = self._tag(b"d", self.received, payload)
            if text:  # compare the lowercase spelling, including malformed non-ASCII input
                sent, tag = sent.encode(), tag.hex().encode()
            if not hmac.compare_digest(sent, tag):
                return None
            self.received += 1
            return payload

    def __init__(
        self,
        *,
        on_tap: Callable[[], Awaitable[None]],
        on_utterance: Callable[..., Awaitable[object]],
        say: Callable[[str], Awaitable[None]],
        held_id: Callable[[], str | None] = lambda: None,
        on_dash_return: Callable[[], Awaitable[None]] | None = None,
        transcribe: Callable[[bytes], Awaitable[str]] | None = None,
        devindash_url: str | None = None,
        route: Callable[[str], Awaitable[str]] | None = None,
        voice: Callable[[str], Awaitable[bytes | None]] | None = None,
        dash_idle_exit: float = 30.0,
        on_card: Callable[[str, dict, Callable[[int], bool]], Awaitable[None]] | None = None,
        on_dismiss: Callable[[], Awaitable[None]] | None = None,
        on_choose: Callable[[str, int], Awaitable[None]] | None = None,
        on_choice_text: Callable[[str, str], bool] | None = None,
        on_answer_text: Callable[[str, str], bool] | None = None,
        on_mute: Callable[[], Awaitable[None]] | None = None,
        on_open_row: Callable[[str], Awaitable[None]] | None = None,
        on_row_text: Callable[[str, str], Awaitable[None]] | None = None,
        on_clear_row: Callable[[str, int | None], Awaitable[None]] | None = None,
        on_send_suggestion: Callable[[str, int | None], Awaitable[None]] | None = None,
        on_later: Callable[[str, bool], Awaitable[None]] | None = None,
        on_menu: Callable[[], Awaitable[None]] | None = None,
        muted: Callable[[], bool] = lambda: False,
        first_use: FirstUse | None = None,
        on_food_draft: Callable[[str], Awaitable[str | None]] | None = None,
        doordash: DoorDashMemory | None = None,
        wall: Callable[[], float] = time.time,
        on_task_text: Callable[[str, str], Awaitable[None]] | None = None,
        on_task_redo: Callable[[str, str], Awaitable[None]] | None = None,
        on_ordered: Callable[[str, bool], Awaitable[None]] | None = None,
        on_bag_off: Callable[[], Awaitable[None]] | None = None,
        on_card_hold: Callable[[bool], Awaitable[None]] | None = None,
        on_card_away: Callable[[int], Awaitable[None]] | None = None,
    ):
        """on_card(kind, message, played): a beaver's confirm_hold or cancel for the lab's task card, with played(id)
        saying whether that same beaver played speech id to the end (its speak_done). muted(): DevinDash's voice is
        silenced (the lab passes Mute or Focus). first_use: the food card explains itself until it has been used once.
        on_task_text(agent, words): a hold that began on the New task screen's agent button (its "task_agent"); None
        when voice tasks are off. on_task_redo(card id, words): words said over the task start card (its Redo).
        on_ordered(eta, revised): DevinDash placed a real order (never a dry run), or gave it a new arrival
        (`revised`): the beaver holds a takeout bag. on_bag_off():
        a tap on the bag put it down."""
        self._on_ordered = on_ordered
        self._on_bag_off = on_bag_off
        self._dash_mood: dict[WebSocket, tuple[str, str]] = {}  # DevinDash's last mood and arrival on each beaver
        self._muted = muted
        self._first_use = first_use
        self._doordash = doordash  # the real orders Devin read (live DevinDash), for the DevinDash page
        self._wall = wall
        self._load_pending = doordash is not None  # Dec 15: only live DevinDash has a saved list
        self._on_food_draft = on_food_draft  # your food request as a draft: the words to send, or ""/None for nothing
        self._on_card = on_card
        self._played: dict[WebSocket, set[int]] = {}  # speech ids each beaver reported played
        self._task_card: dict | None = None  # the lab's task card, while one is up
        self._say = say
        self._dash_url = devindash_url
        self._route = route
        self._voice = voice
        self._dash_idle_exit = dash_idle_exit
        self._dash: dict[WebSocket, DevinDashSession] = {}  # devices that are ordering food right now
        self._food: dict[WebSocket, FoodChoices] = {}  # food-options prototype: the options card on each ordering beaver
        self._fetch = ListFetch()  # the lab's request for your past orders, one for every beaver and session
        self._dash_starting: set[WebSocket] = set()
        # A beaver on the public path may answer task cards only with BEAVER_TASKS_LAN (watch_serve sets this, Dec 15).
        self.remote_tasks = True
        # Real orders on (watch_serve sets this): only the beaver itself, with its hold and undo, may confirm one. The
        # browser stand-in orders right after its hold (Sol, Dec 15).
        self.real_orders = False
        self._page_probe: set[WebSocket] = set()  # a swipe onto the food page is looking for a list it already has
        self._page_tap: dict[WebSocket, bool | None] = {}  # a tap during that look, including its Refresh flag
        self._held_id = held_id
        self._on_dash_return = on_dash_return
        self._heard_ids: dict[WebSocket, set[str]] = {}     # requests each beaver has read out
        self._on_tap = on_tap
        self._on_dismiss = on_dismiss
        self._on_choose = on_choose
        self._on_choice_text = on_choice_text
        self._on_answer_text = on_answer_text
        self._on_mute = on_mute
        self._on_open_row = on_open_row
        self._on_row_text = on_row_text
        self._on_clear_row = on_clear_row
        self._on_send_suggestion = on_send_suggestion
        self._on_later = on_later  # (card id, back): Later put a card aside, or its row brought it back
        self._on_card_hold, self._on_card_away = on_card_hold, on_card_away
        # Beavers in the middle of something, each with its own time limit: new cards wait (Dec 16).
        self._holding: dict[WebSocket, asyncio.TimerHandle] = {}
        self._on_menu = on_menu
        self._on_task_text, self._on_task_redo = on_task_text, on_task_redo
        self._choice: dict | None = None  # the decision card up now, sent again to a beaver that says hello
        self._on_utterance = on_utterance
        self._transcribe = transcribe
        self._clients: dict[WebSocket, asyncio.Lock] = {}
        self._auth: dict[WebSocket, DeviceLink.Session] = {}
        self._streaming: set[WebSocket] = set()
        self._boards: set[WebSocket] = set()  # beavers running the lab firmware, which draws the session rows
        self._board: dict | None = None
        self._state: dict | None = None
        self._card: dict = {"type": "agent_card", "agent": None}
        self._tasks: set[asyncio.Task] = set()

    async def _send(self, ws: WebSocket, frames: list[dict | bytes]) -> None:
        lock = self._clients.get(ws)
        if lock is None:
            return
        auth = self._auth.get(ws)

        async def deliver() -> None:
            async with lock:
                for frame in frames:
                    if auth is not None:  # assign counters in wire order, including speech and DevinDash
                        await auth.send(ws, frame)
                    elif isinstance(frame, bytes):
                        await ws.send_bytes(frame)
                    else:
                        await ws.send_json(frame)

        try:
            # A device that stops reading must not stall everyone else (or the hooks waiting on an announcement).
            await asyncio.wait_for(deliver(), SEND_SECONDS)
        except Exception as exc:
            log.warning("device %s dropped: send failed (%s)", getattr(ws.client, "host", "?"), type(exc).__name__)
            self._drop(ws)
            self._spawn(self._close_quietly(ws))

    def _drop(self, ws: WebSocket) -> None:
        self._clients.pop(ws, None)
        self._auth.pop(ws, None)
        self._page_probe.discard(ws)
        self._page_tap.pop(ws, None)
        self._dash_mood.pop(ws, None)
        self._streaming.discard(ws)
        self._boards.discard(ws)
        self._heard_ids.pop(ws, None)
        self._played.pop(ws, None)
        if ws in self._holding:  # a beaver that left mid-action holds nothing back
            self._card_hold(ws, False)

    def _card_hold(self, ws: WebSocket, on: bool) -> None:
        """One beaver's hold: it lasts until that beaver lets go, leaves, or HOLD_SECONDS pass, each on its own."""
        held = bool(self._holding)
        lease = self._holding.pop(ws, None)
        if lease is not None:
            lease.cancel()
        if on:
            self._holding[ws] = asyncio.get_running_loop().call_later(HOLD_SECONDS, self._card_hold, ws, False)
        if bool(self._holding) != held and self._on_card_hold is not None:
            # Never wait here on the cards and lines a release lets go: the next hold must be read (Sol, Dec 16).
            self._spawn(self._on_card_hold(bool(self._holding)))

    def cards_held(self) -> bool:
        """A beaver is in the middle of something: new cards and questions wait."""
        return bool(self._holding)

    def ordering(self) -> bool:
        """A beaver is ordering food: DevinDash has it, so no task card goes up."""
        return bool(self._dash or self._dash_starting)

    async def card(self, frame: dict) -> None:
        """The lab's task card, or {"type": "card", "id": None} once it is gone. Only a change is sent. A lab-firmware
        beaver gets it as a decision card (task_choice): the v1 firmware draws no "card" frame (Dec 5: a spoken task
        was read back with nothing on the screen to start it)."""
        shown = frame if frame.get("id") else None
        if shown == self._task_card:
            return
        self._task_card = shown
        for ws in list(self._clients):
            if ws not in self._dash:
                await self._send(ws, [task_choice(shown, self._choice_frame()) if ws in self._boards else frame])

    @staticmethod
    async def _close_quietly(ws: WebSocket) -> None:
        try:
            await ws.close(code=1011)
        except Exception:
            pass

    async def goto(self, view: str) -> None:
        """Show one of the swipe pages on every lab beaver ("limits", "hungry"), or its own screen ("home")."""
        for ws in list(self._boards):
            if ws not in self._dash:
                await self._send(ws, [{"type": "goto", "view": view}])

    def has_boards(self) -> bool:
        """A lab-firmware beaver is connected: one that draws cards (the repo's firmware does not)."""
        return bool(self._boards)

    async def later_gone(self, card_id: str) -> None:
        """A card put aside with Later closed (answered on the Mac, or its time ran out): the beavers forget it."""
        for ws in list(self._boards):
            if ws not in self._dash:
                await self._send(ws, [{"type": "later_gone", "id": card_id}])

    def current_choice_id(self) -> str | None:
        """The id of the card on the beavers now, None when there is none."""
        return self._choice.get("id") if isinstance(self._choice, dict) else None

    def _choice_frame(self) -> dict | None:
        """The card up now as it goes out. A card with a deadline ("expires_at", on time.time()) carries the time
        left instead ("left_ms"), worked out at each send: a card shown late (it waited behind another) or sent again
        to a beaver that reconnects counts down to the same moment the Mac does."""
        card = self._choice
        if card and "wait" in card and self._board:
            # A queued question may have its reply by the time it reaches the screen (Dec 15).
            for row in self._board["rows"]:
                if row["key"] == card["key"] and row["wait"] == card["wait"] and row.get("suggestion"):
                    return {**card, "suggestion": row["suggestion"]}
        if not isinstance(card, dict) or "expires_at" not in card:
            return card
        frame = {k: v for k, v in card.items() if k != "expires_at"}
        frame["left_ms"] = max(0, int((card["expires_at"] - time.time()) * 1000))
        return frame

    async def choice(self, card: dict | None) -> None:
        """Show a decision card on every lab beaver ({"type": "choice", "id", "agent", "title", "question",
        "options"}, and "key", its chat's board row, on an agent's question), or close it with None."""
        self._choice = card
        message = self._choice_frame() if card is not None else {"type": "choice", "id": None}
        for ws in list(self._boards):
            if ws not in self._dash:
                await self._send(ws, [message])

    def mark_heard(self, request_id: str) -> None:
        """A held request was just read out: each beaver that got the speech (not one busy with DevinDash) heard it."""
        for ws in self._streaming:
            if ws not in self._dash:
                self._heard_ids.setdefault(ws, set()).add(request_id)

    async def state(self, snapshot: dict) -> None:
        self._state = device_state(snapshot)
        # Which agent the card is about, for a logo. Not in the firmware's protocol: the firmware ignores unknown types.
        card = snapshot.get("card") or {}
        agent_card = {"type": "agent_card", "agent": card.get("agent"), "title": card.get("title"), "status": card.get("status")} \
            if card else {"type": "agent_card", "agent": None}
        frames: list[dict | bytes] = [self._state]
        if agent_card != self._card:
            self._card = agent_card
            frames.append(agent_card)
        self._board = device_board(snapshot)
        for ws in list(self._clients):
            if ws not in self._dash:  # while ordering, the screen belongs to DevinDash
                await self._send(ws, frames + [self._board] if ws in self._boards else frames)

    async def speak(self, speak_id: int, text: str, alert: bool, pcm: bytes | None) -> None:
        """Stream one utterance to every device. Without audio there is nothing the firmware would accept."""
        if not pcm:
            return
        prefix = speak_id.to_bytes(4, "little")
        frames: list[dict | bytes] = [speak_header(speak_id, text, alert)]
        frames += [prefix + pcm[i:i + FRAME_BYTES] for i in range(0, len(pcm), FRAME_BYTES)]
        frames.append({"type": "speak_end", "id": speak_id})
        for ws in list(self._streaming):
            if ws not in self._dash:
                await self._send(ws, frames)

    async def _start_dash(self, ws: WebSocket, turn: int, text: str) -> bool:
        """Hand a food request (your words) to DevinDash. True when the lab should not answer it itself."""
        pcm = await self._voice(text) if self._voice else None
        if not pcm:
            return False
        opened = await self._open_dash(ws, text)
        if opened is None:
            return True
        session, food = opened
        if ws in self._boards:
            # A card of the lab's own goes (it comes back after DevinDash; a touch on it now would reach DevinDash), and
            # the lab firmware gets the facts for its food working screen.
            # The working screen at once (Dec 4, live Devin: the screen stayed black until DevinDash's first state, and a
            # touch on the black screen looked like a frozen beaver): DevinDash's own states replace this one.
            await self._send(ws, [HIDE_BOARD] + ([CLOSE_CHOICE] if self._choice else []) + [food.status(), FOOD_WORKING])
        log.info("handing a food request to DevinDash")
        await session.say(turn, pcm)
        return True

    async def _open_dash(self, ws: WebSocket, shown: str, page: bool = False,
                         quiet: bool = False) -> tuple[DevinDashSession, FoodChoices] | None:
        """A DevinDash session for this beaver, nothing said to it yet. `shown`: what the working screen says you asked
        for. `page`: opened by the DevinDash page (FoodChoices.plan_page). None when DevinDash is not reachable (said
        on the beaver unless `quiet`) or the beaver left meanwhile."""
        session: DevinDashSession | None = None
        # Reorder prototype: DevinDash's frames pass through `food`, which adds the past-orders card (or a refusal).
        food = FoodChoices(lambda frames: self._send(ws, frames), lambda t, pcm: session.say(t, pcm), self._voice,
                           self._transcribe, fold=ascii_text, asked=shown,
                           to_dash=lambda frame: session.from_device(frame), end=lambda: session.close(),
                           first_use=self._first_use, doordash=self._doordash, wall=self._wall, fetch=self._fetch, page=page)

        async def end() -> None:
            if self._dash.get(ws) is session:  # only this session's own exit, never a newer one's
                self._dash.pop(ws, None)
                self._food.pop(ws, None)
            had_food_card = food.close()  # nothing more from the food card to this beaver
            self._maybe_load_orders()
            if ws in self._clients:
                board = [self._board] if ws in self._boards and self._board else []
                # The food card goes with DevinDash; a card of the lab's own comes back in its place.
                card = [self._choice_frame()] if self._choice else [CLOSE_CHOICE] if had_food_card else []
                await self._send(ws, [m for m in (self._state, self._card, self._task_card) if m] + card + board)
                if self._on_dash_return:
                    await self._on_dash_return()

        session = DevinDashSession(
            self._dash_url, lambda frames: self._send(ws, self._hushed(self._placed(ws, food.frames(frames)))), end,
            idle_exit=self._dash_idle_exit,
            # The food card, or the loading screen, waits for you: DevinDash's idle exit waits with it.
            holding=lambda: food.shown or food.loading,
            notice=lambda text: self._say(text, True),
        )
        if not await session.open():
            if not quiet:
                await self._say("DevinDash is not running.")
            return None
        if ws not in self._clients:  # the device left while DevinDash was being reached
            await session.close()
            return None
        self._dash[ws] = session
        self._food[ws] = food
        return session, food

    async def _food_close(self, ws: WebSocket) -> None:
        """Cancel or Close on any DevinDash screen: DevinDash is told to discard, then the beaver goes back to the
        agents at once (Dec 4: minutes on "Removing the cart" after Cancel is a bad experience; every
        screen needs a way out). Nothing is left behind: the relay sends Devin the discard the moment it reads the
        cancel and stays up without us, so Devin empties the cart in the background. While your past orders load there
        is nothing to discard: Close only leaves, and the list lands in DevinDash for the next time the page opens. The
        same once the list is on the card, which has no Close: that Close was meant for the loading screen it replaced
        (Sol, Dec 9: a cancel there set Devin discarding nothing for a minute)."""
        session = self._dash.get(ws)
        if session is None:
            return
        food = self._food.get(ws)
        if food is None or not (food.loading or food.menu is not None):
            try:
                await session.from_device({"type": "cancel"})
            except Exception:
                pass
        await session.close()

    def _maybe_load_orders(self) -> None:
        """Dec 15: wait for the first beaver and a free conversation. Reconnects never spend another message."""
        if not self._load_pending or not self.has_boards() or self.ordering():
            return
        self._load_pending = False
        page = self._doordash.page(self._wall())
        if self._dash_url and self._voice and not page["signed_out"] and page["stale"] and not self._fetch.listing:
            self._spawn(self._load_orders())

    async def _load_orders(self) -> None:
        """Use the page's list request without giving DevinDash a beaver, even on exit."""
        async def discard(frames: list) -> None:
            pass

        async def receive(frames: list) -> None:
            food.frames(frames)  # only the normal board tick carries the saved rows to the screen
            if not food.loading:
                await session.close()

        async def end() -> None:
            if self._fetch.owner is food:
                self._fetch.finish()
            food.close()

        session = DevinDashSession(self._dash_url, receive, end, max_seconds=7 * 60)
        food = FoodChoices(discard, session.say, self._voice, None, end=session.close, page=True,
                           doordash=self._doordash, wall=self._wall, fetch=self._fetch)
        if not await session.open():
            return
        if await session.first_state(FIRST_STATE_SECONDS) is None:
            await session.close()
            return
        if self.ordering() or self._fetch.listing:  # a tap or spoken request got there first
            self._load_pending = not self._fetch.listing  # wait for the conversation to end
            await session.close()
            return
        plan = food.plan_page(refresh=True)
        if plan in ("fetch", "wait"):
            await food.open_page(plan)
        else:
            await session.close()  # no words over a cart or a conversation

    def _dash_started(self, ws: WebSocket) -> None:
        self._dash_starting.discard(ws)
        self._maybe_load_orders()

    async def _food_page(self, ws: WebSocket, tap: bool, refresh: bool | None = None) -> None:
        """Dec 15: newer firmware leaves the page up on a swipe and distinguishes Refresh from a tap on the list."""
        if not tap and refresh is not None:
            return
        if tap and ws in self._page_probe:
            self._page_tap[ws] = refresh  # Sol, Dec 15: a tap during the swipe's look must not be lost
            return
        if not self._dash_url or self._voice is None or ws not in self._clients or ws in self._dash \
                or ws in self._dash_starting:
            return
        signed_out = self._doordash is not None and self._doordash.read().get("signed_out") is True
        if not tap and (signed_out or self._fetch.resting(time.monotonic())):
            return
        self._dash_starting.add(ws)
        if not tap:
            self._page_probe.add(ws)
        try:
            opened = await self._open_dash(ws, FOOD_OPEN_SHOWN, page=True, quiet=not tap)
            if opened is None:
                self._fetch.failed = time.monotonic()
                return
            session, food = opened
            state = await session.first_state(FIRST_STATE_SECONDS)
            plan = food.plan_page(self._page_tap.get(ws, refresh)) if state is not None else None
            if plan is None:  # DevinDash said nothing: back to the page as it was
                self._fetch.failed = time.monotonic()
                await session.close()
                return
            # Dec 15: "fetch" speaks a request to DevinDash, and "wait" can do so once it is free.
            # Leave the page's hint and saved rows in place until a tap.
            if not tap and ws not in self._page_tap and plan not in ("show", "as_is"):
                await session.close()
                return
            if ws in self._boards:
                # DevinDash's screen from here; a card of the lab's own comes back after it (as in _start_dash).
                await self._send(ws, [HIDE_BOARD] + ([CLOSE_CHOICE] if self._choice else []))
            await food.open_page(plan)
        finally:
            self._dash_started(ws)
            self._page_probe.discard(ws)
            self._page_tap.pop(ws, None)

    def _placed(self, ws: WebSocket, frames: list) -> list:
        """Watch DevinDash's states for the moment a real order is placed: once per order, never for a dry run."""
        for frame in frames:
            if isinstance(frame, dict) and frame.get("type") == "state" and isinstance(frame.get("mood"), str):
                eta = str(frame.get("eta") or "")
                before, self._dash_mood[ws] = self._dash_mood.get(ws, ("", "")), (frame["mood"], eta)
                if frame["mood"] != "ordered" or frame.get("dry_run") is not False:
                    continue
                if before[0] != "ordered":
                    if self._doordash is not None:
                        self._doordash.mark_stale()
                    if self._on_ordered is not None:
                        self._spawn(self._on_ordered(eta, False))
                elif self._on_ordered is not None and eta and eta != before[1]:
                    self._spawn(self._on_ordered(eta, True))  # Devin revised the arrival
        return frames

    def _hushed(self, frames: list) -> list:
        """DevinDash's frames with its voice silenced while Mute is on (Dec 4: muted, the beaver still spoke every
        DevinDash line). Same length of silence, so its lines stay on screen as long and speak_done comes as before."""
        if not self._muted():
            return frames
        return [f[:4] + bytes(len(f) - 4) if isinstance(f, bytes) and len(f) > 4 else f for f in frames]

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _start_turn(self, ws: WebSocket, msg: dict, selection: tuple[str, str, float] | None
                          ) -> _Press | FoodChoices | DevinDashSession:
        """Only an untargeted turn may go to the live relay. Its owner keeps every frame through end or cancel."""
        session = self._dash.get(ws)
        origin = msg.get("origin")
        if origin == "card" or "card_id" in msg:
            # The card id alone says where these words go: a selection left by an unsent hold is dropped, not used.
            card = msg.get("card_id")
            if not isinstance(card, str) or not card or origin not in (None, "card"):
                return _Press(rejection=CARD_GONE)
            food = self._food.get(ws) if session is not None else None
            if food is not None and food.accepts_voice(card):
                session.touch()
                return _Press(presented=card, food=food)
            # A lab card: a DevinDash page still opening, or connected but not yet showing, may never take the
            # screen, so whether it did is decided after speech (_answer_card), not at the press (Sol, Dec 16).
            return _Press(presented=card)
        if selection is not None or origin is not None:
            if selection is None:
                return _Press(rejection="That selection expired. Nothing sent.")
            target, name, selected_at = selection
            row = target == "row_target"
            if origin not in (None, "row" if row else "task") or time.monotonic() - selected_at >= ROW_TARGET_SECONDS:
                return _Press(rejection="That selection expired. Pick the chat again. Nothing sent." if row else
                              "That selection expired. Pick the agent again. Nothing started.")
            # DevinDash may own the screen by release, or a page that was opening may have failed: _heard decides.
            return _Press(row=name) if row else _Press(agent=name)
        if session is not None:
            food = self._food.get(ws)
            if food and await food.from_device(msg):
                session.touch()
                return food
            await session.from_device(msg)
            return session
        # Older firmware sends only a turn number over a card. Keep its press snapshot and command routing.
        task = self._task_card if ws in self._boards else None
        redo = task.get("id") if task and task.get("kind") == "start" else None
        return _Press(self._held_id(), self.current_choice_id(), redo)

    async def _answer_card(self, ws: WebSocket, turn: int, press: _Press, text: str) -> None:
        card = press.presented
        assert card is not None
        if not text:
            await self._say("Sorry, I did not catch that.")
        elif press.food is not None:
            if self._food.get(ws) is not press.food or not press.food.accepts_voice(card):
                return await self._reject_turn(ws, turn, CARD_GONE)
            return await press.food.show_draft(turn, text)  # the food card clears its own transcript
        elif ws in self._dash or ws in self._dash_starting:
            return await self._reject_turn(ws, turn, DASH_BUSY)
        elif card.startswith(TASK_CHOICE):
            task = self._task_card
            if not task or task.get("kind") != "start" or card != TASK_CHOICE + str(task["id"]) or not self._on_task_redo:
                return await self._reject_turn(ws, turn, CARD_GONE)
            await self._on_task_redo(task["id"], text)
        elif not self._on_choice_text or not self._on_choice_text(card, text):
            return await self._reject_turn(ws, turn, CARD_GONE)
        await self._clear_turn(ws, turn)

    async def _reject_turn(self, ws: WebSocket, turn: int, reason: str) -> None:
        # Lab speech is muted on a beaver in DevinDash. Give that beaver a visible answer too.
        await self._clear_turn(ws, turn, rejected=True)
        await self._say(reason)

    async def _clear_turn(self, ws: WebSocket, turn: int, *, rejected: bool = False) -> None:
        # Never paint a lab state over a food session that opened during the hold.
        state = [self._state] if self._state and ws not in self._dash else []
        transcript = {"type": "transcript", "turn": turn, "text": ""}
        if rejected:
            transcript["rejected"] = True
        await self._send(ws, [transcript, *state])

    async def _heard(self, ws: WebSocket, turn: int, pcm: bytes, press: _Press) -> None:
        if press.rejection:
            return await self._reject_turn(ws, turn, press.rejection)
        if self._transcribe is None:
            if press.presented or press.agent is not None or press.row is not None:
                return await self._reject_turn(ws, turn, NO_EARS)
            await self._say(NO_EARS)
        else:
            text = ""
            try:
                # Under 0.3 s is a touch, not words: the speech service rejects it (400), so it is not sent at all.
                text = (await self._transcribe(pcm)).strip() if len(pcm) >= SAMPLE_RATE * SAMPLE_WIDTH * 3 // 10 else ""
            except Exception as exc:
                log.warning("Transcription failed (%s)", type(exc).__name__)
                if "Timeout" in type(exc).__name__ or "Connection" in type(exc).__name__:
                    # Not your voice: the speech service did not answer in time. Say so, and nothing else happens.
                    await self._say("The network is slow. Try again.")
                    await self._clear_turn(ws, turn)
                    return
            # local log only: what speech-to-text made of the hold, and how much audio it got
            log.info("heard: %r (%.1f s of audio)", text, len(pcm) / (SAMPLE_RATE * SAMPLE_WIDTH))
            if text:
                await self._send(ws, [{"type": "transcript", "turn": turn, "text": ascii_text(text)}])
            if press.presented is not None:
                await self._answer_card(ws, turn, press, text)
                return
            if ws in self._dash_starting or ws in self._dash:
                if press.row is not None or press.agent is not None:
                    return await self._reject_turn(ws, turn, DASH_BUSY)
                return  # a food request from this beaver is already on its way to DevinDash
            if press.agent is not None:
                # Held on an agent of the New task screen: these words are a task for that agent, nothing else.
                if self._on_task_text is not None:
                    await self._on_task_text(press.agent, text)
                else:
                    return await self._reject_turn(ws, turn, "Voice tasks are off. Nothing started.")
                await self._clear_turn(ws, turn)
                return
            if press.row is not None:
                if press.row and self._on_row_text is not None:
                    await self._on_row_text(press.row, text)
                else:
                    return await self._reject_turn(ws, turn, "That chat is unavailable. Nothing sent.")
                await self._clear_turn(ws, turn)
                return
            if press.task_card is not None and self._on_task_redo is not None and self._task_card \
                    and self._task_card.get("id") == press.task_card:
                await self._on_task_redo(press.task_card, text)  # said over the New task card (Redo): it replaces the task
                await self._clear_turn(ws, turn)
                return
            # Words said over a draft are its Redo, never a new food request (a draft is the one compact card).
            redo = isinstance(self._choice, dict) and bool(self._choice.get("compact")) and \
                self._choice.get("id") == press.card
            wants_food = bool(text and not redo and self._dash_url and self._route and await self._route(text) == "food")
            if wants_food and self._on_food_draft is not None:
                # Your words as a draft first, like every spoken prompt (Dec 4): only Send hands them to DevinDash.
                words = await self._on_food_draft(text)
                if words and ws in self._clients and ws not in self._dash and ws not in self._dash_starting:
                    self._dash_starting.add(ws)
                    try:
                        if await self._start_dash(ws, turn, words):
                            return  # DevinDash has the conversation now
                        await self._say("DevinDash did not get that. Try again.")
                    finally:
                        self._dash_started(ws)
                await self._clear_turn(ws, turn)
                return
            if wants_food:
                self._dash_starting.add(ws)
                try:
                    if await self._start_dash(ws, turn, text):
                        return  # DevinDash has the conversation now
                finally:
                    self._dash_started(ws)
            # An empty utterance still gets an answer ("did not catch that"), so a hold is never met with silence.
            held = press.held
            await self._on_utterance(text, {
                "held_at_press": held, "heard": held is not None and held in self._heard_ids.get(ws, set()),
                "card_at_press": press.card, "card_now": self.current_choice_id(),
                "ms": len(pcm) * 1000 // (SAMPLE_RATE * SAMPLE_WIDTH),
            })
        # Clear the heard line and redraw: the firmware keeps showing the transcript while its mood is
        # "thinking", which is also our mood for "sessions are working".
        await self._clear_turn(ws, turn)

    async def serve(self, ws: WebSocket, snapshot: dict, auth: Session | None = None) -> None:
        if auth is None:  # the loopback browser still speaks plain JSON and PCM
            await ws.accept()
        else:
            self._auth[ws] = auth
        log.info("device %s connected", getattr(ws.client, "host", "?"))
        self._clients[ws] = asyncio.Lock()
        recording = bytearray()
        selection: tuple[str, str, float] | None = None  # row or task agent for the very next hold on this socket
        owner: _Press | FoodChoices | DevinDashSession | None = None
        turn = 0
        try:
            self._state = self._state or device_state(snapshot)
            self._board = self._board or device_board(snapshot)
            await self._send(ws, [m for m in (self._state, self._card, self._task_card) if m])
            while True:
                frame = await ws.receive()
                if frame["type"] == "websocket.disconnect":
                    break
                msg = frame.get("bytes")
                if msg is None:
                    msg = frame.get("text") or ""
                if auth is not None:
                    msg = auth.verify(msg)
                    if msg is None:
                        await ws.close(code=4401)
                        break
                if isinstance(msg, str):
                    try:
                        msg = json.loads(msg)
                    except ValueError:
                        continue
                    if not isinstance(msg, dict):
                        continue
                kind = msg.get("type") if isinstance(msg, dict) else None
                refresh = msg.get("refresh") if kind == "food_page" and isinstance(msg.get("refresh"), bool) else None
                # Count even ignored frames, but never record or forward a remote mic turn (Dec 15).
                if auth is not None and auth.remote and (isinstance(msg, bytes) or kind in ("ptt_start", "ptt_end", "ptt_cancel")):
                    continue
                # Nor answer a task card from the public path without BEAVER_TASKS_LAN, even one made before away mode
                # was turned on (Sol, Dec 15). DevinDash's own Order and Cancel go on below.
                if auth is not None and auth.remote and not self.remote_tasks and ws not in self._dash and (
                        kind == "task_agent" or (kind in ("confirm_hold", "cancel") and self._task_card is not None)
                        or (kind == "choose" and str(msg.get("id", "")).startswith(TASK_CHOICE))):
                    continue
                # The card queue's own messages, before DevinDash takes the rest: they never reach it (Dec 16).
                if kind == "answer_text":  # the desktop beaver's typed answer: like a mic turn, never from the public path
                    if ws not in self._dash and self._on_answer_text and not (auth is not None and auth.remote) \
                            and isinstance(msg.get("id"), str) and isinstance(msg.get("text"), str):
                        self._on_answer_text(msg["id"], msg["text"])
                    continue
                if kind == "card_hold" and isinstance(msg.get("on"), bool):
                    self._card_hold(ws, msg["on"])
                    continue
                if kind == "card_away" and type(msg.get("id")) is int:
                    if self._on_card_away is not None:
                        self._spawn(self._on_card_away(msg["id"]))
                    continue
                # A Send counted down on a row's panel can go out after DevinDash took the screen: it is still yours.
                if kind == "send_suggestion" and isinstance(msg.get("key"), str):
                    wait = msg.get("wait") if type(msg.get("wait")) is int else None
                    if self._on_send_suggestion is not None:
                        self._spawn(self._on_send_suggestion(msg["key"], wait))
                    continue
                # A page open can finish between any two frames, even between row_target and ptt_start.
                if kind == "row_target" and isinstance(msg.get("key"), str):
                    selection = (kind, msg["key"], time.monotonic())
                    continue
                if kind == "task_agent" and msg.get("agent") in TASK_AGENTS:
                    selection = (kind, msg["agent"], time.monotonic())
                    continue
                if kind == "ptt_start":
                    if type(msg.get("turn")) is not int:
                        continue
                    if owner is not None and not isinstance(owner, _Press):
                        await owner.from_device({"type": "ptt_cancel", "turn": turn})
                    turn, recording = msg["turn"], bytearray()
                    selected, selection = selection, None
                    owner = await self._start_turn(ws, msg, selected)
                    continue
                if isinstance(msg, bytes) or kind in ("ptt_end", "ptt_cancel"):
                    if kind is not None and msg.get("turn", turn) != turn:
                        continue
                    if isinstance(owner, _Press):
                        if isinstance(msg, bytes):
                            recording += msg
                            if len(recording) > MAX_PTT_BYTES:
                                await ws.close(code=1009)
                                break
                        elif kind == "ptt_end":
                            self._spawn(self._heard(ws, turn, bytes(recording), owner))
                    elif owner is not None:
                        await owner.from_device(msg)
                    if kind is not None:
                        owner, recording = None, bytearray()
                        if kind == "ptt_cancel":
                            selection = None
                    continue
                session = self._dash.get(ws)
                if session is not None:  # non-voice controls belong to the current session
                    if kind == "hello":
                        continue
                    if auth is None and self.real_orders and kind == "confirm_hold":
                        self._spawn(self._say("Real orders only from the beaver itself. Nothing was ordered."))
                        continue
                    if ws in self._page_probe and (kind == "food_open" or (kind == "food_page" and msg.get("tap") is True)):
                        self._page_tap[ws] = refresh
                        continue
                    if kind in ("cancel", "food_close"):
                        # Leave now, DevinDash discards on its own (_food_close).
                        self._spawn(self._food_close(ws))
                        continue
                    food = self._food.get(ws)  # food-options prototype: except what answers the options card
                    if food and await food.from_device(msg):
                        session.touch()  # DevinDash never sees it, but you are not idle
                    else:
                        await session.from_device(msg)
                    continue
                if kind == "hello" and msg.get("stream") is True:
                    self._streaming.add(ws)
                    if msg.get("board") is True:
                        self._boards.add(ws)
                    # The firmware drops text that arrives before its hello, so the screen sent on accept may be
                    # lost: send it again now, or the beaver shows "Waiting for state" until the next change.
                    again = [m for m in (self._state, self._card, task_choice(self._task_card, None) if ws in self._boards and self._task_card else self._task_card, self._choice_frame()) if m]
                    await self._send(ws, again + ([self._board] if ws in self._boards and self._board else []))
                    self._maybe_load_orders()
                elif kind == "tap":
                    self._spawn(self._on_tap())
                elif kind == "choose" and isinstance(msg.get("id"), str) and msg["id"].startswith(TASK_CHOICE) \
                        and isinstance(msg.get("index"), int) and self._on_card is not None and self._task_card:
                    # The task card as a decision card: Start (or Yes) is the hold, the other button the cancel.
                    # The card shows the whole readback, so reading it counts as hearing it (Dec 5: the spoken line
                    # takes 6 to 7 s, and a Start that beat it was refused, the card stuck on "Sending...").
                    answer = "confirm_hold" if msg["index"] == 0 else "cancel"
                    self._spawn(self._on_card(answer, {"id": msg["id"][len(TASK_CHOICE):]}, lambda speech: True))
                elif kind == "choose" and self._on_choose is not None and isinstance(msg.get("id"), str) \
                        and isinstance(msg.get("index"), int):
                    self._spawn(self._on_choose(msg["id"], msg["index"]))  # an option touched on a decision card
                elif kind == "food_close":
                    # Close on a DevinDash screen whose session is already over: show the agents again.
                    again = [m for m in (self._state, self._card, task_choice(self._task_card, None) if ws in self._boards and self._task_card else self._task_card, self._choice_frame()) if m]
                    await self._send(ws, again + ([self._board] if ws in self._boards and self._board else []))
                elif kind in ("food_page", "food_open"):
                    # The DevinDash page came up ({"tap": false}) or was tapped; older firmware sends food_open on a tap.
                    self._spawn(self._food_page(ws, kind == "food_open" or msg.get("tap") is True, refresh))
                elif kind == "bag_off" and self._on_bag_off is not None:
                    await self._on_bag_off()
                elif kind == "menu" and self._on_menu is not None:
                    self._spawn(self._on_menu())  # a tap on the beaver: Focus, Mute, What did I miss? as buttons
                elif kind in ("later", "bring") and self._on_later is not None and isinstance(msg.get("id"), str):
                    self._spawn(self._on_later(msg["id"], kind == "bring"))  # Later on a card, or its row tapped
                elif kind == "clear_row" and self._on_clear_row is not None and isinstance(msg.get("key"), str):
                    wait = msg.get("wait") if type(msg.get("wait")) is int else None
                    self._spawn(self._on_clear_row(msg["key"], wait))  # "Hide" on a row's panel
                elif kind == "open_row" and self._on_open_row is not None and isinstance(msg.get("key"), str):
                    self._spawn(self._on_open_row(msg["key"]))  # "Open on Mac" on a row's panel
                elif kind == "mute_toggle" and self._on_mute is not None:
                    self._spawn(self._on_mute())  # swipe up: total silence on or off
                elif kind == "dismiss" and self._on_dismiss is not None:
                    self._spawn(self._on_dismiss())  # swipe down: quiet the reminders of what is waiting now
                elif kind == "speak_done" and isinstance(msg.get("id"), int):
                    played = self._played.setdefault(ws, set())
                    played.add(msg["id"])
                    if len(played) > 64:
                        played.discard(min(played))
                elif kind in ("confirm_hold", "cancel") and self._on_card is not None and self._task_card is not None:
                    # Outside DevinDash these answer the lab's task card, and only one this beaver played the line of.
                    self._spawn(self._on_card(kind, msg, lambda speech, ws=ws: speech in self._played.get(ws, ())))
        except Exception:
            log.exception("device client error")
        finally:
            log.info("device %s disconnected", getattr(ws.client, "host", "?"))
            self._drop(ws)
            if ws in self._dash:
                await self._dash[ws].close()
