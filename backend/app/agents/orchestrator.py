"""Orchestrator: job state machine + one pipeline run.

States: uploaded -> ingested -> extracted -> validated -> review (pause for the human)
-> approved -> laid_out -> built; any step -> failed. A run executes steps until the job waits for
review, is built, or fails. The step functions keep their own state checks and outputs; this
module picks the next step and records step / progress / message / error id on the job.
"""
import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.agents.llm_client import LLMClient
from app.core.config import Settings
from app.db.models import Job
from app.pipeline.build import build_model
from app.pipeline.extract import GRAPH_RAW, extract
from app.pipeline.ingest import ingest
from app.pipeline.scene_builder import ANIMATION, BUILD_LOG, MODEL, SCENE, lay_out
from app.pipeline.validate import GRAPH_REVIEWED, GRAPH_VALIDATED, ISSUES, validate
from app.schemas.job import JobState, RunStatus, Step
from app.services import storage
from app.services.blender_runner import BlenderUnavailable

log = logging.getLogger(__name__)

S = JobState
STEPS = list(Step)
ORDER = [S.uploaded, S.ingested, S.extracted, S.validated, S.review, S.approved, S.laid_out, S.built]
ENTRY = {  # state a step starts from
    Step.ingest: S.uploaded, Step.extract: S.ingested, Step.validate: S.extracted,
    Step.layout: S.approved, Step.build: S.laid_out,
}
NEXT = {  # step that follows a state; review (human) and built have none
    S.uploaded: Step.ingest, S.ingested: Step.extract, S.extracted: Step.validate,
    S.validated: Step.validate,  # crash between validate's two commits
    S.approved: Step.layout, S.laid_out: Step.build,
}
OUTPUTS = {  # artifact kinds a step writes; a rerun drops them for that step and every later one
    Step.ingest: ("ingest", "page", "tile"), Step.extract: (GRAPH_RAW,),
    Step.validate: (GRAPH_VALIDATED, GRAPH_REVIEWED, ISSUES), Step.layout: (SCENE,), Step.build: (MODEL, BUILD_LOG, ANIMATION),
}
SPAN = {  # percent of the whole pipeline each step covers
    Step.ingest: (0, 10), Step.extract: (10, 60), Step.validate: (60, 75), Step.layout: (75, 85), Step.build: (85, 100),
}
LABEL = {
    Step.ingest: "Reading drawing", Step.extract: "Extracting symbols", Step.validate: "Checking graph",
    Step.layout: "Laying out 3D", Step.build: "Building 3D model",
}
QUEUED_MSG, WAITING_MSG, DONE_MSG = "Queued", "Waiting for review", "Done"
BLENDER_MISSING_MSG = "3D builder not available."
STEP_FAILED_MSG = "Pipeline step failed."


class RunRefused(Exception):
    """`run` / `rerun` is not possible now; the message is safe for clients."""


def _now() -> datetime:
    return datetime.now(UTC)


def effective_state(job: Job) -> JobState:
    """Pipeline position; a failed job counts as the start state of the step that failed.

    Read from the job's artifacts (each step deletes its own outputs before it starts), so a
    failure from a debug step endpoint is placed right too.
    """
    if job.state != S.failed:
        return S(job.state)
    kinds = {a.kind for a in job.artifacts}
    if SCENE in kinds:
        return S.laid_out
    if GRAPH_VALIDATED in kinds:
        return S.approved  # layout only runs on an approved graph
    if GRAPH_RAW in kinds:
        return S.extracted
    if "ingest" in kinds:
        return S.ingested
    return S.uploaded


def next_step(job: Job) -> Step | None:
    return NEXT.get(effective_state(job))


def rerun_steps(job: Job) -> list[Step]:
    """Steps a rerun may start from: every step whose start state the job has reached."""
    reached = ORDER.index(effective_state(job))
    return [s for s in STEPS if ORDER.index(ENTRY[s]) <= reached]


