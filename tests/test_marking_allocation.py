"""Marking allocation: each marker sees only the assignments and student groups
allocated to them ([[marking.allocation]] in mograder.toml)."""

from __future__ import annotations

from unittest.mock import MagicMock

from mograder.core import view_as
from mograder.core.config import load_config
from mograder.core.models import RemoteSubmission
from mograder.grader.marking import (
    allocated_groups,
    marker_assignments,
    marker_may_edit,
    marker_may_see,
    markers_for,
    set_marking_open,
)
from mograder.grading.gradebook import Gradebook
from mograder.transport.commands import do_fetch_submissions
from mograder.transport.moodle_api import MoodleAPIClient

ALLOC = (
    {"assignment": "A2", "marker": "fc", "name": "Facundo", "groups": ["PX914"]},
    {
        "assignment": "A2",
        "marker": "vv",
        "groups": ["ES98E 15 credit", "ES98E 10 credit"],
    },
    {"assignment": "A9", "marker": "vv", "groups": ["ES98E 10 credit"]},
)
GROUPS = {"alice": ["PX914"], "bob": ["ES98E 15 credit"], "carol": ["ES98E 10 credit"]}


class TestRules:
    def test_no_allocation_means_everything(self):
        assert allocated_groups((), "A2", "fc") is None
        assert marker_assignments({"A2", "A3"}, (), "fc") == {"A2", "A3"}
        assert marker_may_see((), {}, "A2", "nobody", "fc")

    def test_groups_per_marker_and_prefix_match(self):
        assert allocated_groups(ALLOC, "A2-SensitivityAnalysis", "fc") == {"PX914"}
        assert allocated_groups(ALLOC, "A2", "vv") == {
            "ES98E 15 credit",
            "ES98E 10 credit",
        }
        assert allocated_groups(ALLOC, "A3", "fc") == set()
        # "A2" must not match "A20" or "A2b" names that only share a prefix
        assert allocated_groups(ALLOC, "A20-Other", "fc") == set()

    def test_assignments_open_and_allocated(self):
        open_ = {"A2-SensitivityAnalysis", "A9-ApproximateInference", "A3-BLR"}
        assert marker_assignments(open_, ALLOC, "fc") == {"A2-SensitivityAnalysis"}
        assert marker_assignments(open_, ALLOC, "vv") == {
            "A2-SensitivityAnalysis",
            "A9-ApproximateInference",
        }
        assert marker_assignments(open_, ALLOC, "stranger") == set()

    def test_students_by_group(self):
        a = "A2-SensitivityAnalysis"
        assert marker_may_see(ALLOC, GROUPS, a, "alice", "fc")
        assert not marker_may_see(ALLOC, GROUPS, a, "bob", "fc")
        assert marker_may_see(ALLOC, GROUPS, a, "bob", "vv")
        assert marker_may_see(ALLOC, GROUPS, a, "carol", "vv")
        # a student with no recorded group is for instructors only
        assert not marker_may_see(ALLOC, GROUPS, a, "dave", "fc")
        assert not marker_may_see(ALLOC, GROUPS, a, "dave", "vv")

    def test_markers_for_instructor_view(self):
        assert markers_for(ALLOC, "A2-X", ["PX914"]) == ["Facundo"]
        assert markers_for(ALLOC, "A2-X", ["ES98E 10 credit"]) == ["vv"]
        assert markers_for(ALLOC, "A9-X", ["PX914"]) == []

    def test_may_edit_checks_student_group(self, tmp_path):
        a = "A2-SensitivityAnalysis"
        d = tmp_path / "autograded" / a
        d.mkdir(parents=True)
        for s in ("alice", "bob"):
            (d / f"{s}.py").write_text("")
        set_marking_open(tmp_path, a, True)
        kw = dict(allocation=ALLOC, group_lookup=GROUPS)
        assert marker_may_edit(
            d / "alice.py", tmp_path, "autograded", marker="fc", **kw
        )
        assert not marker_may_edit(
            d / "bob.py", tmp_path, "autograded", marker="fc", **kw
        )
        assert marker_may_edit(d / "bob.py", tmp_path, "autograded", marker="vv", **kw)
        # closed for marking: nobody
        set_marking_open(tmp_path, a, False)
        assert not marker_may_edit(
            d / "alice.py", tmp_path, "autograded", marker="fc", **kw
        )
        # without an allocation, the original rule (open → any submission)
        set_marking_open(tmp_path, a, True)
        assert marker_may_edit(d / "bob.py", tmp_path, "autograded", marker="fc")


