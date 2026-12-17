"""Hub FastAPI application — multi-user marimo server."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

from mograder.hub import safe_files
from mograder.hub.auth import (
    ALLOWED_USERS_FILE,
    RemoteUserMiddleware,
    set_internal_secret,
)
from mograder.hub.proxy import create_proxy_router
from mograder.core import view_as
from mograder.core.view_as import as_of_timestamp
from mograder.hub.spawner import HubBusy, SessionManager
from mograder.hub.sandbox import clean_env
from mograder.hub.storage import StorageManager
from mograder.grading.runner import run_notebook
from mograder.grading.safety import check_safety

log = logging.getLogger("mograder.hub")


def create_hub_app(
    course_dir: Path,
    *,
    dev: bool = False,
    notebooks_dir: Path | None = None,
    release_dir: Path | None = None,
    secret: str | None = None,
    port: int = 8080,
    session_ttl: int = 3600,
    trusted_header: str = "X-Remote-User",
    trusted_proxies: set[str] | None = None,
    use_bubblewrap: bool | None = None,
    uv_cache_dir: str = "",
    session_threads: int = 0,
    min_free_mb: int = 0,
    session_mb: int = 0,
    instructors: set[str] | None = None,
    reviewers: set[str] | None = None,
) -> FastAPI:
    """Create the hub FastAPI application."""
    from mograder.core.config import load_config

    config = load_config(course_dir)

    # Resolve directories
    nb_dir = Path(notebooks_dir or course_dir / config.hub_notebooks_dir)
    rel_dir = Path(release_dir or course_dir / config.hub_release_dir)
    nb_dir.mkdir(parents=True, exist_ok=True)
    rel_dir.mkdir(parents=True, exist_ok=True)

    # Resolve secret
    if secret is None:
        secret = os.environ.get("MOGRADER_HUB_SECRET", "")
    if not secret and dev:
        import secrets as _secrets

        secret = _secrets.token_hex(32)
        log.warning("Dev mode: using ephemeral secret")
    if not secret:
        raise ValueError(
            "MOGRADER_HUB_SECRET must be set (or use --dev for ephemeral secret)"
        )

    if use_bubblewrap is None:
        use_bubblewrap = config.use_bubblewrap
    if not use_bubblewrap and not dev:
        log.warning(
            "Notebooks run without a sandbox: student code can read and change the "
            "hub's files. Set [security] use_bubblewrap = true (see the docs)."
        )
    set_internal_secret(secret)

    storage = StorageManager(notebooks_dir=nb_dir, release_dir=rel_dir)
    session_mgr = SessionManager(
        notebooks_dir=nb_dir,
        session_ttl=session_ttl,
        use_bubblewrap=use_bubblewrap,
        uv_cache_dir=uv_cache_dir,
        release_dir=rel_dir,
        session_threads=session_threads,
        min_free_mb=min_free_mb,
        session_mb=session_mb,
        course_dir=Path(course_dir),
    )

    @asynccontextmanager
    async def lifespan(app):
        culler = asyncio.create_task(session_mgr.start_culler())
        sampler = asyncio.create_task(session_mgr.start_sampler())
        yield
        culler.cancel()
        sampler.cancel()
        await session_mgr.shutdown_all()

    app = FastAPI(lifespan=lifespan)

    # Expose managers on app.state for testing
    app.state.session_mgr = session_mgr
    app.state.storage = storage

    # Auth middleware. Localhost is not trusted as such: notebooks run here too
    app.add_middleware(
        RemoteUserMiddleware,
        secret=secret,
        trusted_proxies=trusted_proxies,
        trusted_header=trusted_header,
        dev=dev,
        allowed_users_file=course_dir / ALLOWED_USERS_FILE,
        instructors=instructors,
        reviewers=reviewers,
    )

    # Include proxy router
    proxy_router = create_proxy_router(session_mgr)
    app.include_router(proxy_router)

    # -- Helper to check user owns the resource --

    def _check_owner(request: Request, username: str) -> str:
        """Verify current user matches username or is instructor."""
        user = request.scope.get("user", {})
        current = user.get("username", "")
        if not current:
            raise HTTPException(status_code=403, detail="Authentication required")
        if user.get("is_instructor") or current == username:
            return current
        raise HTTPException(
            status_code=403, detail="Cannot access another user's resources"
        )

    def _check_not_demo(request: Request, name: str) -> None:
        """Demos are run-only with code hidden: no copies or source downloads
        for students (instructors may)."""
        if storage.item_type(name) == "demo" and not request.scope.get("user", {}).get(
            "is_instructor"
        ):
            raise HTTPException(status_code=400, detail="Demos can only be run")

    # -- View as student (instructors testing visibility) --

    @app.get("/view-as")
    async def view_as_switch(request: Request, role: str = "", as_of: str = ""):
        """Switch to the student view (``?role=student``, optionally
        ``&as_of=2027-01-18T09:00`` to see the schedule at that moment), or
        back (``?role=``). Real instructors only; see mograder.core.view_as."""
        if not request.scope.get("user", {}).get("real_is_instructor"):
            raise HTTPException(status_code=403, detail="Instructors only")
        role = "student" if role == "student" else ""
        stamp = None
        if role and as_of:
            from datetime import datetime
            from zoneinfo import ZoneInfo

            try:
                dt = datetime.fromisoformat(as_of)
            except ValueError:
                raise HTTPException(status_code=400, detail="as_of: ISO date/time")
            if dt.tzinfo is None:  # a local date/time (UK term dates)
                dt = dt.replace(tzinfo=ZoneInfo("Europe/London"))
            stamp = dt.isoformat()
        resp = RedirectResponse("./", status_code=303)
        resp.headers["set-cookie"] = view_as.cookie_header(role, stamp).decode()
        resp.headers["cache-control"] = "no-store"
        return resp

    # -- Visibility (scheduled release) --

    def _check_visible(request: Request, name: str) -> None:
        """404 for students if *name* is hidden or not yet open (instructors
        and reviewers pass)."""
        user = request.scope.get("user", {})
        if user.get("is_instructor") or user.get("is_reviewer"):
            return
        visible, opens = storage.visibility(name, now=as_of_timestamp(user))
        if not visible:
            if opens:
                from datetime import datetime

                when = datetime.fromisoformat(opens).strftime("%a %d %b %Y, %H:%M")
                detail = f"Not available until {when}"
            else:
                detail = "Not available"
            raise HTTPException(status_code=404, detail=detail)

    def _require_instructor(request: Request) -> None:
        if not request.scope.get("user", {}).get("is_instructor"):
            raise HTTPException(status_code=403, detail="Instructor access required")

    @app.get("/visibility")
    async def get_visibility(request: Request):
        _require_instructor(request)
        return storage.read_visibility()

    @app.post("/visibility")
    async def set_visibility(request: Request):
        """Set visibility for items (instructor only).

        Body: ``{"items": {name: {"visible_from": iso} | {"hidden": true} | {}},
        "replace": false}``. An empty entry makes the item visible; with
        ``replace`` the given items replace all existing entries.
        """
        from datetime import datetime

        _require_instructor(request)
        body = await request.json()
        items = body.get("items", {})
        data = {} if body.get("replace") else storage.read_visibility()
        for name, entry in items.items():
            if name == "user" or "/" in name or name.startswith("."):
                raise HTTPException(status_code=400, detail=f"Invalid name: {name}")
            entry = entry or {}
            if entry.get("hidden"):
                data[name] = {"hidden": True}
            elif entry.get("visible_from"):
                try:
                    opens = datetime.fromisoformat(entry["visible_from"])
                except ValueError:
                    raise HTTPException(
                        status_code=400, detail=f"Bad datetime for {name}"
                    )
                if opens.tzinfo is None:
                    raise HTTPException(
                        status_code=400,
                        detail=f"visible_from for {name} needs a UTC offset",
                    )
                data[name] = {"visible_from": opens.isoformat()}
            else:
                data.pop(name, None)
        storage.write_visibility(data)
        return data

    # -- Upload --

    @app.post("/upload/{username}/{assignment}")
    async def upload(
        request: Request, username: str, assignment: str, file: UploadFile
    ):
        _check_owner(request, username)
        content = (await file.read()).decode("utf-8", errors="replace")

        # Safety check
        result = check_safety(content)
        if not result.safe:
            details = "; ".join(f.description for f in result.findings)
            raise HTTPException(status_code=400, detail=f"Unsafe code: {details}")

        # Archive existing
        nb = storage.assignment_path(username, assignment)
        if nb.exists():
            ts = time.strftime("%Y%m%dT%H%M%S")
            archive = nb.with_suffix(f".bak.{ts}.py")
            os.replace(nb, archive)

        # Write new file
        storage.ensure_dir(username, assignment)
        safe_files.write_text(nb, content)
        storage.mark_uploaded(username, assignment)

        # Kill running session if any
        if (username, assignment) in session_mgr.sessions:
            await session_mgr.terminate(username, assignment)

        return {"status": "ok", "path": str(nb)}

    # -- Export --

    @app.get("/export/{username}/{assignment}")
    async def export(request: Request, username: str, assignment: str):
        _check_owner(request, username)
        nb = storage.assignment_path(username, assignment)
        try:
            content = safe_files.read_bytes(nb)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Notebook not found")
        storage.mark_exported(username, assignment)
        return Response(
            content,
            media_type="text/x-python",
            headers={"content-disposition": f'attachment; filename="{assignment}.py"'},
        )

    # -- Validate --

    def _run_validation(username: str, assignment: str):
        """Run a copy of the user's notebook, isolated as its edit session is.

        Returns the result and the HTML report (None if there is none).
        """
        with tempfile.TemporaryDirectory(prefix="mograder_validate_") as tmp:
            work, out = Path(tmp) / "work", Path(tmp) / "out"
            work.mkdir()
            out.mkdir()
            nb = storage.snapshot(username, assignment, work)
            result = run_notebook(
                nb,
                timeout=120,
                html_dir=out,
                sandbox_dir=session_mgr._get_sandbox_dir(assignment),
                rlimit_as=0,
                rlimit_nproc=0,
                env=clean_env(),
                wrap=lambda cmd, cwd, outputs: session_mgr.sandboxed(
                    cmd, cwd, assignment, writable=outputs
                ),
            )
            html = result.html_path
            return result, html.read_bytes() if html else None

    @app.post("/validate/{username}/{assignment}")
    async def validate(request: Request, username: str, assignment: str):
        _check_owner(request, username)
        nb = storage.assignment_path(username, assignment)
        if not nb.exists():
            raise HTTPException(status_code=404, detail="Notebook not found")

        # Integrity check
        integrity_level = "hash"
        warnings = []
        try:
            from mograder.grading.integrity import validate_cell_hashes

            text = safe_files.read_text(nb)
            hash_warnings = validate_cell_hashes(text)
            warnings = [str(w) for w in hash_warnings]

            # Source reinjection if release available.  Scoped to check/marks
            # cells only so students' written-response cells are not clobbered.
            release = storage.release_path(assignment)
            if release:
                from mograder.grading.integrity import check_integrity

                release_text = release.read_text(encoding="utf-8")
                result = check_integrity(release_text, text)
                if result.fixed_source != text:
                    safe_files.write_text(nb, result.fixed_source)
                integrity_level = "source"
        except Exception as e:
            warnings.append(f"Integrity check error: {e}")

        # Run notebook
        try:
            nb_result, report = await asyncio.to_thread(
                _run_validation, username, assignment
            )
            if report is not None:
                safe_files.write_bytes(nb.with_suffix(".html"), report)
            checks = [
                {
                    "label": c.label,
                    "status": c.status,
                    "details": c.details,
                }
                for c in nb_result.checks
            ]
            html_available = report is not None
            return {
                "checks": checks,
                "cell_errors": nb_result.cell_errors,
                "export_ok": nb_result.export_ok,
                "export_error": nb_result.export_error,
                "html_available": html_available,
                "integrity_level": integrity_level,
                "integrity_warnings": warnings,
            }
        except Exception as e:
            return JSONResponse(
                status_code=500,
                content={"detail": f"Validation failed: {e}"},
            )

    # -- Submit (copy hub notebook into course submitted/ dir) --

    @app.post("/submit/{username}/{assignment}")
    async def submit(request: Request, username: str, assignment: str):
        _check_owner(request, username)
        nb = storage.assignment_path(username, assignment)
        try:
            text = safe_files.read_text(nb)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Notebook not found")

        # Reinject tampered check/marks cells for the permanent submission
        # (leaves the student's hub-notebooks copy untouched).
        tampered_checks: list[str] = []
        tampered_marks = False
        submit_text = text
        release = storage.release_path(assignment)
        if release is not None:
            from mograder.grading.integrity import check_integrity

            result = check_integrity(release.read_text(encoding="utf-8"), text)
            tampered_checks = result.tampered_checks
            tampered_marks = result.tampered_marks
            submit_text = result.fixed_source

        # The submit cell uses ``mo.ui.run_button`` which hangs
        # ``marimo export`` in headless mode.  Strip it from the grader
        # snapshot so autograde can run without waiting for a click.
        from mograder.grading.cells import strip_submit_cells

        submit_text = strip_submit_cells(submit_text)

        from mograder.transport.https_server import _write_submission

        target_dir = course_dir / config.submitted_dir / assignment
        try:
            timestamped = _write_submission(
                target_dir, username, submit_text.encode("utf-8")
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        storage.mark_submitted(username, assignment)

        return {
            "status": "ok",
            "submitted_path": str(timestamped),
            "tampered_checks": tampered_checks,
            "tampered_marks": tampered_marks,
        }

    # -- Validation report (HTML preview) --

    @app.get("/validate-report/{username}/{assignment}")
    async def validate_report(request: Request, username: str, assignment: str):
        _check_owner(request, username)
        html = storage.assignment_path(username, assignment).with_suffix(".html")
        try:
            return Response(safe_files.read_bytes(html), media_type="text/html")
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="No validation report")

    # -- Reset --

    @app.post("/reset/{username}/{assignment}")
    async def reset(request: Request, username: str, assignment: str):
        _check_owner(request, username)

        # Kill running session if any
        if (username, assignment) in session_mgr.sessions:
            await session_mgr.terminate(username, assignment)

        _check_visible(request, assignment)
        archive = storage.reset_to_release(username, assignment)
        status = storage.assignment_status(username, assignment)
        return {
            "status": "ok",
            "file_status": status,
            "archive": archive.name if archive else None,
        }

    # -- Status --

    @app.get("/status/{username}/{assignment}")
    async def status(request: Request, username: str, assignment: str):
        _check_owner(request, username)
        file_status = storage.assignment_status(username, assignment)
        session_active = (username, assignment) in session_mgr.sessions
        has_release = storage.has_release(assignment)
        return {
            "file_status": file_status,
            "session_active": session_active,
            "has_release": has_release,
        }

    # -- Start edit session --

    @app.post("/start-edit/{username}/{assignment}")
    async def start_edit(request: Request, username: str, assignment: str):
        _check_owner(request, username)
        nb = storage.assignment_path(username, assignment)
        if not nb.exists():
            raise HTTPException(status_code=404, detail="Notebook not found")
        storage.copy_support_files(username, assignment)
        try:
            session = await session_mgr.get_or_spawn(username, assignment)
            return {
                "status": "ok",
                "url": f"edit/user/{username}/{assignment}/",
                "port": session.port,
            }
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Notebook not found")
        except TimeoutError as e:
            raise HTTPException(status_code=504, detail=str(e))
        except HubBusy as e:
            raise HTTPException(status_code=503, detail=str(e))

    # -- Deep link: auto-download + start-edit --

    @app.post("/start-edit-deep/{assignment}")
    async def start_edit_deep(request: Request, assignment: str):
        """Auto-download release (if needed) and start an edit session.

        Used by deep links from lectures and Moodle.  If the student
        already has a copy, it is preserved (not overwritten).
        """
        user = request.scope.get("user", {})
        username = user.get("username", "")
        if not username:
            raise HTTPException(status_code=403, detail="Authentication required")

        if not storage.has_release(assignment):
            raise HTTPException(status_code=404, detail="Assignment not found")
        _check_not_demo(request, assignment)

        # Auto-download if student doesn't have a copy yet (a student who
        # already has a copy keeps access even if the item is hidden again)
        nb = storage.assignment_path(username, assignment)
        if not nb.exists():
            _check_visible(request, assignment)
            storage.fetch_release(username, assignment)
        storage.copy_support_files(username, assignment)

        try:
            session = await session_mgr.get_or_spawn(username, assignment)
            return {
                "status": "ok",
                "url": f"edit/user/{username}/{assignment}/",
                "port": session.port,
            }
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Notebook not found")
        except TimeoutError as e:
            raise HTTPException(status_code=504, detail=str(e))
        except HubBusy as e:
            raise HTTPException(status_code=503, detail=str(e))

    # -- Stop edit session --

    @app.post("/stop-edit/{username}/{assignment}")
    async def stop_edit(request: Request, username: str, assignment: str):
        _check_owner(request, username)
        mode = "run" if request.query_params.get("mode") == "run" else "edit"
        killed = await session_mgr.terminate(username, assignment, mode)
        return {"status": "ok", "terminated": killed}

    # -- List active sessions for current user --

    @app.get("/sessions")
    async def list_sessions(request: Request):
        user = request.scope.get("user", {})
        username = user.get("username", "")
        if not username:
            raise HTTPException(status_code=403, detail="Authentication required")
        result = []
        for mode, sessions in (
            ("edit", session_mgr.sessions),
            ("run", session_mgr.run_sessions),
        ):
            for (u, a), s in list(sessions.items()):
                if u != username and not user.get("is_instructor"):
                    continue
                alive = s.process is not None and s.process.returncode is None
                if not alive:
                    continue
                kind = storage.item_type(a)
                result.append(
                    {
                        "username": u,
                        "assignment": a,
                        "port": s.port,
                        "url": f"{mode}/user/{u}/{a}/",
                        "type": kind if kind in ("lecture", "demo") else "assignment",
                        "mode": mode,
                        "last_seen": s.last_seen,
                    }
                )
        return result

    # -- List assignments --

    @app.get("/assignments")
    async def list_assignments(request: Request):
        user = request.scope.get("user", {})
        if not user.get("username"):
            raise HTTPException(status_code=403, detail="Authentication required")
        username = user["username"]
        sees_all = user.get("is_instructor") or user.get("is_reviewer")

        def _vis(name, started=False):
            """Visibility fields for the listing, or None to leave the item out."""
            visible, opens = storage.visibility(name, now=as_of_timestamp(user))
            if not visible and not sees_all and not started:
                return None
            return {"visible": visible, "visible_from": opens}

        result = []
        # Assignments
        for name in storage.list_assignments():
            status = storage.assignment_status(username, name)
            vis = _vis(name, started=storage.assignment_path(username, name).exists())
            if vis is None:
                continue
            has_release = storage.has_release(name)
            session_active = (username, name) in session_mgr.sessions or (
                username,
                name,
            ) in session_mgr.run_sessions
            result.append(
                {
                    "name": name,
                    "type": "assignment",
                    "file_status": status,
                    "has_release": has_release,
                    "session_active": session_active,
                    "updated": storage.release_updated(username, name),
                    **vis,
                }
            )
        # Lectures
        for name in storage.list_lectures():
            vis = _vis(name)
            if vis is None:
                continue
            session_active = (username, name) in session_mgr.sessions or (
                username,
                name,
            ) in session_mgr.run_sessions
            result.append(
                {
                    "name": name,
                    "type": "lecture",
                    "file_status": "n/a",
                    "has_copy": storage.assignment_path(username, name).exists(),
                    "updated": storage.release_updated(username, name),
                    "has_release": True,
                    "session_active": session_active,
                    **vis,
                }
            )
        return result

    # -- Start lecture run session --

    @app.post("/start-run/{lecture}")
    async def start_run(request: Request, lecture: str):
        """Start a per-user ``marimo run`` session for a lecture."""
        user = request.scope.get("user", {})
        username = user.get("username", "")
        if not username:
            raise HTTPException(status_code=403, detail="Authentication required")

        kind = storage.item_type(lecture)
        if kind not in ("lecture", "demo"):
            raise HTTPException(status_code=400, detail="Not a lecture")
        _check_visible(request, lecture)

        try:
            # demos run with their code hidden; lectures show it
            session = await session_mgr.get_or_spawn_run(
                username, lecture, include_code=kind != "demo"
            )
            return {
                "status": "ok",
                "url": f"run/user/{username}/{lecture}/",
                "port": session.port,
            }
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="Lecture not found")
        except TimeoutError as e:
            raise HTTPException(status_code=504, detail=str(e))
        except HubBusy as e:
            raise HTTPException(status_code=503, detail=str(e))

    # -- Mark exported --

    @app.post("/mark-exported/{username}/{assignment}")
    async def mark_exported(request: Request, username: str, assignment: str):
        _check_owner(request, username)
        storage.mark_exported(username, assignment)
        return {"status": "ok"}

    # -- Server-side copy of release into user's notebook store --

    @app.post("/download-release/{username}/{assignment}")
    async def download_release(request: Request, username: str, assignment: str):
        _check_owner(request, username)
        _check_visible(request, assignment)
        _check_not_demo(request, assignment)
        release = storage.release_path(assignment)
        if release is None:
            raise HTTPException(status_code=404, detail="Assignment not found")
        nb = storage.assignment_path(username, assignment)
        if (username, assignment) in session_mgr.sessions:
            await session_mgr.terminate(username, assignment)
        # An existing copy is archived, never overwritten
        archive = storage.fetch_release(username, assignment)
        return {
            "status": "ok",
            "path": str(nb),
            "archive": archive.name if archive else None,
        }

    # -- Release download --

    @app.get("/release/{assignment}/{filename:path}")
    async def release_download(request: Request, assignment: str, filename: str):
        # Any authenticated user can download releases
        user = request.scope.get("user", {})
        if not user.get("username"):
            raise HTTPException(status_code=403, detail="Authentication required")

        if ".." in filename:
            raise HTTPException(status_code=400, detail="Invalid filename")
        _check_visible(request, assignment)
        _check_not_demo(request, assignment)

        if not rel_dir.is_dir():
            raise HTTPException(status_code=404, detail="No releases available")

        file_path = rel_dir / assignment / filename
        # Safety: verify resolved path stays under release_dir
        try:
            resolved = file_path.resolve()
            if not str(resolved).startswith(str(rel_dir.resolve())):
                raise HTTPException(status_code=400, detail="Path traversal")
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid path")

        if not file_path.is_file():
            raise HTTPException(status_code=404, detail="File not found")

        return FileResponse(file_path)

    # -- Publish (instructor only) --

    @app.post("/publish/{assignment}")
    async def publish(request: Request, assignment: str, files: list[UploadFile] = []):
        user = request.scope.get("user", {})
        if not user.get("is_instructor"):
            raise HTTPException(status_code=403, detail="Instructor access required")

        if assignment == "user":
            raise HTTPException(
                status_code=400,
                detail="'user' is reserved and cannot be used as a name",
            )

        # Read item type from query params (default: "assignment")
        item_type = request.query_params.get("type", "assignment")
        if item_type not in ("assignment", "lecture", "demo"):
            raise HTTPException(status_code=400, detail=f"Unknown type {item_type!r}")

        assignment_dir = rel_dir / assignment
        assignment_dir.mkdir(parents=True, exist_ok=True)

        uploads = []
        base = assignment_dir.resolve()
        for f in files:
            if not f.filename:
                continue
            target = (assignment_dir / f.filename).resolve()
            if base not in target.parents:
                raise HTTPException(status_code=400, detail="Invalid filename")
            uploads.append((target, await f.read()))

        # Replace the release: files left over from an earlier publish (e.g. a
        # stale preview, or a data file since removed) would otherwise stay
        # downloadable. Dotfiles and directories (e.g. a prebuilt .venv) stay.
        if uploads:
            for old in assignment_dir.iterdir():
                if old.is_file() and not old.name.startswith("."):
                    old.unlink()
        for target, content in uploads:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)

        # Build manifest from directory (excluding files.json and dotfiles)
        all_files = sorted(
            p.name
            for p in assignment_dir.iterdir()
            if p.is_file() and not p.name.startswith(".") and p.name != "files.json"
        )
        manifest = {"files": all_files, "type": item_type}
        (assignment_dir / "files.json").write_text(
            json.dumps(manifest, indent=2), encoding="utf-8"
        )

        # Auto-warm cache for the published notebook
        nb = assignment_dir / f"{assignment}.py"
        if nb.exists():
            from mograder.hub.spawner import warm_notebook_cache

            try:
                await asyncio.to_thread(warm_notebook_cache, nb)
            except Exception as e:
                log.warning("warm-cache failed for %s: %s", assignment, e)

        return {"status": "ok", "files": all_files, "type": item_type}

    # -- Warm cache --

    @app.post("/warm-cache")
    async def warm_cache(request: Request):
        user = request.scope.get("user", {})
        if not user.get("is_instructor"):
            raise HTTPException(status_code=403, detail="Instructor access required")

        from mograder.hub.spawner import warm_notebook_cache

        notebooks = []
        if rel_dir.is_dir():
            for d in sorted(rel_dir.iterdir()):
                if d.is_dir():
                    nb = d / f"{d.name}.py"
                    if nb.is_file():
                        notebooks.append(nb)

        warmed = []
        for nb in notebooks:
            try:
                await asyncio.to_thread(warm_notebook_cache, nb)
                warmed.append(nb.stem)
            except Exception as e:
                log.warning("warm-cache failed for %s: %s", nb.stem, e)

        return {"status": "ok", "warmed": warmed}

    # -- Sync allowed users --

    @app.post("/sync-users")
    async def sync_users(request: Request):
        user = request.scope.get("user", {})
        if not user.get("is_instructor"):
            raise HTTPException(status_code=403, detail="Instructor access required")

        body = await request.json()
        users = body.get("users", [])
        if not isinstance(users, list):
            raise HTTPException(status_code=400, detail="'users' must be a list")

        # Write allowed_users.txt
        allowed_path = course_dir / ALLOWED_USERS_FILE
        lines = sorted(set(u.strip() for u in users if u.strip()))
        allowed_path.write_text(
            "# Allowed users — managed by mograder sync-users\n"
            + "\n".join(lines)
            + "\n",
            encoding="utf-8",
        )
        log.info("sync-users: wrote %d users to %s", len(lines), allowed_path)
        return {"status": "ok", "count": len(lines)}

    # -- Intercept /api/status for marimo dashboard --
    # marimo's /api/status requires "edit" permission but run-mode only
    # grants "read", causing a 401 that breaks the JS client.  Return a
    # minimal status response so the dashboard loads.

    @app.get("/api/status")
    async def marimo_status(request: Request):
        return {"status": "ok", "mode": "run", "sessions": 0}

    # -- Mount workshop routes for workshop assignments --
    # Workshop assignments are identified by having a keys_all.json file
    if rel_dir.is_dir():
        from mograder.transport.workshop import generate_dashboard_html
        from mograder.transport.workshop_server import (
            create_workshop_starlette_routes,
        )

        for _ws_dir in sorted(rel_dir.iterdir()):
            _keys_all_path = _ws_dir / "keys_all.json"
            if _ws_dir.is_dir() and _keys_all_path.is_file():
                _keys_all = json.loads(_keys_all_path.read_text(encoding="utf-8"))
                _keys_path = _ws_dir / "keys.json"
                if not _keys_path.exists():
                    _keys_path.write_text("{}", encoding="utf-8")
                # Generate dashboard HTML for instructor control
                (_ws_dir / "dashboard.html").write_text(
                    generate_dashboard_html(list(_keys_all.keys())), encoding="utf-8"
                )
                _ws_app = create_workshop_starlette_routes(
                    export_dir=_ws_dir,
                    keys_path=_keys_path,
                    keys_all=_keys_all,
                    secret=secret,
                )
                app.mount(f"/workshop/{_ws_dir.name}", _ws_app)
                log.info("Mounted workshop routes for %s", _ws_dir.name)

    # -- Mount student dashboard at / --
    # Explicit API routes above take priority over this catch-all mount.
    os.environ["MOGRADER_HUB_MODE"] = "1"
    import marimo

    from mograder.core.edit_sessions import MarimoOptimizeMiddleware

    _student_app_path = str(Path(__file__).parent / "student_app.py")
    _builder = marimo.create_asgi_app(quiet=True, token="")
    _builder = _builder.with_app(
        path="/",
        root=_student_app_path,
        middleware=[MarimoOptimizeMiddleware],
    )
    _dashboard = _builder.build()
    app.mount("/", _dashboard)

    return app


# Module-level app for uvicorn entry point
_course_dir = Path(os.environ.get("MOGRADER_COURSE_DIR", "."))
_dev = os.environ.get("MOGRADER_HUB_DEV") == "1"


def _env_users(name: str) -> set[str]:
    return {u.strip() for u in os.environ.get(name, "").split(",") if u.strip()}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


try:
    app = create_hub_app(
        _course_dir,
        dev=_dev,
        session_ttl=_env_int("MOGRADER_HUB_SESSION_TTL", 3600),
        session_threads=_env_int("MOGRADER_HUB_SESSION_THREADS", 0),
        min_free_mb=_env_int("MOGRADER_HUB_MIN_FREE_MB", 0),
        session_mb=_env_int("MOGRADER_HUB_SESSION_MB", 0),
        instructors=_env_users("MOGRADER_HUB_INSTRUCTORS"),
        reviewers=_env_users("MOGRADER_HUB_REVIEWERS"),
    )
except Exception:
    # Allow import to succeed even without proper config
    app = None
