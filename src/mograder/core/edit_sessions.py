"""Shared headless edit session utilities and ASGI reverse proxy.

Layer 1: spawn_headless_edit() — shared by student_app and grader
Layer 2: EditSessionManager — grader session lifecycle
Layer 3: build_edit_proxy_app() — Starlette ASGI proxy for HTTP + WebSocket
"""

from __future__ import annotations

import asyncio
import atexit
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from subprocess import PIPE, STDOUT
from urllib.parse import urlparse
from uuid import uuid4

logger = logging.getLogger("mograder.edit_sessions")


def _is_disconnect(exc: BaseException) -> bool:
    """A normal end of a relayed WebSocket (either side closed cleanly)."""
    try:
        from starlette.websockets import WebSocketDisconnect

        if isinstance(exc, WebSocketDisconnect):
            return True
    except ImportError:
        pass
    try:
        from websockets.exceptions import ConnectionClosedOK

        return isinstance(exc, ConnectionClosedOK)
    except ImportError:
        return False


# ---------------------------------------------------------------------------
# Layer 1: Shared headless spawn utility
# ---------------------------------------------------------------------------


@dataclass
class HeadlessSession:
    """Result of spawning ``marimo edit --headless``."""

    proc: subprocess.Popen
    url: str  # raw URL from marimo stdout (e.g. http://127.0.0.1:3456)
    port: int  # extracted port number
    uds: str | None = None  # Unix socket to reach a sandboxed editor through
    workdirs: tuple[Path, ...] = ()  # temporary dirs to remove when it ends


def spawn_headless_edit(
    path: str,
    *,
    sandbox: bool = True,
    base_url: str = "",
    host: str = "127.0.0.1",
    token: bool = True,
    timeout: float | None = None,
    spawn_timeout: float = 30,
    extra_env: dict[str, str] | None = None,
) -> HeadlessSession:
    """Spawn ``marimo edit --headless`` and wait for the served URL.

    Returns a :class:`HeadlessSession` with *proc*, *url*, and *port*.
    Raises :exc:`TimeoutError` if the URL is not found within *spawn_timeout*
    seconds.
    """
    cmd: list[str] = [sys.executable, "-m", "marimo", "edit"]
    if sandbox:
        cmd.append("--sandbox")
    cmd.extend(["--headless", "--skip-update-check", "--host", host])
    if base_url:
        cmd.extend(["--base-url", base_url])
    if not token:
        cmd.append("--no-token")
    if timeout is not None:
        cmd.extend(["--timeout", str(timeout)])
    cmd.append(str(path))

    import logging

    log = logging.getLogger("uvicorn.error")
    log.info("spawn_headless_edit: %s", " ".join(cmd))
    env = None
    if extra_env:
        env = {**os.environ, **extra_env}
    proc = subprocess.Popen(
        cmd,
        stdout=PIPE,
        stderr=STDOUT,
        text=True,
        start_new_session=True,  # new process group so we can kill the tree
        env=env,
    )
    log.info("spawn_headless_edit: pid=%d", proc.pid)
    raw_url = _wait_for_url(proc, spawn_timeout)
    port = urlparse(raw_url).port or 0
    return HeadlessSession(proc=proc, url=raw_url, port=port)


def _wait_for_url(proc: subprocess.Popen, spawn_timeout: float) -> str:
    """The URL ``marimo edit`` prints; kills *proc* and raises TimeoutError if
    none comes within *spawn_timeout* seconds."""
    import logging

    log = logging.getLogger("uvicorn.error")
    url_box: list[str] = []
    output_lines: list[str] = []
    found = threading.Event()

    def drain() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            output_lines.append(line.rstrip())
            if not url_box:
                # Match marimo's "URL:" line specifically to avoid
                # capturing pip/uv download URLs from --sandbox
                m = re.search(r"URL:\s+(https?://\S+)", line)
                if m:
                    url_box.append(m.group(1))
                    found.set()
        found.set()  # it ended without one: no need to wait any longer

    threading.Thread(target=drain, daemon=True).start()
    found.wait(timeout=spawn_timeout)

    if not url_box:
        log.error(
            "spawn_headless_edit: timeout (poll=%s), output: %s",
            proc.poll(),
            output_lines,
        )
        proc.kill()
        raise TimeoutError(f"marimo edit did not produce URL within {spawn_timeout}s")
    return url_box[0]


