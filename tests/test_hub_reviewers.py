"""Reviewers (e.g. TAs): see unreleased items, otherwise a student's rights."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from mograder.core.auth import make_token
from mograder.hub.app import create_hub_app

SECRET = "test-secret"


@pytest.fixture
def hub(tmp_path):
    notebooks, release = tmp_path / "hub-notebooks", tmp_path / "hub-release"
    for name in ("A1", "A2"):
        (release / name).mkdir(parents=True)
        (release / name / f"{name}.py").write_text(f"# {name}\n", encoding="utf-8")
    (notebooks / "alice" / "A1").mkdir(parents=True)
    (notebooks / "alice" / "A1" / "A1.py").write_text("# hers\n", encoding="utf-8")
    (tmp_path / "allowed_users.txt").write_text("alice\n", encoding="utf-8")
    app = create_hub_app(
        tmp_path,
        notebooks_dir=notebooks,
        release_dir=release,
        secret=SECRET,
        instructors={"prof"},
        reviewers={"gta", "prof"},
    )
    app.state.storage.write_visibility({"A2": {"hidden": True}})

    def client(user):
        return TestClient(
            app,
            raise_server_exceptions=False,
            headers={"Authorization": f"Bearer {make_token(SECRET, user)}"},
        )

    client.app = app
    return client


def _names(client):
    resp = client.get("/assignments")
    assert resp.status_code == 200, resp.text
    return sorted(a["name"] for a in resp.json())


def test_reviewer_sees_unreleased_items_without_allowlist(hub):
    assert _names(hub("gta")) == ["A1", "A2"]
    assert _names(hub("alice")) == ["A1"]
    assert hub("mallory").get("/assignments").status_code == 403


def test_reviewer_can_download_unreleased_item(hub):
    path = "/release/A2/A2.py"
    assert hub("gta").get(path).status_code == 200
    assert hub("alice").get(path).status_code == 404


@pytest.mark.parametrize(
    "method, path, kwargs",
    [
        ("get", "/visibility", {}),
        ("post", "/visibility", {"json": {"items": {"A2": {}}}}),
        ("post", "/publish/A1", {"files": {"files": ("A1.py", b"# changed\n")}}),
        ("post", "/sync-users", {"json": {"users": ["gta"]}}),
        ("post", "/warm-cache", {}),
        ("get", "/view-as?role=student", {}),
        ("get", "/edit/user/alice/A1/", {}),
        ("post", "/upload/alice/A1", {"files": {"file": ("A1.py", b"# x\n")}}),
    ],
)
def test_reviewer_has_no_instructor_rights(hub, method, path, kwargs):
    before = hub.app.state.storage.read_visibility()
    assert getattr(hub("gta"), method)(path, **kwargs).status_code == 403
    assert hub.app.state.storage.read_visibility() == before


def test_instructor_also_listed_as_reviewer_can_view_as_student(hub):
    prof = hub("prof")
    assert _names(prof) == ["A1", "A2"]
    prof.get("/view-as?role=student", follow_redirects=False)
    assert _names(prof) == ["A1"]
