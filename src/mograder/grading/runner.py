"""Notebook execution via ``marimo export html``."""

import csv
import io
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

from mograder.core.models import CheckResult, NotebookResult
from mograder.grading.parser import count_cell_errors, parse_check_results

log = logging.getLogger("mograder.grading.runner")

# RLIMIT_AS values below this threshold are empirically too tight for
# Python + numpy + marimo to import: the subprocess hangs silently instead
# of raising MemoryError (typically stuck inside a C extension's mmap loop).
# Used to emit a warning when such a cap is configured.
_RLIMIT_AS_SAFE_FLOOR = 1 << 30  # 1 GiB


def _diagnose_empty_output(rlimits: dict, stderr: str) -> str:
    """Return a short hint explaining why marimo export produced no output."""
    if stderr.strip():
        return f"stderr: {stderr.strip()[:400]}"
    as_bytes = rlimits.get("as") or 0
    if as_bytes and as_bytes < _RLIMIT_AS_SAFE_FLOOR:
        return (
            f"rlimit_as={as_bytes} bytes ({as_bytes // (1 << 20)} MiB) is below "
            "1 GiB — Python+numpy+marimo can hang silently under this cap. "
            "Raise [rlimits] as in mograder.toml or set 0 to disable."
        )
    return f"no stderr captured; rlimits={rlimits}. Check mograder log for details."


def _diagnose_timeout(rlimits: dict) -> str:
    """Return a short hint explaining a likely timeout cause."""
    as_bytes = rlimits.get("as") or 0
    if as_bytes and as_bytes < _RLIMIT_AS_SAFE_FLOOR:
        return (
            f"rlimit_as={as_bytes} bytes is below 1 GiB — likely silent hang "
            "during Python imports. Raise [rlimits] as."
        )
    return f"rlimits={rlimits}. Student code may be blocking on I/O or looping."


def _make_apply_rlimits(
    cpu: int = 600, nproc: int = 512, nofile: int = 256, address_space: int = 1 << 30
):
    """Return a preexec_fn that sets resource limits on the subprocess.

    A value of 0 disables that limit.  Caps:
    - CPU time (*cpu* seconds)
    - Total user processes (*nproc* — note: per-user, not per-process)
    - Open file descriptors (*nofile*)
    - Virtual memory (*address_space* bytes, Linux only)
    """

    def _apply():
        import resource

        limits: list[tuple[int, int]] = []
        if cpu:
            limits.append((resource.RLIMIT_CPU, cpu))
        # RLIMIT_NPROC is *per-user*, not per-process.  On busy dev machines
        # (e.g. macOS desktops with hundreds of background processes) a 512
        # cap causes fork(2) to fail with EAGAIN before the grader can run.
        # Skip it on Darwin — real process isolation belongs in bubblewrap
        # (Linux) anyway.
        if nproc and platform.system() != "Darwin":
            limits.append((resource.RLIMIT_NPROC, nproc))
        if nofile:
            limits.append((resource.RLIMIT_NOFILE, nofile))
        # RLIMIT_AS is unreliable on macOS; only apply on Linux.
        if address_space and platform.system() != "Darwin":
            limits.append((resource.RLIMIT_AS, address_space))
        for limit_id, value in limits:
            try:
                resource.setrlimit(limit_id, (value, value))
            except (ValueError, OSError):
                pass

    return _apply


