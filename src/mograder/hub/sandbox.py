"""Isolation of student code from the hub.

Edit sessions and validation run student code as the hub's own system user, so
without a sandbox that code could read the hub's secrets and every student's
work, and rewrite releases and the release schedule. With ``[security]
use_bubblewrap = true`` each runs in bubblewrap, where it sees only its own
folder (writable), its own item's Python environment (read-only),
and no other processes.

The network stays shared: the hub reaches the session on a localhost port.
The hub therefore does not trust localhost (see ``hub.auth``), and each session
requires a token that only the hub knows.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# Own process list; and no user namespaces of its own (bubblewrap >= 0.8), which
# would open more of the kernel to student code than it has outside the sandbox
_NAMESPACES = ["--unshare-user", "--disable-userns", "--unshare-pid", "--unshare-ipc"]

_SECRET_NAME = re.compile(r"SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|API_?KEY", re.I)


def clean_env() -> dict[str, str]:
    """The hub's environment without its settings and anything secret."""
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("MOGRADER_", "AWS_")) and not _SECRET_NAME.search(k)
    }


def _within(path: Path, parents: list[Path]) -> bool:
    return any(path == p or p in path.parents for p in parents)


def sandbox_command(
    cmd: list[str],
    cwd: Path,
    *,
    hide: list[Path] = (),
    read_only: list[Path] = (),
    writable: list[Path] = (),
    network: bool = True,
    binds: list[tuple[Path, Path]] = (),
) -> list[str]:
    """Wrap *cmd* in bubblewrap.

    The root file system is read-only; home directories and *hide* are empty,
    except for *read_only* paths, *writable* files and *cwd* (writable).
    *binds* are ``(source, dest)`` pairs: source shown, writable, at dest.
    Without *network* there is no network at all, not even localhost.
    """
    home = Path.home()
    hidden = [Path("/tmp"), Path("/home"), home, *(Path(p).resolve() for p in hide)]
    tops = [p for p in dict.fromkeys(hidden) if not _within(p.parent, hidden)]
    args = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev"]
    args += [*_NAMESPACES, "--proc", "/proc"]
    if not network:
        args += ["--unshare-net"]
    for p in tops:
        args += ["--tmpfs", str(p)]
    args += ["--dir", str(home)]
    # the interpreter, where it lives in a hidden directory
    python = [home / ".local", Path(sys.prefix), Path(sys.base_prefix)]
    for p in [*python, *read_only]:
        # bind both the path as used and, if it is a link, what it points to
        for q in dict.fromkeys([Path(p).absolute(), Path(p).resolve()]):
            if q.exists() and _within(q, tops):
                args += ["--ro-bind", str(q), str(q)]
    for p in [*writable, cwd]:
        args += ["--bind", str(p), str(p)]
    for src, dest in binds:
        args += ["--bind", str(src), str(dest)]
    args += ["--chdir", str(cwd), "--die-with-parent", "--new-session", "--"]
    return args + cmd


def sandbox_problem() -> str | None:
    """Why bubblewrap cannot be used on this machine, or None if it works."""
    if shutil.which("bwrap") is None:
        return "bwrap is not installed"
    try:
        r = subprocess.run(
            ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", *_NAMESPACES]
            + ["--proc", "/proc", "--", "true"],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)
    return None if r.returncode == 0 else r.stderr.strip() or "bwrap failed"
