"""Today's agent work, read from the agents' own logs: it counts work done before the lab started and survives restarts.

Claude Code: every session writes ~/.claude/projects/<folder>/<session>.jsonl (background agents too, under
subagents/). A turn runs from a prompt to the reply that ends it (or "[Request interrupted"); a turn still going counts
up to now while its log was written in the last few minutes.
Codex: each conversation writes ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl with task_started / task_complete.
Antigravity: each conversation writes ~/.gemini/antigravity*/brain/<id>/.system_generated/logs/transcript.jsonl with
USER_INPUT and PLANNER_RESPONSE steps.

From those intervals: "busy" is the wall-clock time with at least one agent working, "agents" sums every agent's time
(three agents for an hour is three hours), "peak" is the most agents working at once.
"tokens" counts new input and output for interactive sessions. Filtering tokens leaves agent time alone.
Logs are read incrementally: the first read of a file starts at today's first entry, searching back from its end
(one log is gigabytes), then only appended bytes are read.
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from typing import BinaryIO

from watch_transcripts import epoch as _epoch, recent_logs, records

LIVE_SECONDS = 300.0      # an open turn counts up to now while its log was written this recently
CHUNK = 4 * 1024 * 1024   # bytes per backward step when finding today's first entry
HEADER = 64 * 1024        # session metadata when the start of the log predates today's read
INTERRUPTED = "[Request interrupted by user"


def midnight(now: float) -> float:
    t = time.localtime(now)
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


@dataclass
class _Log:
    """What has been read of one file: where to continue, turns, and today's usage."""
    inode: int
    offset: int = -1                      # -1: not read yet
    closed: list[tuple[float, float]] = field(default_factory=list)
    start: float | None = None            # the open turn's start
    last: float | None = None             # the latest entry time seen
    rest: bytes = b""                     # a half-written last line
    session_id: str = ""
    headless: bool = False
    origins: set[str] = field(default_factory=set)
    messages: dict[str, int] = field(default_factory=dict)  # Claude repeats usage for each content block
    meta_seen: bool = False               # a Codex helper can repeat its parent's metadata
    baseline: int | None = None           # Codex: zero for new sessions, first total today for older ones
    tokens: int = 0                       # Codex growth above the baseline


def _count(usage: dict, key: str) -> int:
    value = usage.get(key)
    return value if type(value) is int and value > 0 else 0