def _venv_python(venv_dir: Path) -> Path:
    """Return the path to the Python executable inside a venv (cross-platform)."""
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def create_shared_sandbox(notebook_path: Path) -> Path | None:
    """Create or reuse a shared venv from a notebook's PEP 723 inline script metadata.

    The venv is stored at ``<notebook_parent>/.venv`` so it persists across runs.
    On repeat invocations, ``uv pip install`` is a near-instant no-op when the
    uv cache already has the packages.

    Returns the venv directory, or None if the notebook has no inline deps.
    """
    from mograder.hub.spawner import _uv_env

    env = _uv_env()

    # Extract requirements from PEP 723 metadata
    try:
        proc = subprocess.run(
            ["uv", "export", "--script", str(notebook_path), "--no-hashes"],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None

    if proc.returncode != 0 or not proc.stdout.strip():
        return None

    venv_dir = notebook_path.parent / ".venv"
    reqs_file = venv_dir / "requirements.txt"

    try:
        # Create venv only if it doesn't already exist
        if not _venv_python(venv_dir).exists():
            subprocess.run(
                ["uv", "venv", "--seed", str(venv_dir)],
                capture_output=True,
                text=True,
                timeout=60,
                check=True,
                env=env,
            )

        # Always run install — uv is fast on cache hits
        reqs_file.write_text(proc.stdout, encoding="utf-8")
        venv_python = _venv_python(venv_dir)
        subprocess.run(
            [
                "uv",
                "pip",
                "install",
                "--python",
                str(venv_python),
                "-r",
                str(reqs_file),
            ],
            capture_output=True,
            text=True,
            timeout=300,
            check=True,
            env=env,
        )
    except (
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        FileNotFoundError,
    ):
        shutil.rmtree(venv_dir, ignore_errors=True)
        return None

    return venv_dir


def _read_sidecar(path: Path) -> list[CheckResult]:
    """Read check results from a sidecar JSONL file.

    When the same label appears multiple times (e.g. an empty-check guard
    followed by the real check), only the last entry for each label is kept.
    """
    by_label: dict[str, CheckResult] = {}
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return []
    if not text:
        return []
    for line in text.splitlines():
        try:
            record = json.loads(line)
            cr = CheckResult(
                label=record["label"],
                status=record["status"],
                details=record.get("details", []),
                earned_weight=record.get("earned_weight", 0),
                total_weight=record.get("total_weight", 0),
                hidden=record.get("hidden", False),
            )
            by_label[cr.label] = cr
        except (json.JSONDecodeError, KeyError):
            continue
    return list(by_label.values())


def _poll_sidecar(
    proc: subprocess.Popen,
    sidecar_path: Path,
    timeout: int,
    on_check: Callable[["CheckResult"], None],
    poll_interval: float = 0.5,
) -> None:
    """Poll the sidecar JSONL file while *proc* runs, invoking *on_check*
    for each new check result line that appears."""
    import time

    deadline = time.monotonic() + timeout
    lines_read = 0

    while proc.poll() is None:
        if time.monotonic() > deadline:
            _kill_tree(proc.pid)
            proc.wait()
            raise subprocess.TimeoutExpired(proc.args, timeout)

        # Read any new lines from the sidecar
        try:
            text = sidecar_path.read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        if text:
            all_lines = text.splitlines()
            for line in all_lines[lines_read:]:
                try:
                    record = json.loads(line)
                    on_check(
                        CheckResult(
                            label=record["label"],
                            status=record["status"],
                            details=record.get("details", []),
                            earned_weight=record.get("earned_weight", 0),
                            total_weight=record.get("total_weight", 0),
                            hidden=record.get("hidden", False),
                        )
                    )
                except (json.JSONDecodeError, KeyError):
                    pass
            lines_read = len(all_lines)

        time.sleep(poll_interval)

    # Final drain — process exited, read any remaining lines
    try:
        text = sidecar_path.read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    if text:
        for line in text.splitlines()[lines_read:]:
            try:
                record = json.loads(line)
                on_check(
                    CheckResult(
                        label=record["label"],
                        status=record["status"],
                        details=record.get("details", []),
                        earned_weight=record.get("earned_weight", 0),
                        total_weight=record.get("total_weight", 0),
                        hidden=record.get("hidden", False),
                    )
                )
            except (json.JSONDecodeError, KeyError):
                pass


def _maybe_bwrap_cmd(
    cmd: list[str],
    cwd: Path,
    use_bwrap: bool,
    read_only: list[Path] | None = None,
    writable: list[Path] | None = None,
    hide: list[Path] | None = None,
) -> list[str]:
    """Optionally wrap *cmd* in bubblewrap (see ``mograder.hub.sandbox``).

    The notebook sees an empty ``/tmp``, home and *hide*, except for its own
    folder *cwd* and the *writable* files, in which it returns its results;
    *read_only* paths (the shared venv) stay visible. It has no network.

    Raises RuntimeError if bubblewrap is asked for but missing: student code
    must not silently run without it.
    """
    if not use_bwrap:
        return cmd
    if shutil.which("bwrap") is None:
        raise RuntimeError("use_bubblewrap = true but bubblewrap is not installed")
    from mograder.hub.sandbox import sandbox_command

    return sandbox_command(
        cmd,
        cwd,
        hide=[p for p in hide or [] if p.is_dir()],
        read_only=read_only or [],
        writable=writable or [],
        network=False,
    )


def _kill_tree(pid: int) -> None:
    """Kill a process and all its descendants via /proc walk.

    Sends SIGTERM to leaves first, then SIGKILL stragglers.
    Silently ignores processes that have already exited.
    """
    import signal
    import time as _time

    def _children(parent_pid: int) -> list[int]:
        kids: list[int] = []
        try:
            for entry in os.listdir("/proc"):
                if not entry.isdigit():
                    continue
                try:
                    with open(f"/proc/{entry}/stat", encoding="utf-8") as f:
                        stat = f.read()
                    rparen = stat.rfind(")")
                    fields = stat[rparen + 2 :].split()
                    ppid = int(fields[1])
                    if ppid == parent_pid:
                        kids.append(int(entry))
                except (OSError, ValueError, IndexError):
                    continue
        except OSError:
            pass
        return kids

    def _descendants(root: int) -> list[int]:
        result: list[int] = []
        stack = [root]
        while stack:
            p = stack.pop()
            result.append(p)
            stack.extend(_children(p))
        result.reverse()
        return result

    pids = _descendants(pid)
    for p in pids:
        try:
            os.kill(p, signal.SIGTERM)
        except ProcessLookupError:
            pass
    _time.sleep(0.3)
    for p in pids:
        try:
            os.kill(p, signal.SIGKILL)
        except ProcessLookupError:
            pass


def run_notebook(
    notebook_path: Path,
    timeout: int = 300,
    html_dir: Path | None = None,
    sandbox_dir: Path | None = None,
    on_check: Callable[[CheckResult], None] | None = None,
    safety_check: bool = False,
    rlimit_cpu: int = 600,
    rlimit_nproc: int = 512,
    rlimit_nofile: int = 256,
    rlimit_as: int = 1 << 30,
    isolate_cwd: bool = False,
    use_bubblewrap: bool = False,
    support_dir: Path | None = None,
    env: dict[str, str] | None = None,
    wrap: Callable[[list[str], Path, list[Path]], list[str]] | None = None,
    hide: list[Path] | None = None,
) -> NotebookResult:
    """Execute a notebook and return its check results.

    If *on_check* is provided, the sidecar file is polled while the
    notebook executes and the callback is invoked for each new check
    result as it appears (useful for live progress in the UI).

    If *safety_check* is True, the notebook source is scanned for
    dangerous patterns (denied imports, eval/exec, etc.) before execution.
    If unsafe patterns are found, execution is skipped.

    With *isolate_cwd*, the notebook runs in a fresh temporary directory; the
    supporting files of *support_dir* (the assignment's source or release
    directory: data, images, helper modules) are copied next to it, so
    notebook-relative data paths work. The source notebook itself (which
    contains the solutions), HTML previews and zips are never copied.

    *env* replaces this process's environment as the notebook's. *wrap* turns
    the command, its working directory and the files it must be able to write
    into the command to run (the hub's sandbox). *hide* lists directories that
    are empty inside the *use_bubblewrap* sandbox.
    """
    result = NotebookResult(path=notebook_path)

    if safety_check:
        from mograder.grading.safety import check_safety

        source = notebook_path.read_text(encoding="utf-8")
        safety_result = check_safety(source)
        if not safety_result.safe:
            descs = "; ".join(f.description for f in safety_result.findings)
            result.export_ok = False
            result.export_error = f"safety check failed: {descs}"
            return result

    with tempfile.NamedTemporaryFile(suffix=".html", delete=False) as tmp:
        tmp_path = Path(tmp.name)

    sidecar_fd, sidecar_name = tempfile.mkstemp(
        suffix=".jsonl", prefix="mograder_sidecar_"
    )
    os.close(sidecar_fd)
    sidecar_path = Path(sidecar_name)

    isolate_dir: Path | None = None
    try:
        # Resolve to absolute paths so they remain valid when cwd changes.
        notebook_abs = notebook_path.resolve()
        notebook_cwd = notebook_abs.parent

        # Temp dir isolation: copy notebook into a fresh directory so student
        # code cannot write files next to other submissions.
        if isolate_cwd:
            isolate_dir = Path(tempfile.mkdtemp(prefix="mograder_iso_"))
            if support_dir is not None and support_dir.is_dir():
                from mograder.grading.cells import is_release_aux_file

                for f in support_dir.iterdir():
                    if f.name != f"{support_dir.name}.py" and is_release_aux_file(f):
                        shutil.copy2(f, isolate_dir / f.name)
            shutil.copy2(notebook_abs, isolate_dir / notebook_abs.name)
            notebook_abs = (isolate_dir / notebook_abs.name).resolve()
            notebook_cwd = isolate_dir

        if sandbox_dir is not None:
            python_exe = str(_venv_python(sandbox_dir.resolve()))
        else:
            python_exe = sys.executable

        cmd = [
            python_exe,
            "-m",
            "marimo",
            "export",
            "html",
            str(notebook_abs),
            "-o",
            str(tmp_path),
        ]
        if sandbox_dir is not None:
            cmd.append("--no-sandbox")
        else:
            # Use --sandbox so marimo installs inline deps without prompting.
            # Without this, marimo may prompt interactively via click.confirm()
            # when stdin is a tty, causing the process to hang.
            cmd.append("--sandbox")

        env = {
            **(os.environ if env is None else env),
            "MOGRADER_SIDECAR_PATH": str(sidecar_path),
        }
        # Ensure ~/.local/bin is on PATH so marimo can find uv for sandboxed
        # notebooks (e.g. when running under systemd with a minimal PATH).
        local_bin = str(Path.home() / ".local" / "bin")
        if local_bin not in env.get("PATH", "").split(os.pathsep):
            env["PATH"] = local_bin + os.pathsep + env.get("PATH", "")

        # When bubblewrap is active, skip RLIMIT_NPROC — it counts all user
        # processes and can block bwrap's clone() call.  Bwrap provides its own
        # process isolation via PID namespaces.
        _effective_nproc = 0 if use_bubblewrap else rlimit_nproc
        # --sandbox mode shells out to uv, whose Rust allocator reserves a
        # large chunk of virtual address space. A 1 GiB RLIMIT_AS caps uv
        # before it can even import, so the sandboxed notebook never runs
        # (rc=0 but empty HTML — fails silently). Only enforce RLIMIT_AS in
        # --no-sandbox mode where just the notebook executes.
        _effective_as = 0 if sandbox_dir is None else rlimit_as
        _preexec = (
            _make_apply_rlimits(
                rlimit_cpu, _effective_nproc, rlimit_nofile, _effective_as
            )
            if os.name != "nt"
            else None
        )
        _rlimits_applied = {
            "cpu": rlimit_cpu,
            "nproc": _effective_nproc,
            "nofile": rlimit_nofile,
            "as": _effective_as,
        }
        log.debug("run_notebook %s rlimits=%s", notebook_path.name, _rlimits_applied)
        if (
            _effective_as
            and _effective_as < _RLIMIT_AS_SAFE_FLOOR
            and platform.system() != "Darwin"
        ):
            log.warning(
                "rlimit_as=%d bytes is below 1 GiB on %s — %s may hang silently "
                "(Python+numpy+marimo reserve ~1 GiB of virtual memory to import)",
                _effective_as,
                platform.system(),
                notebook_path.name,
            )

        # Build list of extra paths the bwrap sandbox needs read-only
        # access to: the sandbox venv, ~/.local (for uv binary + uv-managed
        # Python installations which venv symlinks point to).
        _bwrap_ro: list[Path] = []
        if sandbox_dir is not None:
            _bwrap_ro.append(sandbox_dir.resolve())
        _dot_local = Path.home() / ".local"
        if _dot_local.is_dir():
            _bwrap_ro.append(_dot_local)
        cmd = _maybe_bwrap_cmd(
            cmd,
            notebook_cwd,
            use_bubblewrap,
            _bwrap_ro,
            [tmp_path, sidecar_path],
            hide,
        )
        if wrap is not None:
            cmd = wrap(cmd, notebook_cwd, [tmp_path, sidecar_path])

        if on_check is not None:
            # Stream mode: poll sidecar for live check results
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                stdin=subprocess.DEVNULL,
                preexec_fn=_preexec,
                cwd=notebook_cwd,
            )
            _poll_sidecar(proc, sidecar_path, timeout, on_check)
            stderr = proc.stderr.read() if proc.stderr else ""
        else:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
                stdin=subprocess.DEVNULL,
                preexec_fn=_preexec,
                cwd=notebook_cwd,
            )
            stderr = proc.stderr

        html_size = tmp_path.stat().st_size if tmp_path.exists() else 0

        if proc.returncode != 0 and html_size == 0:
            result.export_ok = False
            result.export_error = stderr[:2000] or (
                f"marimo export exited {proc.returncode} with no output "
                f"(rlimits={_rlimits_applied})"
            )
            log.warning(
                "export failed for %s: rc=%d stderr=%.500s",
                notebook_path.name,
                proc.returncode,
                stderr.replace("\n", " "),
            )
            return result

        if html_size == 0:
            # Silent failure: subprocess exited cleanly but wrote nothing.
            # Common causes (in order of likelihood):
            #   - RLIMIT_AS too low — Python/numpy imports loop on mmap
            #   - RLIMIT_NPROC per-user cap exhausted — fork(2) returns EAGAIN
            #   - notebook imports something that hangs on I/O
            hint = _diagnose_empty_output(_rlimits_applied, stderr)
            result.export_ok = False
            result.export_error = (
                f"marimo export produced no HTML (rc={proc.returncode}). {hint}"
            )
            log.error(
                "silent export failure for %s: %s",
                notebook_path.name,
                result.export_error,
            )
            return result

        html_content = tmp_path.read_text(encoding="utf-8")
        result.cell_errors = count_cell_errors(html_content)

        # Prefer sidecar results; fall back to HTML parsing
        sidecar_results = _read_sidecar(sidecar_path)
        if sidecar_results:
            result.checks = sidecar_results
        else:
            result.checks = parse_check_results(html_content)

        if "some cells failed to execute" in stderr:
            result.export_error = "some cells failed to execute"

        if html_dir is not None and html_content:
            saved = html_dir / f"{notebook_path.stem}.html"
            shutil.copy2(tmp_path, saved)
            result.html_path = saved

    except subprocess.TimeoutExpired:
        result.export_ok = False
        result.export_error = (
            f"timeout after {timeout}s. {_diagnose_timeout(_rlimits_applied)}"
        )
        log.warning(
            "export timed out for %s after %ds (rlimits=%s)",
            notebook_path.name,
            timeout,
            _rlimits_applied,
        )
    except Exception as e:
        result.export_ok = False
        result.export_error = str(e)
        log.exception("export raised for %s", notebook_path.name)
    finally:
        tmp_path.unlink(missing_ok=True)
        sidecar_path.unlink(missing_ok=True)
        if isolate_dir is not None:
            shutil.rmtree(isolate_dir, ignore_errors=True)

    return result


