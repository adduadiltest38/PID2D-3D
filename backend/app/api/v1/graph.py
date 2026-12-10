import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.llm_client import LLMClient
from app.api.v1.jobs import get_idle_job, get_job_or_404
from app.core.config import Settings, get_app_settings
from app.core.ratelimit import RATE_LIMITED, rate_limit
from app.db.models import Artifact, Job
from app.db.session import get_db
from app.pipeline.extract import GRAPH_RAW, ExtractStateError, extract
from app.pipeline.review import ApprovalBlocked, ReviewStateError, approve, save_review
from app.pipeline.validate import GRAPH_REVIEWED, GRAPH_VALIDATED, ISSUES, ValidateStateError, validate
from app.schemas.graph import PIDGraph
from app.schemas.job import JobOut
from app.schemas.validation import ValidationReport
from app.services import storage

router = APIRouter(prefix="/jobs", tags=["graph"])


def get_llm_client(request: Request) -> LLMClient:
    """Dependency: the app's shared LLM client (tests swap in one with a mocked transport)."""
    return request.app.state.llm_client


@router.post(
    "/{job_id}/extract",
    response_model=JobOut,
    dependencies=[Depends(rate_limit("step"))],
    responses={
        404: {"description": "Job not found"},
        409: {"description": "Job not ingested, or past extraction"},
        500: {"description": "Extraction failed (job set to failed; reason in job.error)"},
        **RATE_LIMITED,
    },
)
def extract_job(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    llm: LLMClient = Depends(get_llm_client),
) -> Job:
    """Debug step: synchronous (the UI uses `POST /run`)."""
    job = get_idle_job(db, job_id)
    try:
        extract(db, settings, llm, job)
    except ExtractStateError:
        raise HTTPException(status.HTTP_409_CONFLICT, "Job cannot be extracted in its current state.") from None
    return job


@router.post(
    "/{job_id}/validate",
    response_model=JobOut,
    dependencies=[Depends(rate_limit("step"))],
    responses={
        404: {"description": "Job not found"},
        409: {"description": "Job has no extracted graph, or its state does not allow validation"},
        500: {"description": "Validation failed (job set to failed)"},
        **RATE_LIMITED,
    },
)
def validate_job(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    llm: LLMClient = Depends(get_llm_client),
) -> Job:
    """Rules + LLM fixes + dimensions; job ends in `review`. Debug step: synchronous (the UI uses `POST /run`)."""
    job = get_idle_job(db, job_id)
    try:
        validate(db, settings, llm, job)
    except ValidateStateError:
        raise HTTPException(status.HTTP_409_CONFLICT, "Job cannot be validated in its current state.") from None
    return job


def artifact_text(db: Session, settings: Settings, job_id: uuid.UUID, kind: str) -> str | None:
    """Contents of a job's artifact file, located via its Artifact row only."""
    artifact = db.scalar(select(Artifact).where(Artifact.job_id == job_id, Artifact.kind == kind))
    path = storage.safe_join(settings.data_dir, artifact.path) if artifact else None
    return path.read_text(encoding="utf-8") if path is not None and path.is_file() else None


LATEST_GRAPH_KINDS = (GRAPH_REVIEWED, GRAPH_VALIDATED, GRAPH_RAW)


def latest_graph_text(db: Session, settings: Settings, job_id: uuid.UUID, kinds=LATEST_GRAPH_KINDS) -> str | None:
    """The first graph artifact present, in `kinds` order (default: reviewed, validated, raw)."""
    return next((t for kind in kinds if (t := artifact_text(db, settings, job_id, kind)) is not None), None)


@router.get("/{job_id}/graph", response_model=PIDGraph, responses={404: {"description": "Job or graph not found"}})
def get_graph(
    job_id: uuid.UUID,
    stage: Literal["latest", "raw", "validated", "reviewed"] = "latest",
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> PIDGraph:
    """`latest` = reviewed graph if there is one, else validated, else the raw extracted graph."""
    get_job_or_404(db, job_id)
    kinds = {
        "raw": [GRAPH_RAW], "validated": [GRAPH_VALIDATED], "reviewed": [GRAPH_REVIEWED],
        "latest": LATEST_GRAPH_KINDS,
    }[stage]
    text = latest_graph_text(db, settings, job_id, kinds)
    if text is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Graph not found.")
    return PIDGraph.model_validate_json(text)


@router.get(
    "/{job_id}/issues", response_model=ValidationReport, responses={404: {"description": "Job or issues not found"}}
)
def get_issues(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> ValidationReport:
    """Rule findings, validator fixes and LLM step status from the last validation."""
    get_job_or_404(db, job_id)
    text = artifact_text(db, settings, job_id, ISSUES)
    if text is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Issues not found.")
    return ValidationReport.model_validate_json(text)


@router.put(
    "/{job_id}/graph",
    response_model=ValidationReport,
    dependencies=[Depends(rate_limit("edit"))],
    responses={
        404: {"description": "Job not found"},
        409: {"description": "Job is not waiting for review"},
        422: {"description": "Graph does not pass the PIDGraph schema"},
        **RATE_LIMITED,
    },
)
def put_graph(
    job_id: uuid.UUID,
    graph: PIDGraph,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> ValidationReport:
    """Save the human-edited graph (validated graph kept); rules re-run, the new report is returned."""
    job = get_idle_job(db, job_id)
    try:
        return save_review(db, settings, job, graph)
    except ReviewStateError:
        raise HTTPException(status.HTTP_409_CONFLICT, "Graph can only be edited while the job is in review.") from None


@router.post(
    "/{job_id}/approve",
    response_model=JobOut,
    dependencies=[Depends(rate_limit("edit"))],
    responses={
        404: {"description": "Job not found"},
        409: {"description": "Job is not in review, or the graph still has blocking (error) issues"},
        **RATE_LIMITED,
    },
)
def approve_job(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Job:
    """`review -> approved` when the latest graph has no `error` issues."""
    job = get_idle_job(db, job_id)
    try:
        return approve(db, settings, job)
    except ReviewStateError:
        raise HTTPException(status.HTTP_409_CONFLICT, "Job is not waiting for review.") from None
    except ApprovalBlocked as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"Fix {len(exc.issues)} blocking issue(s) before approving."
        ) from None