def test_config_loads_allocation(tmp_path):
    (tmp_path / "mograder.toml").write_text(
        '[[marking.allocation]]\nassignment = "A2"\nmarker = "fc"\ngroups = ["PX914"]\n'
    )
    cfg = load_config(tmp_path)
    assert cfg.marking_allocation == (
        {"assignment": "A2", "marker": "fc", "groups": ["PX914"]},
    )
    assert load_config(tmp_path / "missing").marking_allocation == ()


def test_gradebook_groups_survive_name_updates(tmp_path):
    with Gradebook(tmp_path / "gb.db") as gb:
        gb.upsert_students({"alice": "Alice"})
        gb.set_student_groups({"alice": ["PX914"], "bob": ["ES98E 15 credit"]})
        gb.upsert_students({"alice": "Alice Smith", "bob": "Bob Jones"})
        assert gb.get_group_lookup() == {
            "alice": ["PX914"],
            "bob": ["ES98E 15 credit"],
        }
        assert gb.get_name_lookup() == {"alice": "Alice Smith", "bob": "Bob Jones"}
        gb.set_student_groups({"alice": []})
        assert "alice" not in gb.get_group_lookup()


def test_existing_gradebook_is_migrated(tmp_path):
    import sqlite3

    db = tmp_path / "gb.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE students (username TEXT PRIMARY KEY, full_name TEXT NOT NULL)"
    )
    con.execute("INSERT INTO students VALUES ('alice', 'Alice')")
    con.commit()
    con.close()
    with Gradebook(db) as gb:
        assert gb.get_group_lookup() == {}
        gb.set_student_groups({"alice": ["PX914"]})
        assert gb.get_group_lookup() == {"alice": ["PX914"]}


def test_list_participants_reports_group_names():
    client = MoodleAPIClient("https://moodle.example", "tok")
    client._call = MagicMock(
        return_value=[
            {
                "id": 1,
                "username": "alice",
                "fullname": "A",
                "groups": [{"id": 5, "name": "PX914"}],
            },
            {"id": 2, "username": "bob", "fullname": "B"},
        ]
    )
    parts = client.list_participants(10)
    assert parts[0]["groups"] == ["PX914"] and parts[1]["groups"] == []


def test_fetch_returns_submitters_groups(tmp_path):
    transport = MagicMock()
    transport.get_submissions.return_value = [
        RemoteSubmission("1", "alice", "A2.py", "http://x/a", groups=("PX914",)),
        RemoteSubmission("2", "bob", "A2.py", "http://x/b"),
    ]
    transport.download_file.side_effect = lambda url, dest: dest.write_text("") or dest
    groups = do_fetch_submissions(transport, "A2", tmp_path)
    assert groups == {"alice": ["PX914"]}


def test_view_as_a_particular_marker():
    prof = {"username": "prof", "is_instructor": True}
    seen = view_as.apply(prof, "marker:fc", {"marker"})
    assert seen["is_marker"] and not seen["is_instructor"]
    assert seen["username"] == "fc" and seen["real_username"] == "prof"
    # plain role keeps the instructor's own identity
    assert view_as.apply(prof, "marker", {"marker"})["username"] == "prof"
    # a marker cannot use the cookie to become someone else
    gta = {"username": "vv", "is_instructor": False, "is_marker": True}
    assert view_as.apply(gta, "marker:fc", {"marker"}) == gta


def test_username_template_when_moodle_hides_usernames():
    from mograder.transport.moodle_api import participant_username

    assert (
        participant_username({"username": "u1", "idnumber": "2"}, "u{idnumber_digits}")
        == "u1"
    )
    assert (
        participant_username(
            {"username": "", "idnumber": "1234567"}, "u{idnumber_digits}"
        )
        == "u1234567"
    )
    assert (
        participant_username({"idnumber": "ES1470235"}, "u{idnumber_digits}")
        == "u1470235"
    )
    assert participant_username({"idnumber": ""}, "u{idnumber_digits}") == ""
    assert participant_username({"idnumber": "1234567"}) == ""
    client = MoodleAPIClient(
        "https://moodle.example", "tok", username_template="u{idnumber_digits}"
    )
    client._call = MagicMock(
        return_value=[{"id": 1, "username": "", "idnumber": "7654321"}]
    )
    assert client.list_participants(10)[0]["username"] == "u7654321"


def test_config_loads_username_template(tmp_path):
    (tmp_path / "mograder.toml").write_text(
        '[moodle]\nusername_template = "u{idnumber_digits}"\n'
    )
    assert load_config(tmp_path).moodle_username_template == "u{idnumber_digits}"
    assert load_config(tmp_path / "missing").moodle_username_template is None
