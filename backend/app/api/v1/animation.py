import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.v1.jobs import get_job_or_404
from app.api.v1.models3d import download_name
from app.core.config import Settings, get_app_settings
from app.core.ratelimit import RATE_LIMITED, rate_limit
from app.db.models import Artifact, Job
from app.db.session import get_db
from app.pipeline import animation
from app.pipeline.scene_builder import ANIMATION
from app.schemas.job import AnimationOut
from app.services import blender_runner, storage

router = APIRouter(prefix="/jobs", tags=["animation"])

MP4_MIME = "video/mp4"


def _out(job: Job) -> AnimationOut:
    return AnimationOut(status=animation.status(job), progress=job.anim_progress, error_id=job.anim_error_id)


@router.post(
    "/{job_id}/animation",
    response_model=AnimationOut,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(rate_limit("render"))],
    responses={
        200: {"description": "Clip already rendered", "model": AnimationOut},
        404: {"description": "Job not found"},
        409: {"description": "Job has no built model, or the pipeline has it queued / running"},
        503: {"description": "3D builder (Blender) not available; nothing queued"},
        **RATE_LIMITED,
    },
)
def request_animation(
    job_id: uuid.UUID,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> AnimationOut:
    """Queue the MP4 clip of a built job (rendered once, then kept until a re-layout / rebuild).
    The render takes minutes; poll `GET /jobs/{id}/animation`. 200 when the clip is already ready."""
    job = get_job_or_404(db, job_id)
    try:
        blender_runner.blender_exe(settings)
    except blender_runner.BlenderUnavailable:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "3D builder not available.") from None
    try:
        animation.request_render(db, job)
    except animation.AnimationStateError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    out = _out(job)
    if out.status == "ready":
        response.status_code = status.HTTP_200_OK
    else:
        request.app.state.anim_queue.notify()
    return out


@router.get("/{job_id}/animation", response_model=AnimationOut, responses={404: {"description": "Job not found"}})
def get_animation(job_id: uuid.UUID, db: Session = Depends(get_db)) -> AnimationOut:
    return _out(get_job_or_404(db, job_id))


@router.get(
    "/{job_id}/animation.mp4",
    response_class=FileResponse,
    responses={200: {"content": {MP4_MIME: {}}}, 404: {"description": "Job or clip not found"}},
)
def get_animation_file(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> FileResponse:
    """The rendered clip by job id; the file is located via its Artifact row only. Download name from the document."""
    job = get_job_or_404(db, job_id)
    artifact = db.scalar(select(Artifact).where(Artifact.job_id == job_id, Artifact.kind == ANIMATION))
    path = storage.safe_join(settings.data_dir, artifact.path) if artifact else None
    if path is None or not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Animation not found.")
    return FileResponse(
        path, media_type=MP4_MIME, filename=download_name(job.document.orig_name, ".mp4"),
        headers={"Cache-Control": "no-cache"},  # a re-render replaces the file under the same URL
    )
