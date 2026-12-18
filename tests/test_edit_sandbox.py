"""The grader's editor on student work: sandbox choice, Unix-socket bridge,
proxying through the socket, and (where bubblewrap works) the real thing."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

from mograder.core.config import MograderConfig
from mograder.core.edit_sessions import (
    EditSandbox,
    EditSession,
    EditSessionManager,
    HeadlessSession,
    _wait_for_url,
    grader_edit_sandbox,
)
from mograder.hub.sandbox import sandbox_command, sandbox_problem

# A stand-in for `marimo edit`: serves HTTP on a free port, prints its URL
_FAKE_SERVER = textwrap.dedent(
    """
    import http.server, socketserver, sys
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = ("hello " + self.path).encode()
            self.send_response(200)
            self.send_header("content-type", "text/plain")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *a):
            pass
    class S(http.server.HTTPServer):
        def server_bind(self):  # skip getfqdn(): slow DNS on some CI runners
            socketserver.TCPServer.server_bind(self)
            self.server_name, self.server_port = "localhost", self.server_address[1]
    s = S(("127.0.0.1", 0), H)
    print(f"URL: http://127.0.0.1:{s.server_port}", flush=True)
    s.serve_forever()
    """
)


# Unix sockets, bubblewrap: the sandboxed editor is POSIX-only (in practice Linux)
posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX only")


@pytest.fixture
def short_tmp():
    # Unix socket paths are limited to ~104 bytes; pytest's tmp_path is long
    d = Path(tempfile.mkdtemp(prefix="mgt_", dir="/tmp"))
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def bridge(short_tmp):
    """The bridge running the fake server; yields the socket path."""
    sock = short_tmp / "s.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(sock))
    listener.listen(8)
    cmd = [sys.executable, "-m", "mograder.core.uds_bridge", str(listener.fileno())]
    cmd += ["--", sys.executable, "-c", _FAKE_SERVER]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        pass_fds=(listener.fileno(),),
        start_new_session=True,
    )
    listener.close()
    try:
        url = _wait_for_url(proc, 30)
        yield sock, url, proc
    finally:
        proc.kill()
        proc.wait()


@posix_only
class TestBridge:
    def test_relays_http_over_socket(self, bridge):
        sock, url, _ = bridge
        assert url.startswith("http://127.0.0.1:")
        with httpx.Client(transport=httpx.HTTPTransport(uds=str(sock))) as c:
            for i in range(3):  # several connections
                r = c.get(f"{url}/x{i}")
                assert r.status_code == 200
                assert r.text == f"hello /x{i}"

    def test_proxy_reaches_session_through_socket(self, bridge):
        from starlette.testclient import TestClient

        from mograder.core.edit_sessions import build_edit_proxy_app

        sock, url, proc = bridge
        mgr = EditSessionManager(base_url="/g")
        mgr.sessions["abc"] = EditSession(
            session_id="abc", path="/x.py", port=1, proc=proc, uds=str(sock)
        )
        app = build_edit_proxy_app(mgr, http_client=MagicMock())

        async def authed(scope, receive, send):
            scope["user"] = {"username": "i", "is_instructor": True}
            await app(scope, receive, send)

        r = TestClient(authed).get("/g/_edit/abc/page")
        assert r.status_code == 200
        assert r.text == "hello /g/_edit/abc/page"
        mgr.sessions.clear()


class TestWhichNotebooksAreSandboxed:
    @pytest.fixture
    def course(self, tmp_path):
        src = tmp_path / "source" / "A1"
        src.mkdir(parents=True)
        (src / "A1.py").write_text("# source\n")
        (src / "data.csv").write_text("1\n")
        sub = tmp_path / "autograded" / "A1"
        sub.mkdir(parents=True)
        (sub / "alice.py").write_text("# alice\n")
        (tmp_path / "release" / "A1").mkdir(parents=True)
        return tmp_path

    def cfg(self, bwrap=True):
        return replace(MograderConfig(), use_bubblewrap=bwrap, rlimit_as=123)

    def test_off_without_bubblewrap(self, course):
        sub = course / "autograded" / "A1" / "alice.py"
        assert grader_edit_sandbox(sub, course, self.cfg(False)) is None

    def test_instructors_own_notebooks_are_not(self, course):
        for p in ("source/A1/A1.py", "release/A1/A1.py"):
            assert grader_edit_sandbox(course / p, course, self.cfg()) is None

    @patch("mograder.grading.runner.create_shared_sandbox")
    def test_student_work_uses_the_source_environment(self, mk, course):
        mk.return_value = course / "source" / "A1" / ".venv"
        sub = course / "autograded" / "A1" / "alice.py"
        box = grader_edit_sandbox(sub, course, self.cfg())
        mk.assert_called_once_with(course.resolve() / "source" / "A1" / "A1.py")
        assert box.venv == mk.return_value
        assert box.support_dir == course.resolve() / "source" / "A1"
        assert course.resolve() in box.hide
        assert Path("/etc/mograder") in box.hide
        assert box.rlimit_as == 123

    def test_anything_else_is_sandboxed_too(self, course, tmp_path_factory):
        elsewhere = tmp_path_factory.mktemp("x") / "nb.py"
        box = grader_edit_sandbox(elsewhere, course, self.cfg())
        assert box is not None and box.venv is None


class TestManager:
    def test_sandboxed_spawn_and_cleanup(self, tmp_path):
        work = tmp_path / "work"
        work.mkdir()
        box = EditSandbox(venv=None, support_dir=None)
        proc = MagicMock()
        proc.poll.return_value = None
        hs = HeadlessSession(
            proc=proc,
            url="http://127.0.0.1:2718",
            port=2718,
            uds="/s",
            workdirs=(work,),
        )
        mgr = EditSessionManager(base_url="/g", sandbox_for=lambda p: box)
        with (
            patch(
                "mograder.core.edit_sessions.spawn_sandboxed_edit", return_value=hs
            ) as sb,
            patch("mograder.core.edit_sessions.spawn_headless_edit") as plain,
            patch("mograder.core.edit_sessions._kill_tree"),
        ):
            s = mgr.start("/c/autograded/A1/alice.py")
            sb.assert_called_once()
            plain.assert_not_called()
            assert s.uds == "/s"
            mgr.stop(s.session_id)
        assert not work.exists()

    def test_unsandboxed_when_no_box(self):
        proc = MagicMock()
        proc.poll.return_value = None
        hs = HeadlessSession(proc=proc, url="http://127.0.0.1:1", port=1)
        mgr = EditSessionManager(base_url="/g", sandbox_for=lambda p: None)
        with (
            patch("mograder.core.edit_sessions.spawn_sandboxed_edit") as sb,
            patch(
                "mograder.core.edit_sessions.spawn_headless_edit", return_value=hs
            ) as plain,
            patch("mograder.core.edit_sessions._kill_tree"),
        ):
            mgr.start("/c/source/A1/A1.py")
            sb.assert_not_called()
            plain.assert_called_once()
            mgr.shutdown()


@posix_only
def test_sandbox_command_binds_source_to_dest():
    args = sandbox_command(
        ["true"], Path("/w"), network=False, binds=[(Path("/a/b.py"), Path("/w/b.py"))]
    )
    i = args.index("/a/b.py")
    assert args[i - 1] == "--bind" and args[i + 1] == "/w/b.py"
    assert "--unshare-net" in args


# --- the real thing, where bubblewrap works (Linux CI, the grader) ---

requires_bwrap = pytest.mark.skipif(
    sys.platform != "linux" or sandbox_problem() is not None,
    reason="bubblewrap not usable here",
)

_PROBE = """
import marimo
app = marimo.App()

