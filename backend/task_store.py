"""Task store: every voice task the beaver proposes, from the card to its end, kept on disk.

Each task lives in run/tasks/<id>/task.json, written whole on every save, so a crash never leaves half a file.
Every save also adds one line to run/tasks.jsonl, the ledger the daily caps count from. The ledger only grows, so a
task folder that is cleaned up later still counts for its day, and ids only go up, across restarts.

A task moves proposed -> confirmed -> starting -> running -> waiting, and ends finished, failed, stopped, expired or
interrupted. At lab start, whatever the last run left open is closed: a card that was up expires, and a task that was
accepted or running is interrupted.
"""
from __future__ import annotations

import dataclasses
import json
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from watch import AGENTS

STATES = ("proposed", "confirmed", "starting", "running", "waiting",
          "finished", "failed", "stopped", "expired", "interrupted")
ACTIVE = ("starting", "running", "waiting")
ENDED = ("finished", "failed", "stopped", "expired", "interrupted")
# Where each state may go next. An ended task never moves again. Waiting goes back to running when its question
# is answered.
NEXT = {
    "proposed": ("confirmed", "failed", "stopped", "expired"),
    "confirmed": ("starting", "failed", "stopped", "interrupted"),
    "starting": ("running", "failed", "stopped", "interrupted"),
    "running": ("waiting", "finished", "failed", "stopped", "interrupted"),
    "waiting": ("running", "finished", "failed", "stopped", "interrupted"),
}
MAX_PER_AGENT = 1
MAX_RUNNING = 2
MAX_FIXES_PER_REPO = 1
LOCAL_AGENTS = ("claude", "codex", "antigravity")
LOCAL_PER_DAY = 10
DEVIN_PER_DAY = 3
# What a ledger line keeps: enough to count the caps without the task's folder.
LEDGER_FIELDS = ("id", "agent", "mode", "alias", "state", "started", "finished")


@dataclass
class Task:
    """One voice task, exactly as its task.json holds it."""

    id: int
    agent: str  # claude, codex or devin
    mode: str  # investigate, report or fix
    alias: str  # the target repo's alias in targets.json
    cwd: str
    title: str
    task: str  # what the agent is asked to do
    transcript: str  # what was heard
    state: str = "proposed"
    created: float | None = None
    started: float | None = None
    finished: float | None = None
    session_id: str = ""
    thread_id: str = ""
    devin_id: str = ""
    devin_url: str = ""
    worktree: dict | None = None  # a fix's lab worktree: path, branch, base
    step: str = ""  # the latest step line, such as 'reading builder.py'
    result: str = ""
    failure: str = ""
    question: str = ""  # the question the agent ended on, while it waits for an answer


# Fields set_state may change: everything but the id and the state itself.
_SETTABLE = {f.name for f in dataclasses.fields(Task)} - {"id", "state"}


def _day(ts: float) -> tuple:
    return time.localtime(ts)[:3]


