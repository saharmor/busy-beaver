"""Voice tasks in the lab: a spoken line becomes a card, a hold starts the agent, and its answer comes back aloud.

    "New task: Claude, investigate webapp, why the weekly billing page is slow"

One card is up at a time, on the beaver (a lab-only "card" message) and on the Watcher page:
- a start card after a task line: "Hold to start";
- a commit card after a fix that changed files: "Hold for yes", and the lab commits on its own branch, never pushes;
- an easy-yes card when a run the lab started ends on an easy question: "Hold for yes", and the lab sends "Yes.".
A card is on screen for 30 s and valid for 60 s. Only a 1.5 s hold on a beaver that played the card's readback, or
the Start button on this Mac's own Watcher page, accepts it. Typed text and a spoken yes never do. A permission
request drops the card, and a yes card waits behind any other card.

Claude Code and Codex run as child processes (task_runners.py) in the repo, or for a fix in a worktree the lab makes
(worktrees.py). Devin gets a session capped in ACUs. Each task is a row on the beaver; how it ended is spoken, even in
focus mode, and kept under run/tasks/<id>/ (task_store.py).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import subprocess
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from device_link import ascii_text
from easy_yes import Verdict, classify, log_line, redact
from targets import Target
from task_parser import AGENTS, DEVIN_ACUS, HOLD_TO_START, Proposal, Refusal, parse_task, readback
from task_runners import BUSY, SAFETY, STOPPED, AntigravityRun, ClaudeRun, CodexRun, antigravity_argv, \
    antigravity_resume_argv, claude_argv, claude_resume_argv, codex_argv, codex_resume_argv
from task_store import ACTIVE, ENDED, NEXT, Task, TaskStore
from watch import AGENTS as FULL_NAMES
from watch import Watcher, make_tag
from watch_sources import EYES, condense, question_in
from worktrees import DEFAULT_ROOT, Worktree, WorktreeError, Worktrees

log = logging.getLogger("beaver.tasks")

SHOW_SECONDS = 30.0  # a card closes after this long on screen
VALID_SECONDS = 60.0  # and no hold counts after this long, whatever the screen did
SNOOZE_SECONDS = 600.0  # "Not now" on a yes card
WARN_PERCENT = 80
FIVE_HOUR_STOP = 95
WEEKLY_STOP = 90
RATES_SECONDS = 15 * 60  # how long a run's own rate-limit reading counts
CODEX_MODEL = "gpt-6.1-terra"
YES = "Yes."
PAGE_RESULT_CHARS = 20_000
PAGE_TASKS = 12
LABELS = {"start": ("Hold to start", "Cancel"), "commit": ("Hold for yes", "Not now"), "yes": ("Hold for yes", "Not now")}
DEVIN_PREAMBLE = ("Do not create branches, commits or pull requests, and do not push. Report findings only. Start with "
                  "one sentence a person can hear and understand. End with one yes or no question only if a decision "
                  "is needed. Task:")


@dataclass(frozen=True)
class Pinned:
    """A coding-agent CLI pinned when the lab started: the path it runs from, its version, and the file it was."""

    path: Path
    version: str
    stamp: tuple

    @classmethod
    def at(cls, path: str | Path | None, version: str = "") -> Pinned | None:
        stamp = _stamp(Path(path)) if path else None
        return cls(Path(path), version, stamp) if stamp else None

    def unchanged(self) -> bool:
        """False once the CLI was updated or removed: tasks then wait for a lab restart."""
        return _stamp(self.path) == self.stamp


def _stamp(path: Path) -> tuple | None:
    """The file a CLI path leads to, with its size and time. An update makes a new one."""
    try:
        real = path.resolve()
        stat = real.stat()
    except OSError:
        return None
    return (str(real), stat.st_size, stat.st_mtime_ns) if real.is_file() and os.access(real, os.X_OK) else None


@dataclass
class TaskSettings:
    """What main() decided for voice tasks: where they are kept, the repos, the pinned CLIs and the switches."""

    run_dir: Path
    targets: list[Target]
    default_alias: str
    claude: Pinned | None = None
    codex: Pinned | None = None
    antigravity: Pinned | None = None
    codex_model: str = CODEX_MODEL
    model: object = None  # the OpenAI client that reads task lines and sorts easy questions; None: fixed rules only
    easy_yes: bool = False
    allow_devin: bool = False  # ALLOW_DISPATCH: a Devin task spends ACUs
    devin_answers: bool = False  # ALLOW_DEVIN_ANSWERS: an easy yes may go to Devin
    worktree_root: Path = DEFAULT_ROOT


@dataclass
class Card:
    """The one card on the beaver: what a hold would do, and the line read out before the bar arms."""

    kind: str  # start, commit or yes
    task_id: int
    title: str
    detail: str
    text: str  # what was heard, the question, or the commit, in full
    say: str
    question: str = ""  # a yes card's question word for word: the card is void once the task's question changes
    verdict: Verdict | None = None
    id: str = ""
    created: float = 0.0
    speak_id: int | None = None


def failure_line(task_id: int, failure: str) -> str:
    """One sentence for a task that did not end well, saying what did not happen."""
    if failure == SAFETY:
        return f"Task {task_id} failed a safety check and did not run."
    if failure == BUSY:
        return "Codex is busy with that thread somewhere else. Nothing was sent."
    if failure.endswith("."):
        return failure  # already a whole sentence: a worktree refusal, or Devin's own reason
    return f"Task {task_id} {failure}. Nothing changed in your files."


def first_line(text: str) -> str:
    """The answer's opening line, condensed for the ear (at most 240 characters), or ''."""
    for line in (text or "").splitlines():
        line = re.sub(r"[*`]+", "", re.sub(r"^[\s#>*-]+", "", line)).strip()
        if line:
            return condense(line)
    return ""


