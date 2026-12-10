"""Data retention: delete projects / jobs with their files; find old jobs and orphan files.

Rows go first, files after: a failed unlink leaves an orphan file (found by `orphans`), never a
dangling row. LLMCall rows stay as the cache (their job link becomes NULL).
"""
import logging
import re
import shutil
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.models import Document, Job, Project
from app.schemas.job import AnimStatus, JobState, RunStatus
from app.services import storage

log = logging.getLogger(__name__)


def _remove_files(data_dir: Path, rel_paths: list[str], job_ids: list[uuid.UUID]) -> int:
    """Delete files (relative to DATA_DIR) and the jobs' work dirs. Returns how many removals failed."""
    failed = 0
    for rel in rel_paths:
        try:
            storage.delete_file(data_dir, rel)
        except (OSError, storage.UnsafePathError):
            failed += 1
    for job_id in job_ids:  # leftover work/<job> dirs (tiles/, logs, ...)
        try:
            storage.delete_job_work(data_dir, job_id)
        except OSError:
            failed += 1
    return failed


_ANIM_BUSY = (AnimStatus.queued, AnimStatus.rendering)
_IDLE = (Job.run_status == RunStatus.idle) & Job.anim_status.not_in(_ANIM_BUSY)  # pipeline and render


def _busy(job: Job) -> bool:
    return job.run_status != RunStatus.idle or job.anim_status in _ANIM_BUSY


def _lock_idle(db: Session, job_ids: list[uuid.UUID]) -> bool:
    """Check all jobs are idle (pipeline and animation render) and keep them so until commit: the
    conditional UPDATE takes the write lock, so a run / render request or a worker's claim (all
    conditional UPDATEs too) waits for the delete. False (and rolled back) when one of them is busy."""
    if not job_ids:
        return True
    result = db.execute(update(Job).where(Job.id.in_(job_ids), _IDLE).values(run_status=RunStatus.idle))
    if result.rowcount != len(job_ids):
        db.rollback()
        return False
    db.expire_all()  # read artifact lists after the lock, not before
    return True


def purge_jobs(db: Session, settings: Settings, jobs: list[Job]) -> bool:
    """Delete jobs (artifact rows cascade) and their files. False, nothing deleted, if one is busy."""
    job_ids = [job.id for job in jobs]
    if not _lock_idle(db, job_ids):
        return False
    files = [a.path for job in jobs for a in job.artifacts]
    for job in jobs:
        db.delete(job)
    db.commit()
    if failed := _remove_files(settings.data_dir, files, job_ids):
        log.warning("job file cleanup failed", extra={"jobs": len(job_ids), "failed": failed})
    return True


def purge_project(db: Session, settings: Settings, project: Project) -> bool:
    """Delete a project (documents -> jobs -> artifacts cascade), its uploads and job files.
    False, nothing deleted, if one of its jobs is busy."""
    job_ids = [job.id for doc in project.documents for job in doc.jobs]
    if not _lock_idle(db, job_ids):
        return False
    jobs = [job for doc in project.documents for job in doc.jobs]  # again under the lock
    if any(_busy(job) for job in jobs):  # one added and queued in between
        db.rollback()
        return False
    job_ids = [job.id for job in jobs]
    files = [f"{storage.UPLOADS}/{doc.stored_name}" for doc in project.documents]
    files += [a.path for job in jobs for a in job.artifacts]
    project_id = str(project.id)
    db.delete(project)
    db.commit()
    if failed := _remove_files(settings.data_dir, files, job_ids):
        log.warning("project file cleanup failed", extra={"project_id": project_id, "failed": failed})
    return True


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)  # SQLite returns naive UTC values


def old_jobs(db: Session, days: int, now: datetime | None = None) -> list[Job]:
    """Idle jobs not updated for `days` days. Never a queued / running job (or render), and never one
    waiting for review (its human edits stay until the project is deleted)."""
    cutoff = (now or datetime.now(UTC)) - timedelta(days=days)
    idle = db.scalars(select(Job).where(_IDLE, Job.state != JobState.review).order_by(Job.updated_at))
    return [job for job in idle if _aware(job.updated_at) < cutoff]


@dataclass(frozen=True)
class Orphans:
    work_dirs: list[Path]  # work/<name> with no job row
    uploads: list[Path]  # uploads/<name> with no document row


def orphans(db: Session, data_dir: Path, days: int, now: datetime | None = None) -> Orphans:
    """Work dirs and upload files with no DB row, last modified more than `days` days ago."""
    cutoff = ((now or datetime.now(UTC)) - timedelta(days=days)).timestamp()
    job_ids = {str(job_id) for job_id in db.scalars(select(Job.id))}
    stored = set(db.scalars(select(Document.stored_name)))

    def entries(sub: str, name_re: re.Pattern) -> list[Path]:
        """Only names the server makes; anything else someone put under DATA_DIR is left alone."""
        folder = data_dir / sub
        if not folder.is_dir():
            return []
        return [p for p in sorted(folder.iterdir()) if name_re.fullmatch(p.name) and p.stat().st_mtime < cutoff]

    return Orphans(
        work_dirs=[p for p in entries(storage.WORK, _WORK_NAME_RE) if p.is_dir() and p.name not in job_ids],
        uploads=[p for p in entries(storage.UPLOADS, _UPLOAD_NAME_RE) if p.is_file() and p.name not in stored],
    )


_WORK_NAME_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")  # str(job uuid)
_UPLOAD_NAME_RE = re.compile(r"[0-9a-f]{32}\.(pdf|png|jpg)")  # storage.save_upload names


def remove_orphans(data_dir: Path, found: Orphans) -> int:
    """Delete what `orphans` found (paths re-checked under DATA_DIR). Returns how many removals failed."""
    failed = 0
    for path in found.work_dirs + found.uploads:
        try:
            target = storage.safe_join(data_dir, storage.rel_path(data_dir, path))
            shutil.rmtree(target) if target.is_dir() else target.unlink(missing_ok=True)
        except (OSError, ValueError):
            failed += 1
    return failed
