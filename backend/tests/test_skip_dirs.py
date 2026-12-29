"""BEAVER_SKIP_DIRS: chats in those folders never reach the beaver, from hooks or from their transcripts."""
import asyncio
import json
import time
import unicodedata

import httpx
import pytest
from fastapi.testclient import TestClient

from watch import Watcher
from watch_serve import create_watch_app
from watch_sources import ClaudeHooks, CodexNotify, CodexSessions, skip_roots, skipped, was_skipped

SECRET = "skip-dirs-test-secret"


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    for name in ("vault/sub", "vault-notes", "open"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "vault")
    monkeypatch.setenv("BEAVER_SKIP_DIRS", f"/nowhere: {tmp_path / 'vault'} :")
    return tmp_path


def stamp(now):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))


def claude_chat(dirs, sid, *folders, now=None):
    """A transcript with one prompt per folder the chat was in."""
    file = dirs / "projects" / "any" / f"{sid}.jsonl"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text('{"type": "summary"}\n' + "".join(json.dumps(
        {"type": "user", "message": {"content": "hi"}, "sessionId": sid, "cwd": str(dirs / folder),
         "timestamp": stamp(now or time.time())}) + "\n" for folder in folders))
    return file


def codex_chat(dirs, sid, began, *turns):
    file = dirs / "codex" / "2026" / "12" / "29" / f"rollout-{sid}.jsonl"
    file.parent.mkdir(parents=True, exist_ok=True)
    entries = [("session_meta", {"id": sid, "cwd": str(dirs / began)})]
    for folder in turns:
        entries += [("event_msg", {"type": "task_started"}), ("turn_context", {"cwd": str(dirs / folder)})]
    file.write_text("".join(json.dumps({"type": kind, "payload": payload, "timestamp": stamp(time.time())}) + "\n"
                            for kind, payload in entries))
    return file


async def nothing(*_args):
    pass


@pytest.mark.parametrize("cwd,expected", [
    ("vault", True), ("vault/", True), ("vault/sub", True), ("link/sub", True), ("vault/deleted", True), ("VAULT", True),
    ("vault-notes", False), ("open", False), (".", False)])
def test_a_folder_and_everything_below_it(dirs, cwd, expected):
    assert skipped(f"{dirs}/{cwd}") is expected


def test_accents_match_however_they_are_typed(dirs, monkeypatch):
    monkeypatch.setenv("BEAVER_SKIP_DIRS", str(dirs / unicodedata.normalize("NFC", "caf\u00e9")))
    assert skipped(str(dirs / unicodedata.normalize("NFD", "caf\u00e9") / "sub"))


@pytest.mark.parametrize("cwd", [None, "", 7, "/a\0b", "/a\ud800"])
def test_no_usable_folder_is_not_skipped(dirs, cwd):
    assert not skipped(cwd)


def test_a_bad_entry_does_not_disturb_the_others(dirs, monkeypatch):
    monkeypatch.setenv("BEAVER_SKIP_DIRS", f"~nosuchuser/x:relative:{dirs / 'vault'}")
    assert skip_roots() == [str(dirs.resolve() / "vault").casefold()]
    assert skipped(str(dirs / "vault")) and not skipped(str(dirs / "open"))


def test_a_transcript_is_read_on_from_the_last_look(dirs):
    file = claude_chat(dirs, "s", "open")
    assert not was_skipped(file)
    there = json.dumps({"cwd": str(dirs / "vault")})
    with file.open("a") as out:
        out.write(there)
    assert not was_skipped(file)  # half written
    with file.open("a") as out:
        out.write("\n" + json.dumps({"cwd": str(dirs / "open")}) + "\n")
    assert was_skipped(file) and was_skipped(str(file))


def test_a_damaged_line_does_not_end_the_look(dirs):
    file = claude_chat(dirs, "s", "open")
    good = json.dumps({"cwd": str(dirs / "vault")})
    for damaged in ('{"text": "cut off' + good, '"cwd": "\\x"', f"[{good}]"):
        with file.open("a") as out:
            out.write(damaged + "\n")
        assert not was_skipped(file)
    with file.open("a") as out:
        out.write(good + "\n")
    assert was_skipped(file)


def test_a_transcript_replaced_by_a_shorter_one_is_read_again(dirs):
    file = claude_chat(dirs, "s", "open", "open")
    assert not was_skipped(file)
    claude_chat(dirs, "s", "vault")
    assert was_skipped(file)


