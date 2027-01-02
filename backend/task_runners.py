"""Runs Claude Code and Codex as child processes for voice tasks, with the guards from the approved plan.

The lab builds every command line itself (the pure functions below), starts the pinned binary in its own process
group with stdin from /dev/null and an env built from scratch, and reads the CLI's JSON lines:

- Claude Code, `claude -p --output-format stream-json`. Its first event (system/init) is a launch check: the tools,
  the permission mode, the MCP servers, the folder and the model must be what was asked, or the whole group is killed
  before any work.
- Codex, `codex exec --json`. thread.started gives the thread id, command_execution items the step line, the last
  agent_message the answer.

Read-only runs get no shell and no write tools (Claude) or the read-only sandbox (Codex). A fix edits only a worktree
the lab made (worktrees.py), and the agent never commits. Never `claude -w`, plan mode or bypassPermissions.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from pathlib import Path

log = logging.getLogger("beaver.tasks")

CLAUDE_MODEL = "sonnet"
CLAUDE_TOOLS = {"investigate": "Read,Grep,Glob", "report": "Read,Grep,Glob", "fix": "Read,Grep,Glob,Edit,Write"}
CLAUDE_PERMISSION = {"investigate": "dontAsk", "report": "dontAsk", "fix": "acceptEdits"}
CLAUDE_MAX_TURNS = {"investigate": 25, "report": 25, "fix": 40}
CLAUDE_BUDGET_USD = "5"  # a runaway guard only: under about $0.25 it kills a run, because the estimate uses list price
CLAUDE_NO_HOOKS = '{"disableAllHooks":true}'
CODEX_SANDBOX = {"investigate": "read-only", "report": "read-only", "fix": "workspace-write"}
ANTIGRAVITY_MODE = {"investigate": "plan", "report": "plan", "fix": "accept-edits"}
WALL_CLOCK = {"investigate": 15 * 60, "report": 15 * 60, "fix": 25 * 60}  # seconds
GRACE_SECONDS = 5.0  # between SIGINT, SIGTERM and SIGKILL to the group
STEP_SECONDS = 5.0  # at most one step line this often
STEP_CHARS = 40
LINE_LIMIT = 1 << 24  # stream-json lines carry whole tool results
STDERR_TAIL = 16_384
DEAD_DATABASE_URL = "postgresql://localhost:1/none"  # some repos fall back to a production database when nothing is set
FORBIDDEN_ENV = ("ANTHROPIC_", "CLAUDE_CODE_", "OPENAI_", "DEVIN_", "BEAVER_")
PINNED_ENV = ("PATH", "APP_ENV", "DATABASE_URL")

PREAMBLES = {
    "investigate": ("Read only: do not change any file. Your answer will be read aloud. Start with one sentence a "
                    "person can hear and understand. Use at most 5 sentences. Ask one yes or no question only if a "
                    "decision is needed. Task:"),
    "report": ("Read only: do not change any file. Start with one sentence a person can hear and understand, and keep "
               "that summary to at most 5 sentences. Ask one yes or no question only if a decision is needed. Then "
               "write the full report in Markdown in this same final message. The lab saves it for you. Task:"),
    "fix": ("Make the smallest change that does the task. Change files in this folder only. Do not commit. End with "
            "two sentences: what changed, and how to check it. Task:"),
}

# Failure phrases. Each reads after 'Task 7', for example 'Task 7 failed a safety check.'
SAFETY = "failed a safety check"
STEP_LIMIT = "hit its step limit"
COST_CAP = "stopped at its cost cap"
STOPPED = "was stopped"
BUSY = "was not sent, because Codex is busy with that thread somewhere else"
ERROR = "ended with an error"
CLAUDE_FAILURES = {"error_max_turns": STEP_LIMIT, "error_max_budget_usd": COST_CAP}

STEP_VERBS = {"Read": ("reading", "file_path"), "Edit": ("editing", "file_path"), "Write": ("writing", "file_path"),
              "Grep": ("searching", "pattern"), "Glob": ("looking for", "pattern")}
SHELL_WRAPPED = re.compile(r"^\S*sh -lc (['\"])(.*)\1$", re.S)

OnText = Callable[[str], Awaitable[None]]
OnDone = Callable[[bool, str, str], Awaitable[None]]


def clean_env(exe: Path, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """The child's env, built from scratch rather than copied from the lab's.

    It has who and where the user is, a PATH with only the CLI's own folder (claude's node lives there) and the system
    folders, and a dead local database, so no code an agent reads or runs reaches PROD. API keys (billing would move
    off the Max plan), CLAUDE_CODE_* and the lab's own secrets never get in: extra may not carry them, nor change the
    pinned keys.
    """
    exe = Path(exe)
    if not exe.is_absolute():
        raise ValueError("The CLI must be pinned by its full path")
    env = {key: os.environ[key] for key in ("HOME", "USER", "LANG", "TMPDIR") if key in os.environ}
    env.update(PATH=f"{exe.parent}:/usr/bin:/bin", APP_ENV="local", DATABASE_URL=DEAD_DATABASE_URL)
    for key, value in (extra or {}).items():
        if key.startswith(FORBIDDEN_ENV) or key in PINNED_ENV:
            raise ValueError(f"{key} may not be set for a task run")
        env[key] = value
    return env


def _prompt(mode: str, task: str) -> str:
    """The mode's preamble, then the task as heard. It never starts with '-', so it is never read as a flag."""
    return f"{PREAMBLES[mode]} {task}"