@dataclass
class EditSandbox:
    """How to open student work in the editor: in bubblewrap, with no network,
    the server's secrets left out of its environment, and nothing of the course
    visible but the notebook itself (writable) and its assignment's data files.
    """

    venv: Path | None  # trusted environment, from the assignment's source
    support_dir: Path | None  # its data files, copied next to the notebook
    hide: list[Path] = field(default_factory=list)
    rlimit_as: int = 0


def grader_edit_sandbox(
    path: str | Path, course_dir: Path, config
) -> EditSandbox | None:
    """The sandbox for opening *path* in the grader's editor, or None to open it
    as before: bubblewrap off (``[security] use_bubblewrap``), or a source or
    release notebook (the instructor's own). Everything else, i.e. students'
    work, runs sandboxed, with the packages of the assignment's source
    notebook rather than whatever the student's header asks for."""
    if not config.use_bubblewrap:
        return None
    root = Path(course_dir).resolve()
    nb = Path(path).resolve()
    try:
        rel = nb.relative_to(root).parts
    except ValueError:
        rel = ()
    if len(rel) >= 2 and rel[0] in (config.source_dir, config.release_dir):
        return None
    venv = support = None
    if len(rel) >= 3:
        source = root / config.source_dir / rel[1] / f"{rel[1]}.py"
        if source.is_file():
            from mograder.grading.runner import create_shared_sandbox

            support = source.parent
            venv = create_shared_sandbox(source)
    hide = [root, Path("/etc/mograder"), nb.parent.parent]
    return EditSandbox(venv, support, hide, config.rlimit_as)


def spawn_sandboxed_edit(
    path: str | Path,
    box: EditSandbox,
    *,
    base_url: str,
    timeout: float,
    spawn_timeout: float = 120,
) -> HeadlessSession:
    """Spawn ``marimo edit`` on *path* inside bubblewrap without network.

    The notebook appears, writable, in an otherwise empty temporary folder
    (plus copies of the assignment's data files). The editor is reached
    through a Unix socket the grader creates outside the sandbox and passes in
    as an open file (see :mod:`mograder.core.uds_bridge`).
    """
    from mograder.grading.cells import is_release_aux_file
    from mograder.grading.runner import _make_apply_rlimits, _venv_python
    from mograder.hub.sandbox import clean_env, sandbox_command

    if shutil.which("bwrap") is None:
        raise RuntimeError("use_bubblewrap = true but bubblewrap is not installed")
    nb = Path(path).resolve()
    work = Path(tempfile.mkdtemp(prefix="mograder_edit_"))
    sockdir = Path(tempfile.mkdtemp(prefix="mograder_sock_"))
    try:
        if box.support_dir is not None and box.support_dir.is_dir():
            for f in box.support_dir.iterdir():
                if (
                    f.name not in (f"{box.support_dir.name}.py", nb.name)
                    and is_release_aux_file(f)
                    and not f.is_symlink()
                ):
                    shutil.copy2(f, work / f.name)
        dest = work / nb.name
        dest.touch()
        sock = sockdir / "editor.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(str(sock))
            listener.listen(64)
            python = str(_venv_python(box.venv)) if box.venv else sys.executable
            inner = [
                python,
                "-m",
                "marimo",
                "edit",
                "--no-sandbox",
                "--headless",
                "--skip-update-check",
            ]
            inner += ["--host", "127.0.0.1", "--no-token", "--base-url", base_url]
            inner += ["--timeout", str(timeout), str(dest)]
            # run as a script (standard library only): the package itself
            # may live where the sandbox hides it (e.g. an editable install)
            from mograder.core import uds_bridge

            bridge = Path(uds_bridge.__file__).resolve()
            cmd = [sys.executable, "-I", str(bridge), str(listener.fileno())]
            cmd += ["--", *inner]
            read_only = [bridge, *([box.venv] if box.venv else [])]
            if (Path.home() / ".local").is_dir():
                read_only.append(Path.home() / ".local")
            cmd = sandbox_command(
                cmd,
                work,
                hide=[p for p in box.hide if p.is_dir()],
                read_only=read_only,
                network=False,
                binds=[(nb, dest)],
            )
            proc = subprocess.Popen(
                cmd,
                stdout=PIPE,
                stderr=STDOUT,
                text=True,
                start_new_session=True,
                env=clean_env(),
                cwd=work,
                pass_fds=(listener.fileno(),),
                preexec_fn=_make_apply_rlimits(0, 0, 0, box.rlimit_as)
                if box.rlimit_as
                else None,
            )
        finally:
            listener.close()
        raw_url = _wait_for_url(proc, spawn_timeout)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(sockdir, ignore_errors=True)
        raise
    return HeadlessSession(
        proc=proc,
        url=raw_url,
        port=urlparse(raw_url).port or 0,
        uds=str(sock),
        workdirs=(work, sockdir),
    )


