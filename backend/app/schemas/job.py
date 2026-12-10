"""Job API models and the pipeline state list."""
import uuid
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict


class JobState(StrEnum):
    uploaded = "uploaded"
    ingested = "ingested"
    extracted = "extracted"
    validated = "validated"
    review = "review"
    approved = "approved"
    laid_out = "laid_out"
    built = "built"
    failed = "failed"


class Step(StrEnum):
    """Pipeline steps the orchestrator runs (review/approve is the human's)."""

    ingest = "ingest"
    extract = "extract"
    validate = "validate"
    layout = "layout"
    build = "build"


class RunStatus(StrEnum):
    """Worker queue status of a job (separate from the pipeline state)."""

    idle = "idle"
    queued = "queued"
    running = "running"


class AnimStatus(StrEnum):
    """Animation render queue status of a job (the finished clip is its `animation` artifact)."""

    idle = "idle"
    queued = "queued"
    rendering = "rendering"
    failed = "failed"


class AnimationOut(BaseModel):
    """`none` = never rendered (or dropped by a re-layout / rebuild); `ready` = clip downloadable."""

    status: Literal["none", "queued", "rendering", "ready", "failed"]
    progress: int  # 0-100 while rendering
    error_id: str | None


class JobCreate(BaseModel):
    document_id: uuid.UUID


class JobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    document_id: uuid.UUID
    state: JobState
    error: str | None
    error_id: str | None
    run_status: RunStatus
    step: Step | None
    progress: int
    message: str | None
    next_step: Step | None  # what `POST /run` would do now (None: waiting for review, or built)
    rerun_steps: list[Step]  # allowed `from` values of `POST /rerun`
    created_at: datetime
    updated_at: datetime


class ArtifactKindOut(BaseModel):
    """Artifact summary for clients: kinds and counts only, never paths."""

    kind: str
    count: int