def _claude_flags(mode: str, model: str) -> list[str]:
    return ["--model", model, "--permission-mode", CLAUDE_PERMISSION[mode], "--tools", CLAUDE_TOOLS[mode],
            "--setting-sources", "project", "--settings", CLAUDE_NO_HOOKS, "--strict-mcp-config",
            "--max-turns", str(CLAUDE_MAX_TURNS[mode]), "--max-budget-usd", CLAUDE_BUDGET_USD]


def claude_argv(mode: str, prompt: str, session_id: str, name: str, model: str = CLAUDE_MODEL) -> list[str]:
    """The arguments after the claude binary for a new run. The lab makes session_id (a uuid4) so it can resume it."""
    return ["-p", "--output-format", "stream-json", "--verbose", "--session-id", session_id, "-n", name,
            *_claude_flags(mode, model), _prompt(mode, prompt)]


def claude_resume_argv(session_id: str, text: str, mode: str) -> list[str]:
    """The same flags, sending text (an easy 'Yes.') into a session the lab started. Never a session it did not."""
    return ["-p", "--output-format", "stream-json", "--verbose", "--resume", session_id,
            *_claude_flags(mode, CLAUDE_MODEL), text]


def codex_argv(mode: str, prompt: str, cwd: Path, last_path: Path, model: str) -> list[str]:
    """The arguments after the codex binary for a new run: no user config or rules, the mode's sandbox, JSON lines."""
    return ["exec", "--ignore-user-config", "--ignore-rules", "-c", f'model="{model}"',
            "-c", 'model_reasoning_effort="medium"', "-s", CODEX_SANDBOX[mode], "--json", "-o", str(last_path),
            "-C", str(cwd), _prompt(mode, prompt)]


def codex_resume_argv(thread_id: str, text: str, mode: str, last_path: Path, model: str) -> list[str]:
    """Sends text into a thread the lab started, always by its id, never --last. Resume has no -C: the caller runs it
    in the original folder."""
    return ["exec", "resume", "--ignore-user-config", "--ignore-rules", "-c", f'sandbox_mode="{CODEX_SANDBOX[mode]}"',
            "-c", f'model="{model}"', "--json", "-o", str(last_path), thread_id, text]


