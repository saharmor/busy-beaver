#!/usr/bin/env python3
"""Send one agent event to the Busy Beaver server, signed with the shared secret. The secret itself is never sent.

    beaver_hook.py claude      < event.json    Claude Code hook event (fire and forget)
    beaver_hook.py codex JSON                  Codex notify payload, passed as an argument
    beaver_hook.py permission  < event.json    blocking PermissionRequest: prints the lab's decision for Claude Code,
                                               only when the lab signed that answer with the same secret
    beaver_hook.py rewake      < event.json    background Stop hook (asyncRewake): waits up to an hour for words you
                                               send this chat from the beaver, prints them to stderr and exits 2, which
                                               wakes the same chat with them (no clipboard, no window focus)

The lab proves it knows the secret before it gets the event. The hook also checks the lab's signature on any answer.
Any failure prints nothing and exits 0, so Claude Code and Codex carry on as if the beaver were not there.
"""
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

LAB = Path(__file__).resolve().parents[1]
ROUTES = {"claude": ("/hook/claude", 1.5), "codex": ("/hook/codex", 1.5), "permission": ("/hook/claude/permission", 115),
          "stop": ("/hook/claude/stop", 85), "codex-stop": ("/hook/claude/stop?agent=codex", 85),
          "antigravity": ("/hook/antigravity", 1.5), "antigravity-stop": ("/hook/antigravity/stop", 85),
          "antigravity-permission": ("/hook/antigravity/permission", 115),
          "rewake": ("/hook/claude/wait-reply", 3550)}


def env_file() -> str:
    return Path(os.environ.get("BEAVER_ENV_FILE", LAB / "backend" / ".env")).read_text()


def shared_secret() -> bytes:
    found = re.search(r"^BEAVER_SECRET=(.*)$", env_file(), re.M)
    if not found or not found.group(1).strip():
        raise SystemExit(0)
    return found.group(1).strip().encode()


def watch_port() -> int:
    """The service's own rule: the environment, else WATCH_PORT in backend/.env, else 8788. A port set only in .env
    must not send the hook to whatever else holds 8788 (Sol, Dec 15)."""
    if os.environ.get("WATCH_PORT"):
        return int(os.environ["WATCH_PORT"])
    try:
        found = re.search(r"^WATCH_PORT=\s*(\d+)\s*$", env_file(), re.M)
    except OSError:  # no backend/.env (a fresh clone, the tests): the default port
        return 8788
    return int(found.group(1)) if found else 8788


def sign(key: bytes, *parts: bytes) -> str:
    return hmac.new(key, b"".join(parts), hashlib.sha256).hexdigest()


def hello_timeout(*_):
    raise TimeoutError


def process_args(pid: int) -> list[str]:
    if sys.platform != "darwin":
        args = Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\0").split(b"\0")
        return [os.fsdecode(arg) for arg in args]

    import ctypes

    # macOS KERN_PROCARGS2 returns argc, the executable path, then the original argv and environment.
    libc = ctypes.CDLL(None, use_errno=True)
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    count_size = ctypes.sizeof(ctypes.c_int)
    buf = ctypes.create_string_buffer(os.sysconf("SC_ARG_MAX"))
    size = ctypes.c_size_t(len(buf))
    if libc.sysctl(mib, len(mib), buf, ctypes.byref(size), None, 0) or size.value <= count_size:
        return []
    argc = ctypes.c_int.from_buffer(buf).value
    argv = buf.raw[count_size:size.value].partition(b"\0")[2].lstrip(b"\0")
    return [os.fsdecode(arg) for arg in argv.split(b"\0", argc)[:argc]]


def parent_pid(pid: int) -> int:
    if sys.platform != "darwin":
        status = Path(f"/proc/{pid}/status").read_bytes()
        parent = re.search(rb"^PPid:\s*(\d+)", status, re.M)
        return int(parent[1]) if parent else 0

    import ctypes

    # proc_bsdshortinfo is 64 bytes, with pbsi_pid and pbsi_ppid as its first two uint32_t fields.
    info = (ctypes.c_uint32 * 16)()
    size = ctypes.sizeof(info)
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    read = libproc.proc_pidinfo(pid, 13, ctypes.c_uint64(0), info, size)  # PROC_PIDT_SHORTBSDINFO
    return info[1] if read == size and info[0] == pid else 0


