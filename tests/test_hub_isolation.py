"""Student code must not be able to act as someone else on the hub.

Sessions run as the hub's own system user on the hub's machine, so these tests
play a hostile notebook: requests from localhost, the session environment,
links planted in the student's folder, and (on Linux, with bubblewrap) the
sandbox itself.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from importlib.metadata import version as _version
from types import SimpleNamespace

import httpx
import pytest
from packaging.version import Version as _Version
import websockets
from starlette.testclient import TestClient

from mograder.core.auth import make_token
from mograder.hub import auth, safe_files
from mograder.hub.app import create_hub_app
from mograder.hub.proxy import _session_headers
from mograder.hub.sandbox import clean_env, sandbox_problem
from mograder.hub.spawner import SessionManager

# marimo 0.26 moved saving to its host protocol (no POST /api/kernel/save)
_MARIMO_SAVES_OVER_HOST = _Version(_version("marimo")) >= _Version("0.26")

SECRET = "test-secret"
needs_links = pytest.mark.skipif(os.name == "nt", reason="symbolic links")
needs_bwrap = pytest.mark.skipif(
    sys.platform != "linux" or sandbox_problem() is not None,
    reason="bubblewrap unavailable",
)


@pytest.fixture
def hub(tmp_path):
    course = tmp_path / "course"
    notebooks, release = course / "hub-notebooks", course / "hub-release"
    (release / "A1").mkdir(parents=True)
    (release / "A1" / "A1.py").write_text("# a1\n", encoding="utf-8")
    (release / "A1" / "data.csv").write_text("1\n", encoding="utf-8")
    for user in ("alice", "bob"):
        (notebooks / user / "A1").mkdir(parents=True)
        (notebooks / user / "A1" / "A1.py").write_text(f"# {user}\n", encoding="utf-8")
    app = create_hub_app(course, secret=SECRET, instructors={"prof"})
    client = TestClient(
        app,
        raise_server_exceptions=False,
        headers={"Authorization": f"Bearer {make_token(SECRET, 'alice')}"},
    )
    return SimpleNamespace(
        app=app,
        course=course,
        release=release,
        alice=notebooks / "alice" / "A1",
        bob=notebooks / "bob" / "A1",
        client=client,
    )


# -- requests from localhost --


@pytest.fixture
def live_hub(hub):
    import uvicorn

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(hub.app, port=port, log_level="error", proxy_headers=False)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(10)


def test_notebook_cannot_claim_to_be_the_instructor(live_hub):
    for extra in ({}, {"X-Forwarded-For": "127.0.0.1"}):
        resp = httpx.post(
            f"{live_hub}/visibility",
            json={"items": {"A1": {"hidden": True}}},
            headers={"X-Remote-User": "prof", **extra},
        )
        assert resp.status_code == 403


def test_dashboard_calls_are_authenticated(live_hub):
    resp = httpx.get(f"{live_hub}/sessions", headers=auth.internal_headers("alice"))
    assert resp.status_code == 200


def _table(tmp_path, monkeypatch, uid, state="01", inode="777"):
    f = tmp_path / "tcp"
    f.write_text(
        "  sl  local_address rem_address st tx rx tr tm retrnsmt uid timeout inode\n"
        f"   0: 0100007F:1F90 0100007F:C001 01 0:0 00:0 0 {os.getuid()} 0 5 1\n"
        f"   1: 0100007F:C001 0100007F:1F90 {state} 0:0 00:0 0 {uid} 0 {inode} 1\n",
        encoding="ascii",
    )
    monkeypatch.setattr(auth, "PROC_NET_TCP", f)
    return {"client": ("127.0.0.1", 0xC001), "server": ("127.0.0.1", 0x1F90)}


@pytest.mark.skipif(os.name == "nt", reason="system users")
def test_local_proxy_of_another_user_is_believed(tmp_path, monkeypatch):
    scope = _table(tmp_path, monkeypatch, os.getuid() + 1)
    assert auth.local_proxy_peer(scope)


@pytest.mark.skipif(os.name == "nt", reason="system users")
def test_own_or_unknown_peer_is_not_believed(tmp_path, monkeypatch):
    assert not auth.local_proxy_peer(_table(tmp_path, monkeypatch, os.getuid()))
    # a client that has closed its socket shows as uid 0 with no inode
    for state, inode in (("04", "0"), ("05", "777"), ("01", "0")):
        scope = _table(tmp_path, monkeypatch, 0, state, inode)
        assert not auth.local_proxy_peer(scope)
    assert not auth.local_proxy_peer({"client": ("127.0.0.1", 1), "server": None})


# -- the session's environment and credentials --


def test_sessions_do_not_inherit_secrets(monkeypatch):
    for name in (
        "MOGRADER_HUB_SECRET",
        "MOGRADER_MOODLE_TOKEN",
        "AWS_X",
        "DB_PASSWORD",
    ):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("LANG", "C")
    env = clean_env()
    assert "LANG" in env and "PATH" in env
    assert not [k for k in env if k.startswith(("MOGRADER_", "AWS_"))]
    assert "DB_PASSWORD" not in env


def test_visitors_hub_credentials_are_not_passed_to_a_session():
    request = SimpleNamespace(
        headers={
            "cookie": "mograder_session=abc; session_18000=m; mograder_view_as=s",
            "authorization": "Bearer prof:mac",
            "x-remote-user": "prof",
            "accept": "*/*",
        }
    )
    headers = _session_headers(request, SimpleNamespace(token="t"))
    assert headers["cookie"] == "session_18000=m"
    assert headers["authorization"].startswith("Basic ")
    assert "x-remote-user" not in headers and headers["accept"] == "*/*"


# -- links planted in the student's folder --


@needs_links
def test_hub_does_not_read_through_links(hub):
    nb = hub.alice / "A1.py"
    nb.unlink()
    nb.symlink_to(hub.bob / "A1.py")
    (hub.alice / "A1.html").symlink_to(hub.bob / "A1.py")
    for method, path in (
        ("get", "/export/alice/A1"),
        ("post", "/submit/alice/A1"),
        ("get", "/validate-report/alice/A1"),
        ("post", "/start-edit/alice/A1"),
    ):
        resp = getattr(hub.client, method)(path)
        assert resp.status_code == 404, path
    resp = hub.client.post("/validate/alice/A1")
    assert "bob" not in resp.text


@needs_links
def test_hub_does_not_write_through_links(hub):
    target = hub.release / ".visibility.json"
    target.write_text("{}", encoding="utf-8")
    names = ("A1.py", ".uploaded", ".exported", ".fetched")
    for name in names:
        (hub.alice / name).unlink(missing_ok=True)
        (hub.alice / name).symlink_to(target)
    planted = hub.course / "planted"
    (hub.alice / "data.csv").symlink_to(planted)  # dangling

    files = {"file": ("A1.py", b"x = 1\n")}
    assert hub.client.post("/upload/alice/A1", files=files).status_code == 200
    assert hub.client.post("/reset/alice/A1").status_code == 200
    assert hub.client.post("/download-release/alice/A1").status_code == 200
    assert hub.client.get("/export/alice/A1").status_code == 200

    assert target.read_text(encoding="utf-8") == "{}"
    assert not planted.exists()
    assert (hub.alice / "A1.py").read_text(encoding="utf-8") == "# a1\n"


@needs_links
def test_user_config_is_not_written_through_links(tmp_path):
    outside = tmp_path / "outside"
    (outside / "marimo").mkdir(parents=True)
    (tmp_path / ".config").symlink_to(outside)
    SessionManager._ensure_autorun_config(tmp_path / ".config")
    assert not (outside / "marimo" / "marimo.toml").exists()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes")
def test_named_pipe_does_not_hang_the_hub(tmp_path):
    os.mkfifo(tmp_path / "A1.py")
    with pytest.raises(FileNotFoundError):
        safe_files.read_bytes(tmp_path / "A1.py")


# -- the sandbox itself --

PROBE = """
import json, os, sys
from pathlib import Path
course = Path(sys.argv[1])
def can(f):
    try:
        f()
        return True
    except OSError:
        return False
