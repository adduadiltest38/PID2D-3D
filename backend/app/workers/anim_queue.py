"""Animation worker: one background thread renders queued animation clips, oldest first.

Separate from the job worker, so a render of several minutes never holds up the pipeline. The
queue is the jobs table (`anim_status`); a render left `rendering` by a stopped process is queued
again on start. Claims are conditional UPDATEs, like the job worker's.
"""
import logging
import threading
import uuid

from sqlalchemy import select, update

from app.db.models import Job
from app.pipeline import animation
from app.schemas.job import AnimStatus
from app.services import blender_runner

log = logging.getLogger(__name__)

IDLE_WAIT_S = 2.0


class AnimationQueue:
    def __init__(self, app_state):
        """`app_state` = FastAPI app.state (settings, session_factory)."""
        self._state = app_state
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def recover(self) -> int:
        """Re-queue renders left `rendering` by a stopped process. Returns how many."""
        with self._state.session_factory() as db:
            result = db.execute(
                update(Job).where(Job.anim_status == AnimStatus.rendering)
                .values(anim_status=AnimStatus.queued, anim_progress=0)
            )
            db.commit()
        return result.rowcount

    def start(self) -> None:
        """Call after the job worker's start (that one re-allows Blender runs)."""
        recovered = self.recover()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="anim-worker", daemon=True)
        self._thread.start()
        log.info("animation worker started", extra={"recovered": recovered})

    def stop(self, timeout: float = 5.0) -> None:
        """A running render is killed; the job stays `rendering` and is queued again on the next start."""
        self._stop.set()
        self._wake.set()
        blender_runner.kill_all()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def notify(self) -> None:
        self._wake.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                ran = self.run_next()
            except blender_runner.BlenderStopped:
                log.info("animation worker stopped during a render; it resumes on the next start")
                return
            except Exception:
                log.exception("animation worker error")
                ran = False
            if not ran:
                self._wake.wait(IDLE_WAIT_S)
                self._wake.clear()

    def run_next(self) -> bool:
        """Claim and render the oldest queued clip (blocks until done). False if none queued."""
        job_id = self._claim()
        if job_id is None:
            return False
        state = self._state

        def report(percent: int) -> None:
            with state.session_factory() as db:
                db.execute(update(Job).where(Job.id == job_id, Job.anim_status == AnimStatus.rendering)
                           .values(anim_progress=percent, updated_at=Job.updated_at))  # progress is not a job change
                db.commit()

        try:
            with state.session_factory() as db:
                job = db.get(Job, job_id)
                if job is not None:
                    animation.render_clip(db, state.settings, job, report)
        except Exception:
            # render_clip handles render errors itself; this is a bug or a lost DB: never leave it `rendering`.
            error_id = uuid.uuid4().hex
            log.exception("animation run crashed", extra={"job_id": str(job_id), "error_id": error_id})
            with state.session_factory() as db:
                db.execute(update(Job).where(Job.id == job_id).values(
                    anim_status=AnimStatus.failed, anim_error_id=error_id, anim_progress=0,
                ))
                db.commit()
        return True

    def _claim(self) -> uuid.UUID | None:
        with self._state.session_factory() as db:
            while True:
                job_id = db.scalar(
                    select(Job.id).where(Job.anim_status == AnimStatus.queued).order_by(Job.updated_at).limit(1)
                )
                if job_id is None:
                    return None
                result = db.execute(
                    update(Job).where(Job.id == job_id, Job.anim_status == AnimStatus.queued)
                    .values(anim_status=AnimStatus.rendering, anim_progress=0)
                )
                db.commit()
                if result.rowcount == 1:
                    return job_id
