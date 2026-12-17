"""Moodle REST Web Services API client for mograder."""

from __future__ import annotations

import os
import re
from pathlib import Path

import click
import requests

from mograder.core._token_cache import TokenCache


class MoodleAPIError(Exception):
    """Raised when a Moodle API call returns an error."""

    def __init__(self, message: str, error_code: str | None = None):
        self.error_code = error_code
        super().__init__(message)


def participant_username(p: dict, template: str | None = None) -> str:
    """A participant's username: Moodle's own, else ``template`` formatted
    with the participant's text fields plus ``idnumber_digits`` (the digits
    of ``idnumber``). At Warwick, ``"u{idnumber_digits}"`` gives the SSO
    username (idnumber 1234567 or ES1234567 -> u1234567). Empty if neither
    is available or a field the template needs is empty."""
    if p.get("username"):
        return str(p["username"])
    if not template:
        return ""
    fields = {k: str(v) for k, v in p.items() if isinstance(v, (str, int)) and v != ""}
    digits = re.sub(r"\D", "", str(p.get("idnumber") or ""))
    if digits:
        fields["idnumber_digits"] = digits
    try:
        return template.format(**fields)
    except (KeyError, IndexError, ValueError):
        return ""


class MoodleAPIClient:
    """Client for Moodle's REST Web Services API."""

    def __init__(self, url: str, token: str, username_template: str | None = None):
        self.base_url = url.rstrip("/")
        self.endpoint = f"{self.base_url}/webservice/rest/server.php"
        self.upload_endpoint = f"{self.base_url}/webservice/upload.php"
        self.token = token
        self.username_template = username_template

    def _call(self, wsfunction: str, **params) -> dict | list:
        """Make a Moodle web service API call."""
        data = {
            "wstoken": self.token,
            "moodlewsrestformat": "json",
            "wsfunction": wsfunction,
            **params,
        }
        resp = requests.post(self.endpoint, data=data, timeout=30)
        resp.raise_for_status()
        result = resp.json()
        if isinstance(result, dict) and "exception" in result:
            raise MoodleAPIError(
                result.get("message", result.get("exception", "Unknown error")),
                error_code=result.get("errorcode"),
            )
        return result

    def get_site_info(self) -> dict:
        """Get site info for the authenticated user.

        Returns dict with: userid, username, fullname, sitename.
        """
        result = self._call("core_webservice_get_site_info")
        return {
            "userid": result["userid"],
            "username": result["username"],
            "fullname": result["fullname"],
            "sitename": result["sitename"],
        }

    def get_assignments(self, course_id: int) -> list[dict]:
        """Get assignments for a course.

        Returns a flat list of assignment dicts with keys:
        id, cmid, name, duedate, intro, introattachments.
        """
        result = self._call("mod_assign_get_assignments", **{"courseids[0]": course_id})
        assignments = []
        for course in result.get("courses", []):
            for assign in course.get("assignments", []):
                assignments.append(
                    {
                        "id": assign["id"],
                        "cmid": assign.get("cmid"),
                        "name": assign["name"],
                        "duedate": assign.get("duedate", 0),
                        "intro": assign.get("intro", ""),
                        "introattachments": assign.get("introattachments", []),
                    }
                )
        return assignments

    def download_file(self, file_url: str, dest: Path) -> Path:
        """Download a file from Moodle, appending the token for auth.

        Automatically converts ``pluginfile.php`` URLs to
        ``webservice/pluginfile.php`` so token authentication works.
        """
        # Token auth requires the webservice endpoint
        if (
            "/pluginfile.php/" in file_url
            and "/webservice/pluginfile.php/" not in file_url
        ):
            file_url = file_url.replace(
                "/pluginfile.php/", "/webservice/pluginfile.php/"
            )
        sep = "&" if "?" in file_url else "?"
        authed_url = f"{file_url}{sep}token={self.token}"
        resp = requests.get(authed_url, stream=True, timeout=60)
        resp.raise_for_status()
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "wb") as f:
            for chunk in resp.iter_content(chunk_size=8192):
                f.write(chunk)
        return dest

    def upload_file(self, filepath: Path, itemid: int = 0) -> int:
        """Upload a file to the user's draft area.

        When *itemid* is 0 (default), a new draft area is created.
        Pass a non-zero *itemid* to append to an existing draft area.

        Returns the draft area itemid.
        """
        with open(filepath, "rb") as f:
            resp = requests.post(
                self.upload_endpoint,
                params={"token": self.token},
                files={"file_1": (filepath.name, f)},
                data={"itemid": itemid},
                timeout=60,
            )
        resp.raise_for_status()
        result = resp.json()
        if isinstance(result, dict) and "exception" in result:
            raise MoodleAPIError(
                result.get("message", "Upload failed"),
                error_code=result.get("errorcode"),
            )
        return result[0]["itemid"]

    def upload_files_to_draft(self, filepaths: list[Path]) -> int:
        """Upload multiple files to a single draft area.

        Returns the draft area itemid.
        """
        if not filepaths:
            raise ValueError("No files to upload")
        itemid = 0
        for fp in filepaths:
            itemid = self.upload_file(fp, itemid=itemid)
        return itemid

    def update_introattachments(self, cmid: int, draft_itemid: int) -> None:
        """Attach a draft area to an assignment's introattachments.

        Uses ``core_course_edit_module`` to update the assignment module.
        Raises ``MoodleAPIError`` if the API call fails (e.g. insufficient
        permissions).
        """
        self._call(
            "core_course_edit_module",
            action="update",
            id=cmid,
            **{"introattachments": draft_itemid},
        )

    def update_intro(self, cmid: int, intro_html: str) -> None:
        """Update the assignment description (intro) field.

        Uses ``core_course_edit_module`` to replace the intro HTML.
        """
        self._call(
            "core_course_edit_module",
            action="update",
            id=cmid,
            intro=intro_html,
            introformat=1,
        )

    def save_submission(self, assignment_id: int, item_id: int) -> None:
        """Save a file submission draft for an assignment."""
        self._call(
            "mod_assign_save_submission",
            assignmentid=assignment_id,
            **{
                "plugindata[files_filemanager]": item_id,
            },
        )

    def submit_for_grading(self, assignment_id: int) -> None:
        """Finalize a submission so it's visible to graders."""
        self._call(
            "mod_assign_submit_for_grading",
            assignmentid=assignment_id,
            acceptsubmissionstatement=1,
        )

    def get_submission_status(self, assignment_id: int) -> dict:
        """Get the current user's submission status, grade, and feedback.

        Returns dict with keys: status, graded, grade, feedback.
        """
        result = self._call("mod_assign_get_submission_status", assignid=assignment_id)
        sub_status = "new"
        if "lastattempt" in result:
            sub = result["lastattempt"].get("submission", {})
            sub_status = sub.get("status", "new")

        graded = False
        grade = None
        feedback_text = ""
        if "feedback" in result:
            fb = result["feedback"]
            grade_info = fb.get("grade")
            if grade_info is not None:
                graded = True
                grade = str(grade_info.get("grade", ""))
            for plugin in fb.get("plugins", []):
                if plugin.get("type") == "comments":
                    for field in plugin.get("editorfields", []):
                        if field.get("text"):
                            feedback_text = field["text"]
                            break
                    if not feedback_text:
                        for filearea in plugin.get("fileareas", []):
                            if filearea.get("text"):
                                feedback_text = filearea["text"]
                                break

        return {
            "status": sub_status,
            "graded": graded,
            "grade": grade,
            "feedback": feedback_text,
        }

    def get_submissions(self, assignment_id: int) -> list[dict]:
        """Get all submissions for an assignment.

        Returns list of dicts with keys: userid, status, files.
        Each file has: filename, fileurl, filesize.
        """
        result = self._call(
            "mod_assign_get_submissions", **{"assignmentids[0]": assignment_id}
        )
        submissions = []
        for assign in result.get("assignments", []):
            for sub in assign.get("submissions", []):
                files = []
                for plugin in sub.get("plugins", []):
                    if plugin.get("type") == "file":
                        for filearea in plugin.get("fileareas", []):
                            for f in filearea.get("files", []):
                                files.append(
                                    {
                                        "filename": f["filename"],
                                        "fileurl": f["fileurl"],
                                        "filesize": f.get("filesize", 0),
                                        "timemodified": f.get("timemodified", 0),
                                    }
                                )
                submissions.append(
                    {
                        "userid": sub["userid"],
                        "status": sub.get("status", ""),
                        "files": files,
                    }
                )
        return submissions

    def list_participants(self, assignment_id: int) -> list[dict]:
        """List participants for an assignment.

        Returns list of {id, username, fullname, groups}; ``groups`` holds the
        names of the participant's Moodle groups (empty if none). Sites that
        hide usernames from the web service ("Show user identity") return
        none; ``username_template`` then builds one from the fields that are
        returned (see :func:`participant_username`).
        """
        result = self._call(
            "mod_assign_list_participants",
            assignid=assignment_id,
            groupid=0,
            filter="",
        )
        return [
            {
                "id": p["id"],
                "username": participant_username(p, self.username_template),
                "fullname": p.get("fullname", ""),
                "groups": [
                    g.get("name", "") for g in p.get("groups") or [] if g.get("name")
                ],
            }
            for p in result
        ]

    def save_grades(
        self,
        assignment_id: int,
        grades: list[dict],
        workflow_state: str = "",
    ) -> None:
        """Save grades for multiple students.

        Each grade dict should have: userid, grade, feedback (text).
        Uses the singular save_grade API for broader token compatibility.
        """
        for g in grades:
            params: dict = {
                "assignmentid": assignment_id,
                "userid": g["userid"],
                "grade": g["grade"],
                "attemptnumber": g.get("attemptnumber", -1),
                "addattempt": 0,
                "workflowstate": workflow_state,
                "applytoall": 0,
                "plugindata[assignfeedbackcomments_editor][text]": g.get(
                    "feedback", ""
                ),
                "plugindata[assignfeedbackcomments_editor][format]": 1,
            }
            feedback_file = g.get("feedback_file")
            if feedback_file:
                draft_itemid = self.upload_file(Path(feedback_file))
                params["plugindata[files_filemanager]"] = draft_itemid
            self._call("mod_assign_save_grade", **params)