def test_a_folder_a_tool_only_mentions_does_not_count(dirs):
    file = claude_chat(dirs, "s", "open")
    with file.open("a") as out:
        out.write(json.dumps({"cwd": str(dirs / "open"), "toolUseResult": {"cwd": str(dirs / "vault")}}) + "\n")
        out.write(json.dumps({"type": "event_msg", "payload": {"cwd": str(dirs / "vault")}}) + "\n")
        out.write('not json "cwd": "' + str(dirs / "open") + '"\n')
    assert not was_skipped(file)


@pytest.mark.parametrize("missing", [None, 7, "", "/nowhere/s.jsonl", "/a\0b", "/"])
def test_no_transcript_is_not_skipped(dirs, missing):
    assert not was_skipped(missing)


def test_nothing_is_skipped_by_default(dirs, monkeypatch):
    monkeypatch.delenv("BEAVER_SKIP_DIRS")
    assert not skipped(str(dirs / "vault")) and not was_skipped(claude_chat(dirs, "s", "vault"))


@pytest.mark.parametrize("route", ["claude", "claude/permission", "claude/stop", "claude/stop?agent=codex",
                                   "claude/wait-reply", "codex"])
def test_every_hook_from_a_skipped_folder_gets_an_empty_answer_at_once(dirs, route):
    app = create_watch_app(SECRET, usage_file=None, approvals=True)
    event = {"hook_event_name": "Stop", "session_id": "s", "type": "agent-turn-complete", "thread-id": "s",
             "tool_name": "Bash", "tool_input": {"command": "ls"}, "last_assistant_message": "Commit it?"}
    with TestClient(app) as client:
        began = time.monotonic()
        answer = client.post(f"/hook/{route}", json={**event, "cwd": str(dirs / "vault")},
                             headers={"X-Beaver-Token": SECRET})
        assert (answer.status_code, answer.content) == (204, b"") and time.monotonic() - began < 2
        assert not app.state.watcher.snapshot()["sessions"]
        for more in ({}, {"transcript_path": str(claude_chat(dirs, "s2", "vault/sub", "open")), "session_id": "s2",
                          "thread-id": "s2"}):  # back in an open folder: known by its id, or by its transcript
            moved = {**event, "cwd": str(dirs / "open"), **more}
            assert client.post(f"/hook/{route}", json=moved, headers={"X-Beaver-Token": SECRET}).status_code == 204


@pytest.mark.parametrize("by", ["hook", "poll"])
@pytest.mark.parametrize("route", ["claude/permission", "claude/wait-reply"])
def test_a_held_hook_is_let_go_when_its_chat_moves_into_a_skipped_folder(dirs, route, by):
    app = create_watch_app(SECRET, usage_file=None, approvals=True, transcripts=dirs / "projects")
    event = {"session_id": "s", "tool_name": "Bash", "tool_input": {"command": "cd ../vault"}, "cwd": str(dirs / "open")}

    async def scenario():
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1",
                                     headers={"X-Beaver-Token": SECRET}) as client:
            held = asyncio.create_task(client.post(f"/hook/{route}", json={**event, "hook_event_name": "PermissionRequest"}))
            await asyncio.sleep(0.3)
            assert not held.done()
            if by == "hook":
                await client.post("/hook/claude", json={**event, "hook_event_name": "PostToolUse", "cwd": str(dirs / "vault")})
            else:
                claude_chat(dirs, "s", "open", "vault")
                await ClaudeHooks(app.state.watcher, dirs / "projects").poll()
            answer = await asyncio.wait_for(held, 5)
            assert (answer.status_code, answer.content) == (200, b"") and not app.state.approvals.holds("s")
            assert not app.state.watcher.snapshot()["sessions"]

    asyncio.run(scenario())


def test_a_card_on_the_screen_goes_and_is_not_repeated():
    said = []

    async def say(text, *_rest):
        said.append(text)

    async def scenario():
        watcher = Watcher(nothing, say)
        await watcher.update("claude", "s", name="private title", state="waiting", detail="Send it?")
        await watcher.update("claude", "other", name="open", state="waiting", detail="Go on?")
        assert "private" in watcher.snapshot()["card"]["title"]
        await watcher.hide("claude", "s")
        assert watcher.snapshot()["card"]["title"] == "open"
        await watcher.hide("claude", "other")
        assert watcher.snapshot()["card"] is None
        said.clear()
        await watcher.tap()
        assert not any("open" in text or "private" in text for text in said)

    asyncio.run(scenario())


