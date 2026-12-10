"""Runs fixed Blender scripts headless (the build script; dev tools reuse `run_script`).

Argument list, `shell=False`, timeout, Blender path from config only. The only inputs are
server-made file paths; scene content is data the script checks, never code. `--factory-startup`
skips the user's startup file and add-ons; secrets are stripped from the child environment.
"""
import json
import logging
import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from app.core.config import BACKEND_DIR, Settings

log = logging.getLogger(__name__)

BUILD_SCRIPT = BACKEND_DIR / "blender" / "build_scene.py"
LOG_MAX_CHARS = 200_000  # tail kept in the build log artifact
OK_PREFIX = "BUILD_OK "
KILL_WAIT_S = 10.0  # after a kill: wait this long for the pipes to close
_SECRET_WORDS = ("KEY", "SECRET", "TOKEN", "PASSWORD", "OPENROUTER")
_PYTHON_VARS = ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP")  # would leak our venv into Blender's Python

# Running Blender processes, so a server stop can kill them (no orphan writing model.partial.glb).
_running: set[subprocess.Popen] = set()
_stopped: set[subprocess.Popen] = set()  # killed by kill_all(), not by a timeout
_lock = threading.Lock()
_stopping = False  # set by kill_all(): no new run starts until allow_runs()


class BlenderUnavailable(Exception):
    """BLENDER_PATH is not set or is not a file: a config problem, not a job problem."""


class BlenderError(Exception):
    """The run failed (exit code, timeout, no output). `log` = captured output tail."""

    def __init__(self, message: str, log: str = ""):
        super().__init__(message)
        self.log = log


class BlenderStopped(BaseException):
    """The server is stopping and killed this run. A BaseException (like CancelledError), so the
    steps' `except Exception` handlers let it pass: the job is not failed, it stays `running` and
    the worker resumes it on the next start."""


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill Blender and any child it started (a child holding our pipes would block communicate)."""
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
            subprocess.run([str(taskkill), "/PID", str(proc.pid), "/T", "/F"], shell=False,
                           capture_output=True, stdin=subprocess.DEVNULL, timeout=KILL_WAIT_S, check=False)
        else:
            os.killpg(proc.pid, signal.SIGKILL)  # own session: the group id is the pid
    except (OSError, subprocess.SubprocessError):
        pass
    if proc.poll() is None:
        proc.kill()  # taskkill missing or refused: at least the direct process


def allow_runs() -> None:
    """Worker start: Blender runs may start again."""
    global _stopping
    with _lock:
        _stopping = False


def kill_all() -> int:
    """Kill every running Blender (server stop) and refuse new runs until allow_runs(); those runs
    raise BlenderStopped. Returns how many were killed."""
    global _stopping
    with _lock:
        _stopping = True
        procs = [p for p in _running if p.poll() is None]
        _stopped.update(procs)
    for proc in procs:
        _kill_tree(proc)
    if procs:
        log.info("blender runs killed on stop", extra={"count": len(procs)})
    return len(procs)


@dataclass
class RunResult:
    log: str
    seconds: float
    counts: dict = field(default_factory=dict)  # objects built per type (from the BUILD_OK line)


def blender_exe(settings: Settings) -> Path:
    path = Path(settings.blender_path) if settings.blender_path else None
    if path is None or not path.is_file():
        raise BlenderUnavailable("BLENDER_PATH is not set or not a file")
    return path


def child_env() -> dict[str, str]:
    return {
        k: v for k, v in os.environ.items()
        if not any(w in k.upper() for w in _SECRET_WORDS) and k.upper() not in _PYTHON_VARS
    } | {"PYTHONNOUSERSITE": "1"}


def _tail(text: str) -> str:
    return text if len(text) <= LOG_MAX_CHARS else "[... cut ...]\n" + text[-LOG_MAX_CHARS:]


def _decode(raw: bytes | str | None) -> str:
    if raw is None:
        return ""
    return raw if isinstance(raw, str) else raw.decode("utf-8", errors="replace")


def run_blender(settings: Settings, scene_path: Path, out_path: Path) -> RunResult:
    """scene.json -> .glb. Raises BlenderUnavailable, or BlenderError with the log tail."""
    return run_script(settings, BUILD_SCRIPT, [scene_path, out_path], expect=[out_path], ok_prefix=OK_PREFIX,
                      cwd=out_path.parent)


def run_script(settings: Settings, script: Path, args: list[Path], *, expect: list[Path], ok_prefix: str,
               cwd: Path, timeout_s: float | None = None) -> RunResult:
    """Run one fixed script inside headless Blender with server-made path arguments only.

    Success = exit code 0, every `expect` file present and non-empty, and a last `<ok_prefix>{json}`
    line (its JSON = `counts`). `timeout_s` defaults to BLENDER_TIMEOUT_S. Raises BlenderUnavailable,
    BlenderError with the log tail, or BlenderStopped.
    """
    exe = blender_exe(settings)
    timeout = timeout_s if timeout_s is not None else settings.blender_timeout_s
    cmd = [
        str(exe), "-b", "--factory-startup", "-noaudio", "--python-exit-code", "1",
        "-P", str(script), "--", *(str(a) for a in args),
    ]
    # Own process group / session, so the whole tree can be killed on timeout or server stop.
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    started = time.perf_counter()
    with _lock:  # start + register under the lock: kill_all() never misses a run
        if _stopping:
            raise BlenderStopped("server stopping")
        try:
            proc = subprocess.Popen(
                cmd, shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=child_env(), cwd=cwd, **group,
            )
        except OSError as exc:
            raise BlenderError(f"could not start Blender: {type(exc).__name__}") from None
        _running.add(proc)
    timed_out = False
    try:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(proc)
            try:
                stdout, stderr = proc.communicate(timeout=KILL_WAIT_S)
            except subprocess.TimeoutExpired:  # pipes still held: give up on the output, not the worker
                stdout, stderr = b"", b""
    finally:
        if proc.poll() is None:  # left by an unexpected error (KeyboardInterrupt, MemoryError, ...)
            _kill_tree(proc)
        with _lock:
            _running.discard(proc)
            stopped = proc in _stopped
            _stopped.discard(proc)
    output = _tail(_decode(stdout) + _decode(stderr))
    if stopped:
        raise BlenderStopped("server stopping")
    if timed_out:
        raise BlenderError(f"timed out after {timeout} s", output)
    seconds = time.perf_counter() - started
    if proc.returncode != 0:
        raise BlenderError(f"exit code {proc.returncode}", output)
    if any(not f.is_file() or f.stat().st_size == 0 for f in expect):
        raise BlenderError("no output file", output)
    line = next((ln for ln in reversed(output.splitlines()) if ln.startswith(ok_prefix)), None)
    if line is None:
        raise BlenderError(f"no {ok_prefix.strip()} line", output)
    return RunResult(log=output, seconds=seconds, counts=json.loads(line[len(ok_prefix):]))