def sentence(text: str) -> str:
    text = text.strip()
    return text if not text or text[-1] in ".?!" else f"{text}."


def slug(title: str) -> str:
    """A branch-name slug from the card title: 'weekly-billing-page-slow'."""
    return "-".join(re.findall(r"[a-z0-9]+", title.lower())[:4]) or "task"


def files_changed(stat: str) -> int:
    found = re.search(r"(\d+) files? changed", stat)
    return int(found.group(1)) if found else max(1, len(stat.splitlines()) - 1)


def git_head(cwd: Path) -> str:
    """The HEAD sha in cwd, for the easy-yes log, or '' when there is none."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    done = subprocess.run(["git", "-C", str(cwd), "rev-parse", "HEAD"], capture_output=True, text=True, env=env,
                          check=False)
    return done.stdout.strip() if done.returncode == 0 else ""


def end_leftover(pid_file: Path) -> None:
    """At lab start: a run the last lab left behind is killed with its whole group, if that pid is still the CLI."""
    try:
        pid_text, exe = pid_file.read_text().split(" ", 1)
        pid = int(pid_text)
    except (OSError, ValueError):
        return
    command = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
    if exe.strip() and exe.strip() in command:
        log.warning("Ending a task run the last lab left behind (pid %s)", pid)
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)
    pid_file.unlink(missing_ok=True)


class TaskManager:
    """Proposes, starts, follows and ends voice tasks. All on the lab's event loop."""

    def __init__(self, settings: TaskSettings, watcher: Watcher, *, devin=None,
                 held: Callable[[], bool] = lambda: False, ordering: Callable[[], bool] = lambda: False,
                 claude_usage: Callable[[], dict | None] = lambda: None,
                 codex_usage: Callable[[], list | None] = lambda: None,
                 on_change: Callable[[], Awaitable[None]] | None = None,
                 clock: Callable[[], float] = time.time, make_run=None):
        """held: a permission request is waiting. ordering: a beaver is in DevinDash. make_run(cls, *args, **kwargs)
        builds a run (tests pass fakes)."""
        self._settings = settings
        self._watcher = watcher
        self._devin = devin
        self._held, self._ordering = held, ordering
        self._claude_usage, self._codex_usage = claude_usage, codex_usage
        self._on_change = on_change
        self._clock = clock
        self._make_run = make_run or (lambda cls, *args, **kwargs: cls(*args, **kwargs))
        self._targets = {t.alias: t for t in settings.targets}
        self._store = TaskStore(settings.run_dir / "tasks", clock)
        self._worktrees = Worktrees(settings.worktree_root)
        self._easy_log = settings.run_dir / "easy_yes.jsonl"
        self.card: Card | None = None
        self._queue: list[Card] = []  # yes and commit cards waiting for the beaver, oldest first
        self._snoozed: dict[int, float] = {}  # task id -> until when "Not now" holds
        self._runs: dict[int, object] = {}
        self._devin_asked: dict[int, str] = {}  # task id -> the Devin message id already asked about
        self._rates: tuple[float, dict] | None = None  # (when, the last Claude run's five_hour/seven_day use)
        self._last_result = ""
        self._serial = 0
        self.interrupted = self._store.mark_interrupted()
        for task in self.interrupted:
            end_leftover(self._folder(task) / "pid")

    # Reading

    def owns_thread(self, thread_id: str) -> bool:
        """A Codex thread a task started: the Codex watcher skips it, the task's own row shows it."""
        return any(t.thread_id == thread_id for t in self._store.all())

    def owns_claude(self, session_id: str) -> bool:
        return any(t.agent == "claude" and t.session_id == session_id for t in self._store.all())

    def owns_antigravity(self, session_id: str) -> bool:
        return any(t.agent == "antigravity" and t.session_id == session_id for t in self._store.all())

    def owns_devin(self, session_id: str) -> bool:
        return any(t.devin_id == session_id for t in self._store.all())

    def card_frame(self) -> dict:
        """The card for the beaver. Lab only: the firmware ignores message types it does not know. `agent` and `alias`
        name who and where; a start card's `question` is its readback without the hold (the button says Start)."""
        card = self.card
        if card is None:
            return {"type": "card", "id": None}
        bar, cancel = LABELS[card.kind]
        task = self._store.get(card.task_id)
        frame = {"type": "card", "id": card.id, "kind": card.kind, "title": ascii_text(card.title)[:90],
                 "detail": ascii_text(card.detail)[:120], "text": ascii_text(redact(card.text))[:300],
                 "bar": bar, "cancel": cancel, "speak_id": card.speak_id,
                 "agent": FULL_NAMES.get(task.agent, "") if task else "", "alias": ascii_text(task.alias) if task else ""}
        if card.kind == "start":
            frame["question"] = ascii_text(redact(card.say.removesuffix(HOLD_TO_START)))[:300]
        return frame

    def card_view(self) -> dict | None:
        """The card for the Watcher page, whose Start button works only on this Mac."""
        card = self.card
        if card is None:
            return None
        bar, cancel = LABELS[card.kind]
        return {"id": card.id, "kind": card.kind, "title": card.title, "detail": card.detail,
                "text": redact(card.text), "say": card.say, "bar": bar, "cancel": cancel,
                "expires": card.created + SHOW_SECONDS}

    def view(self) -> list[dict]:
        """The newest tasks for the Watcher page's Tasks panel."""
        rows = []
        for task in reversed(self._store.all()[-PAGE_TASKS:]):
            tree = task.worktree or {}
            rows.append({
                "id": task.id, "agent": AGENTS.get(task.agent, task.agent), "logo": FULL_NAMES.get(task.agent, ""),
                "mode": task.mode, "alias": task.alias, "title": task.title, "task": task.task, "state": task.state,
                "step": task.step, "question": task.question, "failure": task.failure,
                "result": redact(task.result)[:PAGE_RESULT_CHARS], "resume": self._handle(task),
                "branch": tree.get("branch", ""), "worktree": tree.get("path", ""), "stat": tree.get("stat", ""),
                "commit": tree.get("commit", ""), "devin_url": task.devin_url,
                "can_stop": task.state in ACTIVE and task.agent != "devin",
                "can_remove": bool(tree.get("path")) and task.state not in ACTIVE,
            })
        return rows

    def summary(self) -> str:
        """The tasks, for the brief: what each open one is doing, and how many finished today."""
        today = time.localtime(self._clock())[:3]
        parts = [f"task {t.id} waits for you" if t.state == "waiting" else f"task {t.id} is {t.step or 'starting'}"
                 for t in self._store.active()]
        done = sum(t.state == "finished" and t.finished is not None and time.localtime(t.finished)[:3] == today
                   for t in self._store.all())
        line = f"Tasks: {', '.join(parts)}." if parts else ""
        if done:
            line += f" {done} task{'s' if done != 1 else ''} finished today."
        return line.strip() or "No tasks today."

    @staticmethod
    def _handle(task: Task) -> str:
        """How to pick the work up in a terminal, without writing into the lab's own session."""
        if task.agent == "claude" and task.session_id:
            return f"claude --resume {task.session_id} --fork-session"
        if task.agent == "codex" and task.thread_id:
            return f"codex resume {task.thread_id}"
        if task.agent == "antigravity" and task.session_id:
            return f"agy --conversation {task.session_id}"
        return ""

    # Proposing

    def available(self) -> list[str]:
        """The agents a new task may go to, for the beaver's New task screen: Claude Code, Codex and Antigravity when
        their CLI was found, Devin when starting it from the beaver is allowed and a Devin client exists."""
        found = [agent for agent in ("claude", "codex", "antigravity") if self._pinned(agent) is not None]
        return found + ["devin"] if self._settings.allow_devin and self._devin is not None else found

    async def heard(self, text: str, agent: str | None = None) -> None:
        """A task line: a card to hold, or one sentence saying why nothing started. `agent`: chosen on the beaver's
        New task screen before speaking, so the whole line is the task for that agent."""
        why = self._busy() or (self._agent_ready(agent) if agent is not None else "")
        if why:
            await self._say(why)
            return
        found = await parse_task(text, self._settings.targets, self._settings.default_alias,
                                 client=self._settings.model, agent=agent)
        if isinstance(found, Refusal):
            await self._say(found.say)
        else:
            await self.propose(found)

    async def redo(self, card_id: str, text: str) -> None:
        """Words said over a start card (its Redo): a new proposal for the same agent takes the card's place. When the
        new words are refused, the card stays as it was."""
        card = self.card
        task = self._store.get(card.task_id) if card is not None and card.kind == "start" else None
        if task is None or card.id != card_id:
            await self._say("That card is gone. Nothing started.")
            return
        found = await parse_task(text, self._settings.targets, self._settings.default_alias,
                                 client=self._settings.model, agent=task.agent)
        why = found.say if isinstance(found, Refusal) else self._guard(found.agent, found.mode, found.target)
        if why:
            await self._say(why)
            return
        if self.card is not card:  # it closed (or another took its place) while the words were read
            await self._say("That card is gone. Nothing started.")
            return
        self.card = None
        self._store.set_state(task, "stopped", failure="Replaced.")
        await self.propose(found)

    async def propose(self, p: Proposal) -> Card | None:
        """The start card for a proposal, with its readback, when every guard passes; else one sentence."""
        why = self._busy() or self._guard(p.agent, p.mode, p.target)
        if why:
            await self._say(why)
            return None
        task = self._store.new(p.agent, p.mode, p.target.alias, str(p.target.cwd), p.title, p.task, p.transcript)
        line = readback(p)
        warning = self._quota(p.agent)[1]
        if warning:
            line = f"{line.removesuffix(HOLD_TO_START)} {warning}{HOLD_TO_START}"
        safety = f"up to {DEVIN_ACUS} ACUs" if p.agent == "devin" else "new branch" if p.mode == "fix" else "read only"
        card = Card("start", task.id, p.title, f"{AGENTS[p.agent]} in {p.target.alias}: {p.mode}, {safety}",
                    p.transcript, line)  # the third line is what was heard, so a mishearing shows
        await self._show(card)
        return card

    def _busy(self) -> str:
        if self.card is not None:
            return "Another card is up. Tap Cancel first. Nothing started."
        if self._held():
            return "Answer the permission request first. Nothing started."
        if self._ordering():
            return "The beaver is busy with a food order. Nothing started."
        return ""

    def _guard(self, agent: str, mode: str, target: Target | None) -> str:
        """Why this task may not start now, or ''. Checked when the card is built and again at the hold."""
        if target is None:
            return "That repo is gone from targets.json. Nothing started."
        why = self._agent_ready(agent)
        if why:
            return why
        if mode == "fix" and not target.fix_allowed:
            return f"{target.alias[:1].upper()}{target.alias[1:]} is read only from the beaver. Nothing started."
        if agent == "devin" and not target.github:
            return f"I don't know where {target.alias} is on GitHub. Nothing started."
        if not target.cwd.is_dir() or not (target.path / ".git").exists():
            return f"{target.alias[:1].upper()}{target.alias[1:]} is not a git repo on this Mac. Nothing started."
        ok, why = self._store.can_start(agent, mode, target.alias)
        return why if not ok else self._quota(agent)[0]

    def _agent_ready(self, agent: str) -> str:
        name = AGENTS[agent]
        if agent == "devin":
            if self._devin is None:
                return "Devin is not connected. Nothing started."
            return "" if self._settings.allow_devin else "Starting Devin from the beaver is turned off. Nothing started."
        pinned = self._pinned(agent)
        if pinned is None:
            return f"{name} is not on this Mac. Nothing started."
        if not pinned.unchanged():
            return f"{name} changed since the lab started. Restart the lab. Nothing started."
        return ""

    def _pinned(self, agent: str) -> Pinned | None:
        if agent == "claude":
            return self._settings.claude
        if agent == "codex":
            return self._settings.codex
        if agent == "antigravity":
            return self._settings.antigravity
        return None

    def _quota(self, agent: str) -> tuple[str, str]:
        """(refusal, warning) from the agent's usage: refuse at 95% of five hours or 90% of the week, warn at 80%."""
        five = week = None
        if agent == "claude":
            view = self._claude_usage()
            if view and not view.get("stale"):
                if view["window"] == "five hour":
                    five, week = view["used"], view.get("week")
                else:
                    week = view["used"]
            if self._rates and self._clock() - self._rates[0] < RATES_SECONDS:  # the last run's own reading
                rates = self._rates[1]
                if "five_hour" in rates:
                    five = max(five or 0, round(rates["five_hour"] * 100))
                if "seven_day" in rates:
                    week = max(week or 0, round(rates["seven_day"] * 100))
        elif agent == "codex":
            for window in self._codex_usage() or []:
                if window["label"] == "5h":
                    five = round(window["used"])
                elif window["label"] == "wk":
                    week = round(window["used"])
        name = AGENTS[agent]
        if five is not None and five >= FIVE_HOUR_STOP:
            return f"{name}'s five-hour limit is at {five} percent. Nothing started.", ""
        if week is not None and week >= WEEKLY_STOP:
            return f"{name}'s weekly limit is at {week} percent. Nothing started.", ""
        near = [(used, words) for used, words in ((five, "five-hour"), (week, "weekly"))
                if used is not None and used >= WARN_PERCENT]
        if near:
            used, words = max(near)
            return "", f"{name} is at {used} percent of its {words} limit."
        return "", ""

    # The card

    async def _show(self, card: Card) -> None:
        self._serial += 1
        card.id, card.created, card.speak_id = f"{card.kind}-{card.task_id}-{self._serial}", self._clock(), None
        self.card = card
        await self._changed()
        speak_id = await self._say(card.say, True)
        if self.card is card:  # the bar arms on the beaver that plays this speech
            card.speak_id = speak_id if isinstance(speak_id, int) else None
            await self._changed()

    async def accept(self, card_id: object, *, heard: bool = True) -> bool:
        """A hold on the card. heard: the beaver that sent it played the readback (the page's Start passes True)."""
        card = self.card
        if card is None or card_id != card.id:
            await self._say("That card is gone. Nothing started.")
            return False
        if not heard:
            await self._say("Wait for the beaver to finish reading. Nothing started.")
            return False
        if self._clock() - card.created > VALID_SECONDS:
            await self._expire()
            return False
        self.card = None
        await self._changed()
        task = self._store.get(card.task_id)
        if card.kind == "start":
            await self._start(task)
        elif card.kind == "commit":
            await self._commit(task, card)
        else:
            await self._yes(task, card)
        await self.offer()
        return True

    async def from_device(self, kind: str, msg: dict, played: Callable[[int], bool]) -> None:
        """confirm_hold or cancel from a beaver while a card is up. played(id): that beaver played that speech."""
        card = self.card
        if card is None:
            return
        if kind == "cancel":
            if msg.get("id") in (None, card.id):
                await self.cancel()
            return
        await self.accept(msg.get("id"), heard=card.speak_id is not None and played(card.speak_id))

    async def cancel(self) -> None:
        """Cancel on a start card drops it; Not now on a yes card asks again in 10 minutes."""
        card, self.card = self.card, None
        if card is None:
            return
        if card.kind == "start":
            self._store.set_state(self._store.get(card.task_id), "stopped", failure="Dropped.")
            line = "Dropped."
        else:
            if card.verdict is not None:
                self._log_easy(card.question, card.verdict, shown=True, held=False)
            self._snoozed[card.task_id] = self._clock() + SNOOZE_SECONDS
            self._queue.insert(0, card)
            line = "Not now. I'll ask again in 10 minutes."
        await self._changed()
        await self._say(line)
        await self.offer()

    async def _expire(self) -> None:
        card, self.card = self.card, None
        if card.kind == "start":
            self._store.set_state(self._store.get(card.task_id), "expired")
            line = "Expired. Nothing started."
        else:
            if card.verdict is not None:
                self._log_easy(card.question, card.verdict, shown=True, held=False)
            line = "Expired. Nothing was sent." if card.kind == "yes" else "Expired. Nothing was committed."
        await self._changed()
        await self._say(line)
        await self.offer()

    async def permission_arrived(self) -> None:
        """A Claude Code permission request goes first: a start card is dropped, a yes card waits for later."""
        card, self.card = self.card, None
        if card is None:
            return
        if card.kind == "start":
            self._store.set_state(self._store.get(card.task_id), "stopped", failure="Dropped for a permission request.")
        else:
            self._queue.insert(0, card)
        await self._changed()
        if card.kind == "start":
            await self._say("Task not started. Say it again after this.", True)

    async def offer(self) -> None:
        """Show the oldest yes card that still holds, when nothing else has the beaver."""
        if self.card is not None or self._held() or self._ordering():
            return
        now = self._clock()
        for card in list(self._queue):
            task = self._store.get(card.task_id)
            if task is None or task.state != "waiting" or task.question != card.question:
                self._queue.remove(card)
            elif self._snoozed.get(card.task_id, 0.0) <= now:
                self._queue.remove(card)
                await self._show(card)
                return

    async def tick(self) -> None:
        """A few times a minute: close a card that was up too long, follow Devin tasks, show a waiting yes card."""
        if self.card is not None and self._clock() - self.card.created >= SHOW_SECONDS:
            await self._expire()
        await self._poll_devin()
        await self.offer()

    # Running

    async def _start(self, task: Task) -> None:
        target = self._targets.get(task.alias)
        why = self._guard(task.agent, task.mode, target)
        if why:
            self._store.set_state(task, "failed", failure=why)
            await self._changed()
            await self._say(why)
            return
        self._store.set_state(task, "confirmed")
        try:
            if task.agent == "devin":
                await self._start_devin(task, target)
            else:
                await self._start_local(task, target)
        except WorktreeError as exc:
            await self._fail(task, str(exc))
        except Exception:
            log.exception("Task %s could not start", task.id)
            await self._fail(task, f"Task {task.id} could not start. Nothing changed in your files.")

    async def _start_local(self, task: Task, target: Target) -> None:
        cwd, fields = target.cwd, {}
        if task.mode == "fix":
            w = await asyncio.to_thread(self._worktrees.create, target.cwd, task.id, slug(task.title))
            fields["worktree"] = {"repo": str(w.repo), "path": str(w.path), "branch": w.branch, "base": w.base}
            cwd = w.path / target.cwd.resolve().relative_to(w.repo)
        if task.agent == "claude":
            fields["session_id"] = str(uuid.uuid4())  # the lab's own id, so it can resume this run and no other
        self._store.set_state(task, "starting", cwd=str(cwd), **fields)
        await self._row(task, "working", "starting")
        await self._say(f"Started. Task {task.id}.")
        if task.agent == "claude":
            args = claude_argv(task.mode, task.transcript, task.session_id, f"beaver-{task.id} {task.title}")
        elif task.agent == "antigravity":
            args = antigravity_argv(task.mode, task.transcript)
        else:
            args = codex_argv(task.mode, task.transcript, cwd, self._folder(task) / "last.txt",
                              self._settings.codex_model)
        await self._launch(task, cwd, args)

    async def _start_devin(self, task: Task, target: Target) -> None:
        self._store.set_state(task, "starting")
        await self._row(task, "working", "starting")
        try:
            session = await self._devin.create_session(
                f"Repository: {target.github}\n\n{DEVIN_PREAMBLE} {task.transcript}",
                title=f"beaver {task.id}: {task.title}", tags=["beaver", f"beaver-task-{task.id}", task.mode],
                max_acu_limit=DEVIN_ACUS)
        except Exception as exc:
            log.warning("Devin create failed (%s)", type(exc).__name__)
            session = None
        session_id = getattr(session, "session_id", "")
        if not session_id:
            await self._fail(task, f"I could not reach Devin. Task {task.id} did not start.")
            return
        self._store.set_state(task, "running", devin_id=session_id, devin_url=getattr(session, "url", "") or "")
        await self._say(f"Started. Task {task.id}.")

    async def _launch(self, task: Task, cwd: Path, args: list[str]) -> None:
        """Start the pinned CLI for this task. Its end comes back through _ended."""
        pinned = self._pinned(task.agent)
        run = None

        async def on_session(session_id: str) -> None:
            field = "thread_id" if task.agent == "codex" else "session_id"
            if task.state == "starting":
                self._store.set_state(task, "running", **{field: session_id})
            elif getattr(task, field) != session_id:
                setattr(task, field, session_id)
                self._store.save(task)
            await self._changed()

        async def on_step(line: str) -> None:
            task.step = line  # not saved each time: the ledger keeps state changes only
            await self._row(task, "working", line)

        async def on_done(ok: bool, text: str, failure: str) -> None:
            self._runs.pop(task.id, None)
            (self._folder(task) / "pid").unlink(missing_ok=True)
            if getattr(run, "rate_limits", None):
                self._rates = (self._clock(), dict(run.rate_limits))
            try:
                await self._ended(task, ok, text, failure)
            except Exception:  # a git or disk error must not leave the task running forever
                log.exception("Task %s: reading how it ended failed", task.id)
                await self._fail(task, f"Task {task.id} ended, but the lab could not read how. "
                                       "Nothing changed in your files.")

        cls = ClaudeRun if task.agent == "claude" else AntigravityRun if task.agent == "antigravity" else CodexRun
        run = self._make_run(cls, pinned.path, cwd, task.mode, args, on_session=on_session, on_step=on_step,
                             on_done=on_done)
        self._runs[task.id] = run
        try:
            await run.start()
        except BaseException:
            self._runs.pop(task.id, None)
            raise
        if getattr(run, "pid", None):
            (self._folder(task) / "pid").write_text(f"{run.pid} {pinned.path}")

    async def _ended(self, task: Task, ok: bool, text: str, failure: str, *, ask: bool = True) -> None:
        """How a run (or a Devin session) ended: a failure line, a commit card, a question, or the first line."""
        if task.state in ENDED:
            return
        if text:
            (self._folder(task) / "result.md").write_text(text)
        if not ok:
            if failure == BUSY and task.question:  # the yes was not sent: the question still waits
                self._store.set_state(task, "waiting", step="")
                await self._row(task, "waiting", task.question)
                await self._say(failure_line(task.id, failure), True)
            elif failure == STOPPED:
                await self._stopped(task)
            else:
                await self._fail(task, failure_line(task.id, failure))
            return
        name, first = AGENTS[task.agent], first_line(text)
        if task.mode == "fix" and task.worktree and await self._fix_done(task, text):
            return
        question = question_in(text) if ask else ""
        if question:
            await self._asks(task, question, text)
            return
        plain = first not in ("", EYES)  # a line short enough to say; else the answer waits on the Mac
        said = f"{sentence(redact(first))} Details on your Mac." if plain else "The answer is on your Mac."
        if task.mode == "fix":
            line = f"{name} changed no files in {task.alias}. {said}"
        elif task.mode == "report" and plain:
            line = f"Report ready: {sentence(redact(first))} It is on your Mac."
        else:
            line = f"{name} finished task {task.id} on {task.alias}{':' if plain else '.'} {said}"
        self._move(task, "finished", result=text, step="", question="")
        await self._row(task, "finished", first if first != EYES else "")
        self._last_result = line
        await self._say(line)

    async def _fix_done(self, task: Task, text: str) -> bool:
        """A fix ended: an untouched worktree goes at once (False); changed files get the commit card (True)."""
        w = self._worktree(task)
        if not await asyncio.to_thread(self._worktrees.changed, w):
            await asyncio.to_thread(self._worktrees.remove, w)
            task.worktree = None
            return False
        stat = await asyncio.to_thread(self._worktrees.diff_stat, w)
        count, name = files_changed(stat), AGENTS[task.agent]
        changed = f"{name} changed {count} file{'s' if count != 1 else ''} in {task.alias}"
        question = f"Commit them on branch beaver/{task.id}?"
        self._move(task, "waiting", result=text, step="", question=question, worktree={**task.worktree, "stat": stat})
        await self._row(task, "waiting", question)
        self._queue.append(Card("commit", task.id, task.title, changed, f"{question} ({w.branch})",
                                f"{changed}. {question} Hold for yes.", question=question))
        await self.offer()
        return True

    async def _asks(self, task: Task, question: str, text: str) -> None:
        """The answer ends on a question: an easy one gets a yes card, any other waits on the Mac."""
        self._move(task, "waiting", result=text, step="", question=question)
        await self._row(task, "waiting", question)
        asks = f"{AGENTS[task.agent]} on {task.alias} asks: {redact(question)}"
        verdict = None
        if self._settings.easy_yes and (task.agent != "devin" or self._settings.devin_answers):
            verdict = await classify(question, text, self._settings.model)
        if verdict is not None and verdict.easy:
            self._queue.append(Card("yes", task.id, task.title, f"{AGENTS[task.agent]} on {task.alias} asks", question,
                                    f"{asks} Hold for yes.", question=question, verdict=verdict))
            await self.offer()
            return
        if verdict is not None:
            self._log_easy(question, verdict, shown=False, held=False)
        await self._say(f"{asks} Open it on your Mac.", True)

    async def _commit(self, task: Task, card: Card) -> None:
        if task is None or task.state != "waiting" or task.question != card.question:
            await self._say("That card is gone. Nothing was committed.")
            return
        w = self._worktree(task)
        try:
            sha = await asyncio.to_thread(self._worktrees.commit, w, f"beaver task {task.id}: {task.task}")
        except WorktreeError as exc:
            log.warning("Task %s commit failed: %s", task.id, exc)
            await self._say("The commit failed. Nothing was committed. The changes stay in the worktree.")
            return
        self._move(task, "finished", question="", worktree={**task.worktree, "commit": sha})
        self._log_easy(card.question, Verdict(True, "local_commit_non_main", 1.0, "the lab commits a fix"),
                       shown=True, held=True, sent="commit", head=w.base)
        await self._row(task, "finished", f"Committed on {w.branch}")
        self._last_result = f"Committed on branch beaver/{task.id}. Nothing was pushed."
        await self._say(self._last_result)

    async def _yes(self, task: Task, card: Card) -> None:
        """Send "Yes." to the run or Devin session the card was about, if it still asks the same question."""
        if task is None or task.state != "waiting" or task.question != card.question:
            await self._say("That question changed. Nothing was sent.")
            return
        why = self._agent_ready(task.agent) or self._quota(task.agent)[0]
        if why:
            await self._say(why.replace("Nothing started.", "Nothing was sent."))
            return
        head = ""
        if task.agent == "devin":
            if not self._settings.devin_answers:  # ALLOW_DEVIN_ANSWERS, checked again where the yes leaves
                await self._say("Answering Devin from the beaver is turned off. Nothing was sent.")
                return
            try:
                await self._devin.send_message(task.devin_id, YES)
            except Exception as exc:
                log.warning("Devin send failed (%s)", type(exc).__name__)
                await self._say("I could not reach Devin. Nothing was sent.")
                return
            self._store.set_state(task, "running", step="")
        else:
            head = await asyncio.to_thread(git_head, Path(task.cwd))
            if task.agent == "claude":
                args = claude_resume_argv(task.session_id, YES, task.mode)
            elif task.agent == "antigravity":
                args = antigravity_resume_argv(task.session_id, YES, task.mode)
            else:
                args = codex_resume_argv(task.thread_id, YES, task.mode, self._folder(task) / "last-yes.txt",
                                         self._settings.codex_model)
            self._store.set_state(task, "running", step="sending yes")
            try:
                await self._launch(task, Path(task.cwd), args)
            except Exception:
                log.exception("Task %s could not resume", task.id)
                await self._fail(task, f"Task {task.id} could not take the yes. Nothing was sent.")
                return
        self._log_easy(card.question, card.verdict, shown=True, held=True, sent=YES, head=head)
        await self._row(task, "working", "sending yes")
        await self._say(f"Sent yes to task {task.id}.")

    async def _poll_devin(self) -> None:
        """Devin tasks: the row follows the session, a question goes the easy-yes way, the end is spoken."""
        tasks = [t for t in self._store.active() if t.agent == "devin" and t.devin_id]
        if not tasks or self._devin is None:
            return
        try:
            sessions = {s.session_id: s for s in await self._devin.list_sessions()}
        except Exception as exc:
            log.warning("Devin poll failed (%s)", type(exc).__name__)
            return
        for task in tasks:
            s = sessions.get(task.devin_id)
            if s is None:
                continue
            if s.state == "working":
                if task.state == "waiting":
                    self._store.set_state(task, "running", step="")
                task.step = (s.status_detail or "working").replace("_", " ")
                await self._row(task, "working", task.step)
            elif s.state == "waiting":
                message = await self._devin_message(task)
                if message and str(message.get("event_id", "")) != self._devin_asked.get(task.id):
                    self._devin_asked[task.id] = str(message.get("event_id", ""))
                    text = str(message.get("message") or "")
                    question = question_in(text)
                    if question:
                        await self._asks(task, question, text)
                    else:
                        self._move(task, "waiting", result=text, step="", question="")
                        await self._row(task, "waiting", "Needs you")
                        await self._say(f"Devin on {task.alias} needs you. Open it on your Mac.", True)
            elif s.state == "finished":
                message = await self._devin_message(task)
                await self._ended(task, True, str((message or {}).get("message") or ""), "", ask=False)
            elif s.state == "error":
                await self._fail(task, f"Devin stopped task {task.id}: {s.error_reason}.")

    async def _devin_message(self, task: Task) -> dict | None:
        try:
            return await self._devin.latest_devin_message(task.devin_id)
        except Exception as exc:
            log.warning("Devin message read failed (%s)", type(exc).__name__)
            return None

    # Stopping and cleaning up

    async def stop(self, number: int | None = None) -> None:
        """'stop task' (the one running) or 'stop task 7'. With two running and no number, it names them."""
        active = self._store.active()
        if number is None:
            if not active:
                await self._say("No task is running.")
                return
            if len(active) > 1:
                await self._say(f"Tasks {' and '.join(str(t.id) for t in active)} are running. "
                                "Say stop task and its number. Nothing was stopped.")
                return
            number = active[0].id
        task = self._store.get(number)
        if task is None or task.state not in ACTIVE:
            await self._say(f"Task {number} is not running.")
            return
        await self.stop_task(task.id)

    async def stop_task(self, task_id: int) -> None:
        """Stop one task at once: its run ends, or its waiting card goes. Your files are never touched."""
        task = self._store.get(task_id)
        if task is None or task.state not in ACTIVE:
            return
        if task.agent == "devin":
            await self._say("I can't stop Devin from here. Stop it on your Mac.")
            return
        run = self._runs.get(task.id)
        if run is not None:
            await run.stop()  # the run's end says it was stopped
            return
        self._queue = [c for c in self._queue if c.task_id != task.id]
        if self.card is not None and self.card.task_id == task.id:
            self.card = None
            await self._changed()
        await self._stopped(task)

    async def _stopped(self, task: Task) -> None:
        await self._discard(task)
        line = failure_line(task.id, STOPPED)
        self._move(task, "stopped", failure=line, step="", question="")
        await self._row(task, "finished", "Stopped")
        await self._say(line)

    async def _fail(self, task: Task, line: str) -> None:
        await self._discard(task)
        self._move(task, "failed", failure=line, step="", question="")
        await self._row(task, "error", line)
        await self._say(line, True)

    async def _discard(self, task: Task) -> None:
        """A fix worktree nothing was changed in goes; one with changes stays for you on the Mac."""
        if not task.worktree:
            return
        w = self._worktree(task)
        try:
            if not await asyncio.to_thread(self._worktrees.changed, w):
                await asyncio.to_thread(self._worktrees.remove, w)
                task.worktree = None
        except WorktreeError as exc:
            log.warning("Task %s worktree left in place: %s", task.id, exc)

    async def remove_worktree(self, task_id: int) -> None:
        """The page's Remove worktree: git refuses one with changes not committed, so no work is thrown away."""
        task = self._store.get(task_id)
        if task is None or not task.worktree or task.state in ACTIVE:
            return
        try:
            await asyncio.to_thread(self._worktrees.remove, self._worktree(task))
        except WorktreeError:
            await self._say(f"I kept the worktree for task {task.id}. It has changes that are not committed.")
            return
        task.worktree = None
        self._store.save(task)
        await self._changed()
        await self._say(f"Removed the worktree for task {task.id}.")

    async def read_result(self) -> None:
        await self._say(self._last_result or "No task has finished yet.")

    async def start(self) -> None:
        """At lab start: rows a restart left behind for interrupted tasks go."""
        for task in self.interrupted:
            if self._watcher.state_of(task.agent, f"task-{task.id}") is not None:
                await self._watcher.remove(task.agent, f"task-{task.id}")

    async def shutdown(self) -> None:
        """At lab exit: every run the lab started ends with its process group."""
        await asyncio.gather(*(run.stop() for run in list(self._runs.values())), return_exceptions=True)

    # Helpers

    def _move(self, task: Task, state: str, **fields) -> None:
        """set_state, through running when a run ends before it said it started; a task already in that state (a
        Devin session asking again) only gets the new fields."""
        if task.state == state:
            for name, value in fields.items():
                setattr(task, name, value)
            self._store.save(task)
            return
        if task.state == "starting" and state not in NEXT["starting"]:
            self._store.set_state(task, "running")
        self._store.set_state(task, state, **fields)

    async def _row(self, task: Task, state: str, detail: str = "") -> None:
        """The task's row on the beaver: icon, title, 'alias / agent', time, and the step line on the page. A row that
        changes redraws the page too, with the task list."""
        await self._watcher.update(task.agent, f"task-{task.id}", name=task.title, state=state, detail=detail,
                                   tag=make_tag(task.alias), repo=task.alias, quiet=True)

    def _worktree(self, task: Task) -> Worktree:
        w = task.worktree or {}
        return Worktree(Path(w["repo"]), Path(w["path"]), w["branch"], w["base"])

    def _folder(self, task: Task) -> Path:
        return self._settings.run_dir / "tasks" / str(task.id)

    def _log_easy(self, question: str, verdict: Verdict, *, shown: bool, held: bool, sent: str = "",
                  head: str = "") -> None:
        line = log_line(question, verdict, shown=shown, held=held, sent=sent, head=head, at=self._clock())
        try:
            with self._easy_log.open("a") as f:
                f.write(json.dumps(line, ensure_ascii=False) + "\n")
        except OSError as exc:
            log.warning("Could not write the easy-yes log (%s)", type(exc).__name__)

    async def _say(self, text: str, alert: bool = False) -> object:
        return await self._watcher.say(text, alert)

    async def _changed(self) -> None:
        if self._on_change is not None:
            await self._on_change()