print(json.dumps({
    "own": can(lambda: Path("mine.txt").write_text("x")),
    "bob": can(lambda: (course / "hub-notebooks/bob/A1/A1.py").read_text()),
    "release": can(lambda: (course / "hub-release/A1/A1.py").read_text()),
    "other": (course / "allowed_users.txt").exists(),
    "etc": can(lambda: Path("/etc/mograder-probe").write_text("x")),
    "processes": sum(p.isdigit() for p in os.listdir("/proc")),
    "parent": can(lambda: Path(f"/proc/{sys.argv[2]}/environ").read_bytes()),
}))
"""


@pytest.fixture
def sandboxed(hub):
    (hub.course / "allowed_users.txt").write_text("alice\n", encoding="utf-8")
    # this environment stands in for the assignment's pre-built one
    (hub.release / "A1" / ".venv").symlink_to(sys.prefix)
    return SessionManager(
        hub.course / "hub-notebooks",
        release_dir=hub.release,
        course_dir=hub.course,
        use_bubblewrap=True,
        base_port=19300,
        spawn_timeout=60,
    )


@needs_bwrap
def test_sandbox_hides_everything_but_the_students_folder(hub, sandboxed):
    (hub.alice / "probe.py").write_text(PROBE, encoding="utf-8")
    cmd = [sys.executable, "probe.py", str(hub.course), str(os.getpid())]
    r = subprocess.run(
        sandboxed.sandboxed(cmd, hub.alice, "A1"),
        capture_output=True,
        text=True,
        env=clean_env(),
    )
    assert r.returncode == 0, r.stderr
    seen = json.loads(r.stdout)
    assert seen.pop("processes") <= 3
    assert seen.pop("own") and (hub.alice / "mine.txt").exists()
    # the hub's pid is not visible, or is some other process of the sandbox
    seen.pop("parent")
    assert not any(seen.values()), seen


@needs_bwrap
def test_sandboxed_session_needs_the_hubs_token(hub, sandboxed):
    nb = "import marimo\napp = marimo.App()\n"
    (hub.alice / "A1.py").write_text(nb, encoding="utf-8")

    async def run():
        session = await sandboxed.get_or_spawn("alice", "A1")
        url = f"http://127.0.0.1:{session.port}/edit/user/alice/A1/"
        try:
            async with httpx.AsyncClient(follow_redirects=False) as c:
                denied = await c.get(url + "api/status")
            async with httpx.AsyncClient(auth=("hub", session.token)) as c:
                page = await c.get(url)
                status = await c.get(url + "api/status")
            return denied, page, status
        finally:
            await sandboxed.terminate("alice", "A1")

    denied, page, status = asyncio.run(run())
    assert denied.status_code in (401, 403, 303)
    assert page.status_code == 200 and "marimo" in page.text
    assert status.status_code == 200


@pytest.mark.skipif(os.name == "nt", reason="system users")
@pytest.mark.parametrize(
    "use_bubblewrap", [False, pytest.param(True, marks=needs_bwrap)]
)
@pytest.mark.skipif(
    _MARIMO_SAVES_OVER_HOST,
    reason="marimo >= 0.26 saves over its host protocol, not POST /api/kernel/save",
)
def test_student_can_save_their_work(hub, sandboxed, use_bubblewrap):
    """Saving needs more than the notebook itself: marimo also takes a lock."""
    sandboxed.use_bubblewrap = use_bubblewrap
    notebook = hub.alice / "A1.py"
    notebook.write_text(
        "import marimo\napp = marimo.App()\n\n\n"
        "@app.cell\ndef _():\n    x = 1\n    return\n",
        encoding="utf-8",
    )

    async def run():
        session = await sandboxed.get_or_spawn("alice", "A1")
        base = f"127.0.0.1:{session.port}/edit/user/alice/A1/"
        login = httpx.BasicAuth("hub", session.token)
        try:
            async with httpx.AsyncClient(auth=login, timeout=30) as c:
                page = (await c.get(f"http://{base}")).text
                token = re.search(r'"serverToken":\s*"([^"]+)"', page)
                request = c.build_request("GET", f"http://{base}")
                authorization = next(login.auth_flow(request)).headers["Authorization"]
                async with websockets.connect(
                    f"ws://{base}ws?session_id=s_abc123",
                    additional_headers={"Authorization": authorization},
                    max_size=None,
                ) as ws:
                    ready = json.loads(await ws.recv())
                    return await c.post(
                        f"http://{base}api/kernel/save",
                        headers={
                            "Marimo-Session-Id": "s_abc123",
                            "Marimo-Server-Token": token.group(1) if token else "",
                        },
                        json={
                            # marimo < 0.26 lists the cells in kernel-ready; later
                            # versions do not, and the first cell id is always Hbol
                            "cellIds": ready["data"].get("cell_ids", ["Hbol"]),
                            "codes": ["x = 2"],
                            "names": ["_"],
                            "configs": [{}],
                            "filename": str(notebook),
                            "persist": True,
                        },
                    )
        finally:
            await sandboxed.terminate("alice", "A1")

    saved = asyncio.run(run())
    assert saved.status_code == 200, saved.text
    assert "x = 2" in notebook.read_text(encoding="utf-8")


@needs_bwrap
def test_validation_runs_in_the_sandbox(hub):
    nb = """import marimo
app = marimo.App()

@app.cell
def _():
    import os
    from pathlib import Path
    seen = Path(os.environ.get("X_BOB", "/nowhere")).exists()
    print("ran", "LEAK" if seen else "isolated")
    return
"""
    (hub.release / "A1" / "A1.py").unlink()
    (hub.release / "A1" / ".venv").symlink_to(sys.prefix)
    (hub.alice / "A1.py").write_text(nb, encoding="utf-8")
    app = create_hub_app(hub.course, secret=SECRET, use_bubblewrap=True)
    client = TestClient(
        app, headers={"Authorization": f"Bearer {make_token(SECRET, 'alice')}"}
    )
    os.environ["X_BOB"] = str(hub.bob / "A1.py")
    try:
        resp = client.post("/validate/alice/A1")
    finally:
        del os.environ["X_BOB"]
    data = resp.json()
    assert data["export_ok"] and data["html_available"], data
    report = client.get("/validate-report/alice/A1").text
    assert "isolated" in report and "ran LEAK" not in report
