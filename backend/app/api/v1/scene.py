import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.v1.graph import artifact_text
from app.api.v1.jobs import get_idle_job, get_job_or_404
from app.core.config import Settings, get_app_settings
from app.core.ratelimit import RATE_LIMITED, rate_limit
from app.db.models import Job
from app.db.session import get_db
from app.pipeline.scene_builder import SCENE, LayoutStateError, lay_out
from app.schemas.job import JobOut
from app.schemas.scene import SceneSpec

router = APIRouter(prefix="/jobs", tags=["scene"])


@router.post(
    "/{job_id}/layout",
    response_model=JobOut,
    dependencies=[Depends(rate_limit("step"))],
    responses={
        404: {"description": "Job not found"},
        409: {"description": "Job graph is not approved (or the job failed in another step)"},
        500: {"description": "Layout failed (job set to failed; re-run allowed)"},
        **RATE_LIMITED,
    },
)
def layout_job(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Job:
    """Approved graph -> scene.json (`approved -> laid_out`); re-run rebuilds it.
    Debug step: synchronous (the UI uses `POST /run`)."""
    job = get_idle_job(db, job_id)
    try:
        lay_out(db, settings, job)
    except LayoutStateError:
        raise HTTPException(status.HTTP_409_CONFLICT, "Job cannot be laid out in its current state.") from None
    return job


@router.get("/{job_id}/scene", response_model=SceneSpec, responses={404: {"description": "Job or scene not found"}})
def get_scene(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> SceneSpec:
    get_job_or_404(db, job_id)
    text = artifact_text(db, settings, job_id, SCENE)
    if text is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Scene not found.")
    return SceneSpec.model_validate_json(text)
