"""Which assignments are open for marking, and what a marker may open.

Markers (e.g. GTAs, ``MOGRADER_MARKERS``) see an assignment in the formgrader
only once an instructor has opened it for marking, typically after
autograding. The open set is ``marking.json`` (a JSON list of assignment
names) in the course directory.

Optionally, marking is *allocated*: ``[[marking.allocation]]`` entries in
``mograder.toml`` give each marker the student groups (Moodle groups, recorded
in the gradebook) they mark on each assignment::

    [[marking.allocation]]
    assignment = "A2"          # assignment name, or its prefix before "-"
    marker = "u1234567"
    groups = ["PX914"]

With an allocation, a marker sees only assignments allocated to them, and only
submissions of students in their groups; a student with no recorded group is
seen by instructors only. Without one, every marker sees every submission of
an open assignment (the original behaviour).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path

MARKING_FILE = "marking.json"

Allocation = tuple[dict, ...]


def marking_open(course_dir: Path) -> set[str]:
    """Names of the assignments open for marking (empty if none or unreadable)."""
    try:
        data = json.loads((Path(course_dir) / MARKING_FILE).read_text(encoding="utf-8"))
        return {str(n) for n in data}
    except (OSError, ValueError, TypeError):
        return set()


def set_marking_open(course_dir: Path, name: str, is_open: bool) -> None:
    """Open or close ``name`` for marking (atomic write)."""
    names = marking_open(course_dir)
    (names.add if is_open else names.discard)(name)
    path = Path(course_dir) / MARKING_FILE
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(sorted(names)) + "\n", encoding="utf-8")
    tmp.replace(path)


def _same_assignment(entry: str, name: str) -> bool:
    """An allocation's ``assignment`` matches a name exactly or its prefix
    before the first "-" (``"A2"`` matches ``"A2-SensitivityAnalysis"``)."""
    entry, name = str(entry), str(name)
    return entry == name or entry == name.split("-", 1)[0]


def allocated_groups(
    allocation: Allocation, assignment: str, marker: str
) -> set[str] | None:
    """The groups *marker* marks on *assignment*: ``None`` when there is no
    allocation at all (everything visible), else a set (possibly empty)."""
    if not allocation:
        return None
    groups: set[str] = set()
    for entry in allocation:
        if entry.get("marker") == marker and _same_assignment(
            entry.get("assignment", ""), assignment
        ):
            groups.update(str(g) for g in entry.get("groups", []))
    return groups


def marker_assignments(
    open_names: Iterable[str], allocation: Allocation, marker: str
) -> set[str]:
    """Assignments a marker sees: open for marking and (with an allocation)
    allocated to them."""
    if not allocation:
        return set(open_names)
    return {n for n in open_names if allocated_groups(allocation, n, marker)}


def marker_may_see(
    allocation: Allocation,
    group_lookup: Mapping[str, Iterable[str]],
    assignment: str,
    student: str,
    marker: str,
) -> bool:
    """Whether *marker* may see *student*'s submission to *assignment*."""
    groups = allocated_groups(allocation, assignment, marker)
    if groups is None:
        return True
    return bool(groups & set(group_lookup.get(student, ())))


def markers_for(
    allocation: Allocation, assignment: str, student_groups: Iterable[str]
) -> list[str]:
    """Markers allocated to a student (by their groups) on *assignment*,
    for the instructor's view."""
    student_groups = set(student_groups)
    return sorted(
        {
            str(e.get("name") or e.get("marker"))
            for e in allocation
            if _same_assignment(e.get("assignment", ""), assignment)
            and student_groups & {str(g) for g in e.get("groups", [])}
        }
    )


def marker_may_edit(
    path: str | Path,
    course_dir: Path,
    autograded_dir: str,
    *,
    marker: str = "",
    allocation: Allocation = (),
    group_lookup: Mapping[str, Iterable[str]] | None = None,
    enabled: bool = True,
) -> bool:
    """A marker may open only an autograded submission of an assignment that is
    open for marking: ``<course>/<autograded_dir>/<assignment>/<student>.py``,
    and (with an allocation) of a student in one of their groups. Nothing at
    all unless *enabled* (``[defaults] marker_edit``): the editor runs the
    student's code (in a sandbox only with ``use_bubblewrap``)."""
    if not enabled:
        return False
    root = (Path(course_dir) / autograded_dir).resolve()
    try:
        rel = Path(path).resolve().relative_to(root)
    except (ValueError, OSError):
        return False
    if len(rel.parts) < 2 or rel.parts[0] not in marking_open(course_dir):
        return False
    if not allocation:
        return True
    return marker_may_see(
        allocation, group_lookup or {}, rel.parts[0], Path(rel.parts[-1]).stem, marker
    )