def rewrite_codespaces_url(raw_url: str) -> str:
    """Rewrite a localhost URL to a Codespaces port-forwarded URL."""
    parsed = urlparse(raw_url)
    port = parsed.port
    if not port:
        return raw_url
    cs_name = os.environ["CODESPACE_NAME"]
    cs_domain = os.environ.get(
        "GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN", "app.github.dev"
    )
    url = f"https://{cs_name}-{port}.{cs_domain}"
    if parsed.query:
        url += f"?{parsed.query}"
    return url


def _kill_tree(pid: int) -> None:
    """Kill a process and all its descendants.

    Walks ``/proc`` to find children recursively, then sends SIGTERM to the
    whole tree (leaves first).  Falls back to SIGKILL after a short wait if
    any process survives.  Silently ignores processes that have already exited.
    """
    import signal

    def _children(parent_pid: int) -> list[int]:
        """Return direct child PIDs by reading /proc/*/stat."""
        kids: list[int] = []
        try:
            for entry in os.listdir("/proc"):
                if not entry.isdigit():
                    continue
                try:
                    with open(f"/proc/{entry}/stat", encoding="utf-8") as f:
                        stat = f.read()
                    # Field 4 (0-indexed 3) is PPID.  The comm field (2) may
                    # contain spaces/parens, so split from the *last* ')'.
                    rparen = stat.rfind(")")
                    fields = stat[rparen + 2 :].split()
                    ppid = int(fields[1])  # field index 1 after comm = PPID
                    if ppid == parent_pid:
                        kids.append(int(entry))
                except (OSError, ValueError, IndexError):
                    continue
        except OSError:
            pass
        return kids

    def _descendants(root: int) -> list[int]:
        """Return all descendants depth-first (leaves first for clean kill)."""
        result: list[int] = []
        stack = [root]
        while stack:
            p = stack.pop()
            kids = _children(p)
            result.append(p)
            stack.extend(kids)
        # Reverse so leaves come first
        result.reverse()
        return result

    pids = _descendants(pid)
    # SIGTERM first
    for p in pids:
        try:
            os.kill(p, signal.SIGTERM)
        except ProcessLookupError:
            pass

    # Brief wait then SIGKILL stragglers
    time.sleep(0.3)
    for p in pids:
        try:
            os.kill(p, signal.SIGKILL)
        except ProcessLookupError:
            pass


# ---------------------------------------------------------------------------
# Layer 2: Session manager (grader-specific)
# ---------------------------------------------------------------------------


@dataclass
class EditSession:
    """A running headless edit session."""

    session_id: str
    path: str
    port: int
    proc: subprocess.Popen
    uds: str | None = None
    workdirs: tuple[Path, ...] = ()
    created_at: float = field(default_factory=time.time)
    last_activity: float = field(default_factory=time.time)


