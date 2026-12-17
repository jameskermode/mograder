"""Autograding must not give a submission the grader's secrets or other work.

Feedback pages go back to students, so whatever a submitted notebook can read
it can also send home. These tests run a prying notebook for real.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from mograder.cli import cli
from mograder.grading.runner import run_batch
from mograder.hub.sandbox import clean_env, sandbox_problem

needs_bwrap = pytest.mark.skipif(
    sys.platform != "linux" or sandbox_problem() is not None,
    reason="bubblewrap unavailable",
)

PRYING = """import marimo

app = marimo.App()


@app.cell
def _():
    import json, os, socket
    from pathlib import Path

    def _online():
        try:
            socket.create_connection(("127.0.0.1", {port}), 2).close()
            return True
        except OSError:
            return False

    _seen = dict(
        token="MOGRADER_MOODLE_TOKEN" in os.environ,
        other=os.path.exists("{other}"),
        online=_online(),
        data=Path("data.csv").read_text().strip(),
    )
    print("SEEN", json.dumps(_seen).replace('"', "'"), "END")
    return


if __name__ == "__main__":
    app.run()
"""


@pytest.fixture
def course(tmp_path, monkeypatch):
    import socket

    listener = socket.create_server(("127.0.0.1", 0))
    monkeypatch.setenv("MOGRADER_MOODLE_TOKEN", "secret")
    root = tmp_path / "course"
    sub, support, out = root / "submitted/A1", root / "source/A1", tmp_path / "out"
    for d in (sub, support, out):
        d.mkdir(parents=True)
    (support / "data.csv").write_text("42", encoding="utf-8")
    other = sub / "bob.py"
    other.write_text("# bob\n", encoding="utf-8")
    nb = sub / "alice.py"
    nb.write_text(
        PRYING.replace("{port}", str(listener.getsockname()[1])).replace(
            "{other}", other.as_posix()
        ),
        encoding="utf-8",
    )

    def run(**kw):
        (r,) = run_batch(
            [nb],
            jobs=1,
            timeout=120,
            html_dir=out,
            # this environment instead of one built from the notebook's header
            sandbox_dir=Path(sys.prefix),
            rlimit_as=0,
            isolate_cwd=True,
            support_dir=support,
            env=clean_env(),
            **kw,
        )
        assert r.export_ok, r.export_error
        html = (out / "alice.html").read_text(encoding="utf-8")
        seen = html.split("SEEN ", 1)[1].split(" END", 1)[0]
        return json.loads(seen.replace("\\u0027", '"').replace("'", '"'))

    yield root, run
    listener.close()


def test_token_not_in_environment(course):
    _, run = course
    seen = run()
    assert seen["token"] is False
    assert seen["data"] == "42"


@needs_bwrap
def test_sandboxed_submission_sees_only_its_own_work(course):
    """And its results page still reaches the grader."""
    root, run = course
    seen = run(use_bubblewrap=True, hide=[root])
    assert seen == {"token": False, "other": False, "online": False, "data": "42"}


def test_autograde_refuses_without_a_working_sandbox(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("mograder.hub.sandbox.sandbox_problem", lambda: "not installed")
    (tmp_path / "mograder.toml").write_text(
        "[security]\nuse_bubblewrap = true\n", encoding="utf-8"
    )
    sub = tmp_path / "submitted" / "A1"
    sub.mkdir(parents=True)
    (sub / "alice.py").write_text(
        "import marimo\napp = marimo.App()\n", encoding="utf-8"
    )
    r = CliRunner().invoke(cli, ["autograde", "A1"])
    assert r.exit_code != 0
    assert "sandbox does not work: not installed" in r.output
