"""Antigravity CLI hooks, transcript parsing, Stop continuation, and installer tests."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

from watch_serve import create_watch_app
from watch_sources import AntigravityTranscripts

SECRET = "antigravity-test-secret"
LAB = Path(__file__).resolve().parents[2]


def _signed_headers(body: bytes, nonce: str | None = None) -> dict[str, str]:
    nonce = nonce or f"{int(time.time())}.{os.urandom(8).hex()}"
    sig = hmac.new(SECRET.encode(), nonce.encode() + body, hashlib.sha256).hexdigest()
    return {"Content-Type": "application/json", "X-Beaver-Nonce": nonce, "X-Beaver-Sig": sig}


def _write_transcript(path: Path, entries: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    return path


def test_transcript_reads_latest_planner_response_and_enforces_root(tmp_path):
    root = tmp_path / ".gemini"
    transcript = _write_transcript(
        root / "antigravity-cli" / "brain" / "c1" / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {"type": "USER_INPUT", "content": "Old turn"},
            {"type": "PLANNER_RESPONSE", "content": "Should I delete the old branch?"},
            {"type": "USER_INPUT", "content": "New turn"},
            {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command"}]},
            {"type": "GENERIC", "content": "tool output"},
            {"type": "PLANNER_RESPONSE", "content": "All tests pass. Should I push the commit?"},
        ],
    )
    reader = AntigravityTranscripts(root)
    assert reader.last_message(str(transcript)) == "All tests pass. Should I push the commit?"

    # Stops at USER_INPUT so an unanswered new turn never leaks the prior turn's question.
    no_reply = _write_transcript(
        root / "antigravity-cli" / "brain" / "c2" / "transcript.jsonl",
        [
            {"type": "PLANNER_RESPONSE", "content": "Old question?"},
            {"type": "USER_INPUT", "content": "Next turn"},
            {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file"}]},
        ],
    )
    assert reader.last_message(str(no_reply)) == ""

    # Paths outside the configured root are never read.
    outside = _write_transcript(tmp_path / "elsewhere.jsonl", [{"type": "PLANNER_RESPONSE", "content": "Secret?"}])
    assert reader.last_message(str(outside)) == ""


def test_antigravity_lifecycle_and_logo_route(tmp_path):
    root = tmp_path / ".gemini"
    transcript = _write_transcript(
        root / "antigravity-cli" / "brain" / "conv-1" / "transcript.jsonl",
        [{"type": "PLANNER_RESPONSE", "content": "Done refactoring the parser."}],
    )
    app = create_watch_app(SECRET, usage_file=None, antigravity_root=root)
    with TestClient(app) as client:
        assert client.get("/logos/antigravity.png").status_code == 200

        def post(payload: dict):
            body = json.dumps(payload).encode()
            r = client.post("/hook/antigravity", content=body, headers=_signed_headers(body))
            assert r.status_code == 200

        # SessionStart -> quiet finished placeholder
        post({"hookEventName": "SessionStart", "conversationId": "conv-1", "cwd": "/Users/me/code/myapp"})
        assert app.state.watcher.state_of("antigravity", "conv-1") == "finished"
        assert app.state.watcher.names("antigravity")["conv-1"] == "myapp"

        # PreInvocation upgrades title from <USER_REQUEST> and transitions to working
        post({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-1",
            "cwd": "/Users/me/code/myapp",
            "invocationNum": 0,
            "lastUserInput": "<USER_REQUEST>\nRefactor the parser cleanly\n</USER_REQUEST>",
            "transcriptPath": str(transcript),
        })
        assert app.state.watcher.state_of("antigravity", "conv-1") == "working"
        assert app.state.watcher.names("antigravity")["conv-1"] == "Refactor the parser cleanly"

        # Stop with fullyIdle=False keeps working while waiting on background tasks
        post({
            "hookEventName": "Stop",
            "conversationId": "conv-1",
            "cwd": "/Users/me/code/myapp",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": False,
            "transcriptPath": str(transcript),
        })
        assert app.state.watcher.state_of("antigravity", "conv-1") == "working"

        # Normal Stop marks finished
        post({
            "hookEventName": "Stop",
            "conversationId": "conv-1",
            "cwd": "/Users/me/code/myapp",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "transcriptPath": str(transcript),
        })
        assert app.state.watcher.state_of("antigravity", "conv-1") == "finished"

        # Error Stop marks error
        post({
            "hookEventName": "Stop",
            "conversationId": "conv-1",
            "cwd": "/Users/me/code/myapp",
            "terminationReason": "ERROR",
            "error": "rate limit exceeded",
            "fullyIdle": True,
        })
        assert app.state.watcher.state_of("antigravity", "conv-1") == "error"


def test_antigravity_stop_question_returns_signed_continue(tmp_path):
    root = tmp_path / ".gemini"
    transcript = _write_transcript(
        root / "antigravity-cli" / "brain" / "conv-q" / "transcript.jsonl",
        [
            {"type": "USER_INPUT", "content": "Deploy staging"},
            {"type": "PLANNER_RESPONSE", "content": "Build succeeded. Should I deploy to staging now?"},
        ],
    )
    app = create_watch_app(SECRET, usage_file=None, antigravity_root=root)
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={SECRET}") as ws:
            ws.send_json({"type": "hello", "stream": True, "board": True})
            nonce = f"{int(time.time())}.abc123def456"
            body = json.dumps({
                "hookEventName": "Stop",
                "conversationId": "conv-q",
                "cwd": "/Users/me/code/app",
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "lastUserInput": "Deploy staging",
                "transcriptPath": str(transcript),
            }).encode()
            result = {}

            def call_stop():
                result["resp"] = client.post("/hook/antigravity/stop", content=body, headers=_signed_headers(body, nonce))

            t = threading.Thread(target=call_stop)
            t.start()
            card_id = None
            for _ in range(40):
                msg = ws.receive_json()
                if msg.get("type") == "choice" and msg.get("agent") == "Antigravity":
                    card_id = msg["id"]
                    assert msg["options"][:2] == ["Yes", "No"]
                    ws.send_json({"type": "choose", "id": card_id, "index": 0})
                    break
            t.join(timeout=10)
            assert card_id is not None
            resp = result["resp"]
            assert resp.status_code == 200
            data = resp.json()
            # Strict protojson Stop contract: only decision="continue" and reason.
            assert data == {"decision": "continue", "reason": "Yes"}
            expected_sig = hmac.new(SECRET.encode(), b"response:" + nonce.encode() + resp.content, hashlib.sha256).hexdigest()
            assert resp.headers.get("X-Beaver-Sig") == expected_sig
            assert app.state.watcher.state_of("antigravity", "conv-q") == "working"


def test_install_antigravity_hooks_preserves_other_hooks(tmp_path):
    hooks_file = tmp_path / "hooks.json"
    existing = {"other-plugin": {"PreToolUse": [{"matcher": "run_command", "hooks": [{"command": "./check.sh"}]}]}}
    hooks_file.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    installer = LAB / "scripts" / "install_antigravity_hooks.py"

    # Dry-run writes nothing
    dry = subprocess.run([sys.executable, str(installer), "--hooks", str(hooks_file), "--dry-run"],
                         capture_output=True, text=True, check=True)
    assert "busy-beaver" in json.loads(dry.stdout)
    assert json.loads(hooks_file.read_text()) == existing

    # Install preserves other-plugin and creates backup
    subprocess.run([sys.executable, str(installer), "--hooks", str(hooks_file)], check=True)
    installed = json.loads(hooks_file.read_text())
    assert installed["other-plugin"] == existing["other-plugin"]
    assert set(installed["busy-beaver"]) == {"SessionStart", "PreInvocation", "PostToolUse", "Stop"}
    assert installed["busy-beaver"]["Stop"][0]["command"].endswith("antigravity_stop_hook.sh")
    assert hooks_file.with_name("hooks.json.bak-beaver").exists()

    # --no-answers swaps Stop to non-blocking hook
    subprocess.run([sys.executable, str(installer), "--hooks", str(hooks_file), "--no-answers"], check=True)
    no_ans = json.loads(hooks_file.read_text())
    assert no_ans["busy-beaver"]["Stop"][0]["command"].endswith("antigravity_hook.sh")
    assert "PreToolUse" not in no_ans["busy-beaver"]

    # --approvals adds PreToolUse shell & file-edit gate
    subprocess.run([sys.executable, str(installer), "--hooks", str(hooks_file), "--approvals"], check=True)
    with_appr = json.loads(hooks_file.read_text())
    assert "run_command" in with_appr["busy-beaver"]["PreToolUse"][0]["matcher"]
    assert "edit_file" in with_appr["busy-beaver"]["PreToolUse"][0]["matcher"]
    assert "write_file" in with_appr["busy-beaver"]["PreToolUse"][0]["matcher"]
    assert with_appr["busy-beaver"]["PreToolUse"][0]["hooks"][0]["command"].endswith("antigravity_permission_hook.sh")

    # --remove removes only busy-beaver
    subprocess.run([sys.executable, str(installer), "--hooks", str(hooks_file), "--remove"], check=True)
    assert json.loads(hooks_file.read_text()) == existing


def test_antigravity_shell_wrappers_fail_open_with_valid_json(tmp_path):
    env = {"PATH": "/usr/bin:/bin", "WATCH_PORT": "1", "BEAVER_ENV_FILE": str(tmp_path / "missing.env")}
    payload = json.dumps({"hookEventName": "PreInvocation", "conversationId": "c1", "invocationNum": 0})
    for script in ("antigravity_hook.sh", "antigravity_stop_hook.sh"):
        r = subprocess.run(["/bin/sh", str(LAB / "scripts" / script)], input=payload, text=True,
                           capture_output=True, env=env, timeout=5)
        assert r.returncode == 0
        assert json.loads(r.stdout) == {}
    # PreToolUse permission hook MUST fail safe to {"decision": "ask"}, never {} (which defaults to allow).
    perm = subprocess.run(["/bin/sh", str(LAB / "scripts" / "antigravity_permission_hook.sh")], input=payload,
                          text=True, capture_output=True, env=env, timeout=5)
    assert perm.returncode == 0
    assert json.loads(perm.stdout) == {"decision": "ask"}


def test_antigravity_word_boundary_title_poll_and_reconcile(tmp_path):
    from watch import Watcher
    from watch_sources import AntigravityHooks

    now = [1_800_000_000.0]
    root = tmp_path / ".gemini"
    ts_str = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now[0] - 5))
    transcript = _write_transcript(
        root / "antigravity-cli" / "brain" / "conv-poll" / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {
                "type": "USER_INPUT",
                "created_at": ts_str,
                "content": "<USER_REQUEST>\nAsk me a yes/no question about whether to create a demonstration note file\n</USER_REQUEST>",
            },
            {"type": "PLANNER_RESPONSE", "created_at": ts_str, "tool_calls": [{"name": "read_file"}]},
        ],
    )
    os.utime(transcript, (now[0] - 5, now[0] - 5))
    async def noop(*_args, **_kwargs):
        return 0

    watcher = Watcher(noop, noop, clock=lambda: now[0])
    ag = AntigravityHooks(watcher, root)

    # Poll discovers the open transcript and trims the title on a clean word boundary.
    asyncio.run(ag.poll())
    assert watcher.state_of("antigravity", "conv-poll") == "working"
    title = watcher.names("antigravity")["conv-poll"]
    assert title.endswith("...") and not title.endswith("demonstratio...") and len(title) <= 60

    # Hook marks a separate session working, then its transcript finishes without firing Stop -> reconcile fixes it.
    t2 = _write_transcript(
        root / "antigravity-cli" / "brain" / "conv-rec" / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {"type": "USER_INPUT", "created_at": ts_str, "content": "Run checks"},
            {"type": "PLANNER_RESPONSE", "created_at": ts_str, "content": "All green."},
        ],
    )
    asyncio.run(ag.handle({
        "hookEventName": "PreInvocation",
        "conversationId": "conv-rec",
        "cwd": "/Users/me/app",
        "invocationNum": 0,
        "lastUserInput": "Run checks",
        "transcriptPath": str(t2),
    }))
    assert watcher.state_of("antigravity", "conv-rec") == "working"
    now[0] += 30.0
    asyncio.run(ag.reconcile(quiet_for=20.0))
    assert watcher.state_of("antigravity", "conv-rec") == "finished"


def test_antigravity_permission_hook_approves_and_denies(tmp_path):
    root = tmp_path / ".gemini"
    app = create_watch_app(SECRET, usage_file=None, approvals=True, approval_seconds=10, antigravity_root=root)
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={SECRET}") as ws:
            ws.send_json({"type": "hello", "stream": True, "board": True})
            for index, expected in ((0, {"decision": "allow"}),
                                    (1, {"decision": "deny", "reason": "The user denied this from the Busy Beaver."})):
                nonce = f"{int(time.time())}.{os.urandom(6).hex()}"
                body = json.dumps({
                    "hookEventName": "PreToolUse",
                    "conversationId": f"conv-perm-{index}",
                    "cwd": "/Users/me/code/app",
                    "lastUserInput": "Check git status",
                    "toolCall": {"id": f"t{index}", "name": "run_command", "args": {"CommandLine": "git status"}},
                }).encode()
                out = {}

                def call_perm():
                    out["resp"] = client.post("/hook/antigravity/permission", content=body,
                                              headers=_signed_headers(body, nonce))

                t = threading.Thread(target=call_perm)
                t.start()
                card_id = None
                for _ in range(40):
                    msg = ws.receive_json()
                    if msg.get("type") == "choice" and msg.get("agent") == "Antigravity":
                        card_id = msg["id"]
                        assert msg["options"] == ["Yes", "No"]
                        assert "git status" in msg["question"]
                        ws.send_json({"type": "choose", "id": card_id, "index": index})
                        break
                t.join(timeout=10)
                assert card_id is not None
                resp = out["resp"]
                assert resp.status_code == 200
                assert resp.json() == expected
                expected_sig = hmac.new(SECRET.encode(), b"response:" + nonce.encode() + resp.content,
                                        hashlib.sha256).hexdigest()
                assert resp.headers.get("X-Beaver-Sig") == expected_sig


def test_agent_day_counts_antigravity_time_and_tokens(tmp_path):
    from agent_day import AgentDay, midnight

    now = midnight(time.time()) + 12 * 3600
    root = tmp_path / ".gemini"
    log = root / "antigravity-cli" / "brain" / "c-day" / ".system_generated" / "logs" / "transcript.jsonl"
    log.parent.mkdir(parents=True)
    iso = lambda ts: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ts))
    entries = [
        {"step_index": 0, "type": "USER_INPUT", "created_at": iso(now - 1200), "content": "Build feature"},
        {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": iso(now - 900),
         "input_tokens": 1200, "cache_read_tokens": 50000, "output_tokens": 300, "tool_calls": [{"name": "read_file"}]},
        {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": iso(now - 600),
         "input_tokens": 800, "cache_read_tokens": 60000, "output_tokens": 700, "content": "Finished!"},
    ]
    log.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    os.utime(log, (now - 600, now - 600))
    view = AgentDay(None, None, clock=lambda: now, antigravity_root=root).refresh()
    assert view == {"busy": 600, "agents": 600, "peak": 1, "tokens": 3000}


def test_headless_antigravity_filter(monkeypatch):
    monkeypatch.syspath_prepend(str(LAB / "scripts"))
    import beaver_hook

    monkeypatch.setattr(beaver_hook, "parent_pid", lambda pid: 0)
    monkeypatch.setattr(beaver_hook, "process_args", lambda pid: ["/Users/me/.local/bin/agy", "-p=hello"])
    assert beaver_hook.headless_antigravity() is True
    monkeypatch.setattr(beaver_hook, "process_args", lambda pid: ["/Users/me/.local/bin/agy", "--print", "hi"])
    assert beaver_hook.headless_antigravity() is True
    monkeypatch.setattr(beaver_hook, "process_args", lambda pid: ["/Users/me/.local/bin/agy"])
    assert beaver_hook.headless_antigravity() is False


def test_antigravity_permission_hook_handles_edit_and_write_tools(tmp_path):
    root = tmp_path / ".gemini"
    app = create_watch_app(SECRET, usage_file=None, approvals=True, approval_seconds=10, antigravity_root=root)
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws?token={SECRET}") as ws:
            ws.send_json({"type": "hello", "stream": True, "board": True})
            nonce = f"{int(time.time())}.{os.urandom(6).hex()}"
            body = json.dumps({
                "hookEventName": "PreToolUse",
                "conversationId": "conv-edit",
                "cwd": str(tmp_path),
                "lastUserInput": "Update app.py",
                "toolCall": {
                    "id": "t-edit",
                    "name": "edit_file",
                    "args": {"Path": str(tmp_path / "app.py"), "Target": "a = 1", "Replacement": "a = 2"},
                },
            }).encode()
            out = {}

            def call_perm():
                out["resp"] = client.post("/hook/antigravity/permission", content=body, headers=_signed_headers(body, nonce))

            t = threading.Thread(target=call_perm)
            t.start()
            card_id = None
            for _ in range(40):
                msg = ws.receive_json()
                if msg.get("type") == "choice" and msg.get("agent") == "Antigravity":
                    card_id = msg["id"]
                    assert "app.py" in msg["question"]
                    assert msg["options"] == ["Yes", "No"]
                    ws.send_json({"type": "choose", "id": card_id, "index": 0})
                    break
            t.join(timeout=10)
            assert card_id is not None
            assert out["resp"].status_code == 200 and out["resp"].json() == {"decision": "allow"}


def test_idle_antigravity_followup_uses_agy_cli(tmp_path):
    fake_agy = tmp_path / "agy"
    args_log = tmp_path / "args.json"
    sid = "11111111-1111-1111-1111-111111111111"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        f"import json, sys\n"
        f"from pathlib import Path\n"
        f"Path({str(args_log)!r}).write_text(json.dumps(sys.argv[1:]))\n"
        f"print(json.dumps({{'event': 'result', 'result': {{'conversation_id': {sid!r}, "
        f"'status': 'SUCCESS', 'response': 'Done with the follow-up.'}}}}))\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    root = tmp_path / ".gemini"
    transcript = _write_transcript(
        root / "antigravity-cli" / "brain" / sid / "transcript.jsonl",
        [{"type": "PLANNER_RESPONSE", "content": "Should I add a README note?"}],
    )
    app = create_watch_app(SECRET, usage_file=None, antigravity_root=root, antigravity_cli=fake_agy)
    with TestClient(app) as client:
        body = json.dumps({
            "hookEventName": "Stop",
            "conversationId": sid,
            "cwd": str(tmp_path),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "lastUserInput": "Build feature",
            "transcriptPath": str(transcript),
        }).encode()
        assert client.post("/hook/antigravity", content=body, headers=_signed_headers(body)).status_code == 200
        assert app.state.watcher.state_of("antigravity", sid) == "waiting"
        with client.websocket_connect(f"/ws?token={SECRET}") as ws:
            ws.send_json({"type": "hello", "stream": True, "board": True})

            def trigger_reply():
                with client.websocket_connect(f"/watch/ws?token={SECRET}") as watch_ws:
                    watch_ws.receive_json()
                    watch_ws.send_json({"type": "say", "text": "Now add a README note"})
                    time.sleep(0.5)

            t = threading.Thread(target=trigger_reply)
            t.start()
            sent_draft = False
            for _ in range(40):
                msg = ws.receive_json()
                if msg.get("type") == "choice" and msg.get("options") == ["Send", "Delete"]:
                    ws.send_json({"type": "choose", "id": msg["id"], "index": 0})
                    sent_draft = True
                    break
            t.join(timeout=10)
            assert sent_draft
            deadline = time.time() + 5.0
            while not args_log.exists() and time.time() < deadline:
                time.sleep(0.05)
            assert args_log.exists()
            called = json.loads(args_log.read_text())
            assert "--conversation" in called and sid in called
            assert "-p=Now add a README note" in called


def test_antigravity_voice_task_parser_and_runner(tmp_path):
    from targets import Target
    from task_parser import Proposal, parse_task
    from task_runners import AntigravityRun, antigravity_argv, antigravity_resume_argv

    target = Target(alias="webapp", path=tmp_path, subdir="", spoken=("web app",), fix_allowed=True,
                    github="", deploys_on_merge=False)
    parsed = asyncio.run(parse_task("Antigravity, investigate webapp, why the checkout test flakes", [target], "webapp"))
    assert isinstance(parsed, Proposal) and parsed.agent == "antigravity" and parsed.mode == "investigate"
    parsed2 = asyncio.run(parse_task("New task: agy, fix webapp, patch the retry loop", [target], "webapp"))
    assert isinstance(parsed2, Proposal) and parsed2.agent == "antigravity" and parsed2.mode == "fix"

    assert "--mode" in antigravity_argv("investigate", "check logs") and "plan" in antigravity_argv("investigate", "check logs")
    assert "accept-edits" in antigravity_argv("fix", "patch bug")
    assert antigravity_resume_argv("cid-1", "Yes.", "investigate")[:2] == ["--conversation", "cid-1"]

    fake_agy = tmp_path / "agy"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        f"import json, os\n"
        f"print(json.dumps({{'event': 'init', 'conversation_id': 'ag-task-1', 'init': {{'cwd': os.getcwd()}}}}))\n"
        f"print(json.dumps({{'event': 'step_update', 'step_update': {{'step_type': 'grep_search', 'state': 'ACTIVE'}}}}))\n"
        f"print(json.dumps({{'event': 'result', 'result': {{'conversation_id': 'ag-task-1', 'status': 'SUCCESS', 'response': 'Found the race condition.'}}}}))\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    seen = {"sid": "", "steps": [], "done": None}

    async def run_it():
        async def on_session(s): seen["sid"] = s
        async def on_step(s): seen["steps"].append(s)
        async def on_done(ok, text, fail): seen["done"] = (ok, text, fail)
        r = AntigravityRun(fake_agy, tmp_path, "investigate", antigravity_argv("investigate", "check"),
                           on_session=on_session, on_step=on_step, on_done=on_done)
        await r.start()
        await r._watcher

    asyncio.run(run_it())
    assert seen["sid"] == "ag-task-1"
    assert seen["steps"] == ["using grep search"]
    assert seen["done"] == (True, "Found the race condition.", "")
    assert "kLogo_antigravity[484]" in (LAB / "firmware" / "src" / "logos.h").read_text()


