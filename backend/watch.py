"""Watcher core: tracks agent sessions from any source and says when one needs you or is done.

Also keeps the wait clocks (how long agents were kept waiting today, and how impatient the beaver is)
and a short log of what happened, for the brief.
"""
from __future__ import annotations

import asyncio
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass

STATES = ("working", "waiting", "finished", "error")
# Lower sorts first: the beaver's mood follows the most urgent session.
URGENCY = {"waiting": 0, "error": 1, "working": 2, "finished": 3}
# Impatience: stage 1 the moment a session waits, 2 after two minutes, 3 after six.
STAGE_SECONDS = (0.0, 120.0, 360.0)
REMINDER_SECONDS = 300.0  # the one spoken reminder for a session that still waits on you
SPEAK_MILESTONES = False  # the hourly "N hours of agent work" lines (off in v1)
REPEAT_WINDOW = 120.0
CARD_SECONDS = 6.0
AGENTS = {"claude": "Claude Code", "devin": "Devin", "codex": "Codex"}
# Spoken lines say the agent, then the session's name (the tab title).
_LINES = {
    "waiting": "{agent} needs you on {name}.",
    "finished": "{agent} finished {name}.",
    "error": "{agent} hit an error on {name}.",
}
# The card that shows for a few seconds when a session changes: "Claude Code finished: <tab title>".
CARD_STATUS = {"waiting": "needs input", "finished": "finished", "error": "hit an error"}


@dataclass(frozen=True)
class Suggestion:
    kind: str
    reply: str


@dataclass
class Session:
    key: str
    source: str
    name: str
    tag: str
    state: str
    detail: str
    since: float
    seen: float
    nagged: int = 1
    repo: str = ""  # the folder the agent works in, for the row's second line
    reminded: bool = False  # the one spoken reminder was said, or you swiped this wait away
    transcript_only: bool = False  # rediscovered from disk after a restart
    turned: bool = True  # a SessionStart-only row has no prompt cache yet
    wait: int = 0  # which state this is (a new number on each change or new request): Hide names the one it saw

    @property
    def sid(self) -> str:
        return self.key.split(":", 1)[1]

    @property
    def agent(self) -> str:
        return AGENTS.get(self.source, self.source.title())


def make_tag(label: str) -> str:
    """A short screen tag: the first word of the label, at most 8 characters."""
    words = re.findall(r"[A-Za-z0-9]+", label)
    return (words[0] if words else "AGENT")[:8].upper()


def announcement(session: Session) -> str:
    line = _LINES[session.state].format(agent=session.agent, name=session.name)
    detail = session.detail.strip()
    if not detail:
        return line
    return f"{line} {detail if detail[-1] in '.?!' else detail + '.'}"


