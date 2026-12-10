"""Data retention: delete idle jobs not updated for N days, plus orphan files under DATA_DIR.

Run from backend/ while the dev server is NOT running (it works on the dev DB from backend/.env):
  .venv/Scripts/python.exe -m tools.cleanup --days 30          # dry run: lists what would go
  .venv/Scripts/python.exe -m tools.cleanup --days 30 --yes    # deletes

Old job = run_status idle, not waiting for review, updated_at older than N days: its rows and work dir go;
the uploaded document and the project stay (delete the project for those). Orphans = work dirs and
upload files with no DB row (left by a failed unlink), last modified more than N days ago.
LLM call rows stay: they are the reply cache.
"""
import argparse
import sys
import urllib.error
import urllib.request

from app.core.config import get_settings
from app.db.session import init_db
from app.services import retention, storage

SERVER_HEALTH = "http://127.0.0.1:8000/api/v1/health"


def server_running() -> bool:
    """Any HTTP answer (an error status too) means something serves :8000. Only that port is
    probed: a server started on another port is not detected."""
    try:
        with urllib.request.urlopen(SERVER_HEALTH, timeout=1):
            return True
    except urllib.error.HTTPError:
        return True
    except OSError:
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--days", type=int, required=True, help="age in days (>= 1)")
    parser.add_argument("--yes", action="store_true", help="really delete (default: dry run)")
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days must be >= 1")
    if server_running():
        print("The dev server is running on :8000. Stop it first (its worker may pick up a job being deleted).")
        return 2

    settings = get_settings()
    engine, session_factory = init_db(settings)
    try:
        with session_factory() as db:
            jobs = retention.old_jobs(db, args.days)
            found = retention.orphans(db, settings.data_dir, args.days)
            print(f"Old idle jobs (> {args.days} days): {len(jobs)}")
            for job in jobs:
                print(f"  job {job.id}  state={job.state}  updated={job.updated_at:%Y-%m-%d}")
            print(f"Orphan work dirs: {len(found.work_dirs)}, orphan uploads: {len(found.uploads)}")
            for path in found.work_dirs + found.uploads:
                print(f"  {storage.rel_path(settings.data_dir, path)}")
            if not args.yes:
                print("Dry run: nothing deleted. Add --yes to delete.")
                return 0
            if not retention.purge_jobs(db, settings, jobs):
                print("A job was queued meanwhile: nothing deleted. Run again.")
                return 1
            failed = retention.remove_orphans(settings.data_dir, found)
            print(f"Deleted {len(jobs)} job(s), {len(found.work_dirs) + len(found.uploads) - failed} orphan(s)"
                  + (f"; {failed} removal(s) failed" if failed else "") + ".")
            return 1 if failed else 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
