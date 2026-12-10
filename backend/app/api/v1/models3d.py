import re
import uuid
from pathlib import PurePath

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.v1.jobs import get_idle_job, get_job_or_404
from app.core.config import Settings, get_app_settings
from app.core.ratelimit import RATE_LIMITED, rate_limit
from app.db.models import Artifact, Job
from app.db.session import get_db
from app.pipeline.build import BuildStateError, build_model
from app.pipeline.scene_builder import MODEL
from app.schemas.job import JobOut
from app.services import storage
from app.services.blender_runner import BlenderUnavailable

router = APIRouter(prefix="/jobs", tags=["models3d"])

GLB_MIME = "model/gltf-binary"
_UNSAFE_NAME_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def download_name(orig_name: str, ext: str = ".glb") -> str:
    """'<uploaded file stem><ext>' with only [A-Za-z0-9._-] (header-safe); 'model<ext>' when nothing is left."""
    stem = _UNSAFE_NAME_CHARS.sub("_", PurePath(orig_name).stem).strip("._")[:100]
    return f"{stem or 'model'}{ext}"


@router.post(
    "/{job_id}/build",
    response_model=JobOut,
    dependencies=[Depends(rate_limit("step"))],
    responses={
        404: {"description": "Job not found"},
        409: {"description": "Job is not laid out (or the job failed in another step)"},
        500: {"description": "Build failed (job set to failed; re-run allowed)"},
        503: {"description": "3D builder (Blender) not available; job unchanged"},
        **RATE_LIMITED,
    },
)
def build_job(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Job:
    """scene.json -> model.glb (`laid_out -> built`) in headless Blender; re-run rebuilds it.
    Debug step: synchronous (the UI uses `POST /run`)."""
    job = get_idle_job(db, job_id)
    try:
        build_model(db, settings, job)
    except BuildStateError:
        raise HTTPException(status.HTTP_409_CONFLICT, "Job cannot be built in its current state.") from None
    except BlenderUnavailable:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "3D builder not available.") from None
    return job


@router.get(
    "/{job_id}/model.glb",
    response_class=FileResponse,
    responses={200: {"content": {GLB_MIME: {}}}, 404: {"description": "Job or model not found"}},
)
def get_model(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> FileResponse:
    """The built model by job id; the file is located via its Artifact row only. Download name from the document."""
    job = get_job_or_404(db, job_id)
    artifact = db.scalar(select(Artifact).where(Artifact.job_id == job_id, Artifact.kind == MODEL))
    path = storage.safe_join(settings.data_dir, artifact.path) if artifact else None
    if path is None or not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Model not found.")
    return FileResponse(
        path, media_type=GLB_MIME, filename=download_name(job.document.orig_name),
        headers={"Cache-Control": "no-cache"},  # a rebuild replaces the file under the same URL
    )