def minutes(seconds: float) -> str:
    count = int(seconds // 60)
    return f"{count} minute{'' if count == 1 else 's'}"


def duration(seconds: float) -> str:
    """'3h 12m', '45m' or '30s': agent time for the screen."""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h {seconds % 3600 // 60}m"


def spoken_hours(seconds: float) -> str:
    """'1 hour 5 minutes', '45 minutes': agent time for the voice."""
    hours, mins = int(seconds // 3600), int(seconds % 3600 // 60)
    parts = ([f"{hours} hour{'' if hours == 1 else 's'}"] if hours else []) + ([minutes(mins * 60)] if mins or not hours else [])
    return " ".join(parts)


_MILESTONE_WORDS = {1: "One hour", 2: "Two hours", 3: "Three hours", 4: "Four hours", 5: "Five hours", 6: "Six hours"}
_MILESTONE_TAILS = {1: "Good start.", 2: "Nice pace.", 3: "Well done."}


def milestone_line(hours: int) -> str:
    """The short line said at each full hour of agent work in a day."""
    words = _MILESTONE_WORDS.get(hours, f"{hours} hours")
    return f"{words} of agent work today. {_MILESTONE_TAILS.get(hours, 'Your agents are busy beavers.')}"


def stage_of(waited: float) -> int:
    return sum(waited >= limit for limit in STAGE_SECONDS)


VOLUMES = ("high", "mid", "low")  # the control center's volume tile, loudest first

class Watcher:
    def __init__(
        self,
        on_state: Callable[[dict], Awaitable[None]],
        on_say: Callable[[str, bool], Awaitable[None]],
        *,
        clock: Callable[[], float] = time.time,
        day: Callable[[float], object] = lambda ts: time.localtime(ts)[:3],
        max_shown: int = 4,
        finished_ttl: float = 600.0,
        cache_ttl: float = 0.0,  # a finished Claude Code chat stays while its prompt cache is warm (cache_watch.py)
        stale_ttl: float = 7200.0,
        card_seconds: float = CARD_SECONDS,
        speak_filter: Callable[[str, float | None], bool] | None = None,
        on_chime: Callable[[str], Awaitable[None]] | None = None,
        day_source: Callable[[], dict] | None = None,
        suggest: Callable[[str, str, str], Awaitable[Suggestion | None]] | None = None,
        triage: bool = True,
    ):
        # Today's agent time read from the agents' own logs ({"busy", "agents", "peak"}, agent_day.AgentDay.view):
        # it counts work from before the lab started. Without it, the Watcher counts what it saw itself.
        self._day_source = day_source
        self._primed = day_source is None  # the first reading of the logs is history: no milestone for it
        self._on_state = on_state
        self._on_say = on_say
        self._clock = clock
        self._day_of = day
        self._max_shown = max_shown
        self._finished_ttl = finished_ttl
        self._cache_ttl = cache_ttl
        self._stale_ttl = stale_ttl
        self._sessions: dict[str, Session] = {}
        # Waits you hid with Hide on the beaver: off the board, the counts and the reminders until the session does
        # something new (another request, or another state). Its source still reads it as waiting (Dec 10).
        self._aside: dict[str, Session] = {}
        self.hidden: set[str] = set()  # chats that were in a folder you skip: they never show again
        self.on_hide: Callable[[str], None] = lambda key: None  # lets go of what holds that chat's agent
        self._wait_seq = int(clock())  # never the same numbers after a restart: an old touch matches nothing
        self._suggest = suggest
        self._triage = triage
        self._suggestions: dict[tuple[str, int], str] = {}  # (row, wait) -> reply, "" once tried. Never saved (Dec 15).
        self._today = day(clock())
        self._waited_today = 0.0
        self._events: deque[tuple[int, str, str]] = deque(maxlen=500)  # (sequence, session, state)
        self._seq = 0
        self._last_said: tuple[str, float] | None = None
        self._briefed: int | None = None  # sequence number at the last brief
        self._card_seconds = card_seconds
        self._card: dict | None = None
        # Cards wait their turn (Sahar, Dec 16: a second chat's card replaced the first while he was sending to it):
        # (sequence, session, wait, state, turn), in order of arrival. One per chat: its newer change replaces it.
        self._card_queue: list[tuple[int, Session, int, str, float | None]] = []
        # A beaver is in the middle of something: new cards wait. The device link answers, at once (Sol, Dec 16).
        self.held: Callable[[], bool] = lambda: False
        self._tasks: set[asyncio.Task] = set()
        # Whether an announcement is spoken: (state, how long the turn ran or None). The card shows either way.
        self._speak_filter = speak_filter
        self.focus = False  # focus mode: only what needs you is spoken
        self.muted = False  # total silence (a meeting): nothing is spoken, the screen still shows everything
        # Chime only (Dec 15): announcements become a short chime (one for done, one for needs you); what you ask
        # for is still spoken. Off when muted.
        self.chime_only = False
        # The beaver's loudness for everything it plays (Sahar, Dec 15: too loud sometimes, a meeting): high, mid, low.
        self.volume = "high"
        self._on_chime = on_chime
        # Agent time today: wall-clock time with at least one agent working ("busy"), the sum over agents
        # ("agents", so three agents for an hour is three hours), the most agents at once, and the hours already said.
        self._busy_today = 0.0
        self._busy_since: float | None = None
        self._agents_today = 0.0
        self._peak_today = 0
        self._milestones = 0

    def agent_time(self) -> dict:
        if self._day_source is not None:
            return dict(self._day_source())
        now = self._clock()
        busy = self._busy_today + (now - self._busy_since if self._busy_since is not None else 0.0)
        agents = self._agents_today + sum(now - s.since for s in self._sessions.values() if s.state == "working")
        return {"busy": int(busy), "agents": int(agents), "peak": self._peak_today}

    def _account(self, now: float) -> None:
        """Open or close the busy span after any change in which sessions are working."""
        working = sum(s.state == "working" for s in self._sessions.values())
        self._peak_today = max(self._peak_today, working)
        if working and self._busy_since is None:
            self._busy_since = now
        elif not working and self._busy_since is not None:
            self._busy_today += now - self._busy_since
            self._busy_since = None

    def _end_working(self, session: Session, now: float) -> None:
        if session.state == "working":
            self._agents_today += now - session.since

    def export_day(self) -> dict:
        """Today's agent time, to survive a lab restart (a span still open counts up to now)."""
        t = self.agent_time()
        return {"day": list(self._today) if isinstance(self._today, tuple) else self._today,
                "busy": t["busy"], "agents": t["agents"], "peak": t["peak"], "milestones": self._milestones}

    def restore_day(self, saved: object) -> None:
        if not isinstance(saved, dict):
            return
        day = tuple(saved["day"]) if isinstance(saved.get("day"), list) else saved.get("day")
        if day != self._today:
            return  # another day: today starts at zero
        try:
            self._busy_today = float(saved.get("busy", 0))
            self._agents_today = float(saved.get("agents", 0))
            self._peak_today = int(saved.get("peak", 0))
            self._milestones = int(saved.get("milestones", 0))
        except (TypeError, ValueError):
            pass

    @property
    def sound(self) -> str:
        """Talk (announcements spoken), chime (a chime instead) or silent (Mute)."""
        return "silent" if self.muted else "chime" if self.chime_only else "talk"

    async def set_sound(self, mode: str) -> None:
        if mode not in ("talk", "chime", "silent"):
            raise ValueError(f"unknown sound mode {mode!r}")
        if mode != self.sound:
            self.muted, self.chime_only = mode == "silent", mode == "chime"
            await self._on_state(self.snapshot())

    async def set_volume(self, level: str) -> None:
        if level not in VOLUMES:
            raise ValueError(f"unknown volume {level!r}")
        if level != self.volume:
            self.volume = level
            await self._on_state(self.snapshot())

    async def set_muted(self, on: bool) -> None:
        await self.set_sound("silent" if on else "talk")

    async def announce(self, line: str, state: str) -> None:
        """An announcement: spoken, or in chime only a chime of its kind (the service plays it, or not while silent)."""
        if self.chime_only and not self.muted and self._on_chime is not None:
            self._last_said = (line, self._clock())  # "repeat" still says it
            await self._on_chime(state)
            return
        await self.say(line, state != "finished")

    async def set_focus(self, on: bool) -> None:
        if on != self.focus:
            self.focus = on
            await self._on_state(self.snapshot())

    # Reading

    def now(self) -> float:
        return self._clock()

    def state_of(self, source: str, sid: str) -> str | None:
        session = self.session(source, sid)
        return session.state if session else None

    def session(self, source: str, sid: str) -> Session | None:
        key = f"{source}:{sid}"
        return self._sessions.get(key) or self._aside.get(key)

    def touch(self, source: str, sid: str) -> None:
        """Keep an active row alive without resetting its turn clock or redrawing the screen."""
        session = self.session(source, sid)
        if session is not None:
            session.seen = self._clock()

    def names(self, source: str) -> dict[str, str]:
        """Session id to name (the tab title), for one source."""
        return {s.sid: s.name for s in (*self._sessions.values(), *self._aside.values()) if s.source == source}

    def export(self, sources: tuple[str, ...] = ("claude",)) -> list[dict]:
        """Sessions to keep across a lab restart. Claude Code only: Devin and Codex are read again from their sources."""
        return [asdict(s) for s in self._sessions.values() if s.source in sources and not s.transcript_only]

    def restore(self, items: object) -> None:
        """Sessions saved by `export` before a restart, minus those hidden or that would have expired meanwhile."""
        now = self._clock()
        for item in items if isinstance(items, list) else []:
            try:
                session = Session(**item)
            except TypeError:
                continue
            if session.key in self.hidden or session.state not in STATES or now - session.seen > self._stale_ttl or (
                    session.state == "finished" and now - session.since > self._finished_for(session)):
                continue
            self._sessions.setdefault(session.key, session)
            self._wait_seq = max(self._wait_seq, session.wait)
        self._account(now)

    def all_sessions(self) -> list[dict]:
        """Every session kept, shown or not: a chat pushed off the four rows still has a cache cooling (Codex, Dec 4)."""
        return [{"id": s.key, "agent": s.agent, "state": s.state, "since": s.since, "turned": s.turned}
                for s in self._sessions.values()]

    def _finished_for(self, session: Session) -> float:
        """How long a finished row stays: a Claude Code chat until its cache is cold, so its cache clock can show."""
        return max(self._finished_ttl, self._cache_ttl) if session.agent == "Claude Code" else self._finished_ttl

    def quiet_working(self, source: str, quiet_for: float) -> list[tuple[str, str]]:
        """(session id, name) of sessions that say they are working but sent nothing for `quiet_for` seconds."""
        now = self._clock()
        return [(s.sid, s.name) for s in self._sessions.values()
                if s.source == source and s.state == "working" and now - s.seen > quiet_for]

    def waiting(self) -> list[Session]:
        """Sessions that need the user, the longest wait first."""
        return sorted((s for s in self._sessions.values() if s.state == "waiting"), key=lambda s: s.since)

    def kept_waiting(self) -> float:
        now = self._clock()
        return self._waited_today + sum(now - s.since for s in self._sessions.values() if s.state == "waiting")

    # Writing

    async def say(self, text: str, alert: bool = False) -> object:
        """Speak a line. Returns what the speaker returns: in the lab, the speech id a beaver acknowledges."""
        self._last_said = (text, self._clock())
        return await self._on_say(text, alert)

    def _leave(self, session: Session, now: float) -> None:
        self._suggestions.pop((session.key, session.wait), None)
        if session.state == "waiting":
            self._waited_today += now - session.since

    def _ordered(self) -> list[Session]:
        return sorted(self._sessions.values(), key=lambda s: (URGENCY[s.state], s.since))

    def _shown(self, key: str, wait: int) -> bool:
        return any(s.key == key and s.wait == wait for s in self._ordered()[:self._max_shown])

    def _current(self, session: Session, wait: int) -> bool:
        return self._sessions.get(session.key) is session and session.wait == wait

    async def _suggest_reply(self, session: Session, wait: int, message: str, *, triage: bool, turn: float | None) -> None:
        if self._suggest is None or not self._current(session, wait):
            return
        if not triage and not self._shown(session.key, wait):
            return
        result = await self._suggest(session.agent, session.name, message)
        if not self._current(session, wait):  # another turn, a hidden wait or a closed chat
            return
        reply = result.reply if result is not None and self._shown(session.key, wait) else ""
        if reply:
            self._suggestions[session.key, wait] = reply
        if triage and (result is None or result.kind != "nothing"):
            await self._announce_change(session, turn)  # publishes the reply with the card
        elif reply:
            await self.publish()

    def take_suggestion(self, key: str, wait: int | None) -> str:
        """Claim it before delivery so two touches cannot send the same reply twice (Dec 15). Its chat must still be on
        that wait, shown or not: the row can drop below the screen's four while its Send counts down (Sol, Dec 16)."""
        session = self._sessions.get(key)
        if wait is None or session is None or session.wait != wait:
            return ""
        text = self._suggestions.get((key, wait), "")
        if text:
            self._suggestions[key, wait] = ""
        return text

    async def update(
        self, source: str, sid: str, *, name: str, state: str, detail: str = "", tag: str | None = None,
        fresh: bool = False, quiet: bool = False, at: float | None = None, repo: str = "",
        transcript_only: bool = False, turned: bool | None = None, message: object = "",
    ) -> int | None:
        """Record what a session is doing and return the wait for its card. `fresh` marks a new question from a
        session already waiting; `quiet` changes the screen without a word or a card."""
        if state not in STATES:
            raise ValueError(f"unknown state {state!r}")
        key, now = f"{source}:{sid}", self._clock()
        if key in self.hidden:
            return None
        aside = self._aside.get(key)
        if aside is not None:
            if state == aside.state and not fresh:  # still the wait you hid: kept up to date, out of sight
                aside.seen, aside.name, aside.detail = now, name, detail
                aside.tag, aside.repo = tag or aside.tag, repo or aside.repo
                return
            # Something new (another request, or another state): back on the board, announced as any change is.
            # Its time aside was already counted, so the change below counts nothing twice.
            aside.since = now
            self._sessions[key] = self._aside.pop(key)
        session = self._sessions.get(key)
        turn: float | None = None  # how long the state that just ended lasted (a working turn, for "finished")
        if session is None:
            # `at`: when it really happened, for a session first read from a file (a restart must not make it new).
            session = Session(key, source, name, tag or make_tag(name), state, detail, min(at or now, now), now,
                              repo=repo, transcript_only=transcript_only, turned=turned is not False)
            self._sessions[key] = session
            moved_or_new = True
            # A session first seen already finished is old news, unless the source says it just happened (`fresh`):
            # Codex only reports finished turns, so its first sighting is the news.
            changed, announce = True, state in ("waiting", "error") or (fresh and state in _LINES)
        else:
            session.seen = now
            moved = moved_or_new = state != session.state or fresh
            announce = moved and state in _LINES
            first_turn = turned is True and not session.turned
            changed = moved or first_turn or (detail, name, transcript_only) != (
                session.detail, session.name, session.transcript_only)
            if moved:
                self._leave(session, now)
                self._end_working(session, now)
                turn = now - session.since if session.state == "working" else None
            if moved or first_turn:
                session.since, session.nagged, session.reminded = min(at or now, now), 1, False
            session.state, session.detail, session.name = state, detail, name
            session.transcript_only = transcript_only
            session.turned |= first_turn
            if tag:
                session.tag = tag
            if repo:
                session.repo = repo
        if moved_or_new:
            self._wait_seq += 1
            session.wait = self._wait_seq
        wait = session.wait  # keep the card tied to this turn across the awaits below (Dec 15)
        self._account(now)
        announce = announce and not quiet
        # Its card on the screen is old news now (Dec 16): it goes, and the next card in line goes up.
        stale = moved_or_new and self._card is not None and self._card["key"] == key
        triage = self._triage and announce and state == "finished"
        if (self._suggest and not quiet and not transcript_only and state in ("finished", "waiting")
                and (key, wait) not in self._suggestions and isinstance(message, str) and message.strip()
                and (triage or self._shown(key, wait))):
            self._suggestions[key, wait] = ""
            if triage:
                # send the quiet row before even an instant verdict can publish its card
                await (self._next_card(self._card["id"]) if stale else self.publish())
            task = asyncio.create_task(self._suggest_reply(session, wait, message, triage=triage, turn=turn))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            if triage:
                return wait
        if announce:
            await self._announce_change(session, turn)
        elif stale:
            await self._next_card(self._card["id"])
        elif changed:
            await self.publish()
        return wait

    async def _announce_change(self, session: Session, turn: float | None) -> None:
        """A card and its spoken line for this change. They wait their turn, in the order they came, while another
        chat's card is up or a beaver holds cards back. A chat's newer change replaces its own card, waiting or on
        screen."""
        self._seq += 1
        self._events.append((self._seq, session.key, session.state))
        self._card_queue = [c for c in self._card_queue if c[1].key != session.key]
        self._card_queue.append((self._seq, session, session.wait, session.state, turn))
        if self._card is None or self._card["key"] == session.key:
            await self._next_card(self._card["id"] if self._card else None)
        else:
            await self.publish()  # the row changes now, its card waits its turn

    async def _next_card(self, after: int | None) -> None:
        """Card `after` (None: no card) leaves the screen, and the next waiting card goes up with its line. Nothing
        happens if another card took its place meanwhile: a timer and a touch for one card advance once (Sol, Dec 16).
        Cards whose chat moved on since are dropped."""
        if (self._card["id"] if self._card else None) != after:
            return
        self._card = None
        while self._card_queue and not self.held():
            seq, session, wait, state, turn = self._card_queue.pop(0)
            if not (self._current(session, wait) and session.state == state):
                continue
            line = announcement(session)  # now: the session can change during the awaits below (Sol, Dec 16)
            self._card = {
                "id": seq, "key": session.key, "agent": session.agent, "title": session.name,
                "where": session.repo or session.tag.lower(),  # a finish can sort below the board's last row
                "state": state, "status": CARD_STATUS[state],
            }
            up = lambda: self._card is not None and self._card["id"] == seq  # noqa: E731
            try:
                await self.publish()
                if up() and (self._speak_filter is None or self._speak_filter(state, turn)):
                    await self.announce(line, state)
            finally:  # its few seconds start once its line is out, so a long line never eats them (Sol, Dec 16)
                if up():  # and a line that failed never leaves its card up for good
                    asyncio.get_running_loop().call_later(self._card_seconds, self._expire_card, seq)
            return
        await self.publish()

    def _expire_card(self, card_id: int) -> None:
        task = asyncio.ensure_future(self._next_card(card_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def card_away(self, card_id: int) -> None:
        """A touch put the card away on the beaver: the next one goes up now."""
        await self._next_card(card_id)

    async def release_cards(self) -> None:
        """The beaver is done with what held cards back (`held`): the first waiting card goes up."""
        if self._card is None:
            await self._next_card(None)

    def cards_held(self) -> bool:
        return self.held()

    def card_up(self, key: str) -> bool:
        """This chat's card is on the screen now, so its line was said (or is being said)."""
        return self._card is not None and self._card["key"] == key

    def set_aside(self, source: str, sid: str, wait: int) -> bool:
        """Hide on a row that needs you: this wait leaves the board, the counts and the reminders until the session
        does something new. `wait` is the row's number as the board showed it, so a newer request is never hidden.
        No await here, so no other event lands between the check and the change; `publish` shows it."""
        key = f"{source}:{sid}"
        session = self._sessions.get(key)
        if session is None or session.state != "waiting" or session.wait != wait:
            return False
        now = self._clock()
        self._aside[key] = self._sessions.pop(key)
        self._leave(session, now)
        self._account(now)
        return True

    async def publish(self) -> None:
        await self._on_state(self.snapshot())

    async def hide(self, source: str, sid: str) -> None:
        """For good, whatever its source says from now on."""
        key = f"{source}:{sid}"
        if key in self.hidden:
            return
        self.hidden.add(key)
        self.on_hide(key)
        self._last_said = None  # "repeat" may be about it
        await self.remove(source, sid)
        if self.card_up(key):
            await self._next_card(self._card["id"])
        await self.publish()  # saves the id, also when it had no row

    async def remove(self, source: str, sid: str) -> None:
        self._aside.pop(f"{source}:{sid}", None)
        session = self._sessions.pop(f"{source}:{sid}", None)
        if session is not None:
            now = self._clock()
            self._leave(session, now)
            self._end_working(session, now)
            self._account(now)
            await self._on_state(self.snapshot())

    async def tick(self) -> None:
        """Housekeeping, a few times a minute: expire old sessions, roll the day over, and nag."""
        now = self._clock()
        if self._day_of(now) != self._today:
            self._today, self._waited_today = self._day_of(now), 0.0
            working = sum(s.state == "working" for s in self._sessions.values())
            self._busy_today, self._agents_today, self._peak_today, self._milestones = 0.0, 0.0, working, 0
            self._busy_since = now if working else None
        self._aside = {key: s for key, s in self._aside.items() if now - s.seen <= self._stale_ttl}
        gone = [
            key for key, s in self._sessions.items()
            if (s.state == "finished" and now - s.since > self._finished_for(s)) or now - s.seen > self._stale_ttl
        ]
        for key in gone:
            gone_session = self._sessions.pop(key)
            self._leave(gone_session, now)
            self._end_working(gone_session, now)
        if gone:
            self._account(now)
        hours = self.agent_time()["busy"] // 3600
        milestone = None
        if not self._primed:
            self._milestones, self._primed = max(self._milestones, hours), True
        if hours > self._milestones:
            self._milestones = hours
            # v1 (Dec 1): no hourly agent-time lines; the count stays for a later version.
            milestone = milestone_line(hours) if SPEAK_MILESTONES and not self.focus else None
        nags, staged = [], False
        for session in self.waiting():
            stage = stage_of(now - session.since)
            if stage > session.nagged:
                session.nagged, staged = stage, True  # the screen's impatience marks still grow, without a word
            # Spoken: one reminder after a few minutes, never more, and none once you swiped it away.
            if not session.reminded and now - session.since >= REMINDER_SECONDS:
                session.reminded = True
                nags.append(f"{session.agent} is still waiting on {session.name}.")
        if gone or nags or staged:
            await self._on_state(self.snapshot())
        if len(nags) == 1:
            await self.announce(nags[0], "waiting")
        elif nags:  # several waiting at once: one line, not a reminder each (Codex review, Dec 5)
            await self.announce(f"{len(nags)} agents are still waiting on you.", "waiting")
        if milestone:
            await self.say(milestone)

    async def dismiss(self) -> None:
        """Swipe down on the beaver: what waits on you now is not spoken again (its row keeps the "!").
        A new request is still announced."""
        for session in self.waiting():
            session.reminded = True

    async def repeat(self) -> None:
        await self.say(self._last_said[0] if self._last_said else "Nothing to repeat yet.")

    async def brief(self, extra: str = "") -> None:
        """Say what happened since the last brief (or since the Watcher started), then `extra` (the tasks)."""
        since, self._briefed = self._briefed, self._seq
        recent = [(key, state) for seq, key, state in self._events if since is None or seq > since]
        finished = len({key for key, state in recent if state == "finished"})
        errors = len({key for key, state in recent if state == "error"})
        working = sum(s.state == "working" for s in self._sessions.values())
        waiting = len(self.waiting())
        parts = []
        if finished:
            parts.append(f"{finished} finished")
        if errors:
            parts.append(f"{errors} hit an error")
        if working:
            parts.append(f"{working} still working")
        if waiting:
            parts.append(f"{waiting} waiting on you")
        lead = "Since your last check" if since is not None else "So far"
        line = f"{lead}: {', '.join(parts)}." if parts else "Nothing new, and nothing is running."
        busy = self.agent_time()["busy"]
        if busy >= 60:
            line += f" Agents worked {spoken_hours(busy)} today."
        kept = self.kept_waiting()
        if kept >= 60:
            line += f" Agents waited on you {minutes(kept)} today."
        await self.say(f"{line} {extra}" if extra else line)

    async def tap(self) -> None:
        """One tap: repeat a recent announcement, otherwise give the brief. In focus mode a tap says nothing: only what
        needs you is spoken."""
        if self.focus or self.muted:
            return
        if self._last_said and self._clock() - self._last_said[1] < REPEAT_WINDOW:
            await self.repeat()
        else:
            await self.brief()

    def snapshot(self, *, include_hidden: bool = False) -> dict:
        now = self._clock()
        ordered = self._ordered()
        counts = {state: sum(s.state == state for s in ordered) for state in STATES}
        if counts["waiting"]:
            mood, caption = "waiting", f"{counts['waiting']} need{'s' if counts['waiting'] == 1 else ''} you"
        elif counts["error"]:
            mood, caption = "error", f"{counts['error']} hit an error"
        elif counts["working"]:
            mood, caption = "working", f"{counts['working']} working"
        elif counts["finished"]:
            mood, caption = "finished", "All done"
        else:
            mood, caption = "idle", "No sessions"
        shown = ordered if include_hidden else ordered[: self._max_shown]
        return {
            "type": "state",
            "mood": mood,
            "caption": caption,
            "now": now,
            "focus": self.focus,
            "muted": self.muted,
            "sound": self.sound,
            "volume": self.volume,
            "agent_time": self.agent_time(),
            "stage": max((stage_of(now - s.since) for s in ordered if s.state == "waiting"), default=0),
            "kept_waiting": int(self.kept_waiting()),
            "hidden": max(0, len(ordered) - self._max_shown),
            # The same key as the row, captured when the card went up. Chat titles need not be unique.
            "card": self._card.copy() if self._card else None,
            "sessions": [
                {
                    "id": s.key, "source": s.source, "agent": s.agent, "tag": s.tag, "name": s.name,
                    "state": s.state, "detail": s.detail, "since": s.since, "repo": s.repo, "turned": s.turned,
                    "wait": s.wait,
                    **({"suggestion": reply} if (reply := self._suggestions.get((s.key, s.wait))) else {}),
                }
                for s in shown
            ],
        }