def antigravity_argv(mode: str, prompt: str) -> list[str]:
    """The arguments after the agy binary for a new run: plan mode for read-only tasks, accept-edits in a fix worktree."""
    return ["--output-format", "stream-json", "--disable-slash-commands", "--mode", ANTIGRAVITY_MODE[mode],
            f"-p={_prompt(mode, prompt)}"]


def antigravity_resume_argv(conversation_id: str, text: str, mode: str) -> list[str]:
    """Sends text (e.g. an easy 'Yes.') into an Antigravity conversation the lab started."""
    return ["--conversation", conversation_id, "--output-format", "stream-json", "--disable-slash-commands",
            "--mode", ANTIGRAVITY_MODE[mode], f"-p={text}"]


def claude_step(tool: object, args: object) -> str:
    """What a Claude tool call is doing, in a few words: 'reading builder.py', 'searching newsletter'."""
    verb, key = STEP_VERBS.get(str(tool), (f"using {tool}", ""))
    value = str(args.get(key) or "") if isinstance(args, dict) and key else ""
    if key == "file_path":
        value = Path(value).name
    return f"{verb} {value}".strip()[:STEP_CHARS]


def codex_step(command: object) -> str:
    """What a Codex command is doing, from its first two words: 'running git log'."""
    text = str(command or "")
    if wrapped := SHELL_WRAPPED.match(text):
        text = wrapped.group(2)
    return " ".join(["running", *text.split()[:2]])[:STEP_CHARS]


def timed_out(seconds: float) -> str:
    return f"ran over {round(seconds / 60)} minutes and was stopped"


def _dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