def run_batch(
    notebooks: list[Path],
    jobs: int = 4,
    timeout: int = 300,
    html_dir: Path | None = None,
    on_progress: Callable[[int, int, Path], None] | None = None,
    sandbox_dir: Path | None = None,
    safety_check: bool = False,
    rlimit_cpu: int = 600,
    rlimit_nproc: int = 512,
    rlimit_nofile: int = 256,
    rlimit_as: int = 1 << 30,
    isolate_cwd: bool = False,
    use_bubblewrap: bool = False,
    support_dir: Path | None = None,
    env: dict[str, str] | None = None,
    hide: list[Path] | None = None,
) -> list[NotebookResult]:
    """Run notebooks in parallel and return results sorted by filename."""
    results: list[NotebookResult] = []
    total = len(notebooks)
    completed = 0

    with ProcessPoolExecutor(max_workers=jobs) as executor:
        futures = {
            executor.submit(
                run_notebook,
                nb,
                timeout,
                html_dir,
                sandbox_dir,
                None,
                safety_check,
                rlimit_cpu,
                rlimit_nproc,
                rlimit_nofile,
                rlimit_as,
                isolate_cwd,
                use_bubblewrap,
                support_dir,
                env,
                None,
                hide,
            ): nb
            for nb in notebooks
        }
        for future in as_completed(futures):
            nb_path = futures[future]
            try:
                results.append(future.result())
            except Exception as e:
                results.append(
                    NotebookResult(path=nb_path, export_ok=False, export_error=str(e))
                )
            completed += 1
            if on_progress is not None:
                on_progress(completed, total, nb_path)

    results.sort(key=lambda r: r.path.stem)
    return results