class EditSessionManager:
    """Manage headless marimo edit sessions for the grader.

    Sessions are keyed by notebook path — starting a session for an already-
    open notebook returns the existing session.  Stale/dead sessions are
    cleaned up on each ``start()`` call and via an ``atexit`` handler.
    """

    def __init__(
        self,
        base_url: str,
        idle_timeout: float = 1800,
        sandbox_for=None,
    ):
        self.sessions: dict[str, EditSession] = {}
        # path -> EditSandbox to open it in, or None for an ordinary editor
        self.sandbox_for = sandbox_for
        self.base_url = base_url.rstrip("/")
        self.idle_timeout = idle_timeout
        atexit.register(self.shutdown)
        # Also handle SIGTERM (systemd sends this on service restart)
        import signal

        signal.signal(signal.SIGTERM, self._sigterm_handler)

    def _sigterm_handler(self, signum, frame):
        self.shutdown()
        raise SystemExit(0)

    # -- public API --

    def start(self, notebook_path: str) -> EditSession:
        """Start or return an existing edit session for *notebook_path*."""
        # Reuse existing session for the same path
        for s in self.sessions.values():
            if s.path == notebook_path and s.proc.poll() is None:
                s.last_activity = time.time()
                return s

        self.cleanup_stale()

        session_id = uuid4().hex[:12]
        edit_base_url = f"{self.base_url}/_edit/{session_id}"
        box = self.sandbox_for(notebook_path) if self.sandbox_for else None
        if box is not None:
            hs = spawn_sandboxed_edit(
                notebook_path, box, base_url=edit_base_url, timeout=30
            )
        else:
            hs = spawn_headless_edit(
                notebook_path,
                base_url=edit_base_url,
                host="127.0.0.1",
                token=False,  # auth handled by TrustedProxyAuth
                timeout=30,  # auto-shutdown after 30 min idle
                spawn_timeout=120,  # --sandbox dep install can be slow
            )
        session = EditSession(
            session_id=session_id,
            path=notebook_path,
            port=hs.port,
            proc=hs.proc,
            uds=hs.uds,
            workdirs=hs.workdirs,
        )
        self.sessions[session_id] = session
        return session

    def get(self, session_id: str) -> EditSession | None:
        """Return the session for *session_id*, or ``None``."""
        session = self.sessions.get(session_id)
        if session and session.proc.poll() is not None:
            # Process died — remove it
            del self.sessions[session_id]
            return None
        return session

    def stop(self, session_id: str) -> bool:
        """Kill and remove a session. Returns ``True`` if it existed."""
        session = self.sessions.pop(session_id, None)
        if session is None:
            return False
        _kill_tree(session.proc.pid)
        try:
            session.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        for d in session.workdirs:
            shutil.rmtree(d, ignore_errors=True)
        return True

    def cleanup_stale(self) -> None:
        """Kill sessions whose process died or that have been idle too long."""
        now = time.time()
        dead = [
            sid
            for sid, s in self.sessions.items()
            if s.proc.poll() is not None or (now - s.last_activity) > self.idle_timeout
        ]
        for sid in dead:
            self.stop(sid)

    def shutdown(self) -> None:
        """Kill all sessions (called via ``atexit``)."""
        for sid in list(self.sessions):
            self.stop(sid)

    def list_sessions(self) -> list[dict]:
        """Return JSON-serialisable list of active sessions."""
        self.cleanup_stale()
        return [
            {
                "session_id": s.session_id,
                "path": s.path,
                "port": s.port,
                "created_at": s.created_at,
                "last_activity": s.last_activity,
                "url": f"{self.base_url}/_edit/{s.session_id}/",
            }
            for s in self.sessions.values()
        ]


# ---------------------------------------------------------------------------
# Layer 3: ASGI proxy app (Starlette)
# ---------------------------------------------------------------------------

# Matches content-hashed asset filenames (e.g. cells-CCtxWKxf.js)
_ASSET_PATH_RE = re.compile(r"/assets/[^/]+-[A-Za-z0-9_-]{6,}\.\w+$")

_LOADING_SCREEN = (
    b'<div id="root"><div style="display:flex;align-items:center;'
    b"justify-content:center;height:100vh;font-family:'PT Sans',"
    b'system-ui,sans-serif;color:#666;flex-direction:column;gap:16px">'
    b'<svg width="48" height="48" viewBox="0 0 24 24" fill="none" '
    b'stroke="currentColor" stroke-width="1.5" stroke-linecap="round">'
    b'<path d="M21 12a9 9 0 1 1-6.219-8.56">'
    b'<animateTransform attributeName="transform" type="rotate" '
    b'from="0 12 12" to="360 12 12" dur="1s" repeatCount="indefinite"/>'
    b"</path></svg>"
    b"<span>Loading notebook...</span></div></div>"
)


def _inject_loading_screen(content: bytes) -> bytes:
    """Replace empty ``<div id="root"></div>`` with a loading spinner.

    React's ``createRoot().render()`` replaces the inner content automatically,
    so no cleanup is needed.
    """
    return content.replace(b'<div id="root"></div>', _LOADING_SCREEN)


