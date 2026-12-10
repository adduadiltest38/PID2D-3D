"""In-process job worker: background threads run queued jobs through the orchestrator.

The queue is the jobs table itself (`run_status`, `queued_at`), so queued work survives a restart.
Jobs that were `running` when the process stopped are queued again on start: every step is
re-runnable and the LLM cache makes the repeat cheap. `WORKER_CONCURRENCY` threads (default 1)
claim jobs with a conditional UPDATE, so one job never runs twice at the same time.
"""
import logging
import threading
import uuid

from sqlalchemy import select, update

from app.agents import orchestrator
from app.db.models import Job
from app.schemas.job import JobState, RunStatus
from app.services import blender_runner

log = logging.getLogger(__name__)

IDLE_WAIT_S = 2.0  # poll interval when nothing woke the worker
RESUMED_MSG = "Resumed after restart"
WORKER_ERROR_MSG = "Worker error."


class JobQueue:
    def __init__(self, app_state):
        """`app_state` = FastAPI app.state (settings, session_factory, llm_client; tests swap the client)."""
        self._state = app_state
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def recover(self) -> int:
        """Re-queue jobs left `running` by a stopped process. Returns how many."""
        with self._state.session_factory() as db:
            result = db.execute(
                update(Job).where(Job.run_status == RunStatus.running)
                .values(run_status=RunStatus.queued, message=RESUMED_MSG)
            )
            db.commit()
        return result.rowcount

    def start(self) -> None:
        blender_runner.allow_runs()
        recovered = self.recover()
        self._stop.clear()
        count = self._state.settings.worker_concurrency
        self._threads = [
            threading.Thread(target=self._loop, name=f"job-worker-{i}", daemon=True) for i in range(count)
        ]
        for thread in self._threads:
            thread.start()
        log.info("job worker started", extra={"threads": count, "recovered": recovered})

    def stop(self, timeout: float = 5.0) -> None:
        """Ask the threads to stop. A running Blender build is killed (no orphan process); other
        steps are not interrupted. Either way the job stays `running` and resumes on the next start."""
        self._stop.set()
        self._wake.set()
        blender_runner.kill_all()
        for thread in self._threads:
            thread.join(timeout)
        self._threads = []

    def notify(self) -> None:
        """A job was queued: wake an idle thread now instead of at the next poll."""
        self._wake.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                ran = self.run_next()
            except blender_runner.BlenderStopped:
                log.info("job worker stopped during a build; the job resumes on the next start")
                return
            except Exception:
                log.exception("job worker error")
                ran = False
            if not ran:
                self._wake.wait(IDLE_WAIT_S)
                self._wake.clear()

    def run_next(self) -> bool:
        """Claim and run the oldest queued job (blocks until its run ends). False if none queued."""
        job_id = self._claim()
        if job_id is None:
            return False
        state = self._state
        try:
            with state.session_factory() as db:
                job = db.get(Job, job_id)
                if job is not None:
                    orchestrator.run_job(db, state.settings, state.llm_client, job)
        except Exception:
            # The orchestrator handles step errors itself; this is a bug or a lost DB: never leave
            # the job stuck in `running`.
            error_id = uuid.uuid4().hex
            log.exception("job run crashed", extra={"job_id": str(job_id), "error_id": error_id})
            with state.session_factory() as db:
                db.execute(update(Job).where(Job.id == job_id).values(
                    state=JobState.failed, error=WORKER_ERROR_MSG, error_id=error_id,
                    run_status=RunStatus.idle, run_from=None,
                ))
                db.commit()
        return True

    def _claim(self) -> uuid.UUID | None:
        with self._state.session_factory() as db:
            while True:
                job_id = db.scalar(
                    select(Job.id).where(Job.run_status == RunStatus.queued)
                    .order_by(Job.queued_at, Job.created_at).limit(1)
                )
                if job_id is None:
                    return None
                result = db.execute(
                    update(Job).where(Job.id == job_id, Job.run_status == RunStatus.queued)
                    .values(run_status=RunStatus.running)
                )
                db.commit()
                if result.rowcount == 1:
                    return job_id