def discover_labels(results: list[NotebookResult]) -> list[str]:
    """Extract ordered unique labels from results."""
    label_set: dict[str, str] = {}
    for r in results:
        for c in r.checks:
            key = c.label.split(":")[0].strip()
            if key not in label_set:
                label_set[key] = c.label
    return list(label_set.values())


def _compute_auto_mark(
    checks: list[CheckResult], marks: dict[str, int | float]
) -> float:
    """Compute fractional auto_mark from check results and marks dict.

    When a check has ``total_weight > 0``, earned marks are proportional
    to the weight of passing checks.  Otherwise falls back to binary
    (success = full marks, anything else = 0).
    """
    check_map: dict[str, CheckResult] = {}
    for c in checks:
        key = c.label.split(":")[0].strip()
        check_map[key] = c

    total = 0.0
    for k, pts in marks.items():
        cr = check_map.get(k)
        if cr is None:
            continue
        if cr.total_weight > 0:
            total += round(pts * cr.earned_weight / cr.total_weight, 1)
        elif cr.status == "success":
            total += pts
    return total


def format_status(status: str) -> str:
    """Format status for terminal output with ANSI colors."""
    symbols = {
        "success": "\033[32mPASS\033[0m",
        "partial": "\033[34mPART\033[0m",
        "danger": "\033[31mFAIL\033[0m",
        "warn": "\033[33mWAIT\033[0m",
        "error": "\033[31mERR \033[0m",
        "missing": "\033[90m --- \033[0m",
    }
    return symbols.get(status, status)