# marimo's frontend sends a browser notification ("Execution completed") every
# time a run finishes while its tab is in the background, asking for permission
# first if needed; there is no setting to turn it off. On the hub every lecture
# and workshop runs on open, so students get a stream of them. Report the
# permission as denied, which marimo's check treats as "do not notify".
_NO_NOTIFICATIONS = (
    b"<script>try{window.Notification={permission:'denied',"
    b"requestPermission:function(){return Promise.resolve('denied')}}}"
    b"catch(e){}</script>"
)


def _disable_run_notifications(content: bytes) -> bytes:
    """Insert the notification stub at the start of ``<head>``, before marimo's scripts."""
    if b"<head>" not in content or _NO_NOTIFICATIONS in content:
        return content
    return content.replace(b"<head>", b"<head>" + _NO_NOTIFICATIONS, 1)


# Pages that get the stub must not share marimo's ETag: a browser holding a
# copy cached before the stub existed would revalidate with that ETag, get 304
# from marimo and keep the old page. Pages we modify get this suffix in their
# ETag (bump it if the injected content changes). On requests, a suffixed
# If-None-Match is unsuffixed before it reaches marimo, and an unsuffixed one
# for a page (path ending in "/") is dropped, so stale copies are replaced.
_ETAG_SUFFIX = "-mg1"
_CONDITIONAL = ("if-none-match", "if-modified-since")


def _tag_etag(value: str) -> str:
    if _ETAG_SUFFIX in value:
        return value
    if value.endswith('"'):
        return value[:-1] + _ETAG_SUFFIX + '"'
    return value + _ETAG_SUFFIX


def _fix_conditional_header_list(scope, path: str) -> list[tuple[bytes, bytes]]:
    """ASGI version of ``_fix_conditional_headers`` (keeps duplicate headers)."""
    headers = list(scope.get("headers", []))
    inm = next((v for k, v in headers if k == b"if-none-match"), None)
    suffix = _ETAG_SUFFIX.encode()
    if inm is not None and suffix in inm:
        return [
            (k, v.replace(suffix, b"") if k == b"if-none-match" else v)
            for k, v in headers
        ]
    if path.endswith("/"):
        conditional = {c.encode() for c in _CONDITIONAL}
        return [(k, v) for k, v in headers if k not in conditional]
    return headers


def _fix_conditional_headers(headers: dict[str, str], path: str) -> dict[str, str]:
    """Translate or drop conditional request headers (see ``_ETAG_SUFFIX``)."""
    inm = next((v for k, v in headers.items() if k.lower() == "if-none-match"), None)
    if inm is not None and _ETAG_SUFFIX in inm:
        return {
            k: (v.replace(_ETAG_SUFFIX, "") if k.lower() == "if-none-match" else v)
            for k, v in headers.items()
        }
    if path.endswith("/"):
        return {k: v for k, v in headers.items() if k.lower() not in _CONDITIONAL}
    return headers