def _is_prompt(entry: dict) -> bool:
    """A user message that starts a turn: text from a person, not a tool result or a system note."""
    if entry.get("isMeta"):
        return False
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return bool(content.strip()) and not content.startswith("<local-command") and not content.startswith("<command-")
    if isinstance(content, list):
        return any(isinstance(b, dict) and b.get("type") == "text" for b in content) and not all(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    return False


def _claude_step(log: _Log, entry: dict, ts: float | None, since: float) -> None:
    kind = entry.get("type")
    if not log.session_id and isinstance(entry.get("sessionId"), str):
        log.session_id = entry["sessionId"]
    # As in ClaudeActivity.headless, a scripted follow-up in a human chat is still part of that chat.
    if not entry.get("isSidechain") and not entry.get("isMeta"):
        log.headless |= str(entry.get("entrypoint", "")).startswith("sdk-")
        if kind == "user" and entry.get("turnOrigin") in ("sdk", "human"):
            log.origins.add(entry["turnOrigin"])
    if ts is None or ts < since or kind not in ("user", "assistant"):
        return
    log.last = ts
    message = entry.get("message")
    if not isinstance(message, dict):
        return
    if kind == "assistant":
        mid, usage = message.get("id"), message.get("usage")
        if isinstance(mid, str) and mid and mid not in log.messages and isinstance(usage, dict) and usage:
            log.messages[mid] = sum(_count(usage, key) for key in (
                "input_tokens", "cache_creation_input_tokens", "output_tokens"))
        if message.get("stop_reason") == "end_turn" and log.start is not None:
            log.closed.append((log.start, ts))
            log.start = None
        return
    if INTERRUPTED in json.dumps(message):
        if log.start is not None:
            log.closed.append((log.start, ts))
            log.start = None
        return
    if _is_prompt(entry):
        if log.start is not None:   # a new prompt while one was open: the old turn ended at its last reply
            log.closed.append((log.start, ts))
        log.start = ts


def _codex_step(log: _Log, entry: dict, ts: float | None, since: float) -> None:
    payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
    if entry.get("type") == "session_meta" and not log.meta_seen:
        log.meta_seen = True
        if isinstance(payload.get("id"), str):
            log.session_id = payload["id"]
        source = payload.get("source")
        log.headless = (source in ("exec", "subagent") or payload.get("originator") == "codex_exec"
                        or isinstance(source, dict) and "subagent" in source)
        started = _epoch(payload.get("timestamp")) or ts
        if started is not None:
            log.baseline = 0 if started >= since else None
    if ts is None or ts < since:
        if ts is not None and not log.meta_seen:
            log.baseline = None
        return
    kind = payload.get("type")
    log.last = ts
    if kind == "task_started":
        if log.start is not None:
            log.closed.append((log.start, ts))
        log.start = ts
    elif kind == "task_complete" and log.start is not None:
        log.closed.append((log.start, ts))
        log.start = None
    elif kind == "token_count" and not log.headless:
        info = payload.get("info")
        usage = info.get("total_token_usage") if isinstance(info, dict) else None
        if not isinstance(usage, dict) or not any(type(usage.get(k)) is int for k in ("input_tokens", "output_tokens")):
            return  # rate limits alone are not a reading
        fresh = max(0, _count(usage, "input_tokens") - _count(usage, "cached_input_tokens"))
        total = fresh + _count(usage, "output_tokens")
        if log.baseline is None:
            log.baseline = total
        log.tokens = max(0, total - log.baseline)


def _antigravity_step(log: _Log, entry: dict, ts: float | None, since: float) -> None:
    if ts is None or ts < since:
        return
    kind = entry.get("type")
    if kind not in ("USER_INPUT", "PLANNER_RESPONSE"):
        return
    log.last = ts
    if kind == "USER_INPUT":
        if log.start is not None:
            log.closed.append((log.start, ts))
        log.start = ts
        return
    step_idx = entry.get("step_index")
    key = f"ag:{step_idx}" if isinstance(step_idx, int) else ""
    if key and key not in log.messages:
        log.messages[key] = _count(entry, "input_tokens") + _count(entry, "output_tokens")
    if not entry.get("tool_calls") and log.start is not None:
        log.closed.append((log.start, ts))
        log.start = None


def _first_today(f: BinaryIO, size: int, since: float) -> int:
    """A line start at or before today's first entry, searching backwards from the end in chunks. Reading from
    there skips the few older lines; this way a line longer than a chunk can never hide today's first entry."""
    pos = size
    while pos > CHUNK:  # inside the first chunk we will start at zero either way
        pos -= CHUNK
        f.seek(pos)
        chunk = f.read(CHUNK)
        first_break = chunk.find(b"\n")
        if first_break < 0:
            continue
        for line in chunk[first_break + 1:].split(b"\n"):
            ts = _line_time(line)
            if ts is not None and ts < since:
                return pos + first_break + 1  # this chunk reaches into yesterday: read from its first line
    return 0


_STAMP = re.compile(rb'"(?:timestamp|created_at)"\s*:\s*"([^"]+)"')


def _line_time(line: bytes) -> float | None:
    """The entry's time without parsing the whole (possibly huge) line."""
    found = _STAMP.search(line, 0, 4096) or _STAMP.search(line)
    return _epoch(found.group(1).decode(errors="replace")) if found else None


class AgentDay:
    def __init__(self, claude_root: Path | None = Path.home() / ".claude" / "projects",
                 codex_root: Path | None = Path.home() / ".codex" / "sessions",
                 clock: Callable[[], float] = time.time,
                 antigravity_root: Path | None = None):
        self._claude_root = claude_root
        self._codex_root = codex_root
        self._antigravity_root = antigravity_root
        self._clock = clock
        self._logs: dict[Path, _Log] = {}
        self._day = None
        self._view = {"busy": 0, "agents": 0, "peak": 0, "tokens": 0}
        self._intervals: list[tuple[float, float]] = []  # today's work, as of the last refresh()

    def view(self) -> dict:
        """The latest numbers, as of the last refresh()."""
        return dict(self._view)

    def hours(self) -> list[int]:
        """Busy minutes (0-60) in each local hour of today, 24 of them, from the last refresh(): the wall-clock time
        with at least one agent working, like "busy", so two agents in the same minute count it once."""
        if self._day is None:
            return [0] * 24
        t = time.localtime(self._day)
        bounds = [time.mktime((t.tm_year, t.tm_mon, t.tm_mday, h, 0, 0, 0, 0, -1)) for h in range(25)]
        spans = _union(self._intervals)
        out = []
        for start, end in zip(bounds, bounds[1:]):
            busy = sum(max(0.0, min(b, end) - max(a, start)) for a, b in spans)
            out.append(min(60, max(0, round(busy / 60))))
        return out

    def refresh(self, *, owns_claude: Callable[[str], bool] | None = None,
                owns_thread: Callable[[str], bool] | None = None) -> dict:
        """Read what the logs added since the last call and recount today. Safe to run in a thread."""
        now = self._clock()
        since = midnight(now)
        if self._day != since:
            self._day, self._logs = since, {}
        intervals: list[tuple[float, float]] = []
        messages: dict[str, int] = {}
        tokens = 0
        today_folder = time.strftime("%Y/%m/%d", time.localtime(since))
        for path, stat, step in self._files(since):
            log = self._logs.get(path)
            if log is None or log.inode != stat.st_ino or stat.st_size < log.offset:
                log = self._logs[path] = _Log(stat.st_ino)
                if step is _codex_step and path.parent.match(today_folder):
                    log.baseline = 0  # fallback for a rollout without dated session metadata
            try:
                self._read(path, stat.st_size, log, since, step)
            except OSError:
                continue
            intervals += log.closed
            if log.start is not None:
                end = now if now - stat.st_mtime < LIVE_SECONDS else (log.last or log.start)
                intervals.append((log.start, end))
            if log.headless or log.origins == {"sdk"}:
                continue
            if step is _claude_step:
                if not owns_claude or not owns_claude(log.session_id or path.stem):
                    messages.update(log.messages)  # a fork can repeat messages from another file
            elif step is _antigravity_step:
                tokens += sum(log.messages.values())
            elif not (owns_thread and log.session_id and owns_thread(log.session_id)):
                tokens += log.tokens
        today = [(max(a, since), b) for a, b in intervals if b > since and b > a]
        self._view, self._intervals = {**_measure(today), "tokens": tokens + sum(messages.values())}, today
        return dict(self._view)

    def _files(self, since: float):
        for path, stat in recent_logs(self._claude_root, "**/*.jsonl", since):
            yield path, stat, _claude_step
        # Resumed conversations still live in the folder where they started, even weeks later.
        for path, stat in recent_logs(self._codex_root, "*/*/*/rollout-*.jsonl", since):
            yield path, stat, _codex_step
        for path, stat in recent_logs(self._antigravity_root, "antigravity*/brain/*/.system_generated/logs/transcript.jsonl", since):
            yield path, stat, _antigravity_step

    @staticmethod
    def _read(path: Path, size: int, log: _Log, since: float, step) -> None:
        if size == log.offset:
            return
        header = b""
        with open(path, "rb") as f:
            start = log.offset if log.offset >= 0 else _first_today(f, size, since)
            if log.offset < 0 and start:
                # Identity may predate today's read. Codex puts it in the first record, Claude in early turns.
                f.seek(0)
                header = f.readline(start) if step is _codex_step else f.read(min(HEADER, start))
            f.seek(start)
            data = log.rest + f.read(size - start)
        log.offset = size
        *lines, log.rest = data.split(b"\n")
        metadata = records(header.split(b"\n")[:-1], (b'"session_meta"', b'"entrypoint"', b'"turnOrigin"'))
        for entry in chain(metadata, records(lines)):
            # The entry's own time: a message can quote other "timestamp" values (tool output, logs).
            step(log, entry, _epoch(entry.get("timestamp") or entry.get("created_at")), since)


def _union(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """The same time as disjoint spans, in order."""
    spans: list[list[float]] = []
    for a, b in sorted(intervals):
        if spans and a <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], b)
        else:
            spans.append([a, b])
    return [(a, b) for a, b in spans]


def _measure(intervals: list[tuple[float, float]]) -> dict:
    """busy = length of the union, agents = sum of lengths, peak = most overlapping at once."""
    agents = sum(b - a for a, b in intervals)
    events = sorted([(a, 1) for a, _ in intervals] + [(b, -1) for _, b in intervals])
    busy, peak, running, last = 0.0, 0, 0, None
    for t, delta in events:
        if running > 0 and last is not None:
            busy += t - last
        running += delta
        peak = max(peak, running)
        last = t
    return {"busy": int(busy), "agents": int(agents), "peak": peak}