def format_status_plain(status: str) -> str:
    """Format status without ANSI codes."""
    return {
        "success": "PASS",
        "partial": "PARTIAL",
        "danger": "FAIL",
        "warn": "WAIT",
        "error": "ERR",
        "missing": "---",
    }.get(status, status)


def print_summary(
    results: list[NotebookResult],
    all_labels: list[str],
    marks: dict[str, int | float] | None = None,
):
    """Print a formatted summary table to stdout."""
    has_tampering = any(r.tampered for r in results)

    stem_width = max(len(r.path.stem) for r in results) if results else 20
    stem_width = max(stem_width, 10)
    header = f"{'Notebook':<{stem_width}}  "
    header += "  ".join(f"{label[:6]:>6}" for label in all_labels)
    if marks is not None:
        header += "  Marks"
    header += "  Errors"
    if has_tampering:
        header += "  Tampered"
    print(header)
    print("-" * len(header))

    for result in results:
        if not result.export_ok:
            line = f"{result.path.stem:<{stem_width}}  "
            line += f"\033[31mEXPORT FAILED: {result.export_error}\033[0m"
            print(line)
            continue

        check_map = {c.label.split(":")[0].strip(): c.status for c in result.checks}
        line = f"{result.path.stem:<{stem_width}}  "
        for label in all_labels:
            q_key = label.split(":")[0].strip()
            status = check_map.get(q_key, "missing")
            line += f"{format_status(status):>17}  "
        if marks is not None:
            auto_mark = _compute_auto_mark(result.checks, marks)
            total = sum(marks.values())
            am_str = (
                str(int(auto_mark)) if auto_mark == int(auto_mark) else str(auto_mark)
            )
            line += f"  {am_str}/{total}"
        line += f"  {result.cell_errors}"
        if has_tampering:
            line += f"  {', '.join(result.tampered)}" if result.tampered else ""
        print(line)