def headless_claude() -> bool:
    if os.getenv("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk-"):
        return True
    pid = os.getppid()
    try:
        for _ in range(8):  # Claude may launch the hook through a shell or an app helper.
            if pid <= 1:
                break
            args = process_args(pid)
            if args:
                exe = Path(args[0])
                node_cli = exe.name == "node" and len(args) > 1 and Path(args[1]).parts[-2:] == ("claude-code", "cli.js")
                if exe.name == "claude" or "claude/versions/" in exe.as_posix() or node_cli:
                    flags = args[1:args.index("--")] if "--" in args else args[1:]
                    return "-p" in flags or "--print" in flags
            pid = parent_pid(pid)
    except (OSError, ValueError):
        pass  # Hooks still work when process inspection is unavailable.
    return False


def headless_antigravity() -> bool:
    pid = os.getppid()
    try:
        for _ in range(8):
            if pid <= 1:
                break
            args = process_args(pid)
            if args:
                exe = Path(args[0])
                if exe.name in ("agy", "antigravity"):
                    flags = args[1:args.index("--")] if "--" in args else args[1:]
                    return any(f in ("-p", "--print", "--prompt") or f.startswith(("-p=", "--print=", "--prompt="))
                               for f in flags)
            pid = parent_pid(pid)
    except (OSError, ValueError):
        pass
    return False


def with_terminal(kind: str, body: bytes) -> bytes:
    """Only look up a terminal on chat events. Tool calls keep their original body."""
    if kind not in ("claude", "stop", "codex", "codex-stop", "antigravity", "antigravity-stop"):
        return body
    try:
        payload = json.loads(body)
    except ValueError:
        return body
    if not isinstance(payload, dict):
        return body
    if kind in ("claude", "stop", "codex-stop") and payload.get("hook_event_name") not in (
            "SessionStart", "UserPromptSubmit", "Stop", "Notification"):
        return body
    if kind == "antigravity" and payload.get("hookEventName") not in ("SessionStart", "PreInvocation", "Stop"):
        return body
    parent = os.getenv("BEAVER_NOTIFY_PARENT") if kind in ("codex", "antigravity") else None
    try:
        tty = subprocess.check_output(["/bin/ps", "-o", "tty=", "-p", parent or str(os.getppid())],
                                      text=True, timeout=0.5, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.SubprocessError):
        tty = ""
    payload["_beaver_term"] = {"app": os.getenv("__CFBundleIdentifier", ""),
                               "tty": tty if re.fullmatch(r"ttys[0-9]{1,4}", tty) else ""}
    return json.dumps(payload).encode()


def main() -> int:
    kind = sys.argv[1] if len(sys.argv) > 1 else ""
    if kind not in ROUTES:
        return 0
    body = sys.argv[2].encode() if kind == "codex" and len(sys.argv) > 2 else sys.stdin.buffer.read()
    if kind in ("claude", "permission", "stop", "rewake") and headless_claude():
        return 0
    if kind in ("antigravity", "antigravity-stop", "antigravity-permission") and headless_antigravity():
        return 0
    key = shared_secret()
    path, timeout = ROUTES[kind]
    port = watch_port()
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=1)) as lab:
        challenge = secrets.token_hex(16)
        expected = sign(key, b"hello:", challenge.encode()).encode()
        # A listener trickling bytes can outlast a socket timeout. Bound the whole handshake (Dec 15).
        previous = signal.signal(signal.SIGALRM, hello_timeout)
        signal.alarm(2)
        try:
            lab.request("GET", "/hook/hello", headers={"X-Beaver-Nonce": challenge})
            with lab.getresponse() as hello:
                if hello.status != 200 or not hmac.compare_digest(hello.read(65), expected):
                    return 0
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)
        # Dec 15: the port can change hands between requests. Use only the socket that proved the secret.
        if lab.sock is None:
            return 0
        lab.sock.settimeout(timeout)
        body = with_terminal(kind, body)
        nonce = f"{int(time.time())}.{secrets.token_hex(12)}"
        lab.request("POST", path, body, headers={
            "Content-Type": "application/json", "X-Beaver-Nonce": nonce, "X-Beaver-Sig": sign(key, nonce.encode(), body),
        })
        with lab.getresponse() as response:
            if response.status != 200:
                return 0
            answer, signature = response.read(), response.headers.get("X-Beaver-Sig", "")
    signed = bool(answer) and hmac.compare_digest(signature, sign(key, b"response:", nonce.encode(), answer))
    if kind == "rewake" and signed:
        sys.stderr.buffer.write(answer)  # exit 2: Claude Code wakes the chat with this text
        sys.stderr.flush()
        return 2
    if kind in ("permission", "stop", "codex-stop", "antigravity-stop", "antigravity-permission") and signed:
        sys.stdout.buffer.write(answer)
    return 0


if __name__ == "__main__":
    code = 0
    try:
        code = main()
    except BaseException:
        pass
    sys.exit(code)
