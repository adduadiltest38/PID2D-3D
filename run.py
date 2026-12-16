"""Start PID_3D: check the environment, then serve the API and the web UI together.

The FastAPI backend also serves frontend/ at /, so one server runs both:
    python run.py              # check, then serve on http://127.0.0.1:8000
    python run.py --open       # ... and open the browser when the server is up
    python run.py --check      # only run the checks
    python run.py --install    # create backend/.venv if missing, install backend/requirements.txt, then serve
Stop with Ctrl+C.

Any Python can start this file: it re-runs itself with backend/.venv's Python.
"""
import argparse
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BACKEND = ROOT / "backend"
VENV = BACKEND / ".venv"
VENV_PY = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
REQUIREMENTS = BACKEND / "requirements.txt"
DEV_REQUIREMENTS = BACKEND / "requirements-dev.txt"
MIN_PYTHON = (3, 12)
_PIN_RE = re.compile(r"^\s*([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?\s*==\s*([^\s;#]+)")


class Report:
    def __init__(self):
        self.failed = False

    def ok(self, msg: str) -> None:
        print(f"  [ OK ] {msg}", flush=True)

    def warn(self, msg: str) -> None:
        print(f"  [WARN] {msg}", flush=True)

    def fail(self, msg: str) -> None:
        self.failed = True
        print(f"  [FAIL] {msg}", flush=True)


def in_venv() -> bool:
    return Path(sys.prefix).resolve() == VENV.resolve()


def pins(path: Path) -> list[tuple[str, str]]:
    """`name==version` lines (extras and `-r` includes ignored)."""
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        match = _PIN_RE.match(line)
        if match:
            out.append((match.group(1), match.group(2)))
    return out


def missing_pins(path: Path) -> list[str]:
    from importlib.metadata import PackageNotFoundError, version

    problems = []
    for name, wanted in pins(path):
        try:
            have = version(name)
        except PackageNotFoundError:
            problems.append(f"{name} (not installed, need {wanted})")
            continue
        if have != wanted:
            problems.append(f"{name} {have} (need {wanted})")
    return problems


def pip_install(requirements: Path) -> bool:
    print(f"  Installing {requirements.relative_to(ROOT)} ...")
    return subprocess.call([sys.executable, "-m", "pip", "install", "-r", str(requirements)]) == 0


def port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def find_blender() -> "str | None":  # quoted: this module must import on any old Python
    """Usual Blender install location on this OS (only a hint for BLENDER_PATH, never used by itself)."""
    import glob
    import shutil

    if sys.platform == "win32":
        base = os.environ.get("ProgramFiles", r"C:\Program Files")
        hits = sorted(glob.glob(os.path.join(base, "Blender Foundation", "Blender*", "blender.exe")))
    elif sys.platform == "darwin":
        hits = [p for p in ("/Applications/Blender.app/Contents/MacOS/Blender",
                            os.path.expanduser("~/Applications/Blender.app/Contents/MacOS/Blender"))
                if os.path.isfile(p)]
    else:
        hits = []
    return hits[-1] if hits else shutil.which("blender")