def write_csv(
    results: list[NotebookResult],
    all_labels: list[str],
    path: Path,
    marks: dict[str, int | float] | None = None,
):
    """Write results to a CSV file."""
    has_tampering = any(r.tampered for r in results)

    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        q_headers = [label.split(":")[0].strip() for label in all_labels]
        header = ["notebook"] + q_headers + ["cell_errors", "export_error"]
        if marks is not None:
            header.append("auto_mark")
        if has_tampering:
            header.append("tampered")
        writer.writerow(header)

        for result in results:
            if not result.export_ok:
                row = [result.path.stem] + ["EXPORT_FAILED"] * len(all_labels)
                row += [0, result.export_error]
                if marks is not None:
                    row.append("")
                if has_tampering:
                    row.append("; ".join(result.tampered))
            else:
                check_map = {
                    c.label.split(":")[0].strip(): format_status_plain(c.status)
                    for c in result.checks
                }
                row = [result.path.stem]
                row += [check_map.get(q, "---") for q in q_headers]
                row += [result.cell_errors, result.export_error]
                if marks is not None:
                    auto_mark = _compute_auto_mark(result.checks, marks)
                    am_str = (
                        str(int(auto_mark))
                        if auto_mark == int(auto_mark)
                        else str(auto_mark)
                    )
                    row.append(am_str)
                if has_tampering:
                    row.append("; ".join(result.tampered))
            writer.writerow(row)

    print(f"\nCSV written to {path}")