def resolve_credentials(
    cli_url: str | None,
    cli_token: str | None,
    config,
) -> tuple[str, str]:
    """Resolve Moodle URL and token from CLI flags, env vars, or config.

    Priority: CLI flag > environment variable > config file.
    """
    url = (
        cli_url
        or os.environ.get("MOGRADER_MOODLE_URL")
        or getattr(config, "moodle_url", None)
    )
    token = cli_token or os.environ.get("MOGRADER_MOODLE_TOKEN")

    if not url:
        raise click.UsageError(
            "Moodle URL not set. Provide --url, set MOGRADER_MOODLE_URL, "
            "or add url to [moodle] in mograder.toml"
        )
    if not token:
        cached = load_cached_token(url)
        if cached:
            token = cached["token"]
    if not token:
        raise click.UsageError(
            "Moodle token not set. Provide --token, set MOGRADER_MOODLE_TOKEN, "
            "or run 'mograder moodle login'"
        )

    if url.startswith("http://"):
        click.echo("WARNING: using HTTP — consider HTTPS for security", err=True)

    return url, token


def find_assignment(
    client: MoodleAPIClient,
    course_id: int,
    name: str,
) -> dict:
    """Find an assignment by name within a course.

    Tries exact match first, then case-insensitive substring.
    Raises click.UsageError if no match or ambiguous.
    """
    assignments = client.get_assignments(course_id)
    if not assignments:
        raise click.UsageError(f"No assignments found for course {course_id}")

    # Try exact match
    exact = [a for a in assignments if a["name"] == name]
    if len(exact) == 1:
        return exact[0]

    # Try numeric ID
    try:
        aid = int(name)
        by_id = [a for a in assignments if a["id"] == aid]
        if len(by_id) == 1:
            return by_id[0]
    except ValueError:
        pass

    # Try case-insensitive substring
    lower = name.lower()
    matches = [a for a in assignments if lower in a["name"].lower()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = "\n  ".join(a["name"] for a in matches)
        raise click.UsageError(
            f"Ambiguous assignment name '{name}'. Matches:\n  {names}"
        )

    names = "\n  ".join(a["name"] for a in assignments)
    raise click.UsageError(f"No assignment matching '{name}'. Available:\n  {names}")


def sync_assignments(
    client: MoodleAPIClient,
    course_id: int,
    *,
    include_pattern: str | None = None,
) -> list[dict]:
    """Fetch visible assignments from Moodle and return config-ready dicts.

    Each dict has keys: name, id, cmid, duedate, files.
    File URLs use ``pluginfile.php`` (browser-accessible); callers using
    token auth should go through ``MoodleAPIClient.download_file`` which
    converts automatically.
    """
    import re

    assignments = client.get_assignments(course_id)

    # Fetch visibility from course contents (cmid → visible)
    course_contents = client._call("core_course_get_contents", courseid=course_id)
    visible_cmids = set()
    for section in course_contents:
        for mod in section.get("modules", []):
            if mod.get("modname") == "assign" and mod.get("visible"):
                visible_cmids.add(mod["id"])

    include_re = re.compile(include_pattern) if include_pattern else None

    result = []
    for a in assignments:
        if a["cmid"] not in visible_cmids:
            continue
        if include_re and not include_re.search(a["name"]):
            continue
        # Convert webservice/pluginfile.php URLs to pluginfile.php (browser-accessible)
        files = []
        for att in a.get("introattachments", []):
            file_url = att["fileurl"].replace(
                "/webservice/pluginfile.php/", "/pluginfile.php/"
            )
            files.append({"name": att["filename"], "url": file_url})
        result.append(
            {
                "name": a["name"],
                "id": a["id"],
                "cmid": a["cmid"],
                "duedate": a["duedate"],
                "files": files,
            }
        )
    return result


# ---------------------------------------------------------------------------
# Token authentication and caching
# ---------------------------------------------------------------------------

TOKEN_CACHE = Path.home() / ".config" / "mograder" / "token.json"


def _moodle_cache() -> TokenCache:
    return TokenCache(TOKEN_CACHE)


def request_token(
    url: str,
    username: str,
    password: str,
    service: str = "moodle_mobile_app",
) -> str:
    """Exchange username/password for a web service token via /login/token.php.

    Returns the token string.  Raises ``MoodleAPIError`` on failure.
    """
    resp = requests.post(
        f"{url.rstrip('/')}/login/token.php",
        data={"username": username, "password": password, "service": service},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    if "token" not in data:
        raise MoodleAPIError(
            data.get("error", "Login failed"),
            error_code=data.get("errorcode"),
        )
    return data["token"]


def build_sso_login_url(
    url: str,
    passport: str,
    service: str = "moodle_mobile_app",
) -> str:
    """Build the SSO launch URL for browser-based token acquisition.

    The user visits this URL, logs in via SSO, and is redirected to
    ``moodlemobile://token=<base64_encoded_data>``.
    """
    base = url.rstrip("/")
    return f"{base}/admin/tool/mobile/launch.php?service={service}&passport={passport}"


def extract_token_from_sso_url(url_string: str) -> str:
    """Extract the web service token from a ``moodlemobile://token=...`` redirect URL.

    The token payload is base64-encoded as ``siteid:::token`` or
    ``siteid:::token:::privatetoken``.  Returns the token (second field).

    Raises ``MoodleAPIError`` if the URL cannot be parsed.
    """
    import base64
    from urllib.parse import urlparse, parse_qs

    parsed = urlparse(url_string)
    # Try scheme-based: moodlemobile://token=ENCODED
    encoded = None
    if parsed.scheme == "moodlemobile":
        # The path is "token=..." (no host)
        path_part = parsed.netloc + parsed.path
        if path_part.startswith("token="):
            encoded = path_part[len("token=") :]
        else:
            # Try query string
            qs = parse_qs(parsed.query)
            if "token" in qs:
                encoded = qs["token"][0]

    if not encoded:
        # Try as raw base64 string (user may have pasted just the token part)
        encoded = url_string.strip()

    # Pad base64 if needed
    padding = 4 - len(encoded) % 4
    if padding < 4:
        encoded += "=" * padding

    try:
        decoded = base64.b64decode(encoded).decode("utf-8")
    except Exception:
        raise MoodleAPIError("Could not decode SSO token — check the pasted URL")

    parts = decoded.split(":::")
    if len(parts) < 2:
        raise MoodleAPIError(
            f"Unexpected token format (got {len(parts)} part(s), expected 2+)"
        )
    return parts[1]


def load_cached_token(url: str) -> dict | None:
    """Load a cached token for *url*."""
    return _moodle_cache().load(match_key="url", match_value=url)


def save_cached_token(url: str, token: str, fullname: str) -> None:
    """Persist a token to ``~/.config/mograder/token.json``."""
    _moodle_cache().save({"url": url, "token": token, "fullname": fullname})


def clear_cached_token() -> None:
    """Remove the cached token file."""
    _moodle_cache().clear()
