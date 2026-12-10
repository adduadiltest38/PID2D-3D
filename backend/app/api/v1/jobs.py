import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.agents import orchestrator
from app.core.config import Settings, get_app_settings
from app.core.ratelimit import RATE_LIMITED, rate_limit
from app.db.models import Artifact, Document, Job
from app.db.session import get_db
from app.pipeline.ingest import IngestStateError, ingest
from app.schemas.job import ArtifactKindOut, JobCreate, JobOut, JobState, RunStatus, Step
from app.services import retention, storage

router = APIRouter(prefix="/jobs", tags=["jobs"])


def get_job_or_404(db: Session, job_id: uuid.UUID) -> Job:
    job = db.get(Job, job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found.")
    return job


def get_idle_job(db: Session, job_id: uuid.UUID) -> Job:
    """For endpoints that change a job: refused (409) while the worker has it queued or running."""
    job = get_job_or_404(db, job_id)
    if job.run_status != RunStatus.idle:
        raise HTTPException(status.HTTP_409_CONFLICT, "Job is queued or running; wait until it finishes.")
    return job


@router.post("", response_model=JobOut, status_code=status.HTTP_201_CREATED)
def create_job(body: JobCreate, db: Session = Depends(get_db)) -> Job:
    if db.get(Document, body.document_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found.")
    job = Job(document_id=body.document_id, state=JobState.uploaded)
    db.add(job)
    db.commit()
    return job


@router.get("", response_model=list[JobOut])
def list_jobs(document_id: uuid.UUID | None = None, db: Session = Depends(get_db)) -> list[Job]:
    query = select(Job).order_by(Job.created_at.desc())
    if document_id is not None:
        query = query.where(Job.document_id == document_id)
    return list(db.scalars(query))


@router.get("/{job_id}", response_model=JobOut)
def get_job(job_id: uuid.UUID, db: Session = Depends(get_db)) -> Job:
    return get_job_or_404(db, job_id)


@router.delete(
    "/{job_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"description": "Job not found"}, 409: {"description": "Job is queued or running"}},
)
def delete_job(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    """Job rows (artifacts, and LLM call records' job link) + its files + work dir; the document stays."""
    job = get_idle_job(db, job_id)
    if not retention.purge_jobs(db, settings, [job]):  # queued in the meantime
        raise HTTPException(status.HTTP_409_CONFLICT, "Job is queued or running; wait until it finishes.")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{job_id}/ingest",
    response_model=JobOut,
    dependencies=[Depends(rate_limit("step"))],
    responses={
        404: {"description": "Job not found"},
        409: {"description": "Job state does not allow ingest"},
        500: {"description": "Ingest failed (job set to failed)"},
        **RATE_LIMITED,
    },
)
def ingest_job(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Job:
    """Debug step: runs synchronously. The UI uses `POST /jobs/{id}/run`."""
    job = get_idle_job(db, job_id)
    try:
        ingest(db, settings, job)
    except IngestStateError:
        raise HTTPException(status.HTTP_409_CONFLICT, "Job cannot be ingested in its current state.") from None
    return job


_RUN_RESPONSES = {
    404: {"description": "Job not found"},
    409: {"description": "Job is queued / running, waiting for review, built (run), or not that far (rerun)"},
    **RATE_LIMITED,
}
_RUN_LIMIT = [Depends(rate_limit("run"))]


@router.post(
    "/{job_id}/run", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED,
    dependencies=_RUN_LIMIT, responses=_RUN_RESPONSES,
)
def run_job(job_id: uuid.UUID, request: Request, db: Session = Depends(get_db)) -> Job:
    """Queue the pipeline from where the job is (a failed step is retried). The worker runs it
    until the graph waits for review, or the model is built. Poll `GET /jobs/{id}`."""
    return _queue(request, db, job_id, None)


@router.post(
    "/{job_id}/rerun", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED,
    dependencies=_RUN_LIMIT, responses=_RUN_RESPONSES,
)
def rerun_job(
    job_id: uuid.UUID,
    request: Request,
    from_step: Step = Query(alias="from"),
    db: Session = Depends(get_db),
) -> Job:
    """Queue a run from `from`: outputs of that step and later ones are dropped (review edits too,
    from `validate` or earlier); earlier artifacts and cached LLM replies are reused."""
    return _queue(request, db, job_id, from_step)


def _queue(request: Request, db: Session, job_id: uuid.UUID, from_step: Step | None) -> Job:
    job = get_job_or_404(db, job_id)
    try:
        orchestrator.request_run(db, job, from_step)
    except orchestrator.RunRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    request.app.state.job_queue.notify()
    return job


@router.get("/{job_id}/artifacts", response_model=list[ArtifactKindOut], responses={404: {"description": "Job not found"}})
def list_artifacts(job_id: uuid.UUID, db: Session = Depends(get_db)) -> list[ArtifactKindOut]:
    get_job_or_404(db, job_id)
    rows = db.execute(
        select(Artifact.kind, func.count())
        .where(Artifact.job_id == job_id)
        .group_by(Artifact.kind)
        .order_by(Artifact.kind)
    )
    return [ArtifactKindOut(kind=kind, count=count) for kind, count in rows]


@router.get(
    "/{job_id}/page/{n}.png",
    response_class=FileResponse,
    responses={200: {"content": {"image/png": {}}}, 404: {"description": "Job or page not found"}},
)
def get_page_image(
    job_id: uuid.UUID,
    n: int,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> FileResponse:
    """Page image by job id + page number; the file is located via its Artifact row only."""
    get_job_or_404(db, job_id)
    artifact = db.scalar(
        select(Artifact).where(
            Artifact.job_id == job_id,
            Artifact.kind == "page",
            Artifact.path == f"{storage.WORK}/{job_id}/page_{n}.png",
        )
    )
    path = storage.safe_join(settings.data_dir, artifact.path) if artifact else None
    if path is None or not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Page not found.")
    return FileResponse(path, media_type="image/png")
