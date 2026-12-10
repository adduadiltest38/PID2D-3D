"""Live twin API: start (or join) a job's simulated twin, stream its snapshots, read trend history.

The simulation is a physics-lite demo (simulated data, not plant measurements). Sessions live in
memory in `app.state.twin_manager`; nothing here writes to the DB.
"""
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.api.v1.graph import artifact_text, latest_graph_text
from app.api.v1.jobs import get_job_or_404
from app.core.config import Settings, get_app_settings
from app.core.ratelimit import RATE_LIMITED, rate_limit
from app.db.session import get_db
from app.pipeline.scene_builder import SCENE
from app.schemas.graph import PIDGraph
from app.schemas.job import JobState
from app.schemas.scene import SceneSpec
from app.twin.model import build_model
from app.twin.schema import TwinHistoryOut, TwinStartOut
from app.twin.session import HISTORY_MAX_TAGS, TooManyStreams, TwinCapacityError, TwinManager, UnknownTag, source_key
from app.twin.sse import event_stream

router = APIRouter(prefix="/jobs", tags=["twin"])

TWIN_STATES = (JobState.laid_out, JobState.built)
NO_SESSION = "No live twin for this job. Start it first."


def get_twin_manager(request: Request) -> TwinManager:
    return request.app.state.twin_manager


def _live_session(manager: TwinManager, job_id: uuid.UUID):
    session = manager.get(str(job_id))
    if session is None or session.closed:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NO_SESSION)
    return session


@router.post(
    "/{job_id}/twin",
    response_model=TwinStartOut,
    dependencies=[Depends(rate_limit("twin"))],
    responses={
        404: {"description": "Job not found"},
        409: {"description": "Job has no scene yet (needs the layout step)"},
        503: {"description": "All live twin slots are in use (see Retry-After)"},
        **RATE_LIMITED,
    },
)
def start_twin(
    job_id: uuid.UUID,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    manager: TwinManager = Depends(get_twin_manager),
) -> TwinStartOut:
    """Start the job's simulated twin, or join it if it already runs on the same scene + graph.
    A twin started from an older layout is replaced (fresh start at t = 0)."""
    if get_job_or_404(db, job_id).state not in TWIN_STATES:
        raise HTTPException(status.HTTP_409_CONFLICT, "Run the layout step first.")
    scene_text = artifact_text(db, settings, job_id, SCENE)
    graph_text = latest_graph_text(db, settings, job_id)
    if scene_text is None or graph_text is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Run the layout step first.")

    def build():
        return build_model(SceneSpec.model_validate_json(scene_text), PIDGraph.model_validate_json(graph_text))

    try:
        session = manager.get_or_start(str(job_id), source_key(scene_text, graph_text), build)
    except TwinCapacityError:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "All live twin slots are in use. Try again shortly.",
            headers={"Retry-After": "30"},
        ) from None
    return session.summary


@router.get(
    "/{job_id}/twin/stream",
    response_class=StreamingResponse,
    responses={
        200: {"content": {"text/event-stream": {}}, "description": "Snapshot events (Server-Sent Events)"},
        404: {"description": "No live twin for this job"},
        429: {"description": "Too many open twin streams (see Retry-After)"},
    },
)
async def stream_twin(
    job_id: uuid.UUID,
    request: Request,
    once: bool = False,
    manager: TwinManager = Depends(get_twin_manager),
) -> StreamingResponse:
    """`event: snapshot` per tick (data = Snapshot JSON), `: keep-alive` comments, and `event: end`
    when the session stops or the stream is due for a refresh. `once=true` = one snapshot, then close.
    No DB session is held while streaming."""
    session = _live_session(manager, job_id)
    try:
        lease = manager.subscribe(session)
    except TooManyStreams:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "Too many open twin streams.", headers={"Retry-After": "5"}
        ) from None
    return StreamingResponse(
        event_stream(session, lease, once=once, is_disconnected=request.is_disconnected),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.get(
    "/{job_id}/twin/history",
    response_model=TwinHistoryOut,
    responses={404: {"description": "No live twin for this job, or unknown tag"}, 422: {"description": "Too many tags"}},
)
def twin_history(
    job_id: uuid.UUID,
    tags: str = Query("", max_length=4000, description="Comma-separated tag keys; empty = the first 20"),
    seconds: float = Query(300, gt=0, le=3600),
    manager: TwinManager = Depends(get_twin_manager),
) -> TwinHistoryOut:
    """Trend data of the live session (sim time), at most 600 points per tag."""
    session = _live_session(manager, job_id)
    keys = [t.strip() for t in tags.split(",") if t.strip()] or list(session.keys[:HISTORY_MAX_TAGS])
    if len(keys) > HISTORY_MAX_TAGS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"At most {HISTORY_MAX_TAGS} tags.")
    try:
        return session.history_series(keys, min(seconds, manager.history_s))
    except UnknownTag:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown tag.") from None
