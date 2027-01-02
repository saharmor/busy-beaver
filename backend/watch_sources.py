"""Claude Code, Codex, Antigravity, and Devin session sources for the Watcher."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from devin import AT_REST_REASONS, SessionInfo
from devin_usage import MAX_PAGES
from transport import _retry_after
from watch import Watcher, make_tag
from watch_transcripts import epoch as _epoch, log_chunk, recent_logs, records

log = logging.getLogger("beaver.watch")

_SKIP_WORDS = {
    "add", "fix", "update", "implement", "create", "make", "build", "write", "refactor", "remove",
    "the", "a", "an", "to", "for", "of", "in", "on", "and", "with", "new",
}
EYES = "Long question. Open it on your Mac."
CHOOSE_ON_SCREEN = "Your decision is on the screen"
TITLE_CHARS = 60
TAIL_BYTES, HEAD_BYTES = 512 * 1024, 64 * 1024
TURN_TAIL_BYTES = 64 * 1024
INTERRUPTED = "[Request interrupted by user"
LOCAL_COMMAND = ("<command-name>", "<command-message>", "<local-command-stdout>")
RECENT_LOG_SECONDS = 30 * 60
BACKGROUND_FALLBACK_SECONDS = 1800.0  # a turn left to background work is announced after this, if nothing came back
QUIET_WORKING_SECONDS = 20.0  # a working session this quiet gets its transcript checked for a turn that ended


def held_open(paths: list[Path]) -> dict[Path, bool | None]:
    """For each file, whether another process has it open for writing, from one lsof call: a running Codex keeps
    its rollout open that way, and a reader such as `tail -f` does not count. None where lsof cannot tell."""
    if not paths:
        return {}
    try:
        done = subprocess.run([shutil.which("lsof") or "/usr/sbin/lsof", "-w", "-F", "pan", "--", *map(str, paths)],
                              capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return dict.fromkeys(paths)
    names = [(os.path.realpath(path), str(path)) for path in paths]
    if done.returncode not in (0, 1) or any(  # 1 also means some file is open nowhere, with nothing to say
            line.strip() and not any(real in line or given in line for real, given in names)
            for line in done.stderr.splitlines()):
        return dict.fromkeys(paths)  # lsof could not look everywhere (Sol, Dec 9): no answer is safe
    writers, pid, access = set(), "", ""
    for line in done.stdout.splitlines():  # p<pid>, then per open file f<fd>, a<r|w|u>, n<real path>
        field, value = line[:1], line[1:]
        if field == "p":
            pid = value
        elif field == "a":
            access = value
        elif field == "n" and pid != str(os.getpid()) and access in ("w", "u"):
            writers.add(value)
    return {path: None if real in done.stderr or given in done.stderr else real in writers
            for path, (real, given) in zip(paths, names)}


def nickname(title: str) -> str:
    """Up to two telling words from a session title: 'Fix the flaky checkout test' -> 'flaky checkout'."""
    words = [w for w in re.findall(r"[A-Za-z0-9]+", title) if w.lower() not in _SKIP_WORDS]
    return " ".join(words[:2]) or "untitled"


def condense(message: str) -> str:
    """A question short enough to say out loud: two sentences, or a pointer to the Mac when it is long."""
    text = " ".join(message.split())
    if not text:
        return ""
    if "```" in message or len(text) > 400:
        return EYES
    return " ".join(re.split(r"(?<=[.!?])\s+", text)[:2])[:240]


def ask_question(tool_input: object) -> str:
    """The question Claude Code asks with its AskUserQuestion tool, and its options, short enough to say out loud:
    'Should I delete the file? Keep it, or Delete it.' Empty when there is none."""
    questions = tool_input.get("questions") if isinstance(tool_input, dict) else None
    if not isinstance(questions, list) or not questions or not isinstance(questions[0], dict):
        return ""
    first = questions[0]
    text = " ".join(str(first.get("question") or "").split())
    labels = [" ".join(str(o.get("label") or "").split()) for o in first.get("options") or [] if isinstance(o, dict)]
    labels = [label for label in labels if label][:4]
    if labels:
        text += " " + (", ".join(labels[:-1]) + ", or " + labels[-1] if len(labels) > 1 else labels[0]) + "."
    return text if len(text) <= 220 else EYES


# An open question asks for words, not a yes or a no (Dec 3: an open question got Yes / No buttons).
# English and Spanish question words at the start, or a choice between things ("A or B?").
_OPEN_START = re.compile(
    r"^\W*(?:(?:and|so|then|y)\s+)?"
    r"(?:what|which|how|where|who|whom|whose|when|why"
    r"|qué|cuál|cuáles|cómo|dónde|quién|cuándo|por\s+qué|cuántos?|cuántas?)\b", re.I)
_OPEN_CHOICE = re.compile(r"\bor\b|\b(?:options?|approach(?:es)?)\s+(?:#?\d+|[a-d])\b|\(\s*(?:\d+|[a-d])\s*\)", re.I)


def yes_no(question: str) -> bool:
    """True when Yes and No answer the question ("Should I commit?", "Can I delete the branch?"); False for an open question
    ("What should I do next?") or a choice ("Postgres or SQLite?"), which get Reply."""
    sentences = re.split(r"(?<=[.!?:])\s+", " ".join(str(question or "").split()))
    asked = next((x for x in reversed(sentences) if x.rstrip(" )\"'\u201d\u2019").endswith("?")), "")
    if not asked:
        return False
    return not (_OPEN_START.search(asked) or _OPEN_CHOICE.search(asked))


def question_in(message: object, context: bool = False) -> str:
    """The question a turn ends on, short enough to say out loud; "" when the turn does not end on one.

    Only the last paragraph counts, outside code blocks: "Should I commit these?" is a question for you,
    a question quoted earlier in the reply is not. The question may sit anywhere in that paragraph, with notes after
    it ("May I push? I open the PR only with your ok. The banners are still in progress.", Dec 2).
    """
    if not isinstance(message, str):
        return ""
    text = re.sub(r"```.*?```", " ", message, flags=re.S)
    paragraphs = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
    if not paragraphs:
        return ""
    last = re.sub(r"^\s*(?:[-*\u2022]|\d+[.)])\s+", "", paragraphs[-1], flags=re.M)
    last = " ".join(re.sub(r"[*_`#>]+", "", last).split())
    sentences = re.split(r"(?<=[.!?:])\s+", last)
    asked = [x for x in sentences if x.rstrip(" )\"'\u201d\u2019").endswith("?") and not x.lstrip().startswith(("\"", "\u201c"))]
    if not asked:
        return ""
    question = asked[-1]
    if context and len(question) < 60:
        # "Can I go ahead?" alone says nothing on a card (Dec 2): the sentence before it says what "it" is.
        at = sentences.index(question)
        before = sentences[at - 1] if at > 0 else ""
        if not before and len(paragraphs) > 1:
            previous = " ".join(re.sub(r"[*_`#>]+", "", re.sub(r"^\s*(?:[-*\u2022]|\d+[.)])\s+", "", paragraphs[-2],
                                                                   flags=re.M)).split())
            before = re.split(r"(?<=[.!?:])\s+", previous)[-1] if previous else ""
        if before and len(before) + len(question) < 200:
            question = f"{before} {question}"
    return question if len(question) <= 200 else EYES


def has_background_work(payload: dict) -> bool:
    """Claude will resume when these tasks report back. Shells can be long-lived dev servers."""
    tasks = payload.get("background_tasks")
    return isinstance(tasks, list) and any(
        isinstance(task, dict) and task.get("type") in ("subagent", "workflow", "monitor")
        and task.get("status") not in ("finished", "completed", "failed", "killed")
        for task in tasks
    )


@dataclass(frozen=True)
class ClaudeTurn:
    state: str
    cwd: str
    at: float | None


@dataclass(frozen=True)
class ClaudeActivity:
    turn: ClaudeTurn | None = None
    sdk_entrypoint: bool = False
    origins: frozenset[str] = frozenset()

    @property
    def headless(self) -> bool:
        return self.sdk_entrypoint or self.origins == {"sdk"}


class TranscriptTitles:
    """The tab title Claude Code gives a session, read from the session's own transcript file.

    Claude Code writes {"type": "ai-title", "aiTitle": ...} lines into the transcript and repeats them each turn,
    so the end of the file has the current one (the first line has one too). Only files under `root` are read.
    """

    def __init__(self, root: Path | None):
        self._root = root.resolve() if root else None
        self._cache: dict[str, tuple[tuple[int, int], str]] = {}

    def _resolve(self, path: object) -> Path | None:
        if self._root is None or not isinstance(path, str) or not path.endswith(".jsonl"):
            return None
        try:
            real = Path(path).resolve()
            real.relative_to(self._root)
            return real
        except (OSError, ValueError):
            return None

    def activity(self, path: object, previous: ClaudeActivity | None = None) -> ClaudeActivity:
        """Read the latest turn and the metadata that identifies a human chat."""
        prior = previous or ClaudeActivity()
        real = self._resolve(path)
        if real is None:
            return prior
        try:
            start = max(0, real.stat().st_size - TURN_TAIL_BYTES)
            _, chunk = log_chunk(real, start, TURN_TAIL_BYTES)
            header = log_chunk(real, 0, HEAD_BYTES)[1] if start and previous is None else b""
        except OSError:
            return prior
        tail = list(records(reversed(chunk.split(b"\n")[:-1]),
                            (b'"assistant"', b'"user"', b'"stop_hook_summary"', b'"entrypoint"')))
        turn = self._last_turn(tail) or prior.turn
        origins = set(prior.origins)
        sdk_entrypoint = prior.sdk_entrypoint
        for entry in [*tail, *records(header.split(b"\n")[:-1], (b'"entrypoint"', b'"turnOrigin"'))]:
            if entry.get("isSidechain") or entry.get("isMeta"):
                continue
            sdk_entrypoint |= str(entry.get("entrypoint", "")).startswith("sdk-")
            origin = entry.get("turnOrigin")
            if entry.get("type") == "user" and origin in ("sdk", "human"):
                origins.add(origin)
        return ClaudeActivity(turn, sdk_entrypoint, frozenset(origins))

    @staticmethod
    def _last_turn(entries: list[dict]) -> ClaudeTurn | None:
        for entry in entries:
            if entry.get("isSidechain") or entry.get("isMeta"):
                continue
            kind = entry.get("type")
            message = entry.get("message")
            if kind == "assistant" and isinstance(message, dict):
                ended = (message.get("stop_reason") == "end_turn" or entry.get("isApiErrorMessage")
                         or message.get("model") == "<synthetic>")
                state = "finished" if ended else "working"
            elif kind == "user" and isinstance(message, dict):
                content = message.get("content")
                blocks = content if isinstance(content, list) else [{"text": content}]
                texts = [str(block.get("text") or "") for block in blocks if isinstance(block, dict)]
                if any(text.lstrip().startswith(LOCAL_COMMAND) for text in texts):
                    continue
                state = "interrupted" if any(text.startswith(INTERRUPTED) for text in texts) else "working"
            elif kind == "system" and entry.get("subtype") == "stop_hook_summary" and not entry.get("preventedContinuation"):
                state = "finished"
            else:
                continue
            cwd = entry.get("cwd")
            return ClaudeTurn(state, cwd if isinstance(cwd, str) else "", _epoch(entry.get("timestamp")))
        return None

    def turn_over(self, path: object) -> str | None:
        turn = self.activity(path).turn
        return turn.state if turn and turn.state != "working" else None

    def read(self, path: object) -> str:
        real = self._resolve(path)
        if real is None:
            return ""
        try:
            stat = real.stat()
        except OSError:
            return ""
        stamp = (stat.st_size, stat.st_mtime_ns)
        cached = self._cache.get(str(real))
        if cached and cached[0] == stamp:
            return cached[1]
        try:
            with open(real, "rb") as f:
                f.seek(max(0, stat.st_size - TAIL_BYTES))
                title = self._last_title(f.read(TAIL_BYTES))
                if not title and stat.st_size > TAIL_BYTES:
                    f.seek(0)
                    title = self._last_title(f.read(HEAD_BYTES))
        except OSError:
            return ""
        self._cache[str(real)] = (stamp, title)
        return title

    @staticmethod
    def _last_title(chunk: bytes) -> str:
        """The name you gave the chat (Rename, a "custom-title" line) when there is one, else Claude's own: the one
        its tab in Cursor shows, so a reply sent from the beaver finds that tab (Sahar, Dec 16)."""
        titles = {"aiTitle": "", "customTitle": ""}
        for line in chunk.split(b"\n"):
            if b'"ai-title"' not in line and b'"custom-title"' not in line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            for key in titles:
                found = entry.get(key) if isinstance(entry, dict) else None
                if isinstance(found, str) and found.strip():
                    titles[key] = " ".join(found.split())
        title = titles["customTitle"] or titles["aiTitle"]
        return title if len(title) <= TITLE_CHARS else title[: TITLE_CHARS - 3].rstrip() + "..."


class ClaudeHooks:
    """Turns Claude Code hook events into Watcher updates.

    Install scripts/claude_hook.sh for SessionStart, UserPromptSubmit, PostToolUse, PostToolUseFailure,
    PermissionRequest, Notification, Stop, SubagentStop and SessionEnd (scripts/install_claude_hooks.py does it).
    A session is named by its tab title when the transcript has one, else by its folder.
    """

    def __init__(self, watcher: Watcher, transcripts: Path | None = Path.home() / ".claude" / "projects",
                 *, owned: Callable[[str], bool] | None = None):
        self._watcher = watcher
        self._transcripts = transcripts
        self._owned = owned
        self._titles = TranscriptTitles(transcripts)
        self._paths: dict[str, str] = {}
        self._files: dict[Path, tuple[tuple[int, int, int], ClaudeActivity]] = {}
        self._discovered: set[str] = set()
        self._ended: dict[str, float] = {}
        self._reading_title: dict[str, object] = {}
        # Helpers (the Agent tool, workflows, background agents) send their events with the chat's session id plus an
        # agent_id. After the chat has answered, their work must not turn its row back to working.
        self._open: dict[str, bool] = {}         # session id -> whether the chat's own turn is running
        self._background: set[str] = set()      # a Stop ended the transcript turn, but the chat will resume
        self._waiters: dict[str, set[str]] = {}  # session id -> who waits on you: "" for the chat, else an agent id

    def paths(self) -> dict[str, str]:
        return dict(self._paths)

    def restore_paths(self, paths: object) -> None:
        if isinstance(paths, dict):
            self._paths.update({k: v for k, v in paths.items() if isinstance(k, str) and isinstance(v, str)})

    def closed_sessions(self) -> dict[str, float]:
        cutoff = self._watcher.now() - RECENT_LOG_SECONDS
        return {sid: at for sid, at in self._ended.items() if at >= cutoff}

    def restore_closed(self, ended: object) -> None:
        if isinstance(ended, dict):
            self._ended = {sid: at for sid, at in ended.items() if isinstance(at, (int, float))}

    def _recent(self, since: float) -> dict[Path, tuple[tuple[int, int, int], ClaudeActivity]]:
        found = {}
        for path, stat in recent_logs(self._transcripts, "*/*.jsonl", since):
            stamp = (stat.st_size, stat.st_mtime_ns, stat.st_ino)
            previous = self._files.get(path)
            if previous and previous[0] == stamp:
                found[path] = previous
            else:
                prior = previous[1] if previous and previous[0][2] == stat.st_ino and previous[0][0] <= stat.st_size else None
                found[path] = (stamp, self._titles.activity(str(path), prior))
        return found

    async def poll(self) -> None:
        """Recover local sessions that never registered a hook, without generating alerts or decisions."""
        since = self._watcher.now() - RECENT_LOG_SECONDS
        previous = self._files
        self._files = await asyncio.to_thread(self._recent, since)
        live = set()
        for path, (stamp, activity) in sorted(self._files.items(), key=lambda item: item[1][0][1], reverse=True):
            sid = path.stem  # Claude stores the root chat in <project>/<session_id>.jsonl
            if activity.headless or (self._owned and self._owned(sid)):
                current = self._watcher.session("claude", sid)
                if current and current.transcript_only:
                    self._discovered.discard(sid)
                    self._paths.pop(sid, None)
                    await self._watcher.remove("claude", sid)
                continue
            turn = activity.turn
            if not turn or sid in live:
                continue
            at = turn.at if turn.at is not None else stamp[1] / 1e9
            if at < since or (sid in self._ended and (turn.at is None or at <= self._ended[sid])):
                continue
            self._ended.pop(sid, None)
            live.add(sid)
            current = self._watcher.session("claude", sid)
            old = previous.get(path)
            if (sid in self._reading_title or (current and not current.transcript_only)
                    or (old and not old[1].headless and old[1].turn == turn)):
                continue
            self._discovered.add(sid)
            self._paths[sid] = str(path)
            state = "working" if turn.state == "working" else "finished"
            repo = os.path.basename(turn.cwd.rstrip("/"))
            title = await asyncio.to_thread(self._titles.read, str(path))  # the chat's tab title, as hooks name it
            await self._watcher.update("claude", sid, name=self._name(sid, turn.cwd, title), state=state,
                                       detail="Interrupted" if turn.state == "interrupted" else "",
                                       repo=repo, tag=make_tag(repo), at=at, quiet=True, transcript_only=True,
                                       fresh=state == "finished")
        for sid in self._discovered - live:
            self._discovered.discard(sid)
            current = self._watcher.session("claude", sid)
            if current is None or (current.transcript_only and current.state != "finished"):
                self._paths.pop(sid, None)
                await self._watcher.remove("claude", sid)
        # Keep closes while their transcript is still hot, even if a trailing housekeeping write touched it.
        recent_ids = {path.stem for path in self._files}
        self._ended = {sid: at for sid, at in self._ended.items() if at >= since or sid in recent_ids}

    def _close(self, sid: str) -> None:
        self._open[sid] = False
        self._background.discard(sid)
        self._waiters.pop(sid, None)

    def forget_waits(self, sid: str) -> None:
        """You hid this chat's "needs you" on the beaver: nobody in it is waited for any more, so its next prompt or
        tool shows it working again (a stuck helper's wait would otherwise keep it out of sight)."""
        self._waiters.pop(sid, None)

    async def reconcile(self, quiet_for: float = QUIET_WORKING_SECONDS) -> None:
        """A working session that went quiet may be over with no Stop (Esc, or the lab was down): check its
        transcript and mark it finished without a word. It was your own action, or old news.
        A permission prompt dismissed with Esc sends nothing either: its "needs you" would stay up for good."""
        for sid, name in self._watcher.quiet_working("claude", quiet_for):
            current = self._watcher.session("claude", sid)
            if current is None or current.transcript_only:
                continue
            over = await asyncio.to_thread(self._titles.turn_over, self._paths.get(sid))
            if over == "finished" and sid in self._background:
                if self._watcher.now() - current.since < BACKGROUND_FALLBACK_SECONDS:
                    continue  # the Stop we already saw, not the end of the background work
                # No word back from its background work in half an hour: tell you the turn ended (Sol, Dec 15).
                self._close(sid)
                await self._watcher.update("claude", sid, name=name, state="finished", detail="")
                continue
            if over and self._watcher.session("claude", sid) is current and current.state == "working":
                self._close(sid)
                await self._watcher.update("claude", sid, name=name, state="finished",
                                           detail="Interrupted" if over == "interrupted" else "", quiet=True)
        now = self._watcher.now()
        for session in self._watcher.waiting():
            if session.source != "claude" or now - session.since < quiet_for:
                continue
            over = await asyncio.to_thread(self._titles.turn_over, self._paths.get(session.sid))
            if over == "interrupted" and self._watcher.session("claude", session.sid) is session and session.state == "waiting":
                self._close(session.sid)
                await self._watcher.update("claude", session.sid, name=session.name, state="finished",
                                           detail="Interrupted", quiet=True)

    def _name(self, sid: str, cwd: str, title: str) -> str:
        if title:
            return title
        names = self._watcher.names("claude")
        if sid in names:
            return names[sid]
        base = os.path.basename(cwd.rstrip("/")) or "a session"
        taken, name, n = set(names.values()), base, 1
        while name in taken:
            n += 1
            name = f"{base} {n}"
        return name

    async def set_detail(self, sid: str, detail: str) -> None:
        """Change what a waiting session says it needs, without announcing it again."""
        name = self._watcher.names("claude").get(sid)
        if name and self._watcher.state_of("claude", sid) == "waiting":
            await self._watcher.update("claude", sid, name=name, state="waiting", detail=detail)

    async def handle(self, payload: dict, ask: str | None = None, voice_ok: bool = True) -> int | None:
        """`ask` is set when the beaver can approve this permission request: what it would do, e.g. 'run git push'."""
        event, sid = payload.get("hook_event_name"), payload.get("session_id")
        if not isinstance(event, str) or not isinstance(sid, str) or not sid:
            return
        if event == "SessionEnd":
            self._ended[sid] = self._watcher.now()
            self._discovered.discard(sid)
            self._paths.pop(sid, None)
            self._open.pop(sid, None)
            self._background.discard(sid)
            self._waiters.pop(sid, None)
            await self._watcher.remove("claude", sid)
            return
        if event in ("SessionStart", "UserPromptSubmit"):
            self._ended.pop(sid, None)
        elif sid in self._ended:
            return
        actor = payload.get("agent_id") if isinstance(payload.get("agent_id"), str) else ""  # "" = the chat itself
        if event == "Stop" and actor:
            return  # a helper's part ended; the chat's own Stop says when the turn is over
        if isinstance(payload.get("transcript_path"), str):
            self._paths[sid] = payload["transcript_path"]  # the chat's transcript, also in a helper's events
        current = self._watcher.state_of("claude", sid)
        waiters = self._waiters.setdefault(sid, set())
        state, detail, quiet = None, "", False
        if event == "SessionStart":
            if current is None:
                state, quiet = "finished", True  # an open chat at rest
        elif event in ("UserPromptSubmit", "PreToolUse", "PostToolUse", "PostToolUseFailure"):
            waiters.discard(actor)  # whoever asked you was answered and goes on (a failed command too)
            if not actor:
                self._background.discard(sid)
                self._open[sid] = True  # before the check below: a helper's end must know the turn runs (Sol)
            if waiters:
                return  # someone else in this chat still waits on you
            if not actor:
                state = "working"
            elif self._open.get(sid, current != "finished"):
                state = "working"  # a helper inside a turn that is still running
            elif current == "waiting":
                state, quiet = "finished", True  # the helper you answered goes on; the chat itself had answered
            else:
                return  # background work after the chat answered: its row keeps the check
        elif event == "SubagentStop":
            if not actor or actor not in waiters:
                return  # a helper that asked you nothing ended
            waiters.discard(actor)  # a helper that ended asks nothing any more
            if waiters or current != "waiting":
                return
            state, quiet = ("working" if self._open.get(sid) else "finished"), True
        elif event == "Stop":
            waiters.discard("")
            question = question_in(payload.get("last_assistant_message"), context=True)
            # A question always reaches you, background work or not (Sol, Dec 15).
            self._open[sid] = has_background_work(payload) and not question
            if self._open[sid]:
                self._background.add(sid)
                if waiters:
                    return  # keep a helper's actual permission request visible
                state, detail = "working", "Waiting on a background task"
            else:
                self._background.discard(sid)
                if question:
                    waiters.add("")
                    # With a decision card the voice only says it needs you: the question is on the screen.
                    state, detail = "waiting", CHOOSE_ON_SCREEN if payload.get("_beaver_choice") else question
                elif waiters:
                    return  # a background helper still waits on you
                else:
                    state = "finished"
        elif event == "PermissionRequest":
            waiters.add(actor)
            tool = payload.get("tool_name")
            state, detail = "waiting", f"Permission to use {tool}" if isinstance(tool, str) and tool else "Permission needed"
            asked = ask_question(payload.get("tool_input")) if tool == "AskUserQuestion" else ""
            if asked:
                detail = CHOOSE_ON_SCREEN if payload.get("_beaver_choice") else asked
            elif ask:
                detail = f"It wants to {ask}. Say yes or no" if voice_ok else f"It wants to {ask}. Check it on your Mac"
        elif event == "Notification":
            message = str(payload.get("message") or "")
            if "waiting for your input" in message.lower():
                # The idle reminder after a finished turn is not a new request.
                state = "finished" if current in (None, "working") and sid not in self._background else None
            elif current == "waiting":
                # The permission prompt notice follows the PermissionRequest event, which already said more.
                state = None
            else:
                waiters.add(actor)
                state = "waiting"
                detail = re.sub(r"^Claude\s+(needs|wants)\s+(your\s+)?", "", message).strip()[:80]
                detail = detail[:1].upper() + detail[1:]
        if state is None:
            return
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ""
        reading = self._reading_title[sid] = object()
        try:
            title = await asyncio.to_thread(self._titles.read, payload.get("transcript_path"))
        finally:
            if self._reading_title.get(sid) is reading:
                self._reading_title.pop(sid, None)
        if sid in self._ended or (event == "SessionStart" and self._watcher.state_of("claude", sid) is not None):
            return
        self._discovered.discard(sid)
        name = self._name(sid, cwd, title)
        turned = False if event == "SessionStart" else (
            True if event in ("UserPromptSubmit", "PreToolUse", "PostToolUse", "PostToolUseFailure", "Stop",
                              "PermissionRequest") else None)
        return await self._watcher.update(
            "claude", sid, name=name, state=state, detail=detail, tag=make_tag(os.path.basename(cwd.rstrip("/"))),
            repo=os.path.basename(cwd.rstrip("/")),
            message=payload.get("last_assistant_message") if event == "Stop" else "",
            # Each permission request is news even if the session already waits; each new prompt restarts the clock.
            # A turn that ends on a question is a new request too, even if an older one was hidden (Sol, Dec 10).
            fresh=event in ("PermissionRequest", "UserPromptSubmit") or (event == "Stop" and state == "waiting"),
            quiet=quiet, turned=turned,
        )


class CodexTitles:
    """The thread name Codex gives a conversation: ~/.codex/session_index.jsonl lines {"id", "thread_name", ...}."""

    def __init__(self, index: Path | None):
        self._index = index
        self._stamp: tuple[int, int] | None = None
        self._names: dict[str, str] = {}

    def get(self, thread_id: str) -> str:
        if self._index is None:
            return ""
        try:
            stat = self._index.stat()
            stamp = (stat.st_size, stat.st_mtime_ns)
            if stamp != self._stamp:
                with open(self._index, "rb") as f:
                    f.seek(max(0, stat.st_size - TAIL_BYTES))
                    chunk = f.read(TAIL_BYTES)
                names = {}
                for line in chunk.split(b"\n"):
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(entry, dict) and isinstance(entry.get("id"), str) and isinstance(entry.get("thread_name"), str):
                        names[entry["id"]] = " ".join(entry["thread_name"].split())
                self._names, self._stamp = names, stamp
        except OSError:
            return ""
        name = self._names.get(thread_id, "")
        return name if len(name) <= TITLE_CHARS else name[: TITLE_CHARS - 3].rstrip() + "..."


class CodexSessions:
    """Codex sessions read from Codex's own files, ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl.

    Each file is one conversation: session_meta (id, cwd), then per turn event_msg task_started and task_complete
    (with last_agent_message), and token_count events whose rate_limits are Codex's own usage limits. So a Codex
    session shows as working while a turn runs, not only when it ends. Files are read incrementally; what was already
    in a file the first time it is seen (or after the lab restarts) updates the screen without a word.
    """

    ACTIVE_SECONDS = RECENT_LOG_SECONDS
    # A working turn quiet this long has its file checked, once a minute, for a Codex still writing it. A turn found
    # without one stays tracked a while past the scan window, and is remembered for a day so a later write that is
    # not a new turn (the Codex app opening the thread) cannot bring it back.
    GONE_QUIET_SECONDS, GONE_CHECK_SECONDS, GONE_KEEP_SECONDS, GONE_REMEMBER_SECONDS = 120.0, 60.0, 600.0, 86400.0
    STARTED = ("task_started", "turn_started")
    COMPLETE = ("task_complete", "turn_complete")
    THREAD_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.I)
    CONTEXT_PREFIX = re.compile(
        r"^(?:<(?:environment_context|user_instructions|instructions|user_action|turn_aborted|heartbeat|"
        r"recommended_plugins|external_codex_apps_[\w.-]+)(?=[\s/>])|#{1,6}\s+AGENTS\.md\b)", re.I)
    LEADING_IMAGES = re.compile(r"^(?:<image(?:\s[^<>]*)?>\s*</image>\s*)+", re.I)
    LEADING_BLOCK = re.compile(r"^<([a-z][\w:.-]*)(?:\s[^<>]*)?>(.*?)</\1>\s*", re.I)
    HEADING = re.compile(r"^#{1,6}\s+")
    TASK_BLOCK = re.compile(r"<task(?:\s[^<>]*)?>(.*?)</task>", re.I)
    MARKERS = tuple(f'"{kind}"'.encode() for kind in (
        "session_meta", *STARTED, *COMPLETE, "turn_aborted", "token_count", "user_message",
    ))

    def __init__(self, watcher: Watcher, root: Path | None = Path.home() / ".codex" / "sessions",
                 index: Path | None = Path.home() / ".codex" / "session_index.jsonl",
                 clock: Callable[[], float] = time.time, owned: Callable[[str], bool] | None = None,
                 held: Callable[[list[Path]], dict[Path, bool | None]] = held_open):
        """owned(thread id): a thread a lab task started. Its task's row shows it, so it gets no second row.
        held(rollout paths): which files a process still has open for writing (a running Codex keeps its rollout open)."""
        self._watcher = watcher
        self._owned = owned
        self._held = held
        self._root = root
        self._titles = CodexTitles(index)
        self._clock = clock
        self._files: dict[Path, dict] = {}
        self._limits: tuple[float, dict] | None = None  # (when seen, rate_limits)
        self._completed: dict[tuple[str, str], float] = {}  # (thread, turn) seen on disk or via notify
        self._gone: dict[str, tuple[str, float]] = {}  # thread -> (turn, when) of a turn whose Codex was gone
        self._lock = asyncio.Lock()

    def accept_completion(self, thread: str, turn: object, *, notify: bool = False) -> bool:
        """Allow either source to report a completion first, even if the rollout write lags the notification."""
        if isinstance(turn, str) and turn and self._gone.get(thread, ("",))[0] == turn:
            del self._gone[thread]  # the turn a look ended did end after all
        if (self._owned and self._owned(thread)) or (notify and any(
                f["id"] == thread and f.get("helper") for f in self._files.values())):
            return False
        if not isinstance(turn, str) or not turn:
            return not (notify and any(f["id"] == thread and f.get("completed") for f in self._files.values()))
        key = (thread, turn)
        if key in self._completed:
            return False
        self._completed[key] = self._clock()
        return True

    def limits(self) -> dict | None:
        """{'primary': {'used_percent', 'window_minutes', 'resets_at'}, 'secondary': {...}, 'seen': ts} or None."""
        return {**self._limits[1], "seen": self._limits[0]} if self._limits else None

    def _recent(self) -> dict:
        return dict(recent_logs(self._root, "*/*/*/rollout-*.jsonl", self._clock() - self.ACTIVE_SECONDS))

    @classmethod
    def _first_response_prompt(cls, lines: list[bytes]) -> str:
        candidates = (line for line in lines if b'"user"' in line and b'"input_text"' in line)
        for entry in records(candidates, (b'"response_item"',)):
            payload = entry.get("payload")
            if entry.get("type") != "response_item" or not isinstance(payload, dict):
                continue
            content = payload.get("content")
            if payload.get("type") != "message" or payload.get("role") != "user" or not isinstance(content, list):
                continue
            text = " ".join(part["text"] for part in content if isinstance(part, dict)
                            and part.get("type") == "input_text" and isinstance(part.get("text"), str))
            prompt = " ".join(text.split())
            if cls.CONTEXT_PREFIX.match(prompt):
                continue
            prompt = cls.LEADING_IMAGES.sub("", prompt)
            block = cls.LEADING_BLOCK.match(prompt)
            if block:
                remainder = prompt[block.end():]
                if remainder and not remainder.startswith("<"):
                    return cls.HEADING.sub("", remainder)
                task = cls.TASK_BLOCK.search(prompt)
                prompt = (task.group(1) if task else block.group(2)).strip() or prompt
            prompt = cls.HEADING.sub("", prompt)
            if prompt:
                return prompt
        return ""

    def _read_new(
        self, path: Path, offset: int, size: int, *, find_prompt: bool,
    ) -> tuple[int, list[dict], float | None, str]:
        if offset > size:
            offset = 0  # replaced or truncated
        if offset == size:
            return offset, [], None, ""
        start = max(offset, size - TAIL_BYTES)
        begin, chunk = log_chunk(path, start, size - start)
        header = log_chunk(path, 0, HEAD_BYTES)[1] if start and not offset else b""
        end = chunk.rfind(b"\n")
        lines = chunk.split(b"\n")[:-1]  # leave a half-written last record for the next scan
        header_lines = header.split(b"\n")[:-1]
        identity = (b'"session_meta"', b'"user_message"')
        events = [e for e in records(header_lines, identity) if e.get("type") == "session_meta" or (
            isinstance(e.get("payload"), dict) and e["payload"].get("type") == "user_message")]
        events.extend(records(lines, self.MARKERS))
        prompt = ""
        if find_prompt:
            prompt = self._first_response_prompt(header_lines) or self._first_response_prompt(lines)
        activity_at = None
        if start > offset and not any(e.get("type") == "event_msg" and isinstance(e.get("payload"), dict)
                                      and e["payload"].get("type") in (*self.STARTED, *self.COMPLETE, "turn_aborted")
                                      for e in events):
            # A long turn can push its start marker out of the bounded read.
            for entry in records(reversed(lines), (b'"response_item"', b'"turn_context"')):
                if entry.get("type") in ("response_item", "turn_context"):
                    activity_at = _epoch(entry.get("timestamp"))
                    break
        return begin + end + 1, events, activity_at, prompt

    async def poll(self) -> None:
        async with self._lock:
            now = self._clock()
            cutoff = now - self.ACTIVE_SECONDS
            self._completed = {key: seen for key, seen in self._completed.items() if seen >= cutoff}
            self._gone = {sid: gone for sid, gone in self._gone.items() if gone[1] >= now - self.GONE_REMEMBER_SECONDS}
            recent = await asyncio.to_thread(self._recent)
            expired_ids = set()
            for path in self._files.keys() - recent.keys():
                if self._keep(self._files[path]["id"], now):
                    with suppress(OSError):
                        recent[path] = path.stat()  # a quiet turn still working: keep looking at its file
                        continue
                expired_ids.add(self._files.pop(path)["id"])
            quiet: list[tuple[Path, dict, os.stat_result]] = []  # working turns gone quiet, for one lsof below
            for path, stat in recent.items():
                known = path in self._files
                if not known:
                    match = self.THREAD_ID.search(path.stem)
                    self._files[path] = {"offset": 0, "id": match[0] if match else None, "cwd": "", "first": "",
                                         "response_prompt": "", "stamp": None}
                info = self._files[path]
                sid = info["id"]
                if sid and self._owned and self._owned(sid):
                    await self._watcher.remove("codex", sid)
                    continue
                stamp = (stat.st_size, stat.st_mtime_ns)
                if info["stamp"] == stamp:
                    if self._due(info, stat.st_mtime, now):
                        quiet.append((path, info, stat))
                    continue
                previous_prompt = info["first"] or info["response_prompt"]
                try:
                    info["offset"], events, activity_at, prompt = await asyncio.to_thread(
                        self._read_new, path, info["offset"], stat.st_size, find_prompt=not previous_prompt)
                except OSError:
                    continue
                info["stamp"] = stamp
                if prompt:
                    info["response_prompt"] = prompt
                turn: tuple[str, str] | None = None  # the latest (state, detail) in this batch
                turn_at: float | None = None
                message = ""
                completion = None
                wrote = False  # the model answered (a token count) after the latest turn start in this batch
                for entry in events:
                    payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
                    record_type = entry.get("type")
                    kind = payload.get("type") if record_type == "event_msg" else record_type
                    if kind == "session_meta" and not info.get("meta_seen"):
                        info["meta_seen"] = True
                        if info["id"] is None and isinstance(payload.get("id"), str):
                            info["id"] = payload["id"]
                        info["cwd"] = payload.get("cwd") if isinstance(payload.get("cwd"), str) else info["cwd"]
                        source = payload.get("source")
                        subagent = source.get("subagent") if isinstance(source, dict) else None
                        # Not yours to answer: Codex's own helpers, and headless `codex exec` runs another agent or a
                        # script started (Dec 15: Claude's Codex lanes showed up as Codex chats on the beaver).
                        info["helper"] = (isinstance(subagent, dict) and (
                            "thread_spawn" in subagent or subagent.get("other") == "guardian")) or (
                            source == "exec" or payload.get("originator") == "codex_exec")
                    elif info.get("helper") and kind != "token_count":
                        continue
                    elif kind == "user_message" and not info["first"] and isinstance(payload.get("message"), str):
                        info["first"] = self.HEADING.sub("", " ".join(payload["message"].split()))
                    elif kind in self.STARTED:
                        turn, turn_at = ("working", ""), _epoch(entry.get("timestamp"))
                        message = ""
                        info["completed"], completion, wrote = False, None, False
                        info["turn"] = payload.get("turn_id") if isinstance(payload.get("turn_id"), str) else ""
                    elif kind in self.COMPLETE:
                        self._forget_gone(info["id"], payload.get("turn_id"))
                        message = payload.get("last_agent_message")
                        question = question_in(message, context=True)
                        turn = ("waiting", question) if question else ("finished", "")
                        turn_at = _epoch(entry.get("timestamp"))
                        info["completed"], completion = True, payload.get("turn_id")
                    elif kind == "turn_aborted":
                        self._forget_gone(info["id"], payload.get("turn_id"))
                        turn, turn_at = ("finished", "Interrupted"), _epoch(entry.get("timestamp"))
                        message = ""
                        info["completed"], completion = False, None
                    elif kind == "token_count":
                        wrote = wrote or bool(payload.get("info"))  # usage, not a rate-limit-only update
                        if isinstance(payload.get("rate_limits"), dict):
                            when = _epoch(entry.get("timestamp")) or self._clock()
                            if self._limits is None or when >= self._limits[0]:
                                self._limits = (when, payload["rate_limits"])
                sid = info["id"]
                if not sid or not info.get("meta_seen") or info.get("helper"):
                    continue
                if self._owned and self._owned(sid):
                    await self._watcher.remove("codex", sid)
                    continue
                current = self._watcher.state_of("codex", sid)
                gone = self._gone.get(sid)
                if gone and gone[0] and gone[0] == info.get("turn"):  # the turn a look found without its Codex
                    if turn == ("working", "") and not known:
                        turn, turn_at = ("finished", "Interrupted"), gone[1]  # read again from the top: still over
                    elif turn is None and wrote and current == "finished":
                        turn, turn_at = ("working", ""), None  # it wrote again, so its Codex was there after all
                        del self._gone[sid]
                if turn is None and current is None and activity_at is not None:
                    turn, turn_at = ("working", ""), activity_at
                elif turn is None and not known and current is None:
                    turn, turn_at = ("finished", ""), stat.st_mtime
                if turn and (completion is None or self.accept_completion(sid, completion)):
                    await self._show(info, turn, quiet=not known, at=turn_at if not known else None, message=message)
                elif current is not None and previous_prompt != (info["first"] or info["response_prompt"]):
                    await self._show(info, None, quiet=True)
                elif current == "working":
                    self._watcher.touch("codex", sid)
            if quiet:
                await self._end_gone(quiet, now)
            for sid in expired_ids - {info["id"] for info in self._files.values()} - {None}:
                if self._watcher.state_of("codex", sid) == "finished":
                    await self._watcher.remove("codex", sid)

    def _keep(self, sid: str | None, now: float) -> bool:
        """Whether a file past the scan window still needs reading: its turn says working, or a look just ended it."""
        gone = self._gone.get(sid) if sid else None
        return bool(sid) and (self._watcher.state_of("codex", sid) == "working" or (
            gone is not None and now - gone[1] < self.GONE_KEEP_SECONDS))

    def _due(self, info: dict, mtime: float, now: float) -> bool:
        return (bool(info["id"]) and self._watcher.state_of("codex", info["id"]) == "working"
                and now - mtime >= self.GONE_QUIET_SECONDS
                and now - info.get("checked", float("-inf")) >= self.GONE_CHECK_SECONDS)

    async def _end_gone(self, quiet: list[tuple[Path, dict, os.stat_result]], now: float) -> None:
        """A turn whose Codex was killed never gets an end marker, so its row said working for hours (Dec 9).
        When no process has its quiet file open for writing any more, the turn is over: Interrupted, without a word."""
        for _path, info, _stat in quiet:
            info["checked"] = now
        held = await asyncio.to_thread(self._held, [path for path, _info, _stat in quiet])
        for path, info, stat in quiet:
            if held.get(path) is not False:
                continue
            name = await self._name(info)  # first, so nothing can land between the last check and the update
            try:
                again = path.stat()
            except OSError:
                continue
            if ((again.st_dev, again.st_ino, again.st_size, again.st_mtime_ns)
                    != (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
                    or self._watcher.state_of("codex", info["id"]) != "working"
                    or (self._owned and self._owned(info["id"]))):
                continue  # it wrote, ended or was reported while lsof ran: the next poll reads what it wrote
            self._gone[info["id"]] = (info.get("turn", ""), self._clock())
            await self._show(info, ("finished", "Interrupted"), quiet=True, name=name)

    def _forget_gone(self, sid: str | None, turn: object) -> None:
        """A turn a look ended that then ended on disk: no later write may bring it back."""
        if sid and isinstance(turn, str) and turn and self._gone.get(sid, ("",))[0] == turn:
            del self._gone[sid]

    async def _name(self, info: dict) -> str:
        name = await asyncio.to_thread(self._titles.get, info["id"])
        if not name:
            first = info["first"] or info["response_prompt"]
            name = (first if len(first) <= TITLE_CHARS else first[: TITLE_CHARS - 3].rstrip() + "...") or (
                os.path.basename(info["cwd"].rstrip("/")) or "a session")
        return name

    async def _show(self, info: dict, turn: tuple[str, str] | None, *, quiet: bool, at: float | None = None,
                    name: str | None = None, message: object = "") -> None:
        name = name if name is not None else await self._name(info)
        if turn is None:
            current = self._watcher.session("codex", info["id"])
            if current is None:
                return
            state, detail = current.state, current.detail
        else:
            state, detail = turn
        await self._watcher.update(
            "codex", info["id"], name=name, state=state, detail=detail,
            tag=make_tag(os.path.basename(info["cwd"].rstrip("/"))), repo=os.path.basename(info["cwd"].rstrip("/")),
            fresh=turn is not None,  # each turn restarts the clock, and a title update preserves it
            quiet=quiet, at=at, message=message,
        )


class CodexNotify:
    """Codex's `notify` command (scripts/codex_notify.sh) reports each finished turn here.

    Codex sends only `agent-turn-complete` (thread-id, turn-id, cwd, input-messages, last-assistant-message), so a Codex
    session shows up when a turn ends: finished, or needs input when the turn ends on a question.
    """

    def __init__(self, watcher: Watcher, index: Path | None = Path.home() / ".codex" / "session_index.jsonl",
                 sessions: CodexSessions | None = None):
        self._watcher = watcher
        self._titles = CodexTitles(index)
        self._sessions = sessions

    async def handle(self, payload: dict) -> None:
        thread, cwd = payload.get("thread-id"), payload.get("cwd")
        if payload.get("type") != "agent-turn-complete" or not isinstance(thread, str) or not thread:
            return
        if self._sessions is not None:
            # The session files already say the turn ended: read them now instead of announcing it twice.
            await self._sessions.poll()
            if not self._sessions.accept_completion(thread, payload.get("turn-id"), notify=True):
                return
        cwd = cwd if isinstance(cwd, str) else ""
        name = await asyncio.to_thread(self._titles.get, thread)
        if not name:
            asked = payload.get("input-messages")
            first = asked[0] if isinstance(asked, list) and asked and isinstance(asked[0], str) else ""
            first = " ".join(first.split())
            name = (first if len(first) <= TITLE_CHARS else first[: TITLE_CHARS - 3].rstrip() + "...") or (
                os.path.basename(cwd.rstrip("/")) or "a session")
        question = question_in(payload.get("last-assistant-message"), context=True)
        state, detail = ("waiting", question) if question else ("finished", "")
        await self._watcher.update(
            "codex", thread, name=name, state=state, detail=detail, tag=make_tag(os.path.basename(cwd.rstrip("/"))),
            repo=os.path.basename(cwd.rstrip("/")),
            message=payload.get("last-assistant-message"),  # notify can beat the rollout write (Dec 15)
            fresh=True,  # every finished turn is news, even when the last one also finished
        )


class DevinPoller:
    """Polls Devin for sessions and keeps the Watcher in step.

    Discovers every working or waiting session and follows its changes through the end of the run.
    For a waiting session it reads Devin's latest message, so the beaver can say the question.
    Sessions in `exclude`, and the sessions they started, are never tracked: the DevinDash Bot chat orders food on
    a real card, so the Watcher keeps away from it and from the cart sessions it spins off.
    """

    DEEP_POLL_SECONDS = 60.0

    def __init__(self, watcher: Watcher, client, *, poll_seconds: float = 3.0,
                 exclude: set[str] | frozenset[str] = frozenset(), owned: Callable[[str], bool] | None = None):
        """owned(session id): a session a lab task started. Its task's row shows it, so it gets no second row."""
        self._exclude = {s.removeprefix("devin-") for s in exclude if s}
        self._owned = owned
        self._watcher = watcher
        self._client = client
        self._poll_seconds = poll_seconds
        self._tracked: set[str] = set()
        self._asked: dict[str, tuple[str, str]] = {}  # session id -> (event id, spoken question)
        self.urls: dict[str, str] = {}  # session id -> its page in Devin's web app, for Open on Mac (Dec 15)
        self._next_deep_poll = float("-inf")
        self._later_sessions: list[SessionInfo] = []

    async def _question(self, sid: str) -> tuple[str, bool]:
        """The waiting session's question, and whether it is a new one."""
        reader = getattr(self._client, "latest_devin_message", None)
        try:
            message = await reader(sid) if reader else None
        except Exception as exc:
            log.warning("Devin message read failed (%s)", type(exc).__name__)
            message = None
        if not message:
            return self._asked.get(sid, ("", ""))[1], False
        event_id = str(message.get("event_id", ""))
        previous = self._asked.get(sid)
        if previous and previous[0] == event_id:
            return previous[1], False
        question = condense(str(message.get("message") or ""))
        self._asked[sid] = (event_id, question)
        return question, previous is not None

    async def _sessions(self) -> tuple[list[SessionInfo], bool]:
        page = getattr(self._client, "session_page", None)
        if page is None:  # demo and test clients expose their complete list
            return await self._client.list_sessions(), True
        first, after, more = await page(after=None)
        now = self._watcher.now()
        complete = not more
        if not more or not after:
            self._later_sessions = []
            self._next_deep_poll = float("-inf")
        elif now >= self._next_deep_poll:
            self._next_deep_poll = now + self.DEEP_POLL_SECONDS
            later, cursors = [], set()
            for _ in range(MAX_PAGES - 1):
                if not more or not after or after in cursors:
                    break
                cursors.add(after)
                batch, after, more = await page(after=after)
                later.extend(batch)
            self._later_sessions = later
            complete = not more
        first_ids = {s.session_id for s in first}
        self._later_sessions = [s for s in self._later_sessions if s.session_id not in first_ids]
        return first + self._later_sessions, complete

    async def poll_once(self) -> None:
        listed, complete = await self._sessions()
        sessions: list[SessionInfo] = [
            s for s in listed
            if s.session_id.removeprefix("devin-") not in self._exclude
            and (s.parent_session_id or "").removeprefix("devin-") not in self._exclude
            and not (self._owned and self._owned(s.session_id))
        ]
        by_id = {s.session_id: s for s in sessions}
        self.urls.update({sid: s.url for sid, s in by_id.items() if isinstance(s.url, str) and s.url.startswith("https://")})
        for sid in list(self._tracked):
            if complete and sid not in by_id:
                self._tracked.discard(sid)
                self._asked.pop(sid, None)
                await self._watcher.remove("devin", sid)
            elif self._watcher.state_of("devin", sid) is None:
                self._tracked.discard(sid)
                self._asked.pop(sid, None)
        self._tracked.update(sid for sid, s in by_id.items() if s.state in ("working", "waiting"))
        for sid in self._tracked & by_id.keys():
            s = by_id[sid]
            asleep = s.status == "suspended" and s.status_detail in AT_REST_REASONS
            current = self._watcher.session("devin", sid)
            if asleep and current is not None and current.state == "waiting":
                # Put to sleep while it waits on you (about five minutes after its question, Dec 10): it still needs
                # you, and your reply wakes it. Not "finished", and its question stays; a new title still shows.
                nick = nickname(s.title)
                await self._watcher.update("devin", sid, name=nick, state="waiting", detail=current.detail,
                                           tag=make_tag(nick), quiet=True)
                continue
            detail, fresh = "", False
            if s.state == "waiting":
                detail, fresh = await self._question(sid)
            else:
                self._asked.pop(sid, None)
                if s.state == "finished" and s.pr_number:
                    detail = f"PR {s.pr_number.lstrip('#')} is open"
                elif s.state == "error":
                    detail = s.error_reason[:1].upper() + s.error_reason[1:]
            nick = nickname(s.title)
            await self._watcher.update(
                "devin", sid, name=nick, state=s.state, detail=detail, tag=make_tag(nick), fresh=fresh,
                message=detail if s.state == "waiting" and detail != EYES else "",
                quiet=asleep,  # a session put to sleep is not news: never "Devin finished" for it
            )

    async def run(self) -> None:
        while True:
            delay = self._poll_seconds
            try:
                await self.poll_once()
            except Exception as exc:
                log.warning("Devin poll failed (%s)", type(exc).__name__)
                retry_after = _retry_after(exc)
                if retry_after is not None:
                    delay = max(delay, retry_after)
            await asyncio.sleep(delay)


@dataclass(frozen=True)
class AntigravityTurn:
    state: str
    at: float | None
    prompt: str = ""


class AntigravityTranscripts:
    """Reads turn state, first prompt, and latest assistant message from an Antigravity transcript.jsonl under `root`."""

    def __init__(self, root: Path | None):
        self._root = root.resolve() if root else None

    def _resolve(self, path: object) -> Path | None:
        if self._root is None or not isinstance(path, str) or not path.endswith(".jsonl"):
            return None
        try:
            real = Path(path).resolve()
            real.relative_to(self._root)
            return real
        except (OSError, ValueError):
            return None

    def last_message(self, path: object) -> str:
        """The final assistant reply text for the current turn, or '' if unavailable."""
        real = self._resolve(path)
        if real is None:
            return ""
        try:
            start = max(0, real.stat().st_size - TAIL_BYTES)
            _, chunk = log_chunk(real, start, TAIL_BYTES)
        except OSError:
            return ""
        for entry in records(reversed(chunk.split(b"\n")), (b'"PLANNER_RESPONSE"', b'"USER_INPUT"')):
            kind = entry.get("type")
            if kind == "USER_INPUT":
                break  # do not leak an earlier turn's assistant message
            if kind == "PLANNER_RESPONSE":
                content = entry.get("content")
                if isinstance(content, str) and content.strip():
                    return content.strip()
        return ""

    def activity(self, path: object) -> AntigravityTurn | None:
        """Read the latest turn state and the first user prompt from an Antigravity transcript.jsonl."""
        real = self._resolve(path)
        if real is None:
            return None
        try:
            size = real.stat().st_size
            start = max(0, size - TURN_TAIL_BYTES)
            _, tail_chunk = log_chunk(real, start, TURN_TAIL_BYTES)
            head_chunk = log_chunk(real, 0, HEAD_BYTES)[1] if start else tail_chunk
        except OSError:
            return None
        turn_state, at = None, None
        for entry in records(reversed(tail_chunk.split(b"\n")), (b'"PLANNER_RESPONSE"', b'"USER_INPUT"')):
            kind = entry.get("type")
            if kind == "PLANNER_RESPONSE":
                turn_state = "working" if entry.get("tool_calls") else "finished"
            elif kind == "USER_INPUT":
                turn_state = "working"
            else:
                continue
            at = _epoch(entry.get("created_at"))
            break
        if turn_state is None:
            return None
        prompt = ""
        for entry in records(head_chunk.split(b"\n"), (b'"USER_INPUT"',)):
            if entry.get("type") == "USER_INPUT" and isinstance(entry.get("content"), str):
                prompt = entry["content"]
                break
        return AntigravityTurn(turn_state, at, prompt)

    def turn_over(self, path: object) -> bool:
        turn = self.activity(path)
        return bool(turn and turn.state == "finished")


class AntigravityHooks:
    """Turns Antigravity CLI lifecycle hook events (~/.gemini/config/hooks.json) and transcripts into Watcher updates.

    Install scripts/antigravity_hook.sh for SessionStart, PreInvocation, PostToolUse, and
    scripts/antigravity_stop_hook.sh for Stop (scripts/install_antigravity_hooks.py does it).
    """

    def __init__(self, watcher: Watcher, root: Path | None = Path.home() / ".gemini",
                 *, owned: Callable[[str], bool] | None = None):
        self._watcher = watcher
        self._root = root
        self._owned = owned
        self._transcripts = AntigravityTranscripts(root)
        self._paths: dict[str, str] = {}
        self._titled: set[str] = set()
        self._files: dict[Path, tuple[tuple[int, int, int], AntigravityTurn | None]] = {}
        self._discovered: set[str] = set()

    def paths(self) -> dict[str, str]:
        return dict(self._paths)

    def restore_paths(self, paths: object) -> None:
        if isinstance(paths, dict):
            self._paths.update({k: v for k, v in paths.items() if isinstance(k, str) and isinstance(v, str)})

    @staticmethod
    def _prompt_title(raw: object) -> str:
        if not isinstance(raw, str) or not raw.strip():
            return ""
        match = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", raw, flags=re.S)
        text = match.group(1) if match else raw
        text = " ".join(text.split())
        if not text:
            return ""
        if len(text) <= TITLE_CHARS:
            return text
        cut = text[: TITLE_CHARS - 3].rstrip()
        if " " in cut and len(cut.rsplit(" ", 1)[0]) >= TITLE_CHARS // 2:
            cut = cut.rsplit(" ", 1)[0].rstrip(",;:-")
        return cut + "..."

    def _name(self, sid: str, cwd: str, prompt: object) -> str:
        names = self._watcher.names("antigravity")
        if sid in self._titled and sid in names and names[sid]:
            return names[sid]
        title = self._prompt_title(prompt)
        if title:
            self._titled.add(sid)
            return title
        if sid in names and names[sid]:
            return names[sid]
        base = os.path.basename(cwd.rstrip("/")) or "Antigravity"
        taken, name, n = set(names.values()), base, 1
        while name in taken:
            n += 1
            name = f"{base} {n}"
        return name

    def _recent(self, since: float) -> dict[Path, tuple[tuple[int, int, int], AntigravityTurn | None]]:
        found = {}
        for path, stat in recent_logs(self._root, "antigravity*/brain/*/.system_generated/logs/transcript.jsonl", since):
            stamp = (stat.st_size, stat.st_mtime_ns, stat.st_ino)
            previous = self._files.get(path)
            if previous and previous[0] == stamp:
                found[path] = previous
            else:
                found[path] = (stamp, self._transcripts.activity(str(path)))
        return found

    async def poll(self) -> None:
        """Discover recent Antigravity sessions from disk transcripts without generating alerts."""
        since = self._watcher.now() - RECENT_LOG_SECONDS
        previous = self._files
        self._files = await asyncio.to_thread(self._recent, since)
        live = set()
        for path, (stamp, turn) in sorted(self._files.items(), key=lambda item: item[1][0][1], reverse=True):
            if turn is None or len(path.parents) < 3:
                continue
            sid = path.parents[2].name  # brain/<conversation_id>/.system_generated/logs/transcript.jsonl
            if not sid or sid in live:
                continue
            if self._owned and self._owned(sid):
                current = self._watcher.session("antigravity", sid)
                if current and current.transcript_only:
                    self._discovered.discard(sid)
                    self._paths.pop(sid, None)
                    await self._watcher.remove("antigravity", sid)
                continue
            at = turn.at if turn.at is not None else stamp[1] / 1e9
            if at < since:
                continue
            live.add(sid)
            current = self._watcher.session("antigravity", sid)
            old = previous.get(path)
            if (current and not current.transcript_only) or (old and old[1] == turn):
                continue
            self._discovered.add(sid)
            self._paths[sid] = str(path)
            name = self._name(sid, "", turn.prompt)
            await self._watcher.update(
                "antigravity", sid, name=name, state=turn.state, detail="",
                tag=make_tag(name), at=at, quiet=True, transcript_only=True, fresh=turn.state == "finished",
            )
        for sid in self._discovered - live:
            self._discovered.discard(sid)
            current = self._watcher.session("antigravity", sid)
            if current is None or (current.transcript_only and current.state != "finished"):
                self._paths.pop(sid, None)
                await self._watcher.remove("antigravity", sid)

    async def reconcile(self, quiet_for: float = QUIET_WORKING_SECONDS) -> None:
        """If a working Antigravity session went quiet (Esc / Ctrl-C / missed Stop), check its transcript."""
        for sid, name in self._watcher.quiet_working("antigravity", quiet_for):
            current = self._watcher.session("antigravity", sid)
            if current is None or current.transcript_only:
                continue
            over = await asyncio.to_thread(self._transcripts.turn_over, self._paths.get(sid))
            if over and self._watcher.session("antigravity", sid) is current and current.state == "working":
                await self._watcher.update("antigravity", sid, name=name, state="finished", detail="", quiet=True)

    async def last_message(self, payload: dict) -> str:
        path = payload.get("transcriptPath") or self._paths.get(str(payload.get("conversationId") or ""))
        if not path:
            return ""
        return await asyncio.to_thread(self._transcripts.last_message, path)

    async def set_detail(self, sid: str, detail: str) -> None:
        name = self._watcher.names("antigravity").get(sid)
        if name and self._watcher.state_of("antigravity", sid) == "waiting":
            await self._watcher.update("antigravity", sid, name=name, state="waiting", detail=detail)

    async def handle(self, payload: dict, ask: str | None = None, voice_ok: bool = True) -> int | None:
        event, sid = payload.get("hookEventName"), payload.get("conversationId")
        if not isinstance(event, str) or not isinstance(sid, str) or not sid:
            return None
        if isinstance(payload.get("transcriptPath"), str) and payload["transcriptPath"]:
            self._paths[sid] = payload["transcriptPath"]
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ""
        if not cwd and isinstance(payload.get("workspacePaths"), list) and payload["workspacePaths"]:
            first = payload["workspacePaths"][0]
            cwd = first if isinstance(first, str) else ""
        repo = os.path.basename(cwd.rstrip("/"))
        current = self._watcher.state_of("antigravity", sid)
        state, detail, quiet, fresh, message = None, "", False, False, ""

        if event == "SessionStart":
            if current is None:
                state, quiet = "finished", True
        elif event == "PreInvocation":
            inv = payload.get("invocationNum")
            if inv == 0 or current != "working":
                state = "working"
                fresh = inv == 0
        elif event == "PreToolUse":
            tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
            tool = tool_call.get("name")
            state = "waiting"
            fresh = True
            if ask:
                detail = f"It wants to {ask}. Say yes or no" if voice_ok else f"It wants to {ask}. Check it on your Mac"
            else:
                detail = f"Permission to use {tool}" if isinstance(tool, str) and tool else "Permission needed"
        elif event == "PostToolUse":
            if current != "working":
                state = "working"
        elif event == "Stop":
            reason = str(payload.get("terminationReason") or "")
            error = str(payload.get("error") or "").strip()
            message = payload.get("_beaver_message") if isinstance(payload.get("_beaver_message"), str) else ""
            if not message and "_beaver_message" not in payload:
                message = await self.last_message(payload)
            question = question_in(message, context=True)
            if reason == "ERROR" or error:
                state, detail = "error", (error or "Stopped with an error")[:120]
            elif reason == "USER_CANCELED":
                state, detail, quiet = "finished", "Interrupted", True
            elif question:
                state = "waiting"
                detail = CHOOSE_ON_SCREEN if payload.get("_beaver_choice") else question
                fresh = True
            elif payload.get("fullyIdle") is False:
                state, detail = "working", "Waiting on a background task"
            else:
                state = "finished"

        if state is None:
            return None
        self._discovered.discard(sid)
        name = self._name(sid, cwd, payload.get("lastUserInput"))
        turned = False if event == "SessionStart" else True
        return await self._watcher.update(
            "antigravity", sid, name=name, state=state, detail=detail,
            tag=make_tag(repo or name), repo=repo, message=message if event == "Stop" else "",
            fresh=fresh, quiet=quiet, turned=turned,
        )


class DemoDevin:
    """A scripted stand-in for the Devin API, for running the lab with no key. Not real sessions.

    The SSO session asks a question and waits until it is answered; the test session just finishes.
    """

    def __init__(self):
        self._t0 = time.monotonic()
        self.sent: list[tuple[str, str]] = []
        self._next_pr = 484
        self._s: dict[str, dict] = {
            "demo-sso": {
                "title": "Add SSO login to the billing dashboard", "ask_at": 12.0, "then": 18.0, "pr": 482,
                "q": "I found two ways to handle SSO. Extend the existing AuthProvider, or add the next-sso "
                     "library, which brings a new dependency. Which do you prefer?",
            },
            "demo-test": {"title": "Fix the flaky checkout test", "done_at": 24.0, "pr": 483},
        }

    def _elapsed(self) -> float:
        return time.monotonic() - self._t0

    def _detail(self, d: dict) -> str:
        t = self._elapsed()
        if "done_at" in d:
            return "finished" if t >= d["done_at"] else "working"
        if "answered_at" in d:
            return "finished" if t - d["answered_at"] >= d["then"] else "working"
        return "waiting_for_user" if t >= d["ask_at"] else "working"

    async def list_sessions(self, first: int = 100) -> list[SessionInfo]:
        out = []
        for sid, d in self._s.items():
            detail = self._detail(d)
            out.append(SessionInfo(
                session_id=sid, devin_id=f"devin-{sid}", url="", title=d["title"], status="running",
                status_detail=detail, tags=["beaver"],
                pull_requests=[{"pr_url": f"https://github.com/acme/app/pull/{d['pr']}"}] if detail == "finished" else [],
                created_at=0, updated_at=int(self._elapsed()),
            ))
        return out

    async def latest_devin_message(self, session_id: str) -> dict | None:
        d = self._s.get(session_id)
        if not d or "q" not in d:
            return None
        return {"event_id": f"evt-{session_id}-q", "source": "devin", "message": d["q"], "created_at": 0}

    async def send_message(self, session_id: str, text: str) -> dict:
        self.sent.append((session_id, text))
        d = self._s.get(session_id)
        if d and "q" in d and "answered_at" not in d:
            d["answered_at"] = self._elapsed()
        return {}

    async def create_session(self, prompt: str, title: str | None = None, tags=None, max_acu_limit=None) -> SessionInfo:
        sid = f"demo-new-{len(self._s)}"
        self._s[sid] = {"title": title or prompt, "done_at": self._elapsed() + 20.0, "pr": self._next_pr}
        self._next_pr += 1
        return (await self.list_sessions())[-1]

    async def close(self) -> None:
        pass