class TaskStore:
    """The lab's tasks, in memory and under root (run/tasks), with the ledger next to it (run/tasks.jsonl)."""

    def __init__(self, root: Path, clock: Callable[[], float] = time.time):
        self._root = Path(root)
        self._ledger_path = self._root.parent / "tasks.jsonl"
        self._clock = clock
        self._root.mkdir(parents=True, exist_ok=True)
        self._tasks: dict[int, Task] = {}
        self._ledger: dict[int, dict] = {}  # the latest ledger line of each task
        folders = {int(folder.name) for folder in self._root.iterdir() if folder.name.isdigit()}
        for task_id in folders:
            try:
                task = Task(**json.loads((self._root / str(task_id) / "task.json").read_text()))
            except (OSError, ValueError, TypeError):
                continue  # an unreadable folder still keeps its id from being used again
            self._tasks[task.id] = task
        self._read_ledger()
        self._next = max(folders | set(self._ledger), default=0) + 1

    def _read_ledger(self) -> None:
        try:
            text = self._ledger_path.read_text()
        except FileNotFoundError:
            return
        for line in text.splitlines():
            try:
                entry = json.loads(line)
                self._ledger[int(entry["id"])] = entry
            except (ValueError, KeyError, TypeError):
                continue  # a line cut short by a crash
        if text and not text.endswith("\n"):
            with self._ledger_path.open("a") as ledger:  # so the next line does not join the cut one
                ledger.write("\n")

    def new(self, agent: str, mode: str, alias: str, cwd: str, title: str, task: str, transcript: str) -> Task:
        """A proposed task with the next id, saved at once so the id is never handed out twice."""
        proposed = Task(id=self._next, agent=agent, mode=mode, alias=alias, cwd=cwd, title=title, task=task,
                        transcript=transcript, created=self._clock())
        self._next += 1
        self.save(proposed)
        return proposed

    def save(self, task: Task) -> None:
        """Write the task's file whole, through a temp file, then add its line to the ledger."""
        folder = self._root / str(task.id)
        folder.mkdir(exist_ok=True)
        tmp = folder / "task.json.tmp"
        tmp.write_text(json.dumps(asdict(task), ensure_ascii=False))
        tmp.replace(folder / "task.json")
        entry = {"at": self._clock(), **{name: getattr(task, name) for name in LEDGER_FIELDS}}
        with self._ledger_path.open("a") as ledger:
            ledger.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self._tasks[task.id] = task
        self._ledger[task.id] = entry

    def get(self, task_id: int) -> Task | None:
        return self._tasks.get(task_id)

    def all(self) -> list[Task]:
        return [self._tasks[task_id] for task_id in sorted(self._tasks)]

    def active(self) -> list[Task]:
        """Tasks the lab has started and not yet ended: starting, running or waiting."""
        return [task for task in self.all() if task.state in ACTIVE]

    def set_state(self, task: Task, state: str, **fields) -> Task:
        """Move the task on, set the given fields and save it. Starting stamps the start time and an ending stamps
        the finish time. A move the lifecycle does not allow raises ValueError and changes nothing."""
        if state not in NEXT.get(task.state, ()):
            raise ValueError(f"task {task.id} cannot go from {task.state} to {state}")
        unknown = set(fields) - _SETTABLE
        if unknown:
            raise TypeError(f"not a task field: {', '.join(sorted(unknown))}")
        for name, value in fields.items():
            setattr(task, name, value)
        task.state = state
        if state == "starting":
            task.started = self._clock()
        if state in ENDED:
            task.finished = self._clock()
        self.save(task)
        return task

    def can_start(self, agent: str, mode: str, alias: str) -> tuple[bool, str]:
        """Whether a new task fits under the caps. When it does not, the one line the beaver says instead.
        Running caps count active tasks; the daily caps count tasks started today, from the ledger."""
        active = self.active()
        same_agent = [task for task in active if task.agent == agent]
        if len(same_agent) >= MAX_PER_AGENT:
            return False, f"{AGENTS.get(agent, agent)} is busy with task {same_agent[0].id}. Nothing started."
        if len(active) >= MAX_RUNNING:
            return False, f"{MAX_RUNNING} tasks are running already. Nothing started."
        fixes = [task for task in active if task.mode == "fix" and task.alias == alias]
        if mode == "fix" and len(fixes) >= MAX_FIXES_PER_REPO:
            return False, f"Task {fixes[0].id} is already fixing {alias}. Nothing started."
        today = _day(self._clock())
        started = [entry.get("agent") for entry in self._ledger.values()
                   if entry.get("started") is not None and _day(entry["started"]) == today]
        if agent == "devin" and started.count("devin") >= DEVIN_PER_DAY:
            return False, f"Devin already ran {DEVIN_PER_DAY} tasks today. Nothing started."
        if agent in LOCAL_AGENTS and sum(name in LOCAL_AGENTS for name in started) >= LOCAL_PER_DAY:
            return False, f"Today's {LOCAL_PER_DAY} local tasks are used up. Nothing started."
        return True, ""

    def mark_interrupted(self) -> list[Task]:
        """At lab start only: close what the last run left open. A proposal expires, since its card is gone. A task
        that was accepted, starting, running or waiting is interrupted. Returns the interrupted tasks, so the
        caller can stop what is left of them."""
        interrupted = []
        for task in self.all():
            if task.state == "proposed":
                self.set_state(task, "expired")
            elif task.state not in ENDED:
                line = f"Task {task.id} was interrupted when the lab restarted."
                interrupted.append(self.set_state(task, "interrupted", failure=line))
        return interrupted
