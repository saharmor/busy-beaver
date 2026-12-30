"""omp's events on the board, and the installer that makes omp load the extension. e2e/omp_check.py runs the real omp."""
import asyncio
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from watch import Watcher
from watch_serve import create_watch_app
from watch_sources import OmpHooks

SECRET = "omp-test-secret-long"
INSTALL = Path(__file__).resolve().parents[2] / "scripts" / "install_omp_extension.py"


def event(name, **more):
    return {"hook_event_name": name, "session_id": "s1", "cwd": "/code/app", "title": "Fix the  login", **more}


def play(*events):
    """The row after these events, and what was said out loud."""
    said = []

    async def scenario():
        async def state(_snapshot):
            pass

        async def say(text, _alert):
            said.append(text)

        watcher = Watcher(state, say)
        for payload in events:
            await OmpHooks(watcher).handle(payload)
        return [(s["name"], s["repo"], s["state"], s["detail"]) for s in watcher.snapshot()["sessions"]]
    return asyncio.run(scenario()), said


START = event("UserPromptSubmit")


@pytest.mark.parametrize("payload,state,detail,said", [
    (event("Stop", stop_reason="stop", last_assistant_message="All done."), "finished", "", ["omp finished Fix the login."]),
    (event("Stop", stop_reason="stop", last_assistant_message="Tests pass on both. Should I commit the change now?"),
     "waiting", "Tests pass on both. Should I commit the change now?", None),
    (event("Stop", stop_reason="aborted", last_assistant_message="Should I"), "finished", "Interrupted", []),
    (event("Stop", stop_reason="error"), "error", "", ["omp hit an error on Fix the login."]),
    (event("Stop"), "finished", "", ["omp finished Fix the login."]),
    (event("PermissionRequest", tool_name="bash"), "waiting", "Approve bash", None),
    (event("PermissionRequest", tool_name="ask"), "waiting", "Question in omp", None),
    (event("PostToolUse"), "working", "", []),
    (event("SomethingNew"), "working", "", []),
])
def test_each_event_moves_the_row(payload, state, detail, said):
    rows, spoken = play(START, payload)
    assert rows == [("Fix the login", "app", state, detail)]
    assert spoken == said if said is not None else len(spoken) == 1


def test_an_answered_approval_goes_back_to_work_and_the_end_takes_the_row_away():
    ask = event("PermissionRequest", tool_name="bash")
    assert play(START, ask, event("PostToolUse"))[0][0][2] == "working"
    assert play(START, event("SessionEnd"))[0] == []


@pytest.mark.parametrize("payload", [{}, {"hook_event_name": "Stop"}, event("Stop", session_id=7)])
def test_an_event_without_a_chat_is_dropped(payload):
    assert play(payload)[0] == []


def test_a_row_the_service_lost_comes_back_with_the_next_sign_of_work():
    assert play(event("PostToolUse"))[0] == [("Fix the login", "app", "working", "")]


def test_an_untitled_chat_is_named_after_its_folder():
    assert play(event("UserPromptSubmit", title=None))[0][0][0] == "app"
    assert play(event("UserPromptSubmit", title=None, cwd=None))[0][0][0] == "a session"


def test_the_route_needs_the_secret():
    app = create_watch_app(SECRET, usage_file=None)
    with TestClient(app) as client:
        assert client.post("/hook/omp", json=START).status_code == 401
        assert client.post("/hook/omp", json=START, headers={"X-Beaver-Token": SECRET}).status_code == 200
        assert app.state.watcher.state_of("omp", "s1") == "working"


def install(tmp_path, *args):
    return subprocess.run([sys.executable, str(INSTALL), *map(str, args)], capture_output=True, text=True,
                          env={"PI_CODING_AGENT_DIR": str(tmp_path / "agent")})


def test_install_and_remove_for_every_project(tmp_path):
    file = tmp_path / "agent" / "extensions" / "busy-beaver.ts"
    assert install(tmp_path, "--dry-run").returncode == 0 and not file.exists()
    assert install(tmp_path).returncode == 0 and str(INSTALL.with_name("omp_extension.ts")) in file.read_text()
    assert install(tmp_path).returncode == 0  # again, after an update
    assert install(tmp_path, "--remove").returncode == 0 and not file.exists()
    assert install(tmp_path, "--remove").returncode == 0  # nothing left to remove


def test_install_only_in_the_named_projects(tmp_path):
    for name in ("a", "b", "c"):
        (tmp_path / name).mkdir()
    install(tmp_path, "--project", tmp_path / "a", "--project", tmp_path / "b")
    assert sorted(p.relative_to(tmp_path).parts[0] for p in tmp_path.rglob("busy-beaver.ts")) == ["a", "b"]


def test_a_missing_project_or_someone_elses_file_changes_nothing(tmp_path):
    (tmp_path / "a").mkdir()
    assert install(tmp_path, "--project", tmp_path / "a", "--project", tmp_path / "typo").returncode == 1
    assert not (tmp_path / "a" / ".omp").exists()
    theirs = tmp_path / "agent" / "extensions" / "busy-beaver.ts"
    theirs.parent.mkdir(parents=True)
    theirs.write_text("mine")
    assert install(tmp_path).returncode == 1 and install(tmp_path, "--remove").returncode == 1
    assert theirs.read_text() == "mine"


def test_nothing_is_installed_when_one_project_cannot_take_it(tmp_path):
    for name in ("good", "link/.omp/extensions", "file"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "link/.omp/extensions/busy-beaver.ts").symlink_to(tmp_path / "mine.ts")
    (tmp_path / "file/.omp").write_text("mine")
    for bad in ("link", "file"):
        done = install(tmp_path, "--project", tmp_path / "good", "--project", tmp_path / bad)
        assert done.returncode == 1 and "Nothing was changed" in done.stderr
    assert not (tmp_path / "good/.omp").exists() and not (tmp_path / "mine.ts").exists()
