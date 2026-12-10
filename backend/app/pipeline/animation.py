"""Animation clip: a built job's model as an MP4 download (headless Blender, hero_anim.py in orbit mode:
the finished model with tag labels, the camera makes one full turn).

`request_render` queues it (conditional UPDATE); the animation worker claims it and calls
`render_clip`, one render at a time (minutes on a CPU). The job's scene.json and page image are
copied into a temp dir, Blender renders the frames there, and the finished MP4 moves
into the job's work dir only if the job still has the same model: a re-layout / rebuild during the
render makes the clip stale and it is thrown away. Progress = frames rendered, counted in the temp dir.
"""
import json
import logging
import shutil
import tempfile
import threading
import uuid
from collections.abc import Callable
from pathlib import Path

from PIL import Image
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import BACKEND_DIR, Settings
from app.db.models import Artifact, Job
from app.pipeline.scene_builder import ANIMATION, ANIMATION_FILE, MODEL, SCENE
from app.schemas.job import AnimStatus, JobState, RunStatus
from app.services import blender_runner, storage

log = logging.getLogger(__name__)

ANIM_SCRIPT = BACKEND_DIR / "blender" / "hero_anim.py"
OK_PREFIX = "HERO_OK "
PAGE_FILE = "page_1.png"
CLIP_FRAMES = 240  # hero_anim.py ORBIT_END
RENDER_SHARE = 95  # percent of the progress bar for the frames; the MP4 encode takes the rest
PROGRESS_POLL_S = 2.0
BUSY = (AnimStatus.queued, AnimStatus.rendering)


class AnimationStateError(Exception):
    """No clip possible now (not built, no model, or the pipeline has the job); message is safe for clients."""


def _artifact(job: Job, kind: str) -> Artifact | None:
    return next((a for a in job.artifacts if a.kind == kind), None)


def status(job: Job) -> str:
    """Client status: queued / rendering / ready / failed / none."""
    if job.anim_status in BUSY:
        return job.anim_status
    if _artifact(job, ANIMATION) is not None:
        return "ready"
    return "failed" if job.anim_status == AnimStatus.failed else "none"


def request_render(db: Session, job: Job) -> None:
    """Queue a clip render unless one is ready or already queued / rendering. Raises AnimationStateError."""
    if job.state != JobState.built or _artifact(job, MODEL) is None:
        raise AnimationStateError("Job has no built model yet.")
    if job.run_status != RunStatus.idle:
        raise AnimationStateError("Job is queued or running; wait until it finishes.")
    if _artifact(job, ANIMATION) is not None:
        return
    db.execute(
        update(Job).where(Job.id == job.id, Job.anim_status.not_in(BUSY))
        .values(anim_status=AnimStatus.queued, anim_progress=0, anim_error_id=None)
    )
    db.commit()
    db.refresh(job)