@app.cell
def _():
    import os, socket
    from pathlib import Path
    try:
        socket.create_connection(("1.1.1.1", 80), timeout=3)
        net = True
    except OSError:
        net = False
    probe = {
        "net": net,
        "secret": "MOGRADER_MOODLE_TOKEN" in os.environ,
        "course": Path(os.environ["PROBE_COURSE"]).joinpath("secret.txt").exists(),
        "data": Path("data.csv").exists(),
    }
    Path("probe.txt").write_text(repr(probe))
    return

if __name__ == "__main__":
    app.run()
"""


@requires_bwrap
def test_real_editor_is_sandboxed(tmp_path, monkeypatch):
    """Open a notebook through the socket and check what its code can reach:
    run as a script inside the same sandbox the editor gets."""
    from mograder.core.edit_sessions import spawn_sandboxed_edit

    course = tmp_path / "course"
    (course / "autograded" / "A1").mkdir(parents=True)
    (course / "secret.txt").write_text("x")
    support = tmp_path / "support"
    support.mkdir()
    (support / "data.csv").write_text("1\n")
    nb = course / "autograded" / "A1" / "alice.py"
    nb.write_text(_PROBE)
    monkeypatch.setenv("MOGRADER_MOODLE_TOKEN", "t0ken")
    box = EditSandbox(venv=None, support_dir=support, hide=[course])
    hs = spawn_sandboxed_edit(nb, box, base_url="/g/_edit/x", timeout=1)
    try:
        transport = httpx.HTTPTransport(uds=hs.uds)
        with httpx.Client(transport=transport, timeout=30) as c:
            r = c.get("http://127.0.0.1/g/_edit/x/")
            assert r.status_code == 200 and "marimo" in r.text.lower()
        # the editor sees the student's file at its own path, writable
        assert hs.workdirs and (hs.workdirs[0] / "alice.py").exists()
    finally:
        hs.proc.kill()
        hs.proc.wait()
        for d in hs.workdirs:
            shutil.rmtree(d, ignore_errors=True)

    # the same sandbox, running the notebook's code directly
    work = tmp_path / "w"
    work.mkdir()
    shutil.copy(support / "data.csv", work)
    monkeypatch.setenv("PROBE_COURSE", str(course))
    cmd = sandbox_command(
        [sys.executable, str(work / "alice.py")],
        work,
        hide=[course],
        network=False,
        binds=[(nb, work / "alice.py")],
    )
    from mograder.hub.sandbox import clean_env

    env = {**clean_env(), "PROBE_COURSE": str(course)}
    (work / "alice.py").touch()
    subprocess.run(cmd, env=env, cwd=work, check=True, timeout=120)
    probe = eval((work / "probe.txt").read_text())
    assert probe == {"net": False, "secret": False, "course": False, "data": True}
    time.sleep(0)