def serialize_results(
    results: list[NotebookResult],
    all_labels: list[str],
    marks: dict[str, int | float] | None = None,
) -> list[dict]:
    """Convert results to a list of dicts for JSON serialization."""
    q_headers = [label.split(":")[0].strip() for label in all_labels]
    rows = []
    for result in results:
        if not result.export_ok:
            row = {
                "notebook": result.path.stem,
                "checks": {q: "EXPORT_FAILED" for q in q_headers},
                "cell_errors": 0,
                "export_error": result.export_error,
                "tampered": result.tampered,
            }
            if marks is not None:
                row["auto_mark"] = None
                row["total_mark"] = sum(marks.values())
        else:
            check_map = {
                c.label.split(":")[0].strip(): format_status_plain(c.status)
                for c in result.checks
            }
            row = {
                "notebook": result.path.stem,
                "checks": {q: check_map.get(q, "---") for q in q_headers},
                "cell_errors": result.cell_errors,
                "export_error": result.export_error,
                "tampered": result.tampered,
            }
            if marks is not None:
                auto_mark = _compute_auto_mark(result.checks, marks)
                row["auto_mark"] = auto_mark
                row["total_mark"] = sum(marks.values())
        rows.append(row)
    return rows


def build_zip(
    results: list[NotebookResult],
    all_labels: list[str],
    zip_path: Path,
):
    """Bundle .py sources, .html exports, and results.csv into a zip."""
    csv_buf = io.StringIO()
    writer = csv.writer(csv_buf)
    q_headers = [label.split(":")[0].strip() for label in all_labels]
    writer.writerow(["notebook"] + q_headers + ["cell_errors", "export_error"])
    for result in results:
        if not result.export_ok:
            row = [result.path.stem] + ["EXPORT_FAILED"] * len(all_labels)
            row += [0, result.export_error]
        else:
            check_map = {
                c.label.split(":")[0].strip(): format_status_plain(c.status)
                for c in result.checks
            }
            row = [result.path.stem]
            row += [check_map.get(q, "---") for q in q_headers]
            row += [result.cell_errors, result.export_error]
        writer.writerow(row)

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("results.csv", csv_buf.getvalue())
        for result in results:
            zf.write(result.path, f"sources/{result.path.name}")
            if result.html_path and result.html_path.exists():
                zf.write(result.html_path, f"html/{result.html_path.name}")

    print(f"\nGrading bundle written to {zip_path}")