def _watch_frames(frames: Path, report: Callable[[int], None], stop: threading.Event) -> None:
    """Report frame progress until `stop` (runs beside Blender in its own thread)."""
    last = -1
    while not stop.wait(PROGRESS_POLL_S):
        done = sum(1 for _ in frames.glob("f_*.png")) if frames.is_dir() else 0
        percent = min(RENDER_SHARE, done * RENDER_SHARE // CLIP_FRAMES)
        if percent != last:
            last = percent
            try:
                report(percent)
            except Exception:  # progress is cosmetic: never break the render over it
                log.warning("animation progress update failed", exc_info=True)


def _inputs(settings: Settings, job: Job, tmp: Path) -> list[Path]:
    """Copy scene + page into `tmp`, write hero.json (orbit mode, mp4 only); returns the script's arguments."""
    scene_artifact = _artifact(job, SCENE)
    if scene_artifact is None:
        raise AnimationStateError("Job has no scene.")
    work = storage.job_work_dir(settings.data_dir, job.id)
    scene = tmp / "scene.json"
    page = tmp / "page.png"
    shutil.copyfile(storage.safe_join(settings.data_dir, scene_artifact.path), scene)
    shutil.copyfile(work / PAGE_FILE, page)
    with Image.open(page) as img:
        page_size = img.size
    hero = tmp / "hero.json"
    hero.write_text(json.dumps({
        "page_size": list(page_size), "anchors": {}, "stills": None,
        "mode": "orbit", "samples": settings.animation_samples, "formats": ["mp4"],
    }), encoding="utf-8")
    out = tmp / "out"
    out.mkdir()
    return [scene, page, hero, out]


def render_clip(db: Session, settings: Settings, job: Job, report: Callable[[int], None]) -> bool:
    """Render a claimed job's clip (anim_status `rendering`) and store it as the `animation` artifact.

    True = stored; False = stale (model changed or job gone during the render), nothing stored.
    The job goes back to `idle`, or `failed` with an error id (traceback logged under it).
    BlenderStopped passes through: the job stays `rendering` and is queued again on the next start.
    """
    model = _artifact(job, MODEL)
    model_version = _version(model)
    stop = threading.Event()
    tmp = Path(tempfile.mkdtemp(prefix="anim_"))
    try:
        if job.state != JobState.built or model_version is None:
            raise AnimationStateError("Job has no built model.")
        args = _inputs(settings, job, tmp)
        out = args[-1]
        watcher = threading.Thread(target=_watch_frames, args=(out / "frames", report, stop),
                                   name="anim-progress", daemon=True)
        watcher.start()
        try:
            result = blender_runner.run_script(
                settings, ANIM_SCRIPT, args, expect=[out / "hero.mp4"], ok_prefix=OK_PREFIX,
                cwd=tmp, timeout_s=settings.animation_timeout_s,
            )
        finally:
            stop.set()
            watcher.join()
        return _store(db, settings, job, model_version, out / "hero.mp4", result.seconds)
    except blender_runner.BlenderStopped:
        raise
    except Exception as exc:
        db.rollback()
        error_id = uuid.uuid4().hex
        reason = exc.log[-3000:] if isinstance(exc, blender_runner.BlenderError) else ""
        log.error("animation render failed", exc_info=(type(exc), exc, exc.__traceback__),
                  extra={"job_id": str(job.id), "error_id": error_id, "reason": reason})
        db.execute(update(Job).where(Job.id == job.id).values(
            anim_status=AnimStatus.failed, anim_error_id=error_id, anim_progress=0,
        ))
        db.commit()
        return False
    finally:
        # Not a `with TemporaryDirectory`: a cleanup error (a file still held on Windows) after the
        # clip is stored must not turn into a failed render.
        shutil.rmtree(tmp, ignore_errors=True)


def _version(model: Artifact | None) -> tuple | None:
    """Identity of one build's model row: SQLite reuses a deleted row's id, so the id alone is not enough."""
    return (model.id, model.created_at) if model else None


def _store(db: Session, settings: Settings, job: Job, model_version: tuple, clip: Path, seconds: float) -> bool:
    """Move the clip into the work dir if the job still has the model the render started from.

    The UPDATE first takes SQLite's write lock, so a rebuild (which deletes the model row) cannot
    slip in between the check and the insert.
    """
    claimed = db.execute(
        update(Job).where(Job.id == job.id, Job.anim_status == AnimStatus.rendering)
        .values(anim_status=AnimStatus.idle, anim_progress=100)
    ).rowcount == 1
    row = db.execute(  # columns, not the ORM row: the session's identity map would return stale values
        select(Artifact.id, Artifact.created_at).where(Artifact.job_id == job.id, Artifact.kind == MODEL)
    ).first()
    current = tuple(row) if row else None
    if not claimed or current != model_version:
        db.commit()  # idle again (when the row still exists); nothing stored
        log.info("animation discarded (model changed during the render)", extra={"job_id": str(job.id)})
        return False
    for old in db.scalars(select(Artifact).where(Artifact.job_id == job.id, Artifact.kind == ANIMATION)):
        storage.delete_file(settings.data_dir, old.path)
        db.delete(old)
    path = storage.job_work_dir(settings.data_dir, job.id) / ANIMATION_FILE
    shutil.move(clip, path)
    db.add(Artifact(job_id=job.id, kind=ANIMATION, path=storage.rel_path(settings.data_dir, path)))
    db.commit()
    log.info("animation done", extra={
        "job_id": str(job.id), "bytes": path.stat().st_size, "seconds": round(seconds, 1),
    })
    return True