def request_run(db: Session, job: Job, from_step: Step | None = None) -> None:
    """Queue a run (a rerun when `from_step` is set). Raises RunRefused.

    Conditional UPDATE on (idle, unchanged state): of two concurrent requests only one queues.
    """
    if job.run_status != RunStatus.idle:
        raise RunRefused("Job is already queued or running.")
    if from_step is None and next_step(job) is None:
        raise RunRefused(
            "Job is waiting for review." if effective_state(job) == S.review else "Job is already built; use rerun."
        )
    if from_step is not None and from_step not in rerun_steps(job):
        raise RunRefused(f"Job cannot be re-run from {from_step} in its current state.")
    values = {"run_status": RunStatus.queued, "run_from": from_step, "queued_at": _now(), "message": QUEUED_MSG}
    if from_step is not None:
        values["progress"] = SPAN[from_step][0]
    result = db.execute(
        update(Job).where(Job.id == job.id, Job.run_status == RunStatus.idle, Job.state == job.state).values(**values)
    )
    db.commit()
    if result.rowcount != 1:
        raise RunRefused("Job is already queued or running.")
    db.refresh(job)
    log.info("run queued", extra={"job_id": str(job.id), "from": from_step})


def run_job(db: Session, settings: Settings, client: LLMClient, job: Job) -> None:
    """Run a claimed job (run_status `running`) until review, built or failed; then back to idle."""
    ok = True
    if job.run_from:
        from_step = Step(job.run_from)
        try:
            _reset(db, settings, job, from_step)
        except Exception as exc:
            _fail(db, job, from_step, exc)
            ok = False
    # A job that starts out failed retries its failed step; a failure in this run ends it.
    while ok and (step := next_step(job)) is not None:
        ok = _run_step(db, settings, client, job, step)

    job.run_status, job.run_from = RunStatus.idle, None
    if job.state == S.review:
        job.progress, job.message = SPAN[Step.validate][1], WAITING_MSG
    elif job.state == S.built:
        job.progress, job.message = 100, DONE_MSG
    db.commit()
    log.info("run finished", extra={"job_id": str(job.id), "state": job.state, "error_id": job.error_id})


def _reset(db: Session, settings: Settings, job: Job, from_step: Step) -> None:
    """Drop the outputs of `from_step` and every later step; job goes back to that step's start state."""
    kinds = {k for s in STEPS[STEPS.index(from_step):] for k in OUTPUTS[s]}
    for artifact in [a for a in job.artifacts if a.kind in kinds]:
        storage.delete_file(settings.data_dir, artifact.path)
        db.delete(artifact)
    job.state, job.error, job.error_id, job.run_from = ENTRY[from_step], None, None, None
    job.step, job.progress = None, SPAN[from_step][0]
    db.commit()
    db.refresh(job)  # artifacts list without the deleted rows


def _run_step(db: Session, settings: Settings, client: LLMClient, job: Job, step: Step) -> bool:
    """Run one step; False when it failed (job is then `failed` with an error id)."""
    start, end = SPAN[step]
    if job.state == S.failed:
        job.state = ENTRY[step]  # retry: the failed step starts over from its own start state
    job.step, job.progress, job.message, job.error, job.error_id = step, start, LABEL[step], None, None
    db.commit()

    def on_extract_progress(page_index: int, page_count: int, done: int, total: int) -> None:
        job.progress = round(start + (end - start) * (page_index + done / total) / page_count)
        page = f"page {page_index + 1}/{page_count}, " if page_count > 1 else ""
        job.message = f"{LABEL[step]} ({page}call {done}/{total})"
        db.commit()

    try:
        if step == Step.ingest:
            ingest(db, settings, job)
        elif step == Step.extract:
            extract(db, settings, client, job, on_progress=on_extract_progress)
        elif step == Step.validate:
            validate(db, settings, client, job)
        elif step == Step.layout:
            lay_out(db, settings, job)
        else:
            build_model(db, settings, job)
    except Exception as exc:
        _fail(db, job, step, exc)
        return False
    # Steps add Artifact rows without touching `job.artifacts`: reload before the next step reads it.
    db.expire(job)
    job.progress, job.message = end, LABEL[step]
    db.commit()
    return True


def _fail(db: Session, job: Job, step: Step, exc: Exception) -> None:
    """Job -> failed with an error id; the traceback goes to the server log under the same id."""
    db.rollback()
    error_id = uuid.uuid4().hex
    log.error(
        "pipeline step failed", exc_info=(type(exc), exc, exc.__traceback__),
        extra={"job_id": str(job.id), "step": step, "error_id": error_id},
    )
    if job.state != S.failed:  # refused before touching the job (state check, Blender missing)
        job.state = S.failed
        job.error = BLENDER_MISSING_MSG if isinstance(exc, BlenderUnavailable) else STEP_FAILED_MSG
    job.step, job.error_id, job.message = step, error_id, f"{LABEL[step]} failed"
    db.commit()