class MarimoOptimizeMiddleware:
    """ASGI middleware: cache headers for hashed assets + loading screen.

    Wraps any ASGI app to:
    1. Add ``Cache-Control: public, max-age=31536000, immutable`` to
       content-hashed asset responses (e.g. ``/assets/cells-CCtxWKxf.js``).
    2. Inject a loading spinner into HTML responses that contain an empty
       ``<div id="root"></div>``.

    Used by both the edit proxy and the grader marimo app.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        is_asset = bool(_ASSET_PATH_RE.search(path))
        is_html = False  # determined from response headers
        scope = {**scope, "headers": _fix_conditional_header_list(scope, path)}

        async def send_wrapper(message):
            nonlocal is_html
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                if is_asset:
                    # Remove any existing cache-control, add immutable
                    headers = [(k, v) for k, v in headers if k != b"cache-control"]
                    headers.append(
                        (
                            b"cache-control",
                            b"public, max-age=31536000, immutable",
                        )
                    )
                if message.get("status") == 304 and path.endswith("/"):
                    headers = [
                        (k, _tag_etag(v.decode("latin-1")).encode("latin-1"))
                        if k == b"etag"
                        else (k, v)
                        for k, v in headers
                    ]
                # Detect HTML for loading screen injection
                for k, v in headers:
                    if k == b"content-type" and b"text/html" in v:
                        is_html = True
                        # Remove content-length since body size will change
                        headers = [(k, v) for k, v in headers if k != b"content-length"]
                        headers = [
                            (k, _tag_etag(v.decode("latin-1")).encode("latin-1"))
                            if k == b"etag"
                            else (k, v)
                            for k, v in headers
                        ]
                        break
                message = {**message, "headers": headers}
            elif message["type"] == "http.response.body" and is_html:
                body = message.get("body", b"")
                body = _disable_run_notifications(_inject_loading_screen(body))
                message = {**message, "body": body}
            await send(message)

        await self.app(scope, receive, send_wrapper)


_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-encoding",
        "content-length",
    }
)


def _filter_headers(headers) -> dict[str, str]:
    """Filter hop-by-hop headers from a request."""
    return {k: v for k, v in headers.items() if k.lower() not in _HOP_BY_HOP}


def _filter_response_headers(headers) -> dict[str, str]:
    """Filter hop-by-hop headers from an upstream response."""
    return {k: v for k, v in headers.items() if k.lower() not in _HOP_BY_HOP}


async def proxy_http_request(client, request, target_url: str, headers=None):
    """Forward *request* to *target_url* via *client*, filtering hop-by-hop headers.

    *headers* replaces the request's own headers (e.g. with credentials removed).
    """
    from starlette.responses import Response

    body = await request.body()
    path = request.url.path if hasattr(request, "url") else ""
    resp = await client.request(
        method=request.method,
        url=target_url,
        headers=_fix_conditional_headers(
            _filter_headers(request.headers if headers is None else headers), path
        ),
        content=body,
        timeout=60,
    )
    content = resp.content
    headers = _filter_response_headers(resp.headers)
    is_html = "text/html" in resp.headers.get("content-type", "")
    if is_html:
        content = _disable_run_notifications(content)
    # a 304 for a page carries the ETag the browser stores, so tag it too
    if is_html or (resp.status_code == 304 and path.endswith("/")):
        headers = {
            k: (_tag_etag(v) if k.lower() == "etag" else v) for k, v in headers.items()
        }
    return Response(content=content, status_code=resp.status_code, headers=headers)


async def proxy_ws_relay(
    websocket, target_url: str, headers=None, unix_socket: str | None = None
) -> None:
    """Relay WebSocket frames between *websocket* and upstream *target_url*.

    Caller must have already called ``await websocket.accept()``. *headers* are
    sent upstream (the browser's are not).

    No message size limit: marimo sends some large messages, e.g. a widget's
    whole state (a molecule viewer with a 100-frame trajectory is ~3 MB),
    which the ``websockets`` default (1 MiB) refuses. When either direction
    ends, both are closed, so the browser sees the disconnect and marimo's
    frontend reconnects, instead of waiting on a relay that is half dead.
    """
    try:
        import websockets

        if unix_socket:
            connect = websockets.unix_connect(
                unix_socket, target_url, max_size=None, additional_headers=headers
            )
        else:
            connect = websockets.connect(
                target_url, max_size=None, additional_headers=headers
            )
        async with connect as upstream:

            async def client_to_upstream() -> None:
                while True:
                    data = await websocket.receive_text()
                    await upstream.send(data)

            async def upstream_to_client() -> None:
                async for msg in upstream:
                    if isinstance(msg, str):
                        await websocket.send_text(msg)
                    else:
                        await websocket.send_bytes(msg)

            tasks = [
                asyncio.ensure_future(client_to_upstream()),
                asyncio.ensure_future(upstream_to_client()),
            ]
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                exc = task.exception()
                if exc is not None and not _is_disconnect(exc):
                    logger.warning("WebSocket relay to %s ended: %r", target_url, exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("WebSocket relay to %s failed: %r", target_url, exc)
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


def build_edit_proxy_app(
    manager: EditSessionManager,
    http_client: object | None = None,
):
    """Build a Starlette ASGI app that proxies edit sessions and exposes a REST API.

    Parameters
    ----------
    manager : EditSessionManager
        Session lifecycle manager.
    http_client : httpx.AsyncClient, optional
        Injected HTTP client (for testing).  When *None* a persistent client
        is created and closed automatically via the Starlette lifespan.

    Routes:
    - ``/_edit/{session_id}/{path:path}`` — HTTP proxy to marimo edit
    - ``/_edit/{session_id}/{path:path}`` — WebSocket proxy to marimo edit
    - ``/_api/edit`` — POST to create, GET to list, DELETE to stop
    """
    import httpx
    from contextlib import asynccontextmanager

    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route, WebSocketRoute
    from starlette.websockets import WebSocket

    _proxy_client = http_client or httpx.AsyncClient(timeout=60)
    _owns_client = http_client is None

    @asynccontextmanager
    async def lifespan(app):
        yield
        if _owns_client:
            await _proxy_client.aclose()

    async def proxy_http(request: Request) -> Response:
        user = request.scope.get("user", {})
        if not user.get("is_instructor"):
            return Response("403 Forbidden", status_code=403)
        session_id = request.path_params["session_id"]
        session = manager.get(session_id)
        if not session:
            return Response("Not found", status_code=404)
        session.last_activity = time.time()

        # Keep full path — marimo expects it via --base-url
        target_path = request.url.path
        target_url = f"http://127.0.0.1:{session.port}{target_path}"
        if request.url.query:
            target_url += f"?{request.url.query}"

        if session.uds:
            transport = httpx.AsyncHTTPTransport(uds=session.uds)
            async with httpx.AsyncClient(transport=transport) as client:
                return await proxy_http_request(client, request, target_url)
        return await proxy_http_request(_proxy_client, request, target_url)

    async def proxy_ws(websocket: WebSocket) -> None:
        user = websocket.scope.get("user", {})
        if not user.get("is_instructor"):
            await websocket.close(code=1008)
            return
        session_id = websocket.path_params["session_id"]
        session = manager.get(session_id)
        if not session:
            await websocket.close(code=1008)
            return
        session.last_activity = time.time()

        target = f"ws://127.0.0.1:{session.port}{websocket.url.path}"
        if websocket.url.query:
            target += f"?{websocket.url.query}"

        await websocket.accept()
        await proxy_ws_relay(websocket, target, unix_socket=session.uds)

    async def create_session(request: Request) -> JSONResponse:
        user = request.scope.get("user", {})
        if not user.get("is_instructor"):
            return JSONResponse({"error": "Forbidden"}, status_code=403)
        data = await request.json()
        path = data.get("path")
        if not path:
            return JSONResponse({"error": "Missing 'path'"}, status_code=400)
        try:
            # Run in thread pool — start() blocks waiting for marimo URL
            session = await asyncio.to_thread(manager.start, path)
        except TimeoutError as exc:
            return JSONResponse({"error": str(exc)}, status_code=504)
        except RuntimeError as exc:  # e.g. the sandbox it needs is missing
            return JSONResponse({"error": str(exc)}, status_code=500)
        return JSONResponse(
            {
                "session_id": session.session_id,
                "url": f"{manager.base_url}/_edit/{session.session_id}/",
            }
        )

    async def list_sessions_endpoint(request: Request) -> JSONResponse:
        return JSONResponse(manager.list_sessions())

    async def delete_session(request: Request) -> JSONResponse:
        user = request.scope.get("user", {})
        if not user.get("is_instructor"):
            return JSONResponse({"error": "Forbidden"}, status_code=403)
        data = await request.json()
        session_id = data.get("session_id")
        if not session_id:
            return JSONResponse({"error": "Missing 'session_id'"}, status_code=400)
        removed = await asyncio.to_thread(manager.stop, session_id)
        return JSONResponse({"removed": removed})

    async def api_edit(request: Request) -> JSONResponse:
        if request.method == "POST":
            return await create_session(request)
        elif request.method == "DELETE":
            return await delete_session(request)
        else:
            return await list_sessions_endpoint(request)

    base = manager.base_url

    starlette_app = Starlette(
        routes=[
            Route(
                base + "/_api/edit",
                api_edit,
                methods=["GET", "POST", "DELETE"],
            ),
            WebSocketRoute(
                base + "/_edit/{session_id}/{path:path}",
                proxy_ws,
            ),
            Route(
                base + "/_edit/{session_id}/{path:path}",
                proxy_http,
                methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"],
            ),
        ],
        lifespan=lifespan,
    )
    return MarimoOptimizeMiddleware(starlette_app)