def check(args) -> Report:
    report = Report()
    print("Checking environment")

    # Python
    if sys.version_info >= MIN_PYTHON:
        report.ok(f"Python {sys.version.split()[0]} ({VENV.relative_to(ROOT)})")
    else:
        report.fail(f"Python {sys.version.split()[0]}; need {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+")

    # Backend packages
    problems = missing_pins(REQUIREMENTS)
    if problems and args.install:
        if pip_install(REQUIREMENTS):
            problems = missing_pins(REQUIREMENTS)
    if problems:
        report.fail("Packages missing or wrong version: " + ", ".join(problems)
                    + "\n         Fix: python run.py --install")
    else:
        report.ok(f"Packages: all {len(pins(REQUIREMENTS))} pins in backend/requirements.txt installed")
    if DEV_REQUIREMENTS.is_file() and missing_pins(DEV_REQUIREMENTS):
        report.warn("Dev tools (pytest, Playwright demos) not installed: only needed for tests "
                    "(pip install -r backend/requirements-dev.txt)")
    if report.failed:
        return report  # settings below need the packages

    # Settings (backend/.env)
    sys.path.insert(0, str(BACKEND))
    from pydantic import ValidationError

    from app.core.config import Settings

    env_file = BACKEND / ".env"
    if not env_file.is_file():
        report.warn("backend/.env missing: copy backend/.env.example to backend/.env and fill it in")
    try:
        settings = Settings()
    except ValidationError as exc:
        report.fail(f"Invalid settings (backend/.env or environment variables):\n{exc}")
        return report
    report.ok("Settings load (backend/.env)")

    if settings.openrouter_api_key.get_secret_value():
        report.ok("OPENROUTER_API_KEY is set")
    else:
        report.warn("OPENROUTER_API_KEY empty: extraction / validation will fail (UI and API still run)")
    if settings.openrouter_model_vision and settings.openrouter_model_text:
        report.ok(f"Models: vision {settings.openrouter_model_vision}, text {settings.openrouter_model_text}")
    else:
        report.warn("OPENROUTER_MODEL_VISION / OPENROUTER_MODEL_TEXT empty: LLM steps will fail")
    if settings.blender_path and Path(settings.blender_path).is_file():
        report.ok(f"Blender: {settings.blender_path}")
    else:
        found = find_blender()
        hint = f"\n         Found Blender, put this in backend/.env: BLENDER_PATH={found}" if found else ""
        report.warn("BLENDER_PATH not set or not a file: the 3D build step will fail (503)" + hint)

    # Frontend + data
    if (settings.frontend_dir / "index.html").is_file():
        report.ok(f"Frontend: {settings.frontend_dir.relative_to(ROOT)}")
    else:
        report.fail(f"Frontend not found: {settings.frontend_dir / 'index.html'}")
    try:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        probe = settings.data_dir / ".write_test"
        probe.write_bytes(b"")
        probe.unlink()
        report.ok(f"Data dir writable: {settings.data_dir}")
    except OSError as exc:
        report.fail(f"Data dir not writable: {settings.data_dir} ({type(exc).__name__})")

    # Port
    if port_free(args.host, args.port):
        report.ok(f"Port {args.port} free on {args.host}")
    else:
        report.fail(f"Port {args.port} on {args.host} is in use (server already running?). Use --port N")
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        report.warn(f"Host {args.host}: reachable from other machines and there is no login. Trusted networks only.")
    return report


def open_when_up(url: str) -> None:
    """Open the browser once the health endpoint answers (gives up after 60 s)."""
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{url}/api/v1/health", timeout=1):
                webbrowser.open(url)
                return
        except OSError:
            time.sleep(0.5)


def serve(args) -> None:
    import uvicorn

    url = f"http://{'127.0.0.1' if args.host in ('0.0.0.0', '::') else args.host}:{args.port}"
    print(f"\nPID_3D running: web UI {url}/  |  API docs {url}/docs  |  Ctrl+C to stop\n", flush=True)
    if args.open:
        threading.Thread(target=open_when_up, args=(url,), daemon=True).start()
    # Open live-twin streams (SSE) would hold Ctrl+C until they end; 3 s is enough for every other request.
    uvicorn.run("app.main:app", app_dir=str(BACKEND), host=args.host, port=args.port, timeout_graceful_shutdown=3)


def relaunch_in_venv(args) -> int:
    """Run this script again with backend/.venv's Python (creating the venv with --install)."""
    if not VENV_PY.is_file():
        if not args.install:
            print(f"backend/.venv not found. Create it and install packages with:\n  python {Path(__file__).name} --install")
            return 1
        if sys.version_info < MIN_PYTHON:
            print(f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ needed to create the venv (this is {sys.version.split()[0]}).")
            return 1
        print(f"Creating {VENV.relative_to(ROOT)} ...")
        if subprocess.call([sys.executable, "-m", "venv", str(VENV)]) != 0:
            return 1
    proc = subprocess.Popen([str(VENV_PY), str(Path(__file__).resolve()), *sys.argv[1:]])
    while True:
        try:
            return proc.wait()
        except KeyboardInterrupt:  # Ctrl+C reaches the child too; wait for its clean shutdown
            continue


def main() -> int:
    parser = argparse.ArgumentParser(description="Check the environment, then run PID_3D (API + web UI).")
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1, this machine only)")
    parser.add_argument("--port", type=int, default=8000, help="port (default 8000)")
    parser.add_argument("--open", action="store_true", help="open the web UI in the browser once it is up")
    parser.add_argument("--check", action="store_true", help="only run the checks, do not start the server")
    parser.add_argument("--install", action="store_true", help="create backend/.venv if missing and install requirements")
    args = parser.parse_args()

    if not in_venv():
        return relaunch_in_venv(args)

    report = check(args)
    if report.failed:
        print("\nNot started: fix the [FAIL] items above.")
        return 1
    if args.check:
        print("\nAll required checks passed.")
        return 0
    try:
        serve(args)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
