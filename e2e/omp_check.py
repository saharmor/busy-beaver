"""The omp extension, loaded by its installer into the real omp, against the real service. Only the model is a stand-in.

    ./run.sh e2e-omp
Needs omp on the PATH. omp runs with a throwaway profile, so your own settings and chats are not touched.
"""
import asyncio
import fcntl
import json
import os
import pty
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LAB = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(LAB / "backend"), str(LAB / "e2e")]
from emulator_check import SECRET, Server, check, results  # noqa: E402


class Model(BaseHTTPRequestHandler):
    """An OpenAI-compatible model whose reply follows a word in what you typed last."""
    failures = {"OVERLOADED": 2, "DROPPED": 2, "OUTAGE": 99, "FULL": 1, "BLANK": 1}  # so many replies fail; omp retries by itself
    TOOLS = {"BASH": [("bash", {"command": "true"})],
             "BOTH": [("bash", {"command": "true"}), ("write", {"path": "x.txt", "content": "x"})],
             "STEPS": [("read", {"path": "."})],
             "PICK": [("ask", {"questions": [{"id": "q", "question": "Which one?", "options": [{"label": "a"}, {"label": "b"}]}]})],
             "MIXED": [("bash", {"command": "true"}),
                       ("ask", {"questions": [{"id": "q", "question": "Which one?", "options": [{"label": "a"}, {"label": "b"}]}]})],
             "HELPER": [("task", {"i": "x", "context": "x", "tasks": [
                 {"name": "One", "agent": "task", "solutionSpace": "x", "task": "SUBTASK"}]})]}

    def log_message(self, *_args):
        pass

    def do_POST(self):
        messages = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["messages"]
        asked = json.dumps([m["content"] for m in messages if m["role"] == "user"][-1])
        calls = next((tools for word, tools in self.TOOLS.items() if word in asked), None)
        failure = next((word for word, left in self.failures.items() if word in asked and left), None)
        if failure:
            self.failures[failure] -= 1
        self.send_response(400 if failure == "FULL" else 200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            if failure == "FULL":
                self.wfile.write(b'{"error": {"message": "prompt is too long: 200000 tokens > 100000 maximum context length exceeded"}}')
            elif failure == "BLANK":
                self.chunk({}, "stop")
            elif failure == "DROPPED":
                self.chunk({"content": "All d"})  # and the connection closes
            elif failure:
                self.wfile.write(b'data: {"error": {"message": "Overloaded", "type": "overloaded_error", "code": 529}}\n\n')
            elif calls and messages[-1]["role"] != "tool":
                if "STEPS" in asked:
                    self.ticks(15)
                self.chunk({"tool_calls": [{"index": i, "id": f"c{len(messages)}-{i}", "type": "function", "function": {
                    "name": name, "arguments": json.dumps(arguments)}} for i, (name, arguments) in enumerate(calls)]})
                self.chunk({}, "tool_calls")
            else:
                self.ticks(100 if "SLOW" in asked or "STEPS" in asked else 20 if "SUBTASK" in asked else 0)
                self.chunk({"content": "Tests pass. Should I commit it?" if "COMMIT" in asked else "All done."})
                self.chunk({}, "stop")
        except OSError:
            pass  # Esc closed the connection

    def ticks(self, count):
        for _ in range(count):
            self.chunk({"content": "tick "})
            time.sleep(0.2)

    def chunk(self, delta, finish=None):
        choice = {"index": 0, "delta": {"role": "assistant", **delta}, "finish_reason": finish}
        self.wfile.write(f"data: {json.dumps({'id': 'x', 'object': 'chat.completion.chunk', 'created': 1, 'model': 'fake', 'choices': [choice]})}\n\n".encode())
        self.wfile.flush()


class Omp:
    """omp in a terminal of its own."""
    running: set[int] = set()

    def __init__(self, args, cwd, env):
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.chdir(cwd)
            os.execvpe("omp", ["omp", *args], env)
        self.running.add(self.pid)
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        self.drawn, self.quiet_since, self.output = False, time.monotonic(), b""
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            while data := os.read(self.fd, 65536):
                self.drawn, self.quiet_since = True, time.monotonic()
                self.output += data
                if b"\x1b[6n" in data:
                    os.write(self.fd, b"\x1b[1;1R")
        except OSError:
            pass

    async def type(self, text):
        for key in [text] if text == "\x1b" else text:  # one key at a time: a burst counts as a paste
            os.write(self.fd, key.encode())
            await asyncio.sleep(0.01)

    def wrote(self, text):
        return text in re.sub(r"\x1b\[[0-9;?<>=]*[a-zA-Z]", "", self.output.decode(errors="replace"))

    async def exited(self, seconds):
        for _ in range(int(seconds * 10)):
            if os.waitpid(self.pid, os.WNOHANG)[0]:
                self.running.discard(self.pid)
                return True
            await asyncio.sleep(0.1)
        return False


async def until(test, seconds=10.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if test():
            return True
        await asyncio.sleep(0.05)
    return False


class Chat:
    """One omp in its own project folder, and what its service shows and says."""

    def __init__(self, root, name, srv, port=None):
        self.name, self.srv, self.project = name, srv, root / name
        self.env = {**os.environ, "PI_CODING_AGENT_DIR": str(root / "agent"), "BEAVER_ENV_FILE": str(root / ".env"),
                    "WATCH_PORT": str(port or srv.port), "TERM": "xterm-256color"}
        self.said = []
        if srv:
            say = srv.app.state.watcher.announce
            srv.app.state.watcher.announce = lambda text, *rest: (self.said.append(text), say(text, *rest))[1]

    def rows(self):
        return [(s["agent"], s["repo"], s["state"], s["detail"]) for s in self.srv.app.state.watcher.snapshot()["sessions"]]

    async def lose_rows(self):
        """As after a service restart."""
        for row in self.srv.app.state.watcher.snapshot()["sessions"]:
            await self.srv.app.state.watcher.remove("omp", row["id"].partition(":")[2])

    async def open(self):
        self.omp = Omp(["--model", "fake/fake", "--approval-mode", "always-ask"], self.project, self.env)
        await until(lambda: self.omp.drawn and time.monotonic() - self.omp.quiet_since > 1.5, 25)  # it takes keys now

    async def step(self, name, keys, *row, seconds=15.0, said=None):
        """Type, then expect this one row (none: an empty board) and, if given, exactly these new spoken lines."""
        before, wanted = len(self.said), [("omp", self.name, *row)] if row else []
        await self.omp.type(keys)
        ok = await until(lambda: self.rows() == wanted and (said is None or len(self.said) - before >= said), seconds)
        await asyncio.sleep(1)  # nothing else may follow, and omp's screen catches up
        spoken = self.said[before:]
        check("omp", name, ok and self.rows() == wanted and (said is None or len(spoken) == said), f"{self.rows()} {spoken}")


async def basics(root):
    async with Server() as srv:
        chat = Chat(root, "basics", srv)
        await chat.open()
        check("omp", "an open chat with no turn yet has no row", chat.rows() == [], str(chat.rows()))
        await chat.step("a turn that finishes", "hello\r", "finished", "", said=1)
        await chat.step("a turn that ends on a question needs you", "COMMIT\r", "waiting", "Tests pass. Should I commit it?", said=1)
        await chat.step("/clear takes the question away", "/clear\r")
        await chat.step("a running turn works", "SLOW\r", "working", "", said=0)
        await chat.step("Esc ends it without a word or a stuck row", "\x1b", "finished", "Interrupted", said=0)
        old = {s["id"] for s in srv.app.state.watcher.snapshot()["sessions"]}
        await chat.step("/new takes the old chat's row away", "/new\r")
        await chat.step("the new chat finishes", "hello\r", "finished", "")
        check("omp", "in a row of its own", old.isdisjoint(s["id"] for s in srv.app.state.watcher.snapshot()["sessions"]))
        await chat.step("/exit takes the row away", "/exit\r")
        check("omp", "and closes omp", await chat.omp.exited(5))
        done = await asyncio.to_thread(subprocess.run, ["omp", "-p", "--model", "fake/fake", "hello"], cwd=chat.project,
                                       env=chat.env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        check("omp", "a headless omp -p run answers and is not shown", "All done." in done.stdout and not chat.rows(), done.stderr[-200:])


async def asks(root):
    async with Server() as srv:
        chat = Chat(root, "asks", srv)
        await chat.open()
        await chat.step("a tool approval needs you", "BASH\r", "waiting", "Approve bash", said=1)
        await chat.lose_rows()
        await chat.step("a row the service lost comes back, and the approved turn finishes", "\r", "finished", "")
        await chat.step("of two approvals the first shows", "BOTH\r", "waiting", "Approve bash", said=1)
        await chat.step("then the second", "\r", "waiting", "Approve write", said=1)
        await chat.step("then the turn finishes", "\r", "finished", "", said=1)
        await chat.step("omp's own question needs you", "PICK\r", "waiting", "Question in omp", said=1)
        await chat.step("the answered turn finishes", "\r", "finished", "", said=1)
        await chat.step("of an approval and a question the approval shows", "MIXED\r", "waiting", "Approve bash", said=2)
        await chat.step("then the question", "\r", "waiting", "Question in omp", said=1)
        await chat.step("then that turn finishes", "\r", "finished", "", said=1)
        await chat.step("a turn is running", "SLOW\r", "working", "", said=0)
        await chat.step("/exit in the middle of it takes the row away", "/exit\r", said=0)
        check("omp", "for good", await chat.omp.exited(5) and not chat.rows(), str(chat.rows()))


async def long_runs(root):
    async with Server() as srv:
        chat = Chat(root, "long_runs", srv)
        await chat.open()
        await chat.step("a turn of several steps works", "STEPS\r", "working", "", said=0)
        await chat.lose_rows()
        await chat.step("its next step brings back a lost row", "", "working", "", said=0)
        await chat.step("and Esc ends it", "\x1b", "finished", "Interrupted", said=0)
        await chat.step("a turn omp retries by itself finishes once", "OVERLOADED\r", "finished", "", said=1)
        await chat.step("so does one after dropped connections", "DROPPED\r", "finished", "", said=1)
        await chat.step("so does one after a full context", "FULL\r", "finished", "", said=1)
        await chat.step("so does one after an empty reply", "BLANK\r", "finished", "", said=1)
        await chat.step("retries that run out are one error", "OUTAGE\r", "error", "", said=1)
        await chat.step("a subagent asks first", "HELPER\r", "waiting", "Approve task", said=1)
        await chat.step("while it runs in the background the chat works", "\r", "working", "", said=0)
        await chat.step("the chat finishes once, after it", "", "finished", "", said=1)
        await chat.step("another subagent asks", "HELPER\r", "waiting", "Approve task", said=1)
        await chat.step("and runs", "\r", "working", "", said=0)
        await chat.step("Esc stops waiting for it", "\x1b", "finished", "", said=1)
        await asyncio.sleep(5)
        check("omp", "and its end changes nothing", [row[2] for row in chat.rows()] == ["finished"], str(chat.rows()))


async def no_service(root):
    for name, hung in (("no service", False), ("a service that hangs", True)):
        with socket.create_server(("127.0.0.1", 0)) as listener:
            port = listener.getsockname()[1]
            if not hung:
                listener.close()
            chat = Chat(root, "no_service", None, port)
            await chat.open()
            await chat.omp.type("hello\r")
            check("omp", f"with {name}, omp answers", await until(lambda: chat.omp.wrote("All done.")))
            if hung:
                listener.settimeout(5)
                await asyncio.to_thread(listener.accept)  # the extension did call it
            await chat.omp.type("/exit\r")
            began = time.monotonic()
            check("omp", f"with {name}, omp exits within 2 s", await chat.omp.exited(10)
                  and time.monotonic() - began < 2, f"{time.monotonic() - began:.1f} s")


async def main() -> int:
    if not shutil.which("omp"):
        print("omp is not installed: nothing was checked.")
        return 1
    root = Path(tempfile.mkdtemp()).resolve()
    chats = (basics, asks, long_runs, no_service)
    for name in ("agent", *(chat.__name__ for chat in chats)):
        (root / name).mkdir()
    model = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    (root / "agent" / "models.yml").write_text(
        f"providers:\n  fake:\n    baseUrl: http://127.0.0.1:{model.server_port}/v1\n    api: openai-completions\n"
        "    apiKey: none\n    models:\n      - {id: fake, name: Fake, contextWindow: 100000, maxTokens: 1000}\n")
    (root / "agent" / "config.yml").write_text(
        "modelRoles: {default: fake/fake, smol: fake/fake}\nsetupVersion: 3\nupdate: {auto: false}\n"
        "retry: {maxRetries: 3, baseDelayMs: 100}\n")
    (root / ".env").write_text(f"BEAVER_SECRET={SECRET}\n")
    install = [sys.executable, str(LAB / "scripts" / "install_omp_extension.py")]
    subprocess.run(install + [arg for chat in chats for arg in ("--project", str(root / chat.__name__))], check=True)
    try:
        await asyncio.gather(*(chat(root) for chat in chats))
    finally:
        for pid in Omp.running:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        model.shutdown()
        shutil.rmtree(root, ignore_errors=True)
    failed = [r for r in results if not r[2]]
    print(f"{len(results) - len(failed)}/{len(results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