class AgentRun:
    """One CLI run the lab started, from start() until on_done.

    The caller pins the binary and builds args with the functions above. The run gets its own process group (so a stop
    or the wall clock reaches every child it spawned), stdin from /dev/null and clean_env(). At the wall clock (15 min
    to investigate or report, 25 min to fix) the group gets SIGINT, then SIGTERM after 5 s, then SIGKILL.

    on_session gets the session or thread id, on_step a short line such as 'reading builder.py' at most once per 5 s,
    and on_done is called exactly once: ok, the answer, and on failure a phrase that reads after 'Task 7'.
    """

    def __init__(self, exe: Path, cwd: Path, mode: str, args: list[str], *, on_session: OnText, on_step: OnText,
                 on_done: OnDone, wall_clock: float | None = None, grace: float = GRACE_SECONDS,
                 clock: Callable[[], float] = time.monotonic):
        if mode not in WALL_CLOCK:
            raise ValueError(f"Unknown task mode: {mode}")
        self.exe, self.cwd, self.mode, self.args = Path(exe), Path(cwd), mode, list(args)
        self.on_session, self.on_step, self.on_done = on_session, on_step, on_done
        self.wall_clock = WALL_CLOCK[mode] if wall_clock is None else wall_clock
        self.grace = grace
        self._clock = clock
        self._proc: asyncio.subprocess.Process | None = None
        self._watcher: asyncio.Task | None = None
        self._ended_by: str | None = None  # the failure, when the lab ended the run itself
        self._last_step: float | None = None
        self._stderr = b""

    async def start(self) -> None:
        """Starts the CLI and returns at once; on_done follows later. A missing binary raises here."""
        if self._proc is not None:
            raise RuntimeError("This run was already started")
        self._proc = await asyncio.create_subprocess_exec(
            str(self.exe), *self.args, cwd=str(self.cwd), env=clean_env(self.exe), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True, limit=LINE_LIMIT)
        self._watcher = asyncio.create_task(self._watch())

    @property
    def pid(self) -> int | None:
        """The CLI's pid, which is also its process group: the lab notes it so a restart can end a leftover run."""
        return self._proc.pid if self._proc is not None else None

    async def stop(self) -> None:
        """Ends the run now (SIGINT, SIGTERM, SIGKILL to its group) and returns after on_done said it was stopped."""
        if self._watcher is None or self._watcher.done():
            return
        self._ended_by = self._ended_by or STOPPED
        await self._end_group()
        await self._watcher

    async def _event(self, event: dict) -> None:
        raise NotImplementedError

    def _outcome(self, returncode: int | None, stderr: str) -> tuple[bool, str, str]:
        raise NotImplementedError

    async def _watch(self) -> None:
        stderr = asyncio.create_task(self._read_stderr())
        try:
            await asyncio.wait_for(self._read_stdout(), self.wall_clock)
        except TimeoutError:
            self._ended_by = self._ended_by or timed_out(self.wall_clock)
        except Exception:  # an unreadable line or a bug must not leave the CLI running
            log.exception("Task run: reading the CLI's output failed")
            self._ended_by = self._ended_by or ERROR
        if self._ended_by is None:
            with suppress(TimeoutError):
                await asyncio.wait_for(self._proc.wait(), self.grace)
        await self._end_group()  # a run the lab ended, or children a finished run left behind
        await self._proc.wait()
        await stderr
        if self._ended_by:
            ok, text, failure = False, "", self._ended_by
        else:
            ok, text, failure = self._outcome(self._proc.returncode, self._stderr.decode(errors="replace"))
        await self._call(self.on_done, ok, text, failure)

    async def _read_stdout(self) -> None:
        async for line in self._proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                await self._event(event)
            if self._ended_by:
                return

    async def _read_stderr(self) -> None:
        while chunk := await self._proc.stderr.read(4096):
            self._stderr = (self._stderr + chunk)[-STDERR_TAIL:]

    async def _end_group(self) -> None:
        """SIGINT to the whole group, then SIGTERM after the grace, then SIGKILL; returns once the group is gone."""
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
            if not self._signal(sig):
                return
            deadline = time.monotonic() + self.grace
            while time.monotonic() < deadline:
                await asyncio.sleep(0.05)
                if not self._signal(0):
                    return

    def _signal(self, sig: int) -> bool:
        """Sends sig to the run's process group; False once the group is gone."""
        try:
            os.killpg(self._proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return False
        return True

    async def _step(self, text: str) -> None:
        now = self._clock()
        if self._last_step is not None and now - self._last_step < STEP_SECONDS:
            return
        self._last_step = now
        await self._call(self.on_step, text)

    @staticmethod
    async def _call(callback: Callable[..., Awaitable[None]], *args: object) -> None:
        try:
            await callback(*args)
        except Exception:
            log.exception("Task run: a callback failed")


class ClaudeRun(AgentRun):
    """A `claude -p --output-format stream-json` run.

    The first event must be system/init showing exactly the tools asked for, the permission mode asked for, no MCP
    server, the same folder and a sonnet model. Anything else kills the whole group at once, before any work, and
    on_done says it 'failed a safety check'. The last rate_limit_event is kept in rate_limits (five_hour and
    seven_day utilization, 0 to 1), the result event in result.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.session_id: str | None = None  # set once the init event passed the launch check
        self.rate_limits: dict[str, float] = {}
        self.result: dict | None = None

    async def _event(self, event: dict) -> None:
        kind = event.get("type")
        if self.session_id is None:
            if kind == "system" and event.get("subtype") == "init" and self._launch_ok(event):
                self.session_id = str(event.get("session_id") or "")
                await self._call(self.on_session, self.session_id)
            else:
                log.warning("Claude run refused at launch: %s", {key: event.get(key) for key in (
                    "type", "subtype", "tools", "permissionMode", "mcp_servers", "cwd", "model")})
                self._ended_by = SAFETY
                self._signal(signal.SIGKILL)
            return
        if kind == "rate_limit_event":
            windows = _dict(_dict(event.get("rate_limit_info")).get("unifiedWindows"))
            for window in ("five_hour", "seven_day"):
                used = _dict(windows.get(window)).get("utilization")
                if isinstance(used, (int, float)):
                    self.rate_limits[window] = float(used)
        elif kind == "assistant":
            for block in _dict(event.get("message")).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    await self._step(claude_step(block.get("name"), block.get("input")))
        elif kind == "result":
            self.result = event

    def _launch_ok(self, init: dict) -> bool:
        tools, cwd = init.get("tools"), init.get("cwd")
        return (isinstance(tools, list) and sorted(map(str, tools)) == sorted(CLAUDE_TOOLS[self.mode].split(","))
                and init.get("permissionMode") == CLAUDE_PERMISSION[self.mode]
                and init.get("mcp_servers") == []
                and isinstance(cwd, str) and bool(cwd) and os.path.realpath(cwd) == os.path.realpath(self.cwd)
                and "sonnet" in str(init.get("model") or "").lower())

    def _outcome(self, returncode: int | None, stderr: str) -> tuple[bool, str, str]:
        result = self.result or {}
        if result.get("subtype") == "success" and not result.get("is_error"):
            return True, str(result.get("result") or ""), ""
        return False, "", CLAUDE_FAILURES.get(str(result.get("subtype")), ERROR)


class CodexRun(AgentRun):
    """A `codex exec --json` run, or `exec resume`.

    thread.started gives the thread id (owned by the task), a started command_execution item the step line, the last
    agent_message the answer, turn.completed the token usage. Exit 1 with 'already has an active writer' means the
    thread is open somewhere else and nothing was sent.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.thread_id: str | None = None
        self.usage: dict | None = None
        self._text = ""

    async def _event(self, event: dict) -> None:
        kind, item = event.get("type"), _dict(event.get("item"))
        if kind == "thread.started":
            self.thread_id = str(event.get("thread_id") or "")
            await self._call(self.on_session, self.thread_id)
        elif kind == "item.started" and item.get("type") == "command_execution":
            await self._step(codex_step(item.get("command")))
        elif kind == "item.completed" and item.get("type") == "agent_message":
            self._text = str(item.get("text") or "")
        elif kind == "turn.completed":
            self.usage = _dict(event.get("usage"))

    def _outcome(self, returncode: int | None, stderr: str) -> tuple[bool, str, str]:
        if self.usage is not None and returncode == 0:
            return True, self._text, ""
        if "already has an active writer" in stderr:
            return False, "", BUSY
        return False, "", ERROR


class AntigravityRun(AgentRun):
    """An `agy --output-format stream-json -p=...` run, or `--conversation <id>` resume.

    The first init event verifies cwd and supplies conversation_id; step_update events update the progress line;
    the final result event supplies status ('SUCCESS') and response text.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.conversation_id: str | None = None
        self.result: dict | None = None

    async def _event(self, event: dict) -> None:
        kind = event.get("event")
        if kind == "init":
            init = _dict(event.get("init"))
            cwd = init.get("cwd")
            if isinstance(cwd, str) and cwd and os.path.realpath(cwd) != os.path.realpath(self.cwd):
                log.warning("Antigravity run refused at launch: cwd %r != %r", cwd, str(self.cwd))
                self._ended_by = SAFETY
                self._signal(signal.SIGKILL)
                return
            cid = str(event.get("conversation_id") or "")
            if cid and self.conversation_id is None:
                self.conversation_id = cid
                await self._call(self.on_session, cid)
        elif kind == "step_update":
            upd = _dict(event.get("step_update"))
            step_type = str(upd.get("step_type") or "")
            if step_type and step_type not in ("user_input", "agent_response") and upd.get("state") == "ACTIVE":
                await self._step(f"using {step_type.replace('_', ' ')}"[:STEP_CHARS])
        elif kind == "result":
            self.result = _dict(event.get("result"))
            cid = str(self.result.get("conversation_id") or "")
            if cid and self.conversation_id is None:
                self.conversation_id = cid
                await self._call(self.on_session, cid)

    def _outcome(self, returncode: int | None, stderr: str) -> tuple[bool, str, str]:
        result = self.result or {}
        if result.get("status") == "SUCCESS" and returncode == 0:
            return True, str(result.get("response") or ""), ""
        return False, "", ERROR