def test_a_hidden_chat_stays_hidden_after_a_restart(dirs, monkeypatch):
    state = dirs / "sessions.json"

    def restart():
        return TestClient(create_watch_app(SECRET, usage_file=None, state_file=state, transcripts=dirs / "projects"))

    def names_after(client, folder, sid="s"):
        client.post("/hook/claude", headers={"X-Beaver-Token": SECRET}, json={
            "hook_event_name": "UserPromptSubmit", "session_id": sid, "cwd": str(dirs / folder)})
        return set(client.app.state.watcher.names("claude"))

    with restart() as client:
        assert names_after(client, "vault") == set()
    with restart() as client:
        assert names_after(client, "open") == set()
        assert names_after(client, "open", "other") == {"other"}
    monkeypatch.delenv("BEAVER_SKIP_DIRS")
    with restart() as client:
        assert names_after(client, "open") == {"other", "s"}


def test_a_row_saved_before_the_folder_was_skipped_does_not_come_back(dirs):
    now = time.time()
    rows = {"hidden": ("vault",), "moved": ("open", "vault/sub"), "shown": ("open",)}
    session = dict(source="claude", tag="X", state="waiting", detail="Private?", since=now - 2700, seen=now - 2700)
    state = dirs / "sessions.json"
    state.write_text(json.dumps({
        "sessions": [7, {"key": 7}, *({**session, "key": f"claude:{sid}", "name": sid} for sid in rows)],
        "claude_paths": {sid: str(claude_chat(dirs, sid, *folders, now=now - 2700)) for sid, folders in rows.items()}}))
    app = create_watch_app(SECRET, usage_file=None, state_file=state, transcripts=dirs / "projects")
    assert set(app.state.watcher.names("claude")) == {"shown"}  # before the first page, tick or poll


def test_an_unsigned_call_is_refused_before_the_folder_is_looked_at(dirs):
    with TestClient(create_watch_app(SECRET, usage_file=None)) as client:
        assert client.post("/hook/claude", json={"cwd": str(dirs / "vault")}).status_code == 401


async def boards(dirs, *sids):
    """Who shows after each source looked at its files and Codex reported a turn from an open folder. Every chat had a row."""
    said = []

    async def say(text, *_rest):
        said.append(text)

    watcher = Watcher(nothing, say)
    for sid in sids:
        for source in ("claude", "codex"):
            await watcher.update(source, sid, name="private title", state="working")
    await ClaudeHooks(watcher, dirs / "projects").poll()
    sessions = CodexSessions(watcher, dirs / "codex", None)
    for sid in sids:
        await CodexNotify(watcher, None, sessions).handle({
            "type": "agent-turn-complete", "thread-id": sid, "turn-id": "t", "cwd": str(dirs / "open"),
            "last-assistant-message": f"Send {sid}?"})
    return set(watcher.names("claude")), set(watcher.names("codex")), said


def test_transcripts_from_a_skipped_folder_are_not_discovered(dirs):
    rows = {"hidden": ("vault", "vault"), "moved-out": ("vault/sub", "open"), "moved-in": ("open", "vault"),
            "visited": ("open", "vault", "open"), "shown": ("open", "open")}
    for sid, folders in rows.items():
        claude_chat(dirs, sid, *folders)
        codex_chat(dirs, sid, *folders)
    claude, codex, said = asyncio.run(boards(dirs, *rows))
    assert (claude, codex) == ({"shown"}, {"shown"}) and len(said) == 1 and "Send shown?" in said[0]


def test_a_folder_deep_in_a_large_transcript_counts(dirs):
    filler = json.dumps({"type": "response_item", "payload": {"text": "x" * 1000}}) + "\n"
    claude, codex = claude_chat(dirs, "s", "vault", "open"), codex_chat(dirs, "s", "open", "vault")
    first, rest = claude.read_text().split('"cwd"', 1)
    claude.write_text(first + f'"paste": "{"x" * 100_000}", "cwd"' + rest)
    codex.write_text(codex.read_text() + filler * 700)
    assert asyncio.run(boards(dirs, "s")) == (set(), set(), [])


def test_two_copies_of_a_chat_are_both_hidden(dirs):
    older = claude_chat(dirs, "s", "open")
    copy = dirs / "projects" / "other" / older.name
    copy.parent.mkdir()
    older.rename(copy)
    claude_chat(dirs, "s", "vault")

    async def scenario():
        shown = []

        async def on_state(snapshot):
            shown.extend(snapshot["sessions"])

        await ClaudeHooks(Watcher(on_state, nothing), dirs / "projects").poll()
        assert not shown

    asyncio.run(scenario())
